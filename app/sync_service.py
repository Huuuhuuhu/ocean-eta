"""Unified sync execution, concurrency lock, and daily 08:00 (UTC+8) background scheduler."""
from __future__ import annotations

import asyncio
import dataclasses
import datetime
import logging
from typing import Any, Callable

from app.airscript import probe_airscript_health
from app.config import Settings
from app.kdocs import fetch_kdocs_xlsx
from app.parser import parse_workbook_bytes
from app.quota import invalidate_quota_cache
from app.store import StateStore
from app.tracker import track_containers_stream

logger = logging.getLogger("ocean_eta.sync")

# China Standard Time (UTC+8, no DST) — works identically on Windows and Linux without tzdata
BEIJING_TZ = datetime.timezone(datetime.timedelta(hours=8))

# Global lock preventing concurrent manual + scheduled Apify runs from double-charging
QUERY_LOCK = asyncio.Lock()


def now_beijing() -> datetime.datetime:
    return datetime.datetime.now(BEIJING_TZ)


def format_beijing_ts(dt: datetime.datetime | None = None) -> str:
    target = dt or now_beijing()
    return target.astimezone(BEIJING_TZ).strftime("%Y-%m-%d %H:%M:%S")


def compute_next_sync_time(
    now_bj: datetime.datetime,
    *,
    hour: int = 8,
    minute: int = 0,
) -> datetime.datetime:
    """Calculate the next daily sync datetime in Beijing timezone (`UTC+8`)."""
    bj = now_bj.astimezone(BEIJING_TZ)
    candidate = bj.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if candidate <= bj:
        candidate += datetime.timedelta(days=1)
    return candidate


def format_next_sync_label(
    now_bj: datetime.datetime,
    *,
    hour: int = 8,
    minute: int = 0,
) -> str:
    nxt = compute_next_sync_time(now_bj, hour=hour, minute=minute)
    bj = now_bj.astimezone(BEIJING_TZ)
    day_word = "今日" if nxt.date() == bj.date() else "明日"
    return f"{day_word} {nxt.strftime('%H:%M')}"


def build_tracking_specs(rows: list[Any]) -> dict[str, dict[str, str]]:
    specs_by_cno: dict[str, dict[str, str]] = {}
    for r in rows:
        tkey = r.booking_no or r.container_no
        if tkey and tkey not in specs_by_cno:
            specs_by_cno[tkey] = {
                "container_no": tkey,
                "explicit_carrier": r.explicit_carrier,
                "vessel_voyage": r.vessel_voyage,
                "sample_table_eta": r.table_eta,
            }
    return specs_by_cno


async def run_full_sync(
    kdocs_url: str,
    *,
    settings: Settings,
    store: StateStore,
    trigger: str = "auto",
) -> dict[str, Any]:
    """Execute one full KDocs fetch -> parse -> carrier tracking run and persist snapshot."""
    async with QUERY_LOCK:
        today_bj = now_beijing().date().isoformat()
        meta, xlsx_bytes = await fetch_kdocs_xlsx(kdocs_url, wps_sid=settings.kdocs_wps_sid)
        parsed = parse_workbook_bytes(xlsx_bytes, cutoff_date=today_bj)

        specs_by_cno = build_tracking_specs(parsed.rows)
        actors = {
            "OOCL": settings.apify_oocl_actor,
            "COSCO": settings.apify_cosco_actor,
            "CMA CGM": settings.apify_cma_actor,
            "Evergreen": settings.apify_evergreen_actor,
        }

        tracks: dict[str, dict[str, Any]] = {}
        if specs_by_cno:
            async for tr in track_containers_stream(
                list(specs_by_cno.values()),
                track17_api_key=settings.track17_api_key,
                apify_api_token=settings.apify_api_token,
                apify_actors=actors,
            ):
                tracks[tr.container_no] = tr.to_dict()

        invalidate_quota_cache()
        queried_at = format_beijing_ts()
        snapshot = {
            "queried_at": queried_at,
            "trigger": trigger,
            "api_ready": bool(settings.track17_api_key or settings.apify_api_token),
            "meta": dataclasses.asdict(meta),
            "sheets": [dataclasses.asdict(sh) for sh in parsed.sheets],
            "rows": [dataclasses.asdict(r) for r in parsed.rows if (r.booking_no or r.container_no)],
            "unique_containers": parsed.unique_containers,
            "conflicting_containers": parsed.conflicting_containers,
            "tracks": tracks,
        }
        store.save_snapshot(meta.sid, snapshot, make_active=True)
        if settings.airscript_webhook_url and settings.airscript_token:
            await probe_airscript_health(
                settings.airscript_webhook_url,
                settings.airscript_token,
                active_file_id=meta.file_id,
                active_sid=meta.sid,
                force_refresh=True,
            )
        return snapshot


async def daily_scheduler_loop(
    settings_getter: Callable[[], Settings],
    store_getter: Callable[[], StateStore],
) -> None:
    """Background loop running `run_full_sync` every day at configured Beijing time (08:00)."""
    while True:
        s = settings_getter()
        now_bj = now_beijing()
        next_dt = compute_next_sync_time(
            now_bj,
            hour=s.daily_sync_hour,
            minute=s.daily_sync_minute,
        )
        wait_seconds = max(1.0, (next_dt - now_bj).total_seconds())
        logger.info("Next automatic KDocs ETA sync scheduled at %s (in %.0fs)", next_dt.isoformat(), wait_seconds)

        await asyncio.sleep(wait_seconds)

        s = settings_getter()
        store = store_getter()
        target_url = store.get_active_url(s.default_kdocs_url)
        if not target_url:
            continue

        try:
            logger.info("Starting daily scheduled ETA sync for %s", target_url)
            snap = await run_full_sync(target_url, settings=s, store=store, trigger="auto")
            logger.info(
                "Completed daily scheduled ETA sync for %s (%d containers)",
                target_url,
                len(snap.get("tracks") or {}),
            )
        except Exception as exc:
            logger.error("Daily scheduled ETA sync failed for %s: %s", target_url, exc)
            # Avoid tight retry loop if clock edge triggers immediately
            await asyncio.sleep(30.0)
