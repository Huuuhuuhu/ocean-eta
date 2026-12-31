"""Automated tests verifying spreadsheet parsing pitfalls, state store, scheduler, AirScript checks, and API."""
from __future__ import annotations

import datetime
import io
from openpyxl import Workbook
from fastapi.testclient import TestClient
import pytest

from app.airscript import (
    AirScriptError,
    _parse_airscript_http_response,
    check_airscript_status,
    validate_webhook_url,
)
from app.auth import hash_password, verify_password, create_session_token, verify_session_token
from app.exporter import build_export_xlsx
from app.kdocs import extract_kdocs_sid
from app.main import app
from app.parser import (
    normalize_excel_date,
    parse_workbook_bytes,
    verify_iso6346,
)
from app.quota import _compute_reset_date
from app.store import StateStore
from app.sync_service import BEIJING_TZ, compute_next_sync_time, format_next_sync_label
from app.tracker import infer_carrier_from_hints, _parse_apify_item


def test_apify_four_carrier_schemas():
    oocl = _parse_apify_item("OOCU8041310", {"found": True, "arrivalTime": "2027-01-05T10:00:00", "vesselName": "OOCL FRANCE", "voyage": "051W", "portOfDischarge": "Rotterdam"}, carrier_label="OOCL")
    assert oocl is not None and oocl.latest_eta == "2027-01-05" and oocl.port_of_discharge == "Rotterdam"

    cma = _parse_apify_item("CMAU6561024", {"eta": "2027-02-08", "dischargePort": "Hamburg", "vessel": "CMA CGM LOUVRE", "voyage": "01W", "status": "In transit"}, carrier_label="CMA CGM")
    assert cma is not None and cma.latest_eta == "2027-02-08" and cma.port_of_discharge == "Hamburg"

    eg = _parse_apify_item("EGSU9532736", {"date": "2027-01-29", "location": "Antwerp", "latestStatus": "Discharged", "vessel": "EVER ALOT", "voyage": "06W", "delivered": True}, carrier_label="Evergreen")
    assert eg is not None and eg.latest_eta == "2027-01-29" and eg.is_actual_arrival is True

    cosco = _parse_apify_item("CSNU6373758", {"eta": None, "latestStatus": "Loaded at First POL", "latestDate": "2026-11-18T07:40"}, carrier_label="COSCO")
    assert cosco is not None and cosco.query_status == "no_eta" and cosco.is_actual_arrival is False

    cosco_done = _parse_apify_item("OOCU8041310", {"eta": None, "latestStatus": "Gate-out from Final Hub", "latestDate": "2026-12-30T07:34"}, carrier_label="COSCO")
    assert cosco_done is not None and cosco_done.query_status == "found" and cosco_done.latest_eta == "2026-12-30" and cosco_done.is_actual_arrival is True


def test_kdocs_sid_extraction():
    assert extract_kdocs_sid("https://www.kdocs.cn/l/ckN0Q79RzJk7") == "ckN0Q79RzJk7"
    assert extract_kdocs_sid("【金山文档】欧洲海运 https://kdocs.cn/l/ckN0Q79RzJk7?from=docs 分享") == "ckN0Q79RzJk7"
    assert extract_kdocs_sid("ckN0Q79RzJk7") == "ckN0Q79RzJk7"


def test_iso6346_check_digit_and_carrier_routing():
    valid, expected = verify_iso6346("CSNU6373758")
    assert valid is True
    assert expected == 8

    valid_bad, expected_bad = verify_iso6346("CSNU6373759")
    assert valid_bad is False
    assert expected_bad == 8

    assert infer_carrier_from_hints("CSNU6373758") == ("COSCO", False)
    assert infer_carrier_from_hints("OOCU8041310") == ("OOCL", False)
    assert infer_carrier_from_hints("CMAU6561024") == ("CMA CGM", False)
    assert infer_carrier_from_hints("EGSU9532736") == ("Evergreen", False)
    assert infer_carrier_from_hints("TRHU6929260") == ("", True)
    assert infer_carrier_from_hints("TRHU6929260", vessel_voyage="CMA CGM LOUVRE 01W") == ("CMA CGM", True)


def test_date_normalization():
    assert normalize_excel_date("46394") == "2027-01-07"
    assert normalize_excel_date("2027-01-03") == "2027-01-03"
    assert normalize_excel_date("2027/2/4") == "2027-02-04"
    assert normalize_excel_date("-15") is None
    assert _compute_reset_date("2027-01-29T23:59:59.999Z") == "2027-01-30"


def test_workbook_parser_all_seven_pitfalls():
    wb = Workbook()
    ws1 = wb.active
    ws1.title = "测试清关行"
    ws1.append(["客户代码", "EORI号", "运单号", "柜子", "服务类型", "预计到港时间", "到港时间", "客服"])
    ws1.append(["CustA", "FRCN978266427", "1001", "FS261473-EGSU9532736", "欧洲海运递延直送", "=G2-TODAY()", "2027-01-27", "小艺"])
    ws1.append(["CustRail", "FRCN111111111", "1002", "S261-CSNU6373758", "欧洲快铁递延直送", "=G3-TODAY()", "2027-01-25", "小艺"])
    ws1.append(["CustB1", "DE123456", "1003", "S261153-CMAU6561024", "欧洲递延海派", "=G4-TODAY()", 46421, "凯蒂"])
    ws1.append(["CustB2", "DE654321", "1004", "S261153-CMAU6561024", "欧洲递延海派", "=G5-TODAY()", "2027-02-04", "凯蒂"])
    ws1.append(["CustNoBox", "FRCN999988887", "1005", "", "欧洲递延海卡", "=G6-TODAY()", "2027-02-10", "橘子"])

    buf = io.BytesIO()
    wb.save(buf)

    parsed = parse_workbook_bytes(buf.getvalue(), cutoff_date="2027-01-01")
    assert len(parsed.sheets) == 1
    sh = parsed.sheets[0]
    assert sh.eta_column_header == "到港时间"
    assert sh.skipped_non_ocean_rows == 1
    assert sh.active_ocean_rows == 4
    assert sh.unique_containers == 2
    assert parsed.unique_containers == ["EGSU9532736", "CMAU6561024"]

    assert "CMAU6561024" in parsed.conflicting_containers
    assert parsed.conflicting_containers["CMAU6561024"] == ["2027-02-03", "2027-02-04"]

    no_box_row = [r for r in parsed.rows if r.customer == "CustNoBox"][0]
    assert no_box_row.container_no == ""


def test_password_scrypt_and_session():
    pw = "妹妹海运核对@2027 "
    h = hash_password(pw)
    assert verify_password(pw, h) is True
    assert verify_password("wrong", h) is False

    tok = create_session_token("unit-test-secret", ttl_seconds=60)
    assert verify_session_token(tok, "unit-test-secret") is True
    assert verify_session_token(tok, "other-secret") is False


def test_scheduler_next_0800_beijing_time():
    morning_before = datetime.datetime(2026, 12, 31, 7, 45, 0, tzinfo=BEIJING_TZ)
    nxt1 = compute_next_sync_time(morning_before, hour=8, minute=0)
    assert nxt1 == datetime.datetime(2026, 12, 31, 8, 0, 0, tzinfo=BEIJING_TZ)
    assert format_next_sync_label(morning_before, hour=8, minute=0) == "今日 08:00"

    afternoon = datetime.datetime(2026, 12, 31, 13, 30, 0, tzinfo=BEIJING_TZ)
    nxt2 = compute_next_sync_time(afternoon, hour=8, minute=0)
    assert nxt2 == datetime.datetime(2027, 1, 1, 8, 0, 0, tzinfo=BEIJING_TZ)
    assert format_next_sync_label(afternoon, hour=8, minute=0) == "明日 08:00"


def test_airscript_url_validation_and_file_matching():
    import httpx

    valid_url = "https://www.kdocs.cn/api/v3/ide/file/523751827098/script/V2-abc123/sync_task"
    sid_url = "https://www.kdocs.cn/api/v3/ide/file/ckN0Q79RzJk7/script/V2-2mtnpm/sync_task"
    assert validate_webhook_url(valid_url) == valid_url
    assert validate_webhook_url(sid_url) == sid_url

    with pytest.raises(AirScriptError):
        validate_webhook_url("http://www.kdocs.cn/api/v3/ide/file/1/script/2/sync_task")

    with pytest.raises(AirScriptError):
        validate_webhook_url("https://evil.example.com/api/v3/ide/file/1/script/2/sync_task")

    st_ok = check_airscript_status(valid_url, "tok_123", active_file_id=523751827098)
    assert st_ok["configured"] is True and st_ok["matches_file"] is True

    st_sid_ok = check_airscript_status(sid_url, "tok_123", active_sid="ckN0Q79RzJk7")
    assert st_sid_ok["configured"] is True and st_sid_ok["matches_file"] is True

    st_sid_mismatch = check_airscript_status(sid_url, "tok_123", active_sid="cAnotherDoc99")
    assert st_sid_mismatch["configured"] is True and st_sid_mismatch["matches_file"] is False

    # Verify real AirScript v3 `status: "finished"` + `data.logs` JSON extraction
    resp_finished = httpx.Response(
        200,
        json={
            "status": "finished",
            "error": "",
            "data": {
                "result": "[Undefined]",
                "logs": [
                    {"level": "info", "args": ['{"ok":true,"updated_rows":3,"details":[]}']},
                ],
            },
        },
    )
    parsed_ok = _parse_airscript_http_response(resp_finished)
    assert parsed_ok["ok"] is True and parsed_ok["updated_rows"] == 3

    # Verify expired/invalid token HTTP 403 `ApiTokenNotExists` raises `token_expired`
    resp_expired = httpx.Response(
        403,
        json={"errno": 10000, "result": "ApiTokenNotExists"},
    )
    with pytest.raises(AirScriptError) as exc_info:
        _parse_airscript_http_response(resp_expired)
    assert exc_info.value.error_code == "token_expired"
    assert "已过期或失效" in str(exc_info.value)


def test_state_store_and_state_api(tmp_path, monkeypatch):
    monkeypatch.setenv("OCEAN_ETA_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("OCEAN_ETA_DISABLE_SCHEDULER", "1")
    monkeypatch.setenv("OCEAN_ETA_REQUIRE_AUTH", "0")
    monkeypatch.setenv("KDOCS_AIRSCRIPT_WEBHOOK_URL", "")
    monkeypatch.setenv("KDOCS_AIRSCRIPT_TOKEN", "")

    store = StateStore(tmp_path)
    snap_a = {
        "queried_at": "2026-12-31 08:00:05",
        "trigger": "auto",
        "api_ready": True,
        "meta": {
            "sid": "ckN0Q79RzJk7",
            "canonical_url": "https://www.kdocs.cn/l/ckN0Q79RzJk7",
            "file_id": 523751827098,
            "fname": "欧洲海运税号备案情况(1).xlsx",
        },
        "sheets": [],
        "rows": [{"sheet_name": "ASL最新", "row_number": 185, "container_no": "CMAU6561024", "booking_no": "", "table_eta": "2027-02-04"}],
        "unique_containers": ["CMAU6561024"],
        "conflicting_containers": {},
        "tracks": {"CMAU6561024": {"container_no": "CMAU6561024", "query_status": "found", "latest_eta": "2027-02-08"}},
    }
    store.save_snapshot("ckN0Q79RzJk7", snap_a, make_active=True)

    # Promote a second link
    store.promote_active_link(
        sid="cSecondTable99",
        canonical_url="https://www.kdocs.cn/l/cSecondTable99",
        fname="二月新表.xlsx",
        queried_at="2026-12-31 10:00:00",
    )

    with TestClient(app) as client:
        r_state = client.get("/api/state")
        assert r_state.status_code == 200
        body = r_state.json()
        assert body["active_sid"] == "cSecondTable99"
        assert len(body["history"]) == 2

        # Fetch historical snapshot by sid without spending quota
        r_hist = client.get("/api/state?sid=ckN0Q79RzJk7")
        assert r_hist.status_code == 200
        assert r_hist.json()["snapshot"]["meta"]["fname"] == "欧洲海运税号备案情况(1).xlsx"

        # Delete second history entry -> falls back cleanly to remaining history entry
        r_del = client.delete("/api/history/cSecondTable99")
        assert r_del.status_code == 200
        assert r_del.json()["active_sid"] == "ckN0Q79RzJk7"

        # Writeback without configured AirScript credentials returns clear 400 message
        r_wb = client.post(
            "/api/writeback",
            json={
                "sid": "ckN0Q79RzJk7",
                "kdocs_url": "https://www.kdocs.cn/l/ckN0Q79RzJk7",
                "updates": [
                    {
                        "sheet_name": "ASL最新",
                        "key": "CMAU6561024",
                        "new_eta": "2027-02-08",
                        "old_dates": ["2027-02-04"],
                    }
                ],
            },
        )
        assert r_wb.status_code == 400
        detail = r_wb.json()["detail"]
        detail_msg = detail["message"] if isinstance(detail, dict) else str(detail)
        assert "AirScript" in detail_msg


def test_health_and_export_endpoints(monkeypatch):
    monkeypatch.setenv("OCEAN_ETA_DISABLE_SCHEDULER", "1")
    with TestClient(app) as client:
        r = client.get("/health")
        assert r.status_code == 200
        data = r.json()
        assert data["status"] == "ok"
        assert data["service"] == "ocean-eta"
        assert "airscript" in data["providers_configured"]

    xlsx_bytes = build_export_xlsx(
        {
            "rows": [
                {
                    "sheet_name": "ASL最新",
                    "row_number": 185,
                    "customer": "HZXJ2023",
                    "waybill": "10711927",
                    "fba_no": "",
                    "raw_container_cell": "S261153-CMAU6561024",
                    "container_no": "CMAU6561024",
                    "check_digit_valid": True,
                    "table_eta": "2027-02-04",
                }
            ],
            "tracks": {
                "CMAU6561024": {
                    "resolved_carrier": "CMA CGM",
                    "is_leased": False,
                    "query_status": "found",
                    "latest_eta": "2027-02-08",
                    "is_actual_arrival": False,
                    "vessel_voyage": "CMA CGM LOUVRE / 01W",
                    "port_of_discharge": "Rotterdam",
                    "latest_event": "Departed Yantian",
                }
            },
            "conflicting_containers": {},
        }
    )
    assert xlsx_bytes.startswith(b"PK\x03\x04")
