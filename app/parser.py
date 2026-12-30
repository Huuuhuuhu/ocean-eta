r"""Ultra-fast `.xlsx` XML parser implementing all 7 real-world customs table rules.

Rules handled:
1. Dynamic header lookup across top rows (never hardcode column letters).
2. Distinguish true `到港时间` date columns from countdown formula columns (`=I10-TODAY()`).
3. Normalize mixed Excel serial integer dates (`46394` -> `2027-01-07`) and text dates.
4. Skip non-ocean rows (`铁`, `快铁`, `铁卡`, `铁路`, `空运`, `空派`, `卡航`) via `服务类型`.
5. Extract clean 11-char container numbers (`[A-Z]{3}U\d{7}`) strictly from container columns,
   never scanning `EORI` (`FRCN...`) or `VAT`, plus ISO 6346 check-digit typo detection.
6. Deduplicate unique containers across all active sheets per request.
7. Flag intra-table same-container ETA conflicts (e.g. `CMAU6561024` having two different dates).
"""
from __future__ import annotations

import datetime
import io
import re
import xml.etree.ElementTree as ET
import zipfile
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Optional

_NS = {
    "main": "http://schemas.openxmlformats.org/spreadsheetml/2006/main",
}
_REL_ID_ATTR = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"

# Standard ISO 6346 freight container pattern (equipment category U/J/Z, overwhelmingly U)
_CONTAINER_RE = re.compile(r"([A-Z]{3}U\d{7})")
_COL_LETTERS_RE = re.compile(r"([A-Z]+)")

_NON_OCEAN_KEYWORDS = ("快铁", "铁卡", "铁路", "中欧铁", "空运", "空派", "卡航", "铁派")

# ISO 6346 letter weights (multiples of 11 skipped: 11, 22, 33)
_ISO6346_CHAR_MAP: dict[str, int] = {}
_val = 10
for _ch in "ABCDEFGHIJKLMNOPQRSTUVWXYZ":
    if _val in (11, 22, 33):
        _val += 1
    _ISO6346_CHAR_MAP[_ch] = _val
    _val += 1


def compute_iso6346_check_digit(container_no: str) -> Optional[int]:
    """Compute expected 11th check digit for a 10+1 char ISO 6346 container number."""
    c = container_no.strip().upper()
    if len(c) != 11 or not c[:4].isalpha() or not c[4:].isdigit():
        return None
    total = 0
    for idx in range(10):
        ch = c[idx]
        w = _ISO6346_CHAR_MAP[ch] if idx < 4 else int(ch)
        total += w * (1 << idx)
    rem = total % 11
    return 0 if rem == 10 else rem


def verify_iso6346(container_no: str) -> tuple[bool, Optional[int]]:
    """Return (is_valid, expected_digit)."""
    expected = compute_iso6346_check_digit(container_no)
    if expected is None:
        return False, None
    return int(container_no[-1]) == expected, expected


def normalize_excel_date(raw_val: str, *, reference_year: int = 2027) -> Optional[str]:
    """Convert Excel serial integer or various date strings into `YYYY-MM-DD`."""
    if not raw_val:
        return None
    s = str(raw_val).strip()
    if not s:
        return None

    # 1. Excel serial date number (e.g., 46394 or 46394.0 -> 2027-01-07)
    # Valid range roughly 2015-01-01 (42005) to 2040-12-31 (51501)
    if re.fullmatch(r"\d{5}(?:\.\d+)?", s):
        serial = int(float(s))
        if 42000 <= serial <= 52000:
            dt = datetime.date(1899, 12, 30) + datetime.timedelta(days=serial)
            return dt.isoformat()

    # 2. ISO / slash / dot full date: 2027-01-03, 2027/1/3, 2027.01.03, 2027年1月3日
    m = re.search(r"(20\d{2})[-/.年](\d{1,2})[-/.月](\d{1,2})", s)
    if m:
        try:
            return datetime.date(int(m.group(1)), int(m.group(2)), int(m.group(3))).isoformat()
        except ValueError:
            return None

    # 3. Short month-day format like "1月15日"
    m2 = re.fullmatch(r"(\d{1,2})月(\d{1,2})日?", s)
    if m2:
        try:
            return datetime.date(reference_year, int(m2.group(1)), int(m2.group(2))).isoformat()
        except ValueError:
            return None

    return None


def is_non_ocean_service(service_text: str) -> bool:
    if not service_text:
        return False
    s = service_text.strip()
    if any(kw in s for kw in _NON_OCEAN_KEYWORDS):
        return True
    # Bare "铁" without "海"
    if "铁" in s and "海" not in s:
        return True
    return False


@dataclass
class ShipmentRow:
    sheet_name: str
    row_number: int
    broker_name: str
    customer: str
    waybill: str
    fba_no: str
    service_type: str
    cs_name: str
    filing_status: str
    raw_container_cell: str
    batch_code: str
    container_no: str
    booking_no: str
    check_digit_valid: bool
    expected_check_digit: Optional[int]
    vessel_voyage: str
    explicit_carrier: str
    port_of_discharge: str
    table_eta: str  # YYYY-MM-DD


@dataclass
class SheetSummary:
    sheet_name: str
    total_rows: int
    active_ocean_rows: int
    with_container_rows: int
    unique_containers: int
    skipped_non_ocean_rows: int
    eta_column_header: str
    container_column_headers: list[str]


@dataclass
class ParsedWorkbook:
    sheets: list[SheetSummary]
    rows: list[ShipmentRow]
    unique_containers: list[str]
    container_table_etas: dict[str, list[str]] = field(default_factory=dict)
    conflicting_containers: dict[str, list[str]] = field(default_factory=dict)


def parse_workbook_bytes(
    xlsx_bytes: bytes,
    *,
    cutoff_date: Optional[str] = None,
) -> ParsedWorkbook:
    """Parse `.xlsx` bytes and extract active ocean shipments across all sheets.

    `cutoff_date`: ISO `YYYY-MM-DD` minimum `table_eta` to treat a row as active.
    Defaults to today's local date (`YYYY-MM-DD`).
    """
    today = datetime.date.today()
    min_date = cutoff_date or today.isoformat()

    with zipfile.ZipFile(io.BytesIO(xlsx_bytes), "r") as zf:
        shared_strings = _read_shared_strings(zf)
        sheet_targets = _read_sheet_targets(zf)

        sheet_summaries: list[SheetSummary] = []
        all_rows: list[ShipmentRow] = []

        for sheet_name, target in sheet_targets:
            if target not in zf.namelist():
                continue
            summary, srows = _parse_single_sheet(
                zf.read(target),
                sheet_name=sheet_name,
                shared_strings=shared_strings,
                min_date=min_date,
                ref_year=today.year,
            )
            if summary is not None:
                sheet_summaries.append(summary)
                all_rows.extend(srows)

    # Deduplicate containers and detect same-container table ETA conflicts
    eta_sets: dict[str, set[str]] = defaultdict(set)
    ordered_containers: list[str] = []
    seen_c: set[str] = set()

    for r in all_rows:
        key = r.booking_no or r.container_no
        if key:
            if key not in seen_c:
                seen_c.add(key)
                ordered_containers.append(key)
            if r.table_eta:
                eta_sets[key].add(r.table_eta)

    container_table_etas = {c: sorted(dates) for c, dates in eta_sets.items()}
    conflicting = {c: dates for c, dates in container_table_etas.items() if len(dates) > 1}

    return ParsedWorkbook(
        sheets=sheet_summaries,
        rows=all_rows,
        unique_containers=ordered_containers,
        container_table_etas=container_table_etas,
        conflicting_containers=conflicting,
    )


def _read_shared_strings(zf: zipfile.ZipFile) -> list[str]:
    if "xl/sharedStrings.xml" not in zf.namelist():
        return []
    root = ET.fromstring(zf.read("xl/sharedStrings.xml"))
    out: list[str] = []
    for si in root.findall("main:si", _NS):
        out.append("".join((t.text or "") for t in si.findall(".//main:t", _NS)))
    return out


def _read_sheet_targets(zf: zipfile.ZipFile) -> list[tuple[str, str]]:
    wb_root = ET.fromstring(zf.read("xl/workbook.xml"))
    rels_root = ET.fromstring(zf.read("xl/_rels/workbook.xml.rels"))
    rel_map = {rel.attrib["Id"]: rel.attrib["Target"] for rel in rels_root}

    sheets: list[tuple[str, str]] = []
    for s in wb_root.findall(".//main:sheet", _NS):
        name = s.attrib.get("name", "")
        rid = s.attrib.get(_REL_ID_ATTR, "")
        target = rel_map.get(rid, "").lstrip("/")
        if not target.startswith("xl/"):
            target = "xl/" + target
        sheets.append((name, target))
    return sheets


def _clean_header(text: str) -> str:
    return re.sub(r"\s+", "", text or "").strip()


def _parse_single_sheet(
    xml_bytes: bytes,
    *,
    sheet_name: str,
    shared_strings: list[str],
    min_date: str,
    ref_year: int,
) -> tuple[Optional[SheetSummary], list[ShipmentRow]]:
    root = ET.fromstring(xml_bytes)
    xml_rows = root.findall(".//main:row", _NS)
    if not xml_rows:
        return None, []

    def decode_row(row_el: ET.Element) -> dict[str, tuple[str, str]]:
        """Return col_letter -> (value_str, formula_str)."""
        cells: dict[str, tuple[str, str]] = {}
        for c in row_el.findall("main:c", _NS):
            ref = c.attrib.get("r", "")
            m = _COL_LETTERS_RE.match(ref)
            if not m:
                continue
            col = m.group(1)
            ctype = c.attrib.get("t", "")
            v_el = c.find("main:v", _NS)
            f_el = c.find("main:f", _NS)
            val = v_el.text if (v_el is not None and v_el.text is not None) else ""
            if ctype == "s" and val.isdigit():
                idx = int(val)
                val = shared_strings[idx] if 0 <= idx < len(shared_strings) else ""
            elif ctype == "inlineStr":
                val = "".join((t.text or "") for t in c.findall(".//main:t", _NS))
            formula = f_el.text if (f_el is not None and f_el.text is not None) else ""
            if val or formula:
                cells[col] = (val.strip(), formula.strip())
        return cells

    # 1. Detect header row among first 5 XML rows
    header_idx = -1
    headers: dict[str, str] = {}
    header_keywords = {"到港时间", "预计到港时间", "柜子", "箱号", "柜号", "SO", "SO号", "SO号码", "订舱号", "提单号", "运单", "运单号", "用户名", "客户代码", "VAT", "VAT号", "EORI", "EORI号"}

    for idx in range(min(5, len(xml_rows))):
        cand = {col: _clean_header(vf[0]) for col, vf in decode_row(xml_rows[idx]).items() if vf[0]}
        hits = sum(1 for h in cand.values() if h in header_keywords)
        if hits >= 2:
            header_idx = idx
            headers = cand
            break

    if header_idx < 0:
        return None, []

    data_xml_rows = xml_rows[header_idx + 1 :]
    decoded_data: list[tuple[int, dict[str, tuple[str, str]]]] = []
    for r_el in data_xml_rows:
        rnum = int(r_el.attrib.get("r", "0") or 0)
        d = decode_row(r_el)
        if any(vf[0] for vf in d.values()):
            decoded_data.append((rnum, d))

    if not decoded_data:
        return None, []

    # 2. Identify true ETA column (avoiding `=I10-TODAY()` countdown formula columns!)
    eta_candidates: list[tuple[int, str, str]] = []  # (priority, col, header_name)
    for col, h in headers.items():
        if h in ("到港时间", "到港日期", "表内到港时间", "原到港时间"):
            eta_candidates.append((1, col, h))
        elif h in ("预计到港时间", "预计到港日期", "预计到港", "ETA"):
            eta_candidates.append((2, col, h))

    eta_candidates.sort(key=lambda x: x[0])
    chosen_eta_col = ""
    chosen_eta_header = ""

    # Inspect sample values & formulas in candidate columns
    sample_slice = decoded_data[-80:] if len(decoded_data) > 80 else decoded_data
    for _prio, col, h in eta_candidates:
        today_formulas = 0
        valid_dates = 0
        for _rnum, cells in sample_slice:
            val, formula = cells.get(col, ("", ""))
            if "TODAY" in formula.upper():
                today_formulas += 1
            elif normalize_excel_date(val, reference_year=ref_year):
                valid_dates += 1
        if today_formulas > 0 and valid_dates == 0:
            # Definitely a countdown formula column like `预计到港时间` in 海派 / 欧速清（4）!
            continue
        if valid_dates > 0 or not chosen_eta_col:
            chosen_eta_col = col
            chosen_eta_header = h
            if valid_dates > 0:
                break

    if not chosen_eta_col:
        return None, []

    # 3. Map remaining columns dynamically (strictly excluding EORI / VAT from container columns!)
    container_cols: list[str] = []
    booking_cols: list[str] = []
    eori_vat_cols: set[str] = set()
    broker_col = ""
    customer_col = ""
    waybill_col = ""
    fba_col = ""
    service_col = ""
    cs_col = ""
    status_col = ""
    vessel_col = ""
    carrier_col = ""
    pod_col = ""

    for col, h in headers.items():
        hl = h.upper()
        if "EORI" in hl or "VAT" in hl or "税号" in h:
            eori_vat_cols.add(col)
            continue
        if h in ("柜子", "箱号", "柜号", "集装箱号", "集装箱", "柜号/箱号") or hl in ("CONTAINER", "CONTAINERNO"):
            container_cols.append(col)
        elif hl in ("SO", "SO号", "SO号码", "BOOKING", "BOOKINGNO", "BL", "MBL", "B/L") or h in ("订舱号", "提单号", "主提单号", "船东单号"):
            booking_cols.append(col)
        elif h in ("清关代理", "代理"):
            broker_col = broker_col or col
        elif h in ("客户代码", "用户名", "客户", "客户名称", "客户名"):
            customer_col = customer_col or col
        elif h in ("运单号", "运单", "单号"):
            waybill_col = waybill_col or col
        elif "FBA" in hl:
            fba_col = fba_col or col
        elif h in ("服务类型", "渠道", "运输方式", "产品类型"):
            service_col = service_col or col
        elif h in ("客服", "业务员", "跟单"):
            cs_col = cs_col or col
        elif h in ("备案状态", "状态", "清关状态"):
            status_col = status_col or col
        elif h in ("船名航次", "船名", "船名/航次"):
            vessel_col = vessel_col or col
        elif h in ("船司", "船公司", "承运人") or hl == "CARRIER":
            carrier_col = carrier_col or col
        elif h in ("目的港", "卸货港", "到港港口") or hl == "POD":
            pod_col = pod_col or col

    # 4. Iterate rows, filter by date & ocean service, clean container numbers
    active_rows: list[ShipmentRow] = []
    skipped_non_ocean = 0
    sheet_containers: set[str] = set()

    for rnum, cells in decoded_data:
        raw_eta = cells.get(chosen_eta_col, ("", ""))[0]
        norm_eta = normalize_excel_date(raw_eta, reference_year=ref_year)

        # Extract container across designated container columns ONLY
        raw_box_parts: list[str] = []
        for ccol in container_cols:
            if ccol not in eori_vat_cols:
                v = cells.get(ccol, ("", ""))[0]
                if v:
                    raw_box_parts.append(v)
        raw_container_cell = " / ".join(raw_box_parts)
        m_box = _CONTAINER_RE.search(raw_container_cell.upper())
        container_no = m_box.group(1) if m_box else ""

        booking_parts: list[str] = []
        for bcol in booking_cols:
            if bcol not in eori_vat_cols:
                bv = cells.get(bcol, ("", ""))[0]
                if bv:
                    booking_parts.append(bv.strip().upper())
        booking_no = booking_parts[0] if booking_parts else ""

        # Filter out historical rows older than min_date
        if not norm_eta or norm_eta < min_date:
            continue

        service_val = cells.get(service_col, ("", ""))[0] if service_col else ""
        if is_non_ocean_service(service_val):
            skipped_non_ocean += 1
            continue

        batch_code = ""
        if container_no and raw_container_cell:
            prefix_part = raw_container_cell.upper().split(container_no, 1)[0].strip(" -_:/")
            if prefix_part:
                batch_code = prefix_part

        cd_valid = True
        cd_expected: Optional[int] = None
        if container_no:
            cd_valid, cd_expected = verify_iso6346(container_no)

        track_key = booking_no or container_no
        if track_key:
            sheet_containers.add(track_key)

        active_rows.append(
            ShipmentRow(
                sheet_name=sheet_name,
                row_number=rnum,
                broker_name=(cells.get(broker_col, ("", ""))[0] if broker_col else "") or sheet_name,
                customer=cells.get(customer_col, ("", ""))[0] if customer_col else "",
                waybill=cells.get(waybill_col, ("", ""))[0] if waybill_col else "",
                fba_no=cells.get(fba_col, ("", ""))[0] if fba_col else "",
                service_type=service_val,
                cs_name=cells.get(cs_col, ("", ""))[0] if cs_col else "",
                filing_status=cells.get(status_col, ("", ""))[0] if status_col else "",
                raw_container_cell=raw_container_cell,
                batch_code=batch_code,
                container_no=container_no,
                booking_no=booking_no,
                check_digit_valid=cd_valid,
                expected_check_digit=cd_expected,
                vessel_voyage=cells.get(vessel_col, ("", ""))[0] if vessel_col else "",
                explicit_carrier=cells.get(carrier_col, ("", ""))[0] if carrier_col else "",
                port_of_discharge=cells.get(pod_col, ("", ""))[0] if pod_col else "",
                table_eta=norm_eta,
            )
        )

    # Skip pure archive sheets with zero active rows and zero skipped rows
    if not active_rows and skipped_non_ocean == 0:
        return None, []

    summary = SheetSummary(
        sheet_name=sheet_name,
        total_rows=len(decoded_data),
        active_ocean_rows=len(active_rows),
        with_container_rows=sum(1 for r in active_rows if (r.booking_no or r.container_no)),
        unique_containers=len(sheet_containers),
        skipped_non_ocean_rows=skipped_non_ocean,
        eta_column_header=chosen_eta_header,
        container_column_headers=[headers[c] for c in (container_cols + booking_cols)],
    )
    return summary, active_rows
