"""Automated tests verifying spreadsheet parsing pitfalls, auth, health, and Excel export."""
from __future__ import annotations

import io
from openpyxl import Workbook
from fastapi.testclient import TestClient

from app.auth import hash_password, verify_password, create_session_token, verify_session_token
from app.exporter import build_export_xlsx
from app.kdocs import extract_kdocs_sid
from app.main import app
from app.parser import (
    compute_iso6346_check_digit,
    normalize_excel_date,
    parse_workbook_bytes,
    verify_iso6346,
)
from app.tracker import infer_carrier_from_hints, _parse_apify_item


def test_apify_four_carrier_schemas():
    # OOCL schema
    oocl = _parse_apify_item("OOCU8041310", {"found": True, "arrivalTime": "2027-01-05T10:00:00", "vesselName": "OOCL FRANCE", "voyage": "051W", "portOfDischarge": "Rotterdam"}, carrier_label="OOCL")
    assert oocl is not None and oocl.latest_eta == "2027-01-05" and oocl.port_of_discharge == "Rotterdam"

    # CMA CGM schema
    cma = _parse_apify_item("CMAU6561024", {"eta": "2027-02-08", "dischargePort": "Hamburg", "vessel": "CMA CGM LOUVRE", "voyage": "01W", "status": "In transit"}, carrier_label="CMA CGM")
    assert cma is not None and cma.latest_eta == "2027-02-08" and cma.port_of_discharge == "Hamburg"

    # Evergreen schema
    eg = _parse_apify_item("EGSU9532736", {"date": "2027-01-29", "location": "Antwerp", "latestStatus": "Discharged", "vessel": "EVER ALOT", "voyage": "06W", "delivered": True}, carrier_label="Evergreen")
    assert eg is not None and eg.latest_eta == "2027-01-29" and eg.is_actual_arrival is True

    # COSCO container-only schema (no ETA yet -> status=no_eta)
    cosco = _parse_apify_item("CSNU6373758", {"eta": None, "latestStatus": "Loaded at First POL", "latestDate": "2026-11-18T07:40"}, carrier_label="COSCO")
    assert cosco is not None and cosco.query_status == "no_eta" and cosco.is_actual_arrival is False

    # COSCO already gated out at final hub (no ETA, but actual arrival -> uses latestDate)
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


def test_workbook_parser_all_seven_pitfalls():
    wb = Workbook()

    # Sheet 1: Mixed countdown formula column `预计到港时间`, rail rows, EORI false-positive trap,
    # batch-prefixed container numbers, mixed serial/text dates, and intra-table container date conflict!
    ws1 = wb.active
    ws1.title = "测试清关行"
    ws1.append(["客户代码", "EORI号", "运单号", "柜子", "服务类型", "预计到港时间", "到港时间", "客服"])
    # Row 2: Valid ocean LCL row with batch prefix & EORI looking like FRCN...
    ws1.append(["CustA", "FRCN978266427", "1001", "FS261473-EGSU9532736", "欧洲海运递延直送", "=G2-TODAY()", "2027-01-27", "小艺"])
    # Row 3: Rail row -> must be skipped!
    ws1.append(["CustRail", "FRCN111111111", "1002", "S261-CSNU6373758", "欧洲快铁递延直送", "=G3-TODAY()", "2027-01-25", "小艺"])
    # Row 4 & Row 5: Same container CMAU6561024 with conflicting table ETAs (one Excel serial 46421 = 2027-02-03, one string 2027-02-04)
    ws1.append(["CustB1", "DE123456", "1003", "S261153-CMAU6561024", "欧洲递延海派", "=G4-TODAY()", 46421, "凯蒂"])
    ws1.append(["CustB2", "DE654321", "1004", "S261153-CMAU6561024", "欧洲递延海派", "=G5-TODAY()", "2027-02-04", "凯蒂"])
    # Row 6: Ocean row without container number yet ( make sure EORI `FRCN...` is NOT mistakenly extracted!)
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

    # Check conflict flagged on CMAU6561024
    assert "CMAU6561024" in parsed.conflicting_containers
    assert parsed.conflicting_containers["CMAU6561024"] == ["2027-02-03", "2027-02-04"]

    # Verify EORI was NOT extracted for CustNoBox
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


def test_health_and_export_endpoints():
    client = TestClient(app)
    r = client.get("/health")
    assert r.status_code == 200
    data = r.json()
    assert data["status"] == "ok"
    assert data["service"] == "ocean-eta"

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
