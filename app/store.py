"""Atomic JSON state store for retained active link, link history, and daily snapshots.

Stored outside the application code directory in production (`/var/lib/ocean-eta/state.json`)
and under `data/state.json` (gitignored) in local development.
"""
from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from typing import Any, Optional

from app.kdocs import KDocsError, extract_kdocs_sid

MAX_HISTORY_ITEMS = 10


class StateStore:
    """Thread-safe atomic JSON store for active KDocs link, history, and latest snapshots."""

    def __init__(self, data_dir: Path) -> None:
        self._data_dir = Path(data_dir)
        self._state_path = self._data_dir / "state.json"
        self._lock = threading.RLock()

    @property
    def state_path(self) -> Path:
        return self._state_path

    def _default_data(self) -> dict[str, Any]:
        return {
            "active_kdocs_url": "",
            "active_sid": "",
            "history": [],
            "snapshots": {},
        }

    def _read_unlocked(self) -> dict[str, Any]:
        if not self._state_path.is_file():
            return self._default_data()
        try:
            raw = self._state_path.read_text(encoding="utf-8")
            parsed = json.loads(raw)
            if not isinstance(parsed, dict):
                return self._default_data()
            base = self._default_data()
            base["active_kdocs_url"] = str(parsed.get("active_kdocs_url") or "")
            base["active_sid"] = str(parsed.get("active_sid") or "")
            base["history"] = parsed.get("history") if isinstance(parsed.get("history"), list) else []
            base["snapshots"] = parsed.get("snapshots") if isinstance(parsed.get("snapshots"), dict) else {}
            return base
        except (OSError, json.JSONDecodeError):
            return self._default_data()

    def _write_unlocked(self, data: dict[str, Any]) -> None:
        self._data_dir.mkdir(parents=True, exist_ok=True)
        tmp_path = self._data_dir / "state.json.tmp"
        payload = json.dumps(data, ensure_ascii=False, indent=2)
        tmp_path.write_text(payload, encoding="utf-8")
        os.replace(tmp_path, self._state_path)

    def get_active_url(self, fallback_url: str) -> str:
        with self._lock:
            data = self._read_unlocked()
            return data["active_kdocs_url"] or fallback_url

    def get_view_state(self, fallback_url: str, *, requested_sid: Optional[str] = None) -> dict[str, Any]:
        with self._lock:
            data = self._read_unlocked()
            active_url = data["active_kdocs_url"] or fallback_url
            active_sid = data["active_sid"]
            if not active_sid and active_url:
                try:
                    active_sid = extract_kdocs_sid(active_url)
                except KDocsError:
                    active_sid = ""

            target_sid = (requested_sid or "").strip() or active_sid
            snapshots = data["snapshots"]
            snapshot = snapshots.get(target_sid) if target_sid else None

            return {
                "active_kdocs_url": active_url,
                "active_sid": active_sid,
                "history": data["history"],
                "snapshot": snapshot,
            }

    def promote_active_link(
        self,
        *,
        sid: str,
        canonical_url: str,
        fname: str,
        queried_at: str,
    ) -> None:
        """Set `canonical_url` as the active daily-sync link and move it to the top of history."""
        with self._lock:
            data = self._read_unlocked()
            data["active_kdocs_url"] = canonical_url
            data["active_sid"] = sid

            history: list[dict[str, Any]] = [
                item
                for item in data["history"]
                if isinstance(item, dict) and item.get("sid") != sid and item.get("url") != canonical_url
            ]
            history.insert(
                0,
                {
                    "sid": sid,
                    "url": canonical_url,
                    "fname": fname or canonical_url,
                    "last_queried_at": queried_at,
                },
            )
            data["history"] = history[:MAX_HISTORY_ITEMS]
            self._write_unlocked(data)

    def save_snapshot(self, sid: str, snapshot: dict[str, Any], *, make_active: bool = True) -> None:
        """Persist complete query result snapshot for `sid`."""
        with self._lock:
            data = self._read_unlocked()
            meta = snapshot.get("meta") or {}
            canonical_url = str(meta.get("canonical_url") or f"https://www.kdocs.cn/l/{sid}")
            fname = str(meta.get("fname") or canonical_url)
            queried_at = str(snapshot.get("queried_at") or "")

            if make_active:
                data["active_kdocs_url"] = canonical_url
                data["active_sid"] = sid

            history: list[dict[str, Any]] = [
                item
                for item in data["history"]
                if isinstance(item, dict) and item.get("sid") != sid and item.get("url") != canonical_url
            ]
            history.insert(
                0,
                {
                    "sid": sid,
                    "url": canonical_url,
                    "fname": fname,
                    "last_queried_at": queried_at,
                },
            )
            data["history"] = history[:MAX_HISTORY_ITEMS]

            snapshots: dict[str, Any] = data["snapshots"]
            snapshots[sid] = snapshot

            # Keep snapshots bounded to history sids + active sid
            keep_sids = {data["active_sid"], sid} | {
                str(it.get("sid") or "") for it in data["history"] if isinstance(it, dict)
            }
            data["snapshots"] = {k: v for k, v in snapshots.items() if k in keep_sids}
            self._write_unlocked(data)

    def refresh_snapshot_table_data(
        self,
        sid: str,
        *,
        meta: dict[str, Any],
        sheets: list[dict[str, Any]],
        rows: list[dict[str, Any]],
        unique_containers: list[str],
        conflicting_containers: dict[str, list[str]],
    ) -> Optional[dict[str, Any]]:
        """Update table rows/meta in stored snapshot after write-back without re-running Apify."""
        with self._lock:
            data = self._read_unlocked()
            snap = data["snapshots"].get(sid)
            if not isinstance(snap, dict):
                snap = {"tracks": {}, "queried_at": "", "trigger": "manual"}
            snap["meta"] = meta
            snap["sheets"] = sheets
            snap["rows"] = rows
            snap["unique_containers"] = unique_containers
            snap["conflicting_containers"] = conflicting_containers
            data["snapshots"][sid] = snap
            self._write_unlocked(data)
            return snap

    def delete_history(self, sid: str, fallback_url: str) -> dict[str, Any]:
        """Remove a link from history (and adjust active link if needed)."""
        with self._lock:
            data = self._read_unlocked()
            data["history"] = [
                item for item in data["history"] if isinstance(item, dict) and item.get("sid") != sid
            ]
            data["snapshots"].pop(sid, None)
            if data["active_sid"] == sid:
                if data["history"]:
                    top = data["history"][0]
                    data["active_sid"] = str(top.get("sid") or "")
                    data["active_kdocs_url"] = str(top.get("url") or fallback_url)
                else:
                    data["active_sid"] = ""
                    data["active_kdocs_url"] = fallback_url
            self._write_unlocked(data)
            return {
                "active_kdocs_url": data["active_kdocs_url"] or fallback_url,
                "active_sid": data["active_sid"],
                "history": data["history"],
            }
