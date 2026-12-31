"""Apify monthly credit & usage lookup with light in-memory TTL caching."""
from __future__ import annotations

import datetime
import time
from typing import Any, Optional

import httpx

from app.tracker import _get_outbound_proxy

_CACHE_TTL_SECONDS = 60.0
_cached_quota: Optional[dict[str, Any]] = None
_cached_at_mono: float = 0.0
_cached_token_fingerprint: str = ""


def invalidate_quota_cache() -> None:
    """Clear cached Apify balance so post-query balance refreshes immediately."""
    global _cached_quota, _cached_at_mono
    _cached_quota = None
    _cached_at_mono = 0.0


def _compute_reset_date(end_at_iso: str) -> str:
    """Convert Apify cycle `endAt` (e.g. `2027-01-29T23:59:59.999Z`) to reset date `YYYY-MM-DD`."""
    if not end_at_iso or len(end_at_iso) < 10:
        return ""
    try:
        end_date = datetime.date.fromisoformat(end_at_iso[:10])
        return (end_date + datetime.timedelta(days=1)).isoformat()
    except ValueError:
        return end_at_iso[:10]


async def fetch_apify_quota(api_token: str, *, force_refresh: bool = False) -> dict[str, Any]:
    """Return remaining Apify monthly USD balance without exposing credentials."""
    global _cached_quota, _cached_at_mono, _cached_token_fingerprint

    tok = (api_token or "").strip()
    if not tok:
        return {
            "configured": False,
            "remaining_usd": None,
            "limit_usd": None,
            "used_usd": None,
            "reset_date": "",
            "estimated_per_query_usd": "0.06~0.09",
        }

    fp = tok[-6:]
    now_mono = time.monotonic()
    if (
        not force_refresh
        and _cached_quota is not None
        and _cached_token_fingerprint == fp
        and (now_mono - _cached_at_mono) < _CACHE_TTL_SECONDS
    ):
        return _cached_quota

    timeout = httpx.Timeout(connect=8.0, read=10.0, write=8.0, pool=8.0)
    try:
        async with httpx.AsyncClient(proxy=_get_outbound_proxy(), timeout=timeout) as client:
            resp = await client.get(
                "https://api.apify.com/v2/users/me/limits",
                headers={"Authorization": f"Bearer {tok}"},
            )
            if resp.status_code != 200:
                return {
                    "configured": True,
                    "remaining_usd": None,
                    "limit_usd": None,
                    "used_usd": None,
                    "reset_date": "",
                    "estimated_per_query_usd": "0.06~0.09",
                    "error": f"HTTP {resp.status_code}",
                }
            payload = resp.json().get("data") or {}
            limits = payload.get("limits") or {}
            current = payload.get("current") or {}
            cycle = payload.get("monthlyUsageCycle") or {}

            limit_usd = float(limits.get("maxMonthlyUsageUsd") or 5.0)
            used_usd = float(current.get("monthlyUsageUsd") or 0.0)
            remaining_usd = round(max(0.0, limit_usd - used_usd), 2)
            reset_date = _compute_reset_date(str(cycle.get("endAt") or ""))

            result = {
                "configured": True,
                "remaining_usd": remaining_usd,
                "limit_usd": round(limit_usd, 2),
                "used_usd": round(used_usd, 3),
                "reset_date": reset_date,
                "estimated_per_query_usd": "0.06~0.09",
            }
            _cached_quota = result
            _cached_at_mono = now_mono
            _cached_token_fingerprint = fp
            return result
    except (httpx.HTTPError, ValueError, TypeError) as exc:
        return {
            "configured": True,
            "remaining_usd": None,
            "limit_usd": None,
            "used_usd": None,
            "reset_date": "",
            "estimated_per_query_usd": "0.06~0.09",
            "error": str(exc),
        }
