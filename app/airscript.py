"""Kingsoft Docs AirScript 2.0 Webhook write-back client and validation."""
from __future__ import annotations

import json
import re
from typing import Any
from urllib.parse import urlparse

import httpx

_WEBHOOK_FILE_ID_RE = re.compile(r"/file/(\d+)/script/")
_ALLOWED_HOSTS = ("www.kdocs.cn", "kdocs.cn", "airsheet.wps.cn")


class AirScriptError(Exception):
    """User-facing error raised when calling Kingsoft Docs AirScript Webhook."""


def validate_webhook_url(webhook_url: str) -> str:
    url = (webhook_url or "").strip()
    if not url:
        raise AirScriptError("服务端尚未配置金山文档 AirScript Webhook 链接")
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https" or not (
        host in _ALLOWED_HOSTS or host.endswith(".kdocs.cn") or host.endswith(".wps.cn")
    ):
        raise AirScriptError("AirScript Webhook 链接域名不合法（必须为 https://www.kdocs.cn/...）")
    return url


def check_airscript_status(
    webhook_url: str,
    token: str,
    *,
    active_file_id: int = 0,
) -> dict[str, Any]:
    """Check whether AirScript write-back is configured and matches `active_file_id`."""
    url = (webhook_url or "").strip()
    tok = (token or "").strip()
    if not url or not tok:
        return {
            "configured": False,
            "matches_file": False,
            "reason": "未配置 AirScript Webhook 或脚本令牌",
        }

    try:
        validate_webhook_url(url)
    except AirScriptError as exc:
        return {
            "configured": False,
            "matches_file": False,
            "reason": str(exc),
        }

    m = _WEBHOOK_FILE_ID_RE.search(url)
    if m and active_file_id > 0:
        webhook_fid = int(m.group(1))
        if webhook_fid != active_file_id:
            return {
                "configured": True,
                "matches_file": False,
                "reason": "当前打开的表格与已配置回写脚本的表格不是同一个文件",
            }

    return {
        "configured": True,
        "matches_file": True,
        "reason": "",
    }


async def execute_airscript_writeback(
    *,
    webhook_url: str,
    token: str,
    updates: list[dict[str, Any]],
    active_file_id: int = 0,
    cutoff_date: str = "",
) -> dict[str, Any]:
    """Invoke Kingsoft Docs AirScript `/sync_task` Webhook to update confirmed ETA cells."""
    status = check_airscript_status(webhook_url, token, active_file_id=active_file_id)
    if not status["configured"]:
        raise AirScriptError(status["reason"] or "服务端尚未配置金山文档 AirScript 回写令牌")
    if not status["matches_file"]:
        raise AirScriptError(status["reason"] or "当前表格与 AirScript 回写脚本不匹配")

    if not updates:
        raise AirScriptError("未选择需要写入的记录")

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
        raise AirScriptError(f"连接金山文档脚本接口失败：{exc}") from exc

    if resp.status_code in (401, 403):
        raise AirScriptError("金山文档脚本令牌（AirScript-Token）无效或已过期，请在表格脚本编辑器中重新生成")
    if resp.status_code == 404:
        raise AirScriptError("AirScript Webhook 地址不存在，请确认脚本位于「文档共享脚本」下")
    if resp.status_code != 200:
        raise AirScriptError(f"金山文档脚本接口返回 HTTP {resp.status_code}")

    try:
        body = resp.json()
    except ValueError as exc:
        raise AirScriptError("金山文档脚本返回格式异常") from exc

    err = body.get("error")
    if err or body.get("status") not in ("success", "ok", None):
        detail = body.get("error_details") or err or body.get("result") or "未知脚本错误"
        raise AirScriptError(f"金山文档脚本执行出错：{detail}")

    data_obj = body.get("data") if isinstance(body.get("data"), dict) else {}
    script_result = data_obj.get("result")
    if isinstance(script_result, str):
        try:
            script_result = json.loads(script_result)
        except ValueError:
            pass

    # Fallback: check console.log JSON marker in data.logs if `data.result` was omitted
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
            raise AirScriptError(str(script_result.get("error") or "脚本未能定位到目标列"))
        return {
            "ok": True,
            "updated_rows": int(script_result.get("updated_rows") or 0),
            "details": script_result.get("details") or [],
        }

    return {
        "ok": True,
        "updated_rows": len(updates),
        "details": [],
    }
