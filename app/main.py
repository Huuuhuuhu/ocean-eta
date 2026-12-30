"""FastAPI application entry point for Ocean ETA.

Aligned with `server-port-deploy` conventions:
- Binds to `127.0.0.1:18xxx` behind Nginx.
- Desensitized `GET /health` endpoint (never exposes keys or hashes).
- Signed HttpOnly cookie login when `OCEAN_ETA_PASSWORD_HASH` is configured.
- Stateless SSE streaming query (`POST /api/query/stream`) with `X-Accel-Buffering: no`.
- In-memory `.xlsx` export (`POST /api/export`) requiring zero writable disk directories.
"""
from __future__ import annotations

import dataclasses
import datetime
import json
from pathlib import Path
from typing import AsyncIterator, Optional
from urllib.parse import quote

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from app import __version__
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
from app.tracker import track_containers_stream

STATIC_DIR = Path(__file__).resolve().parent / "static"

# Optional in-memory dev-only API keys set via loopback browser UI during local testing
_LOCAL_DEV_KEYS: dict[str, str] = {
    "track17_api_key": "",
    "apify_api_token": "",
}

app = FastAPI(
    title="Ocean ETA - 金山文档海运到港自动核对看板",
    version=__version__,
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)

app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


def _effective_keys() -> tuple[str, str]:
    s = load_settings()
    t17 = s.track17_api_key or (_LOCAL_DEV_KEYS["track17_api_key"] if s.allow_local_key_test else "")
    apify = s.apify_api_token or (_LOCAL_DEV_KEYS["apify_api_token"] if s.allow_local_key_test else "")
    return t17, apify


def _is_pure_local_loopback(request: Request) -> bool:
    peer = request.client.host if request.client else ""
    if peer not in ("127.0.0.1", "::1", "testclient"):
        return False
    # If forwarded through Nginx from external client, X-Forwarded-For / X-Real-IP will be set
    if request.headers.get("x-forwarded-for") or request.headers.get("x-real-ip"):
        return False
    return True


def require_authenticated(request: Request) -> None:
    s = load_settings()
    if not s.require_auth:
        return
    if not s.password_hash:
        raise HTTPException(
            status_code=503,
            detail="服务端已启用认证保护，但尚未通过加密凭据库配置 OCEAN_ETA_PASSWORD_HASH",
        )
    token = request.cookies.get(SESSION_COOKIE_NAME)
    if not verify_session_token(token, s.session_secret):
        raise HTTPException(status_code=401, detail="请先输入访问口令登录")


class LoginRequest(BaseModel):
    password: str = Field(..., min_length=1, max_length=256)


class LocalKeysRequest(BaseModel):
    track17_api_key: str = Field(default="", max_length=256)
    apify_api_token: str = Field(default="", max_length=256)


class QueryRequest(BaseModel):
    kdocs_url: str = Field(..., min_length=4, max_length=512)
    lookback_days: int = Field(default=0, ge=0, le=90)
    mode: str = Field(default="auto")  # "auto" | "live" | "demo"


class ExportRequest(BaseModel):
    fname: str = Field(default="海运到港核对结果.xlsx", max_length=120)
    rows: list[dict]
    tracks: dict[str, dict]
    conflicting_containers: dict[str, list[str]] = Field(default_factory=dict)


@app.get("/health")
async def health_check() -> dict:
    s = load_settings()
    t17, apify = _effective_keys()
    return {
        "status": "ok",
        "service": "ocean-eta",
        "version": __version__,
        "auth_required": s.require_auth,
        "providers_configured": {
            "track17": bool(t17),
            "apify": bool(apify),
        },
    }


@app.get("/")
async def index_page() -> FileResponse:
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/api/auth/status")
async def auth_status(request: Request) -> dict:
    s = load_settings()
    t17, apify = _effective_keys()
    authenticated = True
    if s.require_auth:
        token = request.cookies.get(SESSION_COOKIE_NAME)
        authenticated = bool(s.password_hash) and verify_session_token(token, s.session_secret)

    return {
        "auth_required": s.require_auth,
        "authenticated": authenticated,
        "default_kdocs_url": s.default_kdocs_url if (authenticated or not s.require_auth) else "",
        "providers_configured": {
            "track17": bool(t17),
            "apify": bool(apify),
        },
        "can_set_local_keys": bool(s.allow_local_key_test and _is_pure_local_loopback(request)),
    }


@app.post("/api/auth/login")
async def auth_login(body: LoginRequest, request: Request, response: Response) -> dict:
    s = load_settings()
    if not s.password_hash:
        if not s.require_auth:
            return {"ok": True, "authenticated": True}
        raise HTTPException(status_code=503, detail="服务端尚未配置访问口令哈希")

    ip = client_ip_from_request(request)
    check_login_rate_limit(ip)

    if not verify_password(body.password, s.password_hash):
        record_login_failure(ip)
        raise HTTPException(status_code=401, detail="访问口令不正确")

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


@app.post("/api/local-keys")
async def update_local_dev_keys(
    body: LocalKeysRequest,
    request: Request,
    _auth: None = Depends(require_authenticated),
) -> dict:
    s = load_settings()
    if not (s.allow_local_key_test and _is_pure_local_loopback(request)):
        raise HTTPException(status_code=403, detail="仅本地回环调试模式允许临时设置内存测试 Key")
    _LOCAL_DEV_KEYS["track17_api_key"] = body.track17_api_key.strip()
    _LOCAL_DEV_KEYS["apify_api_token"] = body.apify_api_token.strip()
    t17, apify = _effective_keys()
    return {
        "ok": True,
        "providers_configured": {
            "track17": bool(t17),
            "apify": bool(apify),
        },
    }


@app.post("/api/query/stream")
async def query_kdocs_stream(
    body: QueryRequest,
    _auth: None = Depends(require_authenticated),
) -> StreamingResponse:
    s = load_settings()
    t17, apify = _effective_keys()

    cutoff_dt = datetime.date.today() - datetime.timedelta(days=body.lookback_days)
    cutoff_iso = cutoff_dt.isoformat()

    effective_mode = body.mode
    if effective_mode == "auto":
        effective_mode = "live"

    def sse_event(event_type: str, data: dict) -> str:
        return f"event: {event_type}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"

    async def event_generator() -> AsyncIterator[str]:
        yield sse_event("progress", {"stage": "kdocs_fetch", "message": "正在直连金山文档获取实时最新版本..."})
        try:
            meta, xlsx_bytes = await fetch_kdocs_xlsx(body.kdocs_url, wps_sid=s.kdocs_wps_sid)
        except KDocsError as exc:
            yield sse_event("error", {"message": str(exc)})
            return
        except Exception as exc:
            yield sse_event("error", {"message": f"读取金山文档异常：{exc}"})
            return

        yield sse_event(
            "progress",
            {
                "stage": "parsing",
                "message": f"已拉取《{meta.fname}》(版本 v{meta.fver})，正在解析活跃海运表...",
            },
        )

        try:
            parsed = parse_workbook_bytes(xlsx_bytes, cutoff_date=cutoff_iso)
        except Exception as exc:
            yield sse_event("error", {"message": f"解析表格结构失败：{exc}"})
            return

        # Build deduplicated container tracking specs
        specs_by_cno: dict[str, dict[str, str]] = {}
        for r in parsed.rows:
            if r.container_no and r.container_no not in specs_by_cno:
                specs_by_cno[r.container_no] = {
                    "container_no": r.container_no,
                    "explicit_carrier": r.explicit_carrier,
                    "vessel_voyage": r.vessel_voyage,
                    "sample_table_eta": r.table_eta,
                }

        # Immediately send parsed workbook & rows so table renders right away!
        yield sse_event(
            "workbook",
            {
                "meta": dataclasses.asdict(meta),
                "cutoff_date": cutoff_iso,
                "mode": effective_mode,
                "providers_configured": {"track17": bool(t17), "apify": bool(apify)},
                "sheets": [dataclasses.asdict(sh) for sh in parsed.sheets],
                "rows": [dataclasses.asdict(r) for r in parsed.rows],
                "unique_containers": parsed.unique_containers,
                "container_table_etas": parsed.container_table_etas,
                "conflicting_containers": parsed.conflicting_containers,
            },
        )

        total_c = len(specs_by_cno)
        if total_c == 0:
            yield sse_event("complete", {"tracked_count": 0, "mode": effective_mode})
            return

        actors = {
            "OOCL": s.apify_oocl_actor,
            "COSCO": s.apify_cosco_actor,
            "CMA CGM": s.apify_cma_actor,
            "Evergreen": s.apify_evergreen_actor,
        }

        done_c = 0
        async for tr in track_containers_stream(
            list(specs_by_cno.values()),
            mode=effective_mode,
            track17_api_key=t17,
            apify_api_token=apify,
            apify_actors=actors,
        ):
            done_c += 1
            yield sse_event(
                "track_item",
                {
                    "done": done_c,
                    "total": total_c,
                    "result": tr.to_dict(),
                },
            )

        yield sse_event("complete", {"tracked_count": done_c, "mode": effective_mode})

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@app.post("/api/export")
async def export_updated_excel(
    body: ExportRequest,
    _auth: None = Depends(require_authenticated),
) -> Response:
    xlsx_data = build_export_xlsx(body.model_dump())
    today_str = datetime.date.today().strftime("%Y%m%d")
    base_name = body.fname.replace(".xlsx", "").strip() or "海运到港核对"
    out_name = f"{base_name}_船期核对_{today_str}.xlsx"
    encoded_name = quote(out_name)
    return Response(
        content=xlsx_data,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={
            "Content-Disposition": f"attachment; filename*=UTF-8''{encoded_name}",
        },
    )
