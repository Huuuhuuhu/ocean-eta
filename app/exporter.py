"""In-memory Excel (`.xlsx`) exporter generating a clean, color-coded arrival check workbook."""
from __future__ import annotations

import io
from collections import defaultdict
from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter


def build_export_xlsx(payload: dict) -> bytes:
    """Build a two-sheet styled `.xlsx` report purely in memory (`io.BytesIO`)."""
    wb = Workbook()
    ws_detail = wb.active
    ws_detail.title = "在途海运到港核对明细"
    ws_containers = wb.create_sheet(title="按货柜去重汇总")

    header_fill = PatternFill("solid", fgColor="0F172A")
    header_font = Font(name="Microsoft YaHei", size=10, bold=True, color="FFFFFF")
    body_font = Font(name="Microsoft YaHei", size=10, color="1E293B")
    bold_font = Font(name="Microsoft YaHei", size=10, bold=True, color="0F172A")

    fill_delay = PatternFill("solid", fgColor="FFE4E6")    # Rose-100: Delayed
    fill_early = PatternFill("solid", fgColor="DCFCE7")    # Emerald-100: Early
    fill_arrived = PatternFill("solid", fgColor="DBEAFE")  # Blue-100: Arrived (ATA)
    fill_conflict = PatternFill("solid", fgColor="FEF3C7") # Amber-100: Table conflict / Check

    thin_side = Side(border_style="thin", color="E2E8F0")
    border = Border(left=thin_side, right=thin_side, top=thin_side, bottom=thin_side)

    rows = payload.get("rows") or []
    tracks = payload.get("tracks") or {}
    conflicts = payload.get("conflicting_containers") or {}

    # --- Sheet 1: Shipment-level detail ---
    detail_headers = [
        "清关代理(Sheet)",
        "原表行号",
        "客户/用户名",
        "运单号",
        "FBA单号",
        "原柜子字段",
        "标准11位箱号",
        "识别船司",
        "船名航次",
        "目的港",
        "表内原到港时间",
        "最新查询到港(ETA/ATA)",
        "变动天数(+延误/-提前)",
        "状态与核对提醒",
        "最新物流节点",
    ]
    ws_detail.append(detail_headers)
    _style_header_row(ws_detail, len(detail_headers), header_fill, header_font)

    grouped_by_cno: dict[str, list[dict]] = defaultdict(list)

    for r in rows:
        cno = r.get("container_no") or ""
        if cno:
            grouped_by_cno[cno].append(r)

        tr = tracks.get(cno) or {}
        latest_eta = tr.get("latest_eta") or ""
        is_ata = bool(tr.get("is_actual_arrival"))
        resolved_carrier = tr.get("resolved_carrier") or r.get("explicit_carrier") or ""
        if cno and tr.get("is_leased") and resolved_carrier:
            carrier_disp = f"{resolved_carrier} (租箱)"
        elif cno and tr.get("is_leased"):
            carrier_disp = "租箱(待识别)"
        else:
            carrier_disp = resolved_carrier

        diff_days = _calc_diff(r.get("table_eta", ""), latest_eta)
        diff_str = _format_diff(diff_days)

        notes: list[str] = []
        row_fill = None
        if not cno:
            notes.append("表内暂无箱号")
        else:
            if not r.get("check_digit_valid", True):
                notes.append(f"⚠️箱号校验位疑似笔误(应为{r.get('expected_check_digit')})")
                row_fill = fill_conflict
            if cno in conflicts:
                notes.append(f"⚠️同柜表内日期不一致({' / '.join(conflicts[cno])})")
                row_fill = fill_conflict
            qstatus = tr.get("query_status", "")
            if qstatus == "demo":
                notes.append("演示模拟数据")
            elif qstatus == "unconfigured":
                notes.append("未配置查船API Key")
            elif qstatus in ("not_found", "error"):
                notes.append("暂未查到·请人工核对")
                row_fill = row_fill or fill_conflict

            if is_ata:
                notes.insert(0, "已实际到港(ATA)")
                row_fill = row_fill or fill_arrived
            elif diff_days is not None and diff_days > 0:
                notes.insert(0, f"延误 {diff_days} 天")
                row_fill = fill_delay
            elif diff_days is not None and diff_days < 0:
                notes.insert(0, f"提前 {abs(diff_days)} 天")
                row_fill = fill_early
            elif diff_days == 0 and latest_eta:
                notes.insert(0, "船期正常无变动")

        ws_detail.append(
            [
                r.get("sheet_name", ""),
                r.get("row_number", ""),
                r.get("customer", ""),
                r.get("waybill", ""),
                r.get("fba_no", ""),
                r.get("raw_container_cell", ""),
                cno,
                carrier_disp,
                tr.get("vessel_voyage") or r.get("vessel_voyage") or "",
                tr.get("port_of_discharge") or r.get("port_of_discharge") or "",
                r.get("table_eta", ""),
                f"{latest_eta} (ATA)" if (latest_eta and is_ata) else latest_eta,
                diff_str,
                "；".join(notes),
                tr.get("latest_event", ""),
            ]
        )
        curr_idx = ws_detail.max_row
        for col_i in range(1, len(detail_headers) + 1):
            cell = ws_detail.cell(row=curr_idx, column=col_i)
            cell.font = bold_font if col_i in (7, 11, 12, 13) else body_font
            cell.border = border
            if row_fill is not None:
                cell.fill = row_fill

    ws_detail.freeze_panes = "A2"
    ws_detail.auto_filter.ref = f"A1:{get_column_letter(len(detail_headers))}{max(1, ws_detail.max_row)}"
    _auto_fit_columns(ws_detail)

    # --- Sheet 2: Container-level deduplicated summary ---
    cnt_headers = [
        "标准11位箱号",
        "识别船司",
        "是否租箱",
        "关联票数",
        "涉及清关代理(Sheet)",
        "表内原到港日期",
        "最新查询到港(ETA/ATA)",
        "变动天数",
        "船名航次",
        "目的港",
        "最新物流节点",
        "涉及客户列表",
    ]
    ws_containers.append(cnt_headers)
    _style_header_row(ws_containers, len(cnt_headers), header_fill, header_font)

    for cno, rlist in grouped_by_cno.items():
        tr = tracks.get(cno) or {}
        table_dates = sorted({r.get("table_eta", "") for r in rlist if r.get("table_eta")})
        sheets_set = sorted({r.get("sheet_name", "") for r in rlist if r.get("sheet_name")})
        customers = sorted({r.get("customer", "") for r in rlist if r.get("customer")})
        latest_eta = tr.get("latest_eta") or ""
        is_ata = bool(tr.get("is_actual_arrival"))
        diff_days = _calc_diff(table_dates[-1] if table_dates else "", latest_eta)

        row_fill = None
        if len(table_dates) > 1:
            row_fill = fill_conflict
        elif diff_days is not None and diff_days > 0:
            row_fill = fill_delay
        elif diff_days is not None and diff_days < 0:
            row_fill = fill_early
        elif is_ata:
            row_fill = fill_arrived

        ws_containers.append(
            [
                cno,
                tr.get("resolved_carrier") or tr.get("inferred_carrier") or "",
                "是(租箱)" if tr.get("is_leased") else "自有箱",
                len(rlist),
                " / ".join(sheets_set),
                " ⚠️冲突: ".join(table_dates) if len(table_dates) > 1 else (table_dates[0] if table_dates else ""),
                f"{latest_eta} (ATA)" if (latest_eta and is_ata) else latest_eta,
                _format_diff(diff_days),
                tr.get("vessel_voyage") or "",
                tr.get("port_of_discharge") or "",
                tr.get("latest_event") or "",
                "、".join(customers[:12]) + (" 等" if len(customers) > 12 else ""),
            ]
        )
        curr_idx = ws_containers.max_row
        for col_i in range(1, len(cnt_headers) + 1):
            cell = ws_containers.cell(row=curr_idx, column=col_i)
            cell.font = bold_font if col_i in (1, 6, 7, 8) else body_font
            cell.border = border
            if row_fill is not None:
                cell.fill = row_fill

    ws_containers.freeze_panes = "A2"
    ws_containers.auto_filter.ref = f"A1:{get_column_letter(len(cnt_headers))}{max(1, ws_containers.max_row)}"
    _auto_fit_columns(ws_containers)

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _style_header_row(ws, col_count: int, fill: PatternFill, font: Font) -> None:
    ws.row_dimensions[1].height = 24
    for col_i in range(1, col_count + 1):
        c = ws.cell(row=1, column=col_i)
        c.fill = fill
        c.font = font
        c.alignment = Alignment(vertical="center", horizontal="left")


def _auto_fit_columns(ws) -> None:
    for col in ws.columns:
        max_len = 10
        col_letter = get_column_letter(col[0].column)
        for cell in col[:250]:
            val = str(cell.value or "")
            # Approximate CJK double width
            width = sum(2 if ord(ch) > 127 else 1 for ch in val)
            if width > max_len:
                max_len = width
        ws.column_dimensions[col_letter].width = min(max_len + 4, 44)


def _calc_diff(table_eta: str, latest_eta: str):
    if not table_eta or not latest_eta:
        return None
    import datetime as _dt
    try:
        return (_dt.date.fromisoformat(latest_eta[:10]) - _dt.date.fromisoformat(table_eta[:10])).days
    except ValueError:
        return None


def _format_diff(diff_days) -> str:
    if diff_days is None:
        return ""
    if diff_days > 0:
        return f"+{diff_days}天 (延误)"
    if diff_days < 0:
        return f"{diff_days}天 (提前)"
    return "0天 (准点)"
