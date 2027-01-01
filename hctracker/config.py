"""Environment driven configuration."""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .proxies import expand_proxy_pool

from .catalog import DEFAULT_TARGETS

TRUE_VALUES = {"1", "true", "yes", "on", "y"}


def _env_bool(name: str, default: bool) -> bool:
    value = os.environ.get(name)
    if value is None or value.strip() == "":
        return default
    return value.strip().lower() in TRUE_VALUES


def _env_int(name: str, default: int) -> int:
    value = os.environ.get(name)
    try:
        return int(value) if value not in (None, "") else default
    except (TypeError, ValueError):
        return default


def _env_float(name: str, default: float) -> float:
    value = os.environ.get(name)
    try:
        return float(value) if value not in (None, "") else default
    except (TypeError, ValueError):
        return default


def load_dotenv(path: str | Path = ".env") -> None:
    """Tiny .env loader (no external dependency). Existing env wins."""
    p = Path(path)
    if not p.is_file():
        return
    try:
        for raw_line in p.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            key = key.strip()
            value = value.strip().strip('"').strip("'")
            if key and key not in os.environ:
                os.environ[key] = value
    except OSError:
        pass


@dataclass
class TargetSpec:
    sitekey: str
    host: str
    label: str = ""
    enabled: bool = True
    note: str = ""


@dataclass
class Settings:
    # Discord
    discord_bot_token: str = ""
    discord_channel_id: str = ""
    discord_owner_id: str = ""
    discord_guild_id: str = ""
    discord_proxy: str = ""
    discord_proxy_fallback: bool = True
    sync_commands_on_start: bool = True
    force_command_sync: bool = False
    # Storage
    data_dir: Path = field(default_factory=lambda: Path("./data"))
    tmp_dir: Path = field(default_factory=lambda: Path(tempfile.gettempdir()) / "hctracker")
    mongodb_uri: str = ""
    mongodb_db: str = "hcaptcha_tracker"
    # Web
    port: int = 8080
    web_host: str = "0.0.0.0"
    admin_api_key: str = ""
    render_external_url: str = ""
    self_ping_enabled: bool = True
    self_ping_interval_seconds: int = 600
    # Tracker
    tracker_enabled: bool = True
    tracker_interval_seconds: int = 240
    tracker_samples_per_target: int = 3
    tracker_startup_delay_seconds: int = 12
    seed_baseline: bool = True
    # Collection defaults (per question: 60 tasks normal, 10 tasks video).
    # Collection is manual by default: new-challenge alerts wait for the Scrap
    # button (or `/collect`). Set AUTO_COLLECT_ON_START=true to opt into a
    # startup queue for new/unreviewed questions.
    auto_collect_on_start: bool = False
    auto_collect_total: int = 60
    auto_collect_drag_drop_cap: int = 60
    auto_collect_video_cap: int = 10
    collect_total_default: int = 60
    collect_drag_drop_default: int = 60
    collect_video_default: int = 10
    collect_max_attempts: int = 2000
    collect_time_limit_seconds: int = 900
    collect_max_total_mb: int = 180
    # Parallel fetch workers for /collect, the alert Scrap button, the auto
    # queue and CLI collect (lightweight HTTP clients sharing the HSW pool).
    collect_workers: int = 3
    default_sitekeys: str = ""
    # Solvability policy: skip_solvable (do not scrape model-solvable questions),
    # only_solvable, or off (scrape everything).
    solvable_policy: str = "skip_solvable"
    # /scrap
    scrap_workers: int = 3
    scrap_time_limit_seconds: int = 240
    scrap_max_attempts: int = 600
    # /setup review scrape
    setup_time_limit_seconds: int = 75
    setup_max_attempts: int = 120
    # Reference image handling
    reference_max_side: int = 512
    reference_jpeg_quality: int = 78
    # hCaptcha network
    hsw_workers: int = 1  # persistent Playwright worker thread (1 fits 512 MB Render containers)
    hcaptcha_min_delay: float = 0.20
    hcaptcha_max_delay: float = 0.45
    hcaptcha_timeout: float = 25.0
    hcaptcha_version: str = ""
    proxy_urls: list[str] = field(default_factory=list)
    proxy_cooldown_seconds: int = 60
    proxy_max_cooldown_seconds: int = 600
    # Discord uploads
    discord_upload_limit_mb: float = 8.0
    discord_max_zip_parts: int = 20
    # Media safety caps
    max_media_bytes_per_task: int = 6_000_000
    max_media_file_bytes: int = 5_000_000
    # Targets
    targets: list[TargetSpec] = field(default_factory=list)
    # Misc
    log_level: str = "INFO"
    app_version: str = "1.6.2"

    @property
    def upload_limit_bytes(self) -> int:
        return max(1_000_000, int(self.discord_upload_limit_mb * 1024 * 1024))

    @property
    def use_mongo(self) -> bool:
        return bool(self.mongodb_uri.strip())

    @property
    def db_path(self) -> Path:
        return self.data_dir / "tracker.sqlite3"


def _parse_targets() -> list[TargetSpec]:
    raw = os.environ.get("TARGETS_JSON", "").strip()
    if raw:
        try:
            payload = json.loads(raw)
            if isinstance(payload, dict):
                payload = payload.get("targets", [])
            targets: list[TargetSpec] = []
            for item in payload:
                if not isinstance(item, dict):
                    continue
                sitekey = str(item.get("sitekey", "")).strip()
                if not sitekey:
                    continue
                host = str(item.get("host", "")).strip() or "accounts.hcaptcha.com"
                targets.append(
                    TargetSpec(
                        sitekey=sitekey,
                        host=host,
                        label=str(item.get("label", "")),
                        enabled=bool(item.get("enabled", True)),
                        note=str(item.get("note", "")),
                    )
                )
            if targets:
                return targets
        except Exception:
            pass
    return [TargetSpec(**dict(t)) for t in DEFAULT_TARGETS]


def _parse_policy(raw: str | None) -> str:
    value = (raw or "skip_solvable").strip().lower()
    return value if value in ("skip_solvable", "only_solvable", "off") else "skip_solvable"


def _parse_proxies() -> list[str]:
    raw = os.environ.get("PROXY_URLS", "").strip()
    proxy_file = os.environ.get("PROXY_FILE", "").strip()
    items: list[str] = []
    if proxy_file and Path(proxy_file).is_file():
        try:
            items.extend(Path(proxy_file).read_text(encoding="utf-8").splitlines())
        except OSError:
            pass
    if raw:
        items.extend(raw.replace("\n", ",").split(","))
    # Deduplicate, mint sticky sessions from rotating bases when needed, and
    # interleave providers fairly so one failing provider does not starve others.
    auto_sticky = max(0, min(200, _env_int("PROXY_AUTO_STICKY_COUNT", 25)))
    return expand_proxy_pool(items, auto_sticky_count=auto_sticky)


def load_settings(env_file: str | Path = ".env") -> Settings:
    load_dotenv(env_file)
    port = _env_int("PORT", 8080)
    data_dir = Path(os.environ.get("DATA_DIR", "./data")).expanduser()
    tmp_dir_raw = os.environ.get("TMP_DIR", "").strip()
    tmp_dir = Path(tmp_dir_raw).expanduser() if tmp_dir_raw else Path(tempfile.gettempdir()) / "hctracker"
    render_url = os.environ.get("RENDER_EXTERNAL_URL", "").strip().rstrip("/")

    s = Settings(
        discord_bot_token=os.environ.get("DISCORD_BOT_TOKEN", "").strip(),
        discord_channel_id=os.environ.get("DISCORD_CHANNEL_ID", "").strip(),
        discord_owner_id=os.environ.get("DISCORD_OWNER_ID", "").strip(),
        discord_guild_id=os.environ.get("DISCORD_GUILD_ID", "").strip(),
        discord_proxy=os.environ.get("DISCORD_PROXY", "").strip(),
        discord_proxy_fallback=_env_bool("DISCORD_PROXY_FALLBACK", True),
        sync_commands_on_start=_env_bool("SYNC_COMMANDS_ON_START", True),
        force_command_sync=_env_bool("FORCE_COMMAND_SYNC", False),
        data_dir=data_dir,
        tmp_dir=tmp_dir,
        mongodb_uri=os.environ.get("MONGODB_URI", "").strip(),
        mongodb_db=os.environ.get("MONGODB_DB", "hcaptcha_tracker").strip() or "hcaptcha_tracker",
        port=port,
        web_host=os.environ.get("WEB_HOST", "0.0.0.0").strip() or "0.0.0.0",
        admin_api_key=os.environ.get("ADMIN_API_KEY", "").strip(),
        render_external_url=render_url,
        self_ping_enabled=_env_bool("SELF_PING_ENABLED", bool(render_url)),
        self_ping_interval_seconds=max(60, _env_int("SELF_PING_INTERVAL_SECONDS", 600)),
        tracker_enabled=_env_bool("TRACKER_ENABLED", True),
        tracker_interval_seconds=max(30, _env_int("TRACKER_INTERVAL_SECONDS", 240)),
        tracker_samples_per_target=max(1, _env_int("TRACKER_SAMPLES_PER_TARGET", 3)),
        tracker_startup_delay_seconds=max(0, _env_int("TRACKER_STARTUP_DELAY_SECONDS", 12)),
        seed_baseline=_env_bool("SEED_BASELINE", True),
        auto_collect_on_start=_env_bool("AUTO_COLLECT_ON_START", False),
        auto_collect_total=max(1, _env_int("AUTO_COLLECT_TOTAL", 60)),
        auto_collect_drag_drop_cap=max(0, _env_int("AUTO_COLLECT_DRAG_DROP_CAP", 60)),
        auto_collect_video_cap=max(0, _env_int("AUTO_COLLECT_VIDEO_CAP", 10)),
        collect_total_default=60,
        collect_drag_drop_default=60,
        collect_video_default=10,
        collect_max_attempts=max(10, _env_int("COLLECT_MAX_ATTEMPTS", 2000)),
        collect_time_limit_seconds=max(30, _env_int("COLLECT_TIME_LIMIT_SECONDS", 900)),
        collect_max_total_mb=max(10, _env_int("COLLECT_MAX_TOTAL_MB", 180)),
        collect_workers=max(1, min(8, _env_int("COLLECT_WORKERS", 3))),
        default_sitekeys=os.environ.get("DEFAULT_SITEKEYS", "").strip(),
        solvable_policy=_parse_policy(os.environ.get("SOLVABLE_POLICY", "skip_solvable")),
        scrap_workers=max(1, min(8, _env_int("SCRAP_WORKERS", 3))),
        scrap_time_limit_seconds=max(20, _env_int("SCRAP_TIME_LIMIT_SECONDS", 240)),
        scrap_max_attempts=max(10, _env_int("SCRAP_MAX_ATTEMPTS", 600)),
        setup_time_limit_seconds=max(15, _env_int("SETUP_TIME_LIMIT_SECONDS", 75)),
        setup_max_attempts=max(10, _env_int("SETUP_MAX_ATTEMPTS", 120)),
        reference_max_side=max(128, min(1024, _env_int("REFERENCE_MAX_SIDE", 512))),
        reference_jpeg_quality=max(40, min(95, _env_int("REFERENCE_JPEG_QUALITY", 78))),
        hsw_workers=max(1, min(8, _env_int("HSW_WORKERS", 1))),
        hcaptcha_min_delay=max(0.0, _env_float("HCAPTCHA_MIN_DELAY", 0.20)),
        hcaptcha_max_delay=max(0.0, _env_float("HCAPTCHA_MAX_DELAY", 0.45)),
        hcaptcha_timeout=max(5.0, _env_float("HCAPTCHA_TIMEOUT", 25.0)),
        hcaptcha_version=os.environ.get("HCAPTCHA_VERSION", "").strip(),
        proxy_urls=_parse_proxies(),
        proxy_cooldown_seconds=max(5, _env_int("PROXY_COOLDOWN_SECONDS", 60)),
        proxy_max_cooldown_seconds=max(30, _env_int("PROXY_MAX_COOLDOWN_SECONDS", 600)),
        discord_upload_limit_mb=max(1.0, min(20.0, _env_float("DISCORD_UPLOAD_LIMIT_MB", 8.0))),
        discord_max_zip_parts=max(1, _env_int("DISCORD_MAX_ZIP_PARTS", 20)),
        max_media_bytes_per_task=max(500_000, _env_int("MAX_MEDIA_BYTES_PER_TASK", 6_000_000)),
        max_media_file_bytes=max(200_000, _env_int("MAX_MEDIA_FILE_BYTES", 5_000_000)),
        targets=_parse_targets(),
        log_level=os.environ.get("LOG_LEVEL", "INFO").upper(),
        app_version=os.environ.get("APP_VERSION", "1.6.2").strip() or "1.6.2",
    )
    if s.hcaptcha_max_delay < s.hcaptcha_min_delay:
        s.hcaptcha_max_delay = s.hcaptcha_min_delay
    if s.proxy_max_cooldown_seconds < s.proxy_cooldown_seconds:
        s.proxy_max_cooldown_seconds = s.proxy_cooldown_seconds
    return s


def public_config_summary(s: Settings) -> dict[str, Any]:
    """Safe, secret-free config values for /status and dashboard."""
    return {
        "db": "mongodb" if s.use_mongo else "sqlite",
        "data_dir": str(s.data_dir),
        "tmp_dir": str(s.tmp_dir),
        "upload_limit_mb": s.discord_upload_limit_mb,
        "tracker_interval_seconds": s.tracker_interval_seconds,
        "tracker_samples_per_target": s.tracker_samples_per_target,
        "proxies": len(s.proxy_urls),
        "proxy_cooldown_seconds": s.proxy_cooldown_seconds,
        "proxy_max_cooldown_seconds": max(s.proxy_max_cooldown_seconds, s.proxy_cooldown_seconds),
        "auto_collect_on_start": s.auto_collect_on_start,
        "solvable_policy": s.solvable_policy,
        "collect_workers": s.collect_workers,
        "scrap_workers": s.scrap_workers,
        "hsw_workers": s.hsw_workers,
        "reference_max_side": s.reference_max_side,
        "discord_proxy_fallback": s.discord_proxy_fallback,
        "discord_proxy_configured": bool(s.discord_proxy),
    }
