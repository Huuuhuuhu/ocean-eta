"""Runtime configuration loaded from environment variables (or gitignored local `.env` in dev).

Follows `server-port-deploy` rules:
- No secrets hardcoded in code, git, or frontend bundles.
- Production secrets are injected via `credentials.py exec --bind ...` into env.
"""
from __future__ import annotations

import os
import secrets
from dataclasses import dataclass
from pathlib import Path

try:
    from dotenv import load_dotenv
except ImportError:  # pragma: no cover
    load_dotenv = None  # type: ignore[assignment]

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
if load_dotenv is not None and os.environ.get("OCEAN_ETA_ENV", "dev").strip().lower() != "prod":
    _dotenv_path = _PROJECT_ROOT / ".env"
    if _dotenv_path.is_file():
        load_dotenv(_dotenv_path, override=False)

_FALLBACK_SESSION_SECRET = secrets.token_hex(32)


@dataclass(frozen=True)
class Settings:
    env: str
    data_dir: Path
    password_hash: str
    require_auth: bool
    session_secret: str
    track17_api_key: str
    apify_api_token: str
    apify_oocl_actor: str
    apify_cosco_actor: str
    apify_cma_actor: str
    apify_evergreen_actor: str
    kdocs_wps_sid: str
    default_kdocs_url: str
    airscript_webhook_url: str
    airscript_token: str
    daily_sync_hour: int
    daily_sync_minute: int
    disable_scheduler: bool


def _parse_int_env(name: str, default: int, *, low: int, high: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        val = int(raw)
    except ValueError:
        return default
    return max(low, min(high, val))


def load_settings() -> Settings:
    env = os.environ.get("OCEAN_ETA_ENV", "dev").strip().lower()
    data_dir_raw = os.environ.get("OCEAN_ETA_DATA_DIR", "").strip()
    data_dir = Path(data_dir_raw) if data_dir_raw else (_PROJECT_ROOT / "data")

    password_hash = os.environ.get("OCEAN_ETA_PASSWORD_HASH", "")
    require_auth_raw = os.environ.get("OCEAN_ETA_REQUIRE_AUTH", "").strip().lower()
    if require_auth_raw in ("1", "true", "yes"):
        require_auth = True
    elif require_auth_raw in ("0", "false", "no"):
        require_auth = False
    else:
        require_auth = bool(password_hash) or (env == "prod")

    session_secret = os.environ.get("OCEAN_ETA_SESSION_SECRET", "").strip() or _FALLBACK_SESSION_SECRET
    disable_sched = os.environ.get("OCEAN_ETA_DISABLE_SCHEDULER", "").strip().lower() in ("1", "true", "yes")

    return Settings(
        env=env,
        data_dir=data_dir,
        password_hash=password_hash,
        require_auth=require_auth,
        session_secret=session_secret,
        track17_api_key=os.environ.get("TRACK17_API_KEY", "").strip(),
        apify_api_token=os.environ.get("APIFY_API_TOKEN", "").strip(),
        apify_oocl_actor=os.environ.get("APIFY_OOCL_ACTOR", "memo23~oocl-cargo-tracking").strip(),
        apify_cosco_actor=os.environ.get("APIFY_COSCO_ACTOR", "memo23~cosco-cargo-tracking-scraper").strip(),
        apify_cma_actor=os.environ.get("APIFY_CMA_ACTOR", "memo23~cma-cgm-cargo-tracking").strip(),
        apify_evergreen_actor=os.environ.get("APIFY_EVERGREEN_ACTOR", "memo23~evergreen-cargo-tracking-scraper").strip(),
        kdocs_wps_sid=os.environ.get("KDOCS_WPS_SID", "").strip(),
        default_kdocs_url=os.environ.get("DEFAULT_KDOCS_URL", "https://www.kdocs.cn/l/ckN0Q79RzJk7").strip(),
        airscript_webhook_url=os.environ.get("KDOCS_AIRSCRIPT_WEBHOOK_URL", "").strip(),
        airscript_token=os.environ.get("KDOCS_AIRSCRIPT_TOKEN", "").strip(),
        daily_sync_hour=_parse_int_env("OCEAN_ETA_SYNC_HOUR", 8, low=0, high=23),
        daily_sync_minute=_parse_int_env("OCEAN_ETA_SYNC_MINUTE", 0, low=0, high=59),
        disable_scheduler=disable_sched,
    )
