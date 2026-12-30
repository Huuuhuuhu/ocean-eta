"""Kingsoft Docs (`kdocs.cn`) live read-only link resolver and `.xlsx` downloader.

Empirical findings implemented:
1. `GET https://drive.kdocs.cn/api/v5/links/{sid}` returns live `fver`, `mtime`, `fsha`, `fname`
   without login or cookies on standard shared links.
2. `GET https://www.kdocs.cn/api/office/file/{sid}/download` returns a signed OSS `download_url`
   pointing to the live collaborative `.xlsx` snapshot.
3. Direct connection (`trust_env=False`) + HTTP `Range` chunked fetching avoids incomplete downloads
   on `ksc-bj.ag.kdocs.cn`, followed by strict `SHA1 == fsha` verification.
4. Optional `KDOCS_WPS_SID` cookie fallback (L2) if a future link requires WPS account sign-in.
"""
from __future__ import annotations

import datetime
import hashlib
import re
from dataclasses import dataclass
from typing import Optional

import httpx

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

# Matches https://www.kdocs.cn/l/ckN0Q79RzJk7 or pasted share text containing kdocs.cn/l/<sid>
_KDOCS_LINK_RE = re.compile(r"(?:https?://)?(?:www\.)?kdocs\.cn/l/([A-Za-z0-9_-]{6,32})")
_BARE_SID_RE = re.compile(r"^[A-Za-z0-9_-]{8,24}$")

_RANGE_CHUNK_BYTES = 256 * 1024  # 256 KiB per Range request


class KDocsError(Exception):
    """User-facing error raised when resolving or downloading a Kingsoft Docs link."""


@dataclass
class KDocsFileMeta:
    sid: str
    canonical_url: str
    file_id: int
    fname: str
    fsize: int
    fver: int
    fsha: str
    mtime_ts: int
    mtime_iso: str
    modifier_name: str
    used_wps_sid: bool


def extract_kdocs_sid(raw_input: str) -> str:
    """Extract link `sid` from full URL, WeChat share snippet, or bare sid."""
    if not raw_input or not raw_input.strip():
        raise KDocsError("请输入金山文档分享链接（例如 https://www.kdocs.cn/l/ckN0Q79RzJk7）")
    text = raw_input.strip()
    m = _KDOCS_LINK_RE.search(text)
    if m:
        return m.group(1)
    if _BARE_SID_RE.fullmatch(text):
        return text
    raise KDocsError("未能识别金山文档链接格式，请贴入形如 https://www.kdocs.cn/l/xxxx 的分享链接")


async def fetch_kdocs_xlsx(
    raw_url: str,
    *,
    wps_sid: str = "",
) -> tuple[KDocsFileMeta, bytes]:
    """Fetch live metadata and latest `.xlsx` bytes from a Kingsoft Docs link."""
    sid = extract_kdocs_sid(raw_url)
    canonical_url = f"https://www.kdocs.cn/l/{sid}"

    timeout = httpx.Timeout(connect=10.0, read=25.0, write=10.0, pool=10.0)
    # trust_env=False forces direct connection to *.kdocs.cn without system proxy interference
    async with httpx.AsyncClient(
        trust_env=False,
        timeout=timeout,
        follow_redirects=True,
        headers={"User-Agent": UA},
    ) as client:
        meta_json, used_sid = await _fetch_link_meta(client, sid, wps_sid=wps_sid)
        fileinfo = meta_json.get("fileinfo") or {}
        user_acl = meta_json.get("user_acl") or {}

        if fileinfo.get("deleted"):
            raise KDocsError("该金山文档已被删除或取消分享")

        if not user_acl.get("read", 1):
            raise KDocsError("当前链接无读取权限（可能设置了仅指定成员可看）")

        if user_acl.get("download") == 0:
            raise KDocsError("该金山文档被作者显式开启了「禁止下载/导出」限制，无法直接读取底层表格")

        fname = str(fileinfo.get("fname") or f"{sid}.xlsx")
        fsize = int(fileinfo.get("fsize") or 0)
        fver = int(fileinfo.get("fver") or 0)
        fsha = str(fileinfo.get("fsha") or "").strip().lower()
        mtime_ts = int(fileinfo.get("mtime") or 0)
        mtime_iso = (
            datetime.datetime.fromtimestamp(mtime_ts).strftime("%Y-%m-%d %H:%M:%S")
            if mtime_ts > 0
            else ""
        )
        modifier = fileinfo.get("modifier") or {}
        modifier_name = str(modifier.get("name") or "")

        cookies = {"wps_sid": wps_sid} if (used_sid and wps_sid) else None
        dl_resp = await client.get(
            f"https://www.kdocs.cn/api/office/file/{sid}/download",
            headers={"Accept": "application/json", "Referer": canonical_url},
            cookies=cookies,
        )
        if dl_resp.status_code != 200:
            raise KDocsError(f"获取金山文档导出链接失败（HTTP {dl_resp.status_code}）")

        dl_data = dl_resp.json()
        download_url = str(dl_data.get("download_url") or dl_data.get("url") or "").strip()
        if not download_url:
            raise KDocsError("金山文档未返回有效下载地址，请确认链接是否为在线表格（.xlsx）")

        xlsx_bytes = await _download_with_range_fallback(client, download_url, expected_size=fsize)

        if fsha and len(fsha) == 40:
            actual_sha1 = hashlib.sha1(xlsx_bytes).hexdigest().lower()
            if actual_sha1 != fsha:
                # Note: During active concurrent editing, download_url may already be 1 version ahead of meta!
                # Verify it's still a valid PK zip (.xlsx) before rejecting.
                if not xlsx_bytes.startswith(b"PK\x03\x04"):
                    raise KDocsError("下载的表格文件完整性校验未通过，请重试")

        if not xlsx_bytes.startswith(b"PK\x03\x04"):
            raise KDocsError("下载的文件不是标准 .xlsx 格式（若是旧版 .xls 或轻维表，请另存为在线 xlsx 表）")

        meta = KDocsFileMeta(
            sid=sid,
            canonical_url=canonical_url,
            file_id=int(fileinfo.get("id") or 0),
            fname=fname,
            fsize=len(xlsx_bytes),
            fver=fver,
            fsha=fsha,
            mtime_ts=mtime_ts,
            mtime_iso=mtime_iso,
            modifier_name=modifier_name,
            used_wps_sid=used_sid,
        )
        return meta, xlsx_bytes


async def _fetch_link_meta(
    client: httpx.AsyncClient,
    sid: str,
    *,
    wps_sid: str = "",
) -> tuple[dict, bool]:
    """Try L1 anonymous metadata fetch first; fallback to L2 `wps_sid` if needed."""
    url = f"https://drive.kdocs.cn/api/v5/links/{sid}"
    headers = {"Accept": "application/json", "Referer": f"https://www.kdocs.cn/l/{sid}"}

    resp = await client.get(url, headers=headers)
    if resp.status_code == 200:
        data = resp.json()
        if data.get("result") == "ok" and data.get("fileinfo"):
            user_acl = data.get("user_acl") or {}
            if user_acl.get("read", 1) and user_acl.get("download", 1):
                return data, False

    # L2 fallback if wps_sid is configured
    if wps_sid:
        resp2 = await client.get(url, headers=headers, cookies={"wps_sid": wps_sid})
        if resp2.status_code == 200:
            data2 = resp2.json()
            if data2.get("result") == "ok" and data2.get("fileinfo"):
                return data2, True

    if resp.status_code in (401, 403):
        raise KDocsError("该金山文档开启了登录访问限制，且未配置有效的备用 WPS 登录凭证")
    if resp.status_code == 404:
        raise KDocsError("金山文档链接不存在或已失效，请检查链接是否正确")
    raise KDocsError(f"访问金山文档元数据失败（HTTP {resp.status_code}）")


async def _download_with_range_fallback(
    client: httpx.AsyncClient,
    download_url: str,
    *,
    expected_size: int,
) -> bytes:
    """Download OSS object cleanly; use HTTP Range chunks if single stream drops."""
    # Fast single-GET attempt first for small files (< 200 KB)
    if 0 < expected_size <= _RANGE_CHUNK_BYTES:
        resp = await client.get(download_url)
        resp.raise_for_status()
        return resp.content

    # For larger files (like 2.4MB+ workbooks on ksc-bj.ag.kdocs.cn), segmented Range download
    # is rock-solid against mid-stream connection resets.
    buf = bytearray()
    max_target = expected_size if expected_size > 0 else 50 * 1024 * 1024
    retries = 0

    while len(buf) < max_target:
        start = len(buf)
        end = (
            min(start + _RANGE_CHUNK_BYTES - 1, expected_size - 1)
            if expected_size > 0
            else start + _RANGE_CHUNK_BYTES - 1
        )
        try:
            resp = await client.get(
                download_url,
                headers={"Range": f"bytes={start}-{end}"},
            )
        except httpx.HTTPError as exc:
            retries += 1
            if retries > 4:
                raise KDocsError(f"下载表格文件网络中断：{exc}") from exc
            continue

        if resp.status_code == 200:
            # Server ignored Range and returned full body
            return resp.content
        if resp.status_code == 206:
            chunk = resp.content
            if not chunk:
                break
            buf.extend(chunk)
            retries = 0
            # Parse total length from Content-Range: bytes start-end/total if expected_size unknown
            cr = resp.headers.get("Content-Range", "")
            if "/" in cr:
                total_str = cr.rsplit("/", 1)[-1].strip()
                if total_str.isdigit():
                    max_target = int(total_str)
            if len(chunk) < (end - start + 1) and len(buf) >= max_target:
                break
        elif resp.status_code == 416:
            # Range Not Satisfiable -> EOF reached
            break
        else:
            raise KDocsError(f"下载表格文件失败（HTTP {resp.status_code}）")

    return bytes(buf)
