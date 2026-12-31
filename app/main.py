"""FastAPI application entry point for Ocean ETA."""
from __future__ import annotations

import asyncio
import contextlib
import dataclasses
from contextlib import asynccontextmanager
import json
from pathlib import Path
import re
from typing import AsyncIterator, Optional
from urllib.parse import quote

from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from app import __version__
from app.airscript import (
    AirScriptError,
    execute_airscript_writeback,
    probe_airscript_health,
)
from app.auth import (
    SESSION_COOKIE_NAME,
    SESSION_MAX_AGE_SECONDS,
    check_login_rate_limit,
    clear_login_failures,
    client_ip_from_request,
    create_session_token,
    is_https_request,
    record_login_failure,
    verify_password,
    verify_session_token,
)
from app.config import load_settings
from app.exporter import build_export_xlsx
from app.kdocs import KDocsError, fetch_kdocs_xlsx
from app.parser import parse_workbook_bytes
from app.quota import fetch_apify_quota, invalidate_quota_cache
from app.store import StateStore
from app.sync_service import (
    QUERY_LOCK,
    build_tracking_specs,
    daily_scheduler_loop,
    format_beijing_ts,
    format_next_sync_label,
    now_beijing,
)
from app.tracker import track_containers_stream

STATIC_DIR = Path(__file__).resolve().parent / "static"
_ISO_DATE_RE = re.compile(r"^20\d{2}-\d{2}-\d{2}$")


def get_store() -> StateStore:
    return StateStore(load_settings().data_dir)


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    s = load_settings()
    sched_task: Optional[asyncio.Task[None]] = None
    if not s.disable_scheduler:
        sched_task = asyncio.create_task(daily_scheduler_loop(load_settings, get_store))
    try:
        yield
    finally:
        if sched_task is not None:
            sched_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await sched_task


app = FastAPI(
    title="海运到港日期查询",
    version=__version__,
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
    lifespan=lifespan,
)

app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


def _is_request_authenticated(request: Request) -> bool:
    s = load_settings()
    if not s.require_auth:
        return True
    token = request.cookies.get(SESSION_COOKIE_NAME)
    return bool(s.password_hash) and verify_session_token(token, s.session_secret)


def require_authenticated(request: Request) -> None:
    s = load_settings()
    if not s.require_auth:
        return
    if not s.password_hash:
        raise HTTPException(
            status_code=503,
            detail="服务端未配置访问口令哈希",
        )
    if not _is_request_authenticated(request):
        raise HTTPException(status_code=401, detail="请先输入访问口令")


class LoginRequest(BaseModel):
    password: str = Field(..., min_length=1, max_length=256)


class QueryRequest(BaseModel):
    kdocs_url: str = Field(..., min_length=4, max_length=512)


class WritebackItem(BaseModel):
    sheet_name: str = Field(..., min_length=1, max_length=120)
    key: str = Field(..., min_length=4, max_length=64)
    new_eta: str = Field(..., min_length=10, max_length=10)
    old_dates: list[str] = Field(default_factory=list)


class WritebackRequest(BaseModel):
    sid: str = Field(..., min_length=4, max_length=64)
    kdocs_url: str = Field(..., min_length=4, max_length=512)
    updates: list[WritebackItem] = Field(..., min_length=1, max_length=500)


class ExportRequest(BaseModel):
    fname: str = Field(default="海运到港日期核对.xlsx", max_length=120)
    rows: list[dict]
    tracks: dict[str, dict]
    conflicting_containers: dict[str, list[str]] = Field(default_factory=dict)


@app.get("/health")
async def health_check() -> dict:
    s = load_settings()
    return {
        "status": "ok",
        "service": "ocean-eta",
        "version": __version__,
        "auth_required": s.require_auth,
        "providers_configured": {
            "track17": bool(s.track17_api_key),
            "apify": bool(s.apify_api_token),
            "airscript": bool(s.airscript_webhook_url and s.airscript_token),
        },
    }


@app.get("/")
async def index_page() -> FileResponse:
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/api/auth/status")
async def auth_status(request: Request) -> dict:
    s = load_settings()
    authenticated = _is_request_authenticated(request)
    store = get_store()
    active_url = store.get_active_url(s.default_kdocs_url) if authenticated else ""
    return {
        "auth_required": s.require_auth,
        "authenticated": authenticated,
        "default_kdocs_url": active_url,
        "api_ready": bool(s.track17_api_key or s.apify_api_token),
    }


@app.get("/api/state")
async def app_state(
    request: Request,
    sid: Optional[str] = Query(default=None, max_length=64),
) -> dict:
    """Return initial page state: active link, history, cached snapshot, schedule & writeback readiness."""
    s = load_settings()
    authenticated = _is_request_authenticated(request)
    if not authenticated:
        return {
            "auth_required": s.require_auth,
            "authenticated": False,
            "api_ready": False,
            "active_kdocs_url": "",
            "active_sid": "",
            "history": [],
            "snapshot": None,
            "next_auto_sync": "",
            "sync_time_str": "",
            "writeback": {"configured": False, "matches_file": False, "reason": ""},
        }

    store = get_store()
    view = store.get_view_state(s.default_kdocs_url, requested_sid=sid)
    snapshot = view["snapshot"]
    snap_meta = (snapshot or {}).get("meta") or {}
    file_id = int(snap_meta.get("file_id") or 0)
    snap_sid = str(snap_meta.get("sid") or view["active_sid"] or "")
    wb_status = await probe_airscript_health(
        s.airscript_webhook_url,
        s.airscript_token,
        active_file_id=file_id,
        active_sid=snap_sid,
    )
    sync_time_str = f"{s.daily_sync_hour:02d}:{s.daily_sync_minute:02d}"
    next_sync = format_next_sync_label(
        now_beijing(),
        hour=s.daily_sync_hour,
        minute=s.daily_sync_minute,
    )

    return {
        "auth_required": s.require_auth,
        "authenticated": True,
        "api_ready": bool(s.track17_api_key or s.apify_api_token),
        "active_kdocs_url": view["active_kdocs_url"],
        "active_sid": view["active_sid"],
        "history": view["history"],
        "snapshot": snapshot,
        "next_auto_sync": next_sync,
        "sync_time_str": sync_time_str,
        "writeback": wb_status,
    }


@app.get("/api/quota")
async def quota_status(
    force: bool = Query(default=False),
    _auth: None = Depends(require_authenticated),
) -> dict:
    s = load_settings()
    return await fetch_apify_quota(s.apify_api_token, force_refresh=force)


@app.delete("/api/history/{sid}")
async def remove_history_item(
    sid: str,
    _auth: None = Depends(require_authenticated),
) -> dict:
    s = load_settings()
    store = get_store()
    updated = store.delete_history(sid.strip(), s.default_kdocs_url)
    return {"ok": True, **updated}


@app.post("/api/auth/login")
async def auth_login(body: LoginRequest, request: Request, response: Response) -> dict:
    s = load_settings()
    if not s.password_hash:
        if not s.require_auth:
            return {"ok": True, "authenticated": True}
        raise HTTPException(status_code=503, detail="服务端尚未配置访问口令")

    ip = client_ip_from_request(request)
    check_login_rate_limit(ip)

    if not verify_password(body.password, s.password_hash):
        record_login_failure(ip)
        raise HTTPException(status_code=401, detail="口令不正确")

    clear_login_failures(ip)
    token = create_session_token(s.session_secret, ttl_seconds=SESSION_MAX_AGE_SECONDS)
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=token,
        max_age=SESSION_MAX_AGE_SECONDS,
        httponly=True,
        samesite="lax",
        secure=is_https_request(request),
        path="/",
    )
    return {"ok": True, "authenticated": True}


@app.post("/api/auth/logout")
async def auth_logout(response: Response) -> dict:
    response.delete_cookie(key=SESSION_COOKIE_NAME, path="/")
    return {"ok": True}


@app.post("/api/query/stream")
async def query_kdocs_stream(
    body: QueryRequest,
    _auth: None = Depends(require_authenticated),
) -> StreamingResponse:
    s = load_settings()
    store = get_store()
    cutoff_iso = now_beijing().date().isoformat()

    def sse_event(event_type: str, data: dict) -> str:
        return f"event: {event_type}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"

    async def event_generator() -> AsyncIterator[str]:
        if QUERY_LOCK.locked():
            yield sse_event("progress", {"message": "正在等待当前查询任务完成..."})

        async with QUERY_LOCK:
            yield sse_event("progress", {"message": "正在读取在线表格..."})
            try:
                meta, xlsx_bytes = await fetch_kdocs_xlsx(body.kdocs_url, wps_sid=s.kdocs_wps_sid)
            except KDocsError as exc:
                yield sse_event("error", {"message": str(exc)})
                return
            except Exception as exc:
                yield sse_event("error", {"message": f"读取表格失败：{exc}"})
                return

            try:
                parsed = parse_workbook_bytes(xlsx_bytes, cutoff_date=cutoff_iso)
            except Exception as exc:
                yield sse_event("error", {"message": f"解析表格失败：{exc}"})
                return

            queried_at = format_beijing_ts()
            store.promote_active_link(
                sid=meta.sid,
                canonical_url=meta.canonical_url,
                fname=meta.fname,
                queried_at=queried_at,
            )

            specs_by_cno = build_tracking_specs(parsed.rows)
            meta_dict = dataclasses.asdict(meta)
            sheets_list = [dataclasses.asdict(sh) for sh in parsed.sheets]
            rows_list = [dataclasses.asdict(r) for r in parsed.rows if (r.booking_no or r.container_no)]
            wb_status = await probe_airscript_health(
                s.airscript_webhook_url,
                s.airscript_token,
                active_file_id=meta.file_id,
                active_sid=meta.sid,
            )
            cur_history = store.get_view_state(s.default_kdocs_url)["history"]

            yield sse_event(
                "workbook",
                {
                    "meta": meta_dict,
                    "api_ready": bool(s.track17_api_key or s.apify_api_token),
                    "sheets": sheets_list,
                    "rows": rows_list,
                    "unique_containers": parsed.unique_containers,
                    "conflicting_containers": parsed.conflicting_containers,
                    "queried_at": queried_at,
                    "trigger": "manual",
                    "writeback": wb_status,
                    "history": cur_history,
                },
            )

            total_c = len(specs_by_cno)
            tracks: dict[str, dict] = {}
            done_c = 0

            if total_c > 0:
                actors = {
                    "OOCL": s.apify_oocl_actor,
                    "COSCO": s.apify_cosco_actor,
                    "CMA CGM": s.apify_cma_actor,
                    "Evergreen": s.apify_evergreen_actor,
                }
                async for tr in track_containers_stream(
                    list(specs_by_cno.values()),
                    track17_api_key=s.track17_api_key,
                    apify_api_token=s.apify_api_token,
                    apify_actors=actors,
                ):
                    done_c += 1
                    tr_dict = tr.to_dict()
                    tracks[tr.container_no] = tr_dict
                    yield sse_event(
                        "track_item",
                        {
                            "done": done_c,
                            "total": total_c,
                            "result": tr_dict,
                        },
                    )

            finished_at = format_beijing_ts()
            snapshot = {
                "queried_at": finished_at,
                "trigger": "manual",
                "api_ready": bool(s.track17_api_key or s.apify_api_token),
                "meta": meta_dict,
                "sheets": sheets_list,
                "rows": rows_list,
                "unique_containers": parsed.unique_containers,
                "conflicting_containers": parsed.conflicting_containers,
                "tracks": tracks,
            }
            store.save_snapshot(meta.sid, snapshot, make_active=True)

            invalidate_quota_cache()
            quota = await fetch_apify_quota(s.apify_api_token, force_refresh=True)
            final_history = store.get_view_state(s.default_kdocs_url)["history"]

            yield sse_event(
                "complete",
                {
                    "tracked_count": done_c,
                    "queried_at": finished_at,
                    "trigger": "manual",
                    "quota": quota,
                    "history": final_history,
                },
            )

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@app.post("/api/writeback")
async def writeback_to_kdocs(
    body: WritebackRequest,
    _auth: None = Depends(require_authenticated),
) -> dict:
    """Write user-confirmed ETA updates back to Kingsoft Docs via AirScript, then refresh table rows."""
    s = load_settings()
    store = get_store()

    normalized_updates: list[dict] = []
    for item in body.updates:
        eta = item.new_eta.strip()
        if not _ISO_DATE_RE.fullmatch(eta):
            raise HTTPException(status_code=400, detail=f"非法日期格式：{eta}")
        normalized_updates.append(
            {
                "sheet_name": item.sheet_name.strip(),
                "key": item.key.strip().upper(),
                "new_eta": eta,
                "old_dates": [d.strip() for d in item.old_dates if _ISO_DATE_RE.fullmatch(d.strip())],
            }
        )

    existing_view = store.get_view_state(s.default_kdocs_url, requested_sid=body.sid)
    existing_snap = existing_view.get("snapshot") or {}
    active_file_id = int(((existing_snap.get("meta") or {}).get("file_id")) or 0)
    cutoff_iso = now_beijing().date().isoformat()

    try:
        wb_res = await execute_airscript_writeback(
            webhook_url=s.airscript_webhook_url,
            token=s.airscript_token,
            updates=normalized_updates,
            active_file_id=active_file_id,
            active_sid=body.sid.strip(),
            cutoff_date=cutoff_iso,
        )
    except AirScriptError as exc:
        raise HTTPException(
            status_code=400,
            detail={"message": str(exc), "error_code": exc.error_code},
        ) from exc

    # Re-fetch KDocs spreadsheet ($0 Apify cost) so UI immediately reflects updated `表内到港`
    refreshed_snapshot = None
    try:
        meta, xlsx_bytes = await fetch_kdocs_xlsx(body.kdocs_url, wps_sid=s.kdocs_wps_sid)
        parsed = parse_workbook_bytes(xlsx_bytes, cutoff_date=cutoff_iso)
        refreshed_snapshot = store.refresh_snapshot_table_data(
            meta.sid,
            meta=dataclasses.asdict(meta),
            sheets=[dataclasses.asdict(sh) for sh in parsed.sheets],
            rows=[dataclasses.asdict(r) for r in parsed.rows if (r.booking_no or r.container_no)],
            unique_containers=parsed.unique_containers,
            conflicting_containers=parsed.conflicting_containers,
        )
    except Exception:
        # Even if immediate OSS re-download lags by 1s, write-back itself succeeded
        refreshed_snapshot = None

    return {
        "ok": True,
        "updated_rows": wb_res["updated_rows"],
        "details": wb_res["details"],
        "snapshot": refreshed_snapshot,
    }


@app.post("/api/export")
async def export_updated_excel(
    body: ExportRequest,
    _auth: None = Depends(require_authenticated),
) -> Response:
    xlsx_data = build_export_xlsx(body.model_dump())
    today_str = now_beijing().strftime("%Y%m%d")
    base_name = body.fname.replace(".xlsx", "").strip() or "到港日期核对"
    out_name = f"{base_name}_到港核对_{today_str}.xlsx"
    encoded_name = quote(out_name)
    return Response(
        content=xlsx_data,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={
            "Content-Disposition": f"attachment; filename*=UTF-8''{encoded_name}",
        },
    )
