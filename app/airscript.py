"""Kingsoft Docs AirScript 2.0 Webhook write-back client, validation, and proactive token health check."""
from __future__ import annotations

import json
import re
import time
from typing import Any, Optional
from urllib.parse import urlparse

import httpx

_WEBHOOK_FILE_KEY_RE = re.compile(r"/file/([A-Za-z0-9_-]+)/script/")
_ALLOWED_HOSTS = ("www.kdocs.cn", "kdocs.cn", "airsheet.wps.cn")

# Cache healthy token check for 6 hours, unhealthy check for 2 minutes (so renewals recover fast)
_HEALTH_TTL_OK_SECONDS = 6 * 3600.0
_HEALTH_TTL_ERR_SECONDS = 120.0

_cached_health: Optional[dict[str, Any]] = None
_cached_health_at_mono: float = 0.0
_cached_health_fp: str = ""

TOKEN_EXPIRED_GUIDANCE = (
    "金山文档回写脚本令牌（AirScript-Token）已过期或失效，当前无法自动改表。"
    "请打开表格「效率 → 高级开发 → AirScript脚本编辑器」，点击顶部「脚本令牌」重新生成并更新服务器配置。"
)


class AirScriptError(Exception):
    """User-facing error raised when calling Kingsoft Docs AirScript Webhook."""

    def __init__(self, message: str, *, error_code: str = "airscript_error") -> None:
        super().__init__(message)
        self.error_code = error_code


def invalidate_airscript_health_cache() -> None:
    global _cached_health, _cached_health_at_mono
    _cached_health = None
    _cached_health_at_mono = 0.0


def record_airscript_health_failure(error_code: str, message: str, *, webhook_url: str, token: str) -> None:
    """Immediately flip cached token health to unhealthy when a live call fails."""
    global _cached_health, _cached_health_at_mono, _cached_health_fp
    _cached_health_fp = f"{webhook_url}|{(token or '')[-6:]}"
    _cached_health_at_mono = time.monotonic()
    _cached_health = {
        "token_valid": False,
        "error_code": error_code,
        "alert_message": message,
    }


def validate_webhook_url(webhook_url: str) -> str:
    url = (webhook_url or "").strip()
    if not url:
        raise AirScriptError("服务端尚未配置金山文档 AirScript Webhook 链接", error_code="unconfigured")
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https" or not (
        host in _ALLOWED_HOSTS or host.endswith(".kdocs.cn") or host.endswith(".wps.cn")
    ):
        raise AirScriptError(
            "AirScript Webhook 链接域名不合法（必须为 https://www.kdocs.cn/...）",
            error_code="invalid_url",
        )
    return url


def check_airscript_status(
    webhook_url: str,
    token: str,
    *,
    active_file_id: int = 0,
    active_sid: str = "",
) -> dict[str, Any]:
    """Check static configuration & whether `webhook_url` targets the active workbook (`sid` or `file_id`)."""
    url = (webhook_url or "").strip()
    tok = (token or "").strip()
    if not url or not tok:
        return {
            "configured": False,
            "matches_file": False,
            "token_valid": None,
            "error_code": "unconfigured",
            "reason": "未配置 AirScript Webhook 或脚本令牌",
        }

    try:
        validate_webhook_url(url)
    except AirScriptError as exc:
        return {
            "configured": False,
            "matches_file": False,
            "token_valid": False,
            "error_code": exc.error_code,
            "reason": str(exc),
        }

    m = _WEBHOOK_FILE_KEY_RE.search(url)
    if m:
        file_key = m.group(1)
        if file_key.isdigit():
            if active_file_id > 0 and int(file_key) != active_file_id:
                return {
                    "configured": True,
                    "matches_file": False,
                    "token_valid": None,
                    "error_code": "file_mismatch",
                    "reason": "当前打开的表格与已配置回写脚本的表格不是同一个文件",
                }
        else:
            if active_sid and file_key != active_sid:
                return {
                    "configured": True,
                    "matches_file": False,
                    "token_valid": None,
                    "error_code": "file_mismatch",
                    "reason": "当前打开的表格与已配置回写脚本的表格不是同一个文件",
                }

    return {
        "configured": True,
        "matches_file": True,
        "token_valid": True,
        "error_code": "",
        "reason": "",
    }


def _parse_airscript_http_response(resp: httpx.Response) -> dict[str, Any]:
    """Validate HTTP status & AirScript v3 `/sync_task` JSON body (`status: 'finished'`)."""
    body: dict[str, Any] = {}
    try:
        parsed = resp.json()
        if isinstance(parsed, dict):
            body = parsed
    except ValueError:
        body = {}

    result_tag = str(body.get("result") or "")
    if (
        resp.status_code in (401, 403)
        or result_tag in ("ApiTokenNotExists", "ApiTokenExpired", "TokenExpired", "InvalidToken")
        or "token" in result_tag.lower()
    ):
        raise AirScriptError(TOKEN_EXPIRED_GUIDANCE, error_code="token_expired")

    if resp.status_code == 404 or "scriptnotexists" in result_tag.lower():
        raise AirScriptError(
            "未找到金山文档回写脚本（可能已被删除或不在「文档共享脚本」目录下），请在表格 AirScript 脚本编辑器中检查。",
            error_code="script_missing",
        )

    if resp.status_code != 200:
        raise AirScriptError(
            f"金山文档脚本接口返回异常（HTTP {resp.status_code}）",
            error_code="http_error",
        )

    if not body:
        raise AirScriptError("金山文档脚本接口返回格式异常", error_code="bad_json")

    err = body.get("error")
    status_str = body.get("status")
    if err or status_str not in ("finished", "success", "ok", None):
        detail = body.get("error_details") or err or result_tag or f"status={status_str}"
        raise AirScriptError(f"金山文档回写脚本执行出错：{detail}", error_code="script_error")

    data_obj = body.get("data") if isinstance(body.get("data"), dict) else {}
    script_result: Any = data_obj.get("result")
    if isinstance(script_result, str) and script_result not in ("", "[Undefined]"):
        try:
            script_result = json.loads(script_result)
        except ValueError:
            pass

    if not isinstance(script_result, dict):
        for log_entry in data_obj.get("logs") or []:
            if not isinstance(log_entry, dict):
                continue
            for arg in log_entry.get("args") or []:
                if isinstance(arg, str) and arg.startswith("{") and "updated_rows" in arg:
                    try:
                        script_result = json.loads(arg)
                        break
                    except ValueError:
                        pass

    if isinstance(script_result, dict):
        if script_result.get("ok") is False:
            raise AirScriptError(
                str(script_result.get("error") or "脚本未能定位到目标列"),
                error_code="script_logic_error",
            )
        return {
            "ok": True,
            "updated_rows": int(script_result.get("updated_rows") or 0),
            "details": script_result.get("details") or [],
        }

    return {
        "ok": True,
        "updated_rows": 0,
        "details": [],
    }


async def probe_airscript_health(
    webhook_url: str,
    token: str,
    *,
    active_file_id: int = 0,
    active_sid: str = "",
    force_refresh: bool = False,
) -> dict[str, Any]:
    """Run a zero-mutation (`updates: []`) dry-run check against AirScript with TTL caching.

    Detects expired/revoked `AirScript-Token` or deleted scripts proactively so the web page
    can immediately display a clear warning banner before the user even clicks write-back.
    """
    global _cached_health, _cached_health_at_mono, _cached_health_fp

    base = check_airscript_status(
        webhook_url,
        token,
        active_file_id=active_file_id,
        active_sid=active_sid,
    )
    if not base["configured"]:
        return base

    fp = f"{webhook_url.strip()}|{token.strip()[-6:]}"
    now_mono = time.monotonic()

    if not force_refresh and _cached_health is not None and _cached_health_fp == fp:
        ttl = _HEALTH_TTL_OK_SECONDS if _cached_health.get("token_valid") else _HEALTH_TTL_ERR_SECONDS
        if (now_mono - _cached_health_at_mono) < ttl:
            merged = dict(base)
            merged["token_valid"] = _cached_health["token_valid"]
            if not _cached_health["token_valid"]:
                merged["error_code"] = _cached_health["error_code"]
                merged["reason"] = _cached_health["alert_message"]
                merged["alert_message"] = _cached_health["alert_message"]
            return merged

    url = validate_webhook_url(webhook_url)
    headers = {
        "Content-Type": "application/json",
        "AirScript-Token": token.strip(),
    }
    payload = {"Context": {"argv": {"updates": []}}}

    timeout = httpx.Timeout(connect=6.0, read=12.0, write=6.0, pool=6.0)
    try:
        async with httpx.AsyncClient(trust_env=False, timeout=timeout) as client:
            resp = await client.post(url, headers=headers, json=payload)
        _parse_airscript_http_response(resp)
        health_entry = {
            "token_valid": True,
            "error_code": "",
            "alert_message": "",
        }
    except AirScriptError as exc:
        health_entry = {
            "token_valid": False,
            "error_code": exc.error_code,
            "alert_message": str(exc),
        }
    except httpx.HTTPError:
        # Transient network hiccup: don't falsely claim token expired
        return base

    _cached_health = health_entry
    _cached_health_at_mono = now_mono
    _cached_health_fp = fp

    merged = dict(base)
    merged["token_valid"] = health_entry["token_valid"]
    if not health_entry["token_valid"]:
        merged["error_code"] = health_entry["error_code"]
        merged["reason"] = health_entry["alert_message"]
        merged["alert_message"] = health_entry["alert_message"]
    return merged


async def execute_airscript_writeback(
    *,
    webhook_url: str,
    token: str,
    updates: list[dict[str, Any]],
    active_file_id: int = 0,
    active_sid: str = "",
    cutoff_date: str = "",
) -> dict[str, Any]:
    """Invoke Kingsoft Docs AirScript `/sync_task` Webhook to update confirmed ETA cells."""
    status = check_airscript_status(
        webhook_url,
        token,
        active_file_id=active_file_id,
        active_sid=active_sid,
    )
    if not status["configured"]:
        raise AirScriptError(
            status["reason"] or "服务端尚未配置金山文档 AirScript 回写令牌",
            error_code="unconfigured",
        )
    if not status["matches_file"]:
        raise AirScriptError(
            status["reason"] or "当前表格与 AirScript 回写脚本不匹配",
            error_code="file_mismatch",
        )

    if not updates:
        raise AirScriptError("未选择需要写入的记录", error_code="empty_updates")

    url = validate_webhook_url(webhook_url)
    headers = {
        "Content-Type": "application/json",
        "AirScript-Token": token.strip(),
    }
    payload = {
        "Context": {
            "argv": {
                "updates": updates,
                "cutoff_date": cutoff_date,
            }
        }
    }

    timeout = httpx.Timeout(connect=10.0, read=35.0, write=10.0, pool=10.0)
    try:
        async with httpx.AsyncClient(trust_env=False, timeout=timeout) as client:
            resp = await client.post(url, headers=headers, json=payload)
    except httpx.HTTPError as exc:
        raise AirScriptError(f"连接金山文档脚本接口失败：{exc}", error_code="network_error") from exc

    try:
        parsed_res = _parse_airscript_http_response(resp)
    except AirScriptError as exc:
        if exc.error_code in ("token_expired", "script_missing", "script_error"):
            record_airscript_health_failure(
                exc.error_code,
                str(exc),
                webhook_url=url,
                token=token,
            )
        raise

    # Mark health cache fresh & valid on successful write-back
    global _cached_health, _cached_health_at_mono, _cached_health_fp
    _cached_health = {"token_valid": True, "error_code": "", "alert_message": ""}
    _cached_health_at_mono = time.monotonic()
    _cached_health_fp = f"{url}|{token.strip()[-6:]}"
    return parsed_res
