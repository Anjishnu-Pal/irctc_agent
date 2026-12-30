"""Configuration loader reading .env and config.json with strict validation."""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Literal

from dotenv import load_dotenv

VALID_QUOTAS = {"GENERAL", "TATKAL", "PREMIUM_TATKAL"}
VALID_CLASSES = {"SL", "3E", "3A", "2A", "1A", "CC", "EC", "2S"}
VALID_SEAT_PREFS = {"LB", "MB", "UB", "SL", "SU", "WS", "NC"}
QUOTA_LABELS: dict[str, str] = {
    "GENERAL": "GENERAL",
    "TATKAL": "TATKAL",
    "PREMIUM_TATKAL": "PREMIUM TATKAL",
}


def quota_to_dropdown_label(quota: str) -> str:
    """Convert quota enum/string to IRCTC PrimeNG dropdown label."""
    normalized = " ".join(quota.replace("_", " ").strip().upper().split())
    return QUOTA_LABELS.get(quota.strip().upper(), normalized)

_ENV_PATTERN = re.compile(r"^\$\{([A-Za-z_][A-Za-z0-9_]*)\}$")
_PLACEHOLDER_NAME_PATTERNS: tuple[str, ...] = (
    "exact saved name",
    "your name",
    "passenger",
    "full name",
    "master list name",
)


def _validate_non_blank(value: str, field_name: str) -> str:
    cleaned = value.strip()
    if not cleaned:
        raise ValueError(f"Startup preflight failed: '{field_name}' cannot be blank.")
    return cleaned


def _is_placeholder_passenger_name(name: str) -> bool:
    normalized = " ".join(name.lower().split())
    if not normalized:
        return True
    if any(pat in normalized for pat in _PLACEHOLDER_NAME_PATTERNS):
        return True
    return bool(re.match(r"^\{\{.*\}\}$", normalized))


def _resolve_env_value(value: str, field_name: str) -> str:
    match = _ENV_PATTERN.match(value.strip())
    if match:
        env_key = match.group(1)
        resolved = os.getenv(env_key, "")
        if not resolved:
            raise ValueError(
                f"Config field '{field_name}' references missing env var '{env_key}'. "
                f"Set it in .env or environment."
            )
        return resolved
    return value


def _parse_bool_env(key: str, default: bool) -> bool:
    raw = os.getenv(key)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True, slots=True)
class AuthConfig:
    username: str
    password: str

    def __repr__(self) -> str:
        return "AuthConfig(username='***', password='***')"


@dataclass(frozen=True, slots=True)
class JourneyConfig:
    from_station_code: str
    to_station_code: str
    journey_date: str  # DD/MM/YYYY
    quota: str
    train_number: str
    travel_class: str
    target_window_open_ist: str  # HH:MM:SS or IMMEDIATE


@dataclass(frozen=True, slots=True)
class PassengerConfig:
    master_list_name: str
    seat_preference: str


@dataclass(frozen=True, slots=True)
class PaymentConfig:
    method: str
    preferred_qr_gateway: str


@dataclass(frozen=True, slots=True)
class RulesConfig:
    allow_wl: bool
    allow_rac: bool
    require_all_confirmed: bool
    auto_upgradation: bool


@dataclass(frozen=True, slots=True)
class MonitoringConfig:
    heartbeat_interval_sec: float = 3.0
    stuck_spinner_timeout_sec: float = 7.0
    page_load_timeout_sec: float = 12.0
    selector_timeout_sec: float = 5.0
    min_passenger_dwell_sec: float = 3.0
    max_passenger_dwell_sec: float = 4.5
    pnr_timeout_sec: float = 300.0
    alert_channel: str = "CONSOLE + DESKTOP_NOTIFICATION + SOUND"
    arp_hash_retry_interval_sec: float = 10.0
    arp_hash_max_retries: int = 30


@dataclass(frozen=True, slots=True)
class RuntimeConfig:
    dry_run_mode: bool
    chrome_user_data_dir: Path
    chrome_channel: str
    enable_desktop_notifications: bool
    enable_sound_alerts: bool
    stop_at_qr_mode: bool = False
    keystroke_min_ms: int = 20
    keystroke_max_ms: int = 45
    click_jitter_min_ms: int = 25
    click_jitter_max_ms: int = 60


@dataclass(frozen=True, slots=True)
class AppConfig:
    auth: AuthConfig
    journey: JourneyConfig
    passengers: tuple[PassengerConfig, ...]
    payment: PaymentConfig
    rules: RulesConfig
    monitoring: MonitoringConfig
    runtime: RuntimeConfig


def load_config(
    config_path: str | Path = "config.json",
    env_path: str | Path = ".env",
    dry_run_override: bool | None = None,
    stop_at_qr_override: bool | None = None,
) -> AppConfig:
    """Load and strictly validate config.json + .env."""
    env_file = Path(env_path)
    if env_file.exists():
        load_dotenv(env_file, override=False)

    cfg_file = Path(config_path)
    if not cfg_file.exists():
        raise FileNotFoundError(
            f"Configuration file not found: {cfg_file}. "
            "Copy config.example.json to config.json and fill in your trip details."
        )

    raw = json.loads(cfg_file.read_text(encoding="utf-8"))

    # Auth — prefer .env variables when placeholders are used or blank
    auth_raw = raw.get("auth", {})
    username_raw = str(auth_raw.get("username", "${IRCTC_USERNAME}"))
    password_raw = str(auth_raw.get("password", "${IRCTC_PASSWORD}"))
    username = (
        _resolve_env_value(username_raw, "auth.username")
        if username_raw
        else os.getenv("IRCTC_USERNAME", "")
    )
    password = (
        _resolve_env_value(password_raw, "auth.password")
        if password_raw
        else os.getenv("IRCTC_PASSWORD", "")
    )
    if not username or not password:
        raise ValueError("auth.username and auth.password must be set via .env or config.json.")

    # Journey validation (startup preflight)
    j = raw["journey"]
    from_station_code = _validate_non_blank(
        str(j.get("from_station_code", "")), "journey.from_station_code"
    ).upper()
    to_station_code = _validate_non_blank(
        str(j.get("to_station_code", "")), "journey.to_station_code"
    ).upper()
    train_number = _validate_non_blank(
        str(j.get("train_number", "")), "journey.train_number"
    )
    journey_date = _validate_non_blank(
        str(j.get("journey_date", "")), "journey.journey_date"
    )
    try:
        datetime.strptime(journey_date, "%d/%m/%Y")
    except ValueError as exc:
        raise ValueError(
            f"journey.journey_date must be DD/MM/YYYY, got '{journey_date}'"
        ) from exc

    quota = _validate_non_blank(str(j.get("quota", "")), "journey.quota").upper()
    if quota not in VALID_QUOTAS:
        raise ValueError(f"journey.quota must be one of {sorted(VALID_QUOTAS)}, got '{quota}'")

    travel_class = _validate_non_blank(
        str(j.get("travel_class", "")), "journey.travel_class"
    ).upper()
    if travel_class not in VALID_CLASSES:
        raise ValueError(
            f"journey.travel_class must be one of {sorted(VALID_CLASSES)}, got '{travel_class}'"
        )

    target_window = str(j.get("target_window_open_ist", "IMMEDIATE")).strip().upper()
    if target_window != "IMMEDIATE":
        try:
            datetime.strptime(target_window, "%H:%M:%S")
        except ValueError as exc:
            raise ValueError(
                "journey.target_window_open_ist must be 'IMMEDIATE' or 'HH:MM:SS', "
                f"got '{target_window}'"
            ) from exc

    journey = JourneyConfig(
        from_station_code=from_station_code,
        to_station_code=to_station_code,
        journey_date=journey_date,
        quota=quota,
        train_number=train_number,
        travel_class=travel_class,
        target_window_open_ist=target_window,
    )

    # Passengers validation (startup preflight: reject empty or placeholder names)
    passengers_list: list[PassengerConfig] = []
    for idx, p in enumerate(raw.get("passengers", [])):
        name = str(p.get("master_list_name", "")).strip()
        pref = str(p.get("seat_preference", "NC")).strip().upper()
        if not name:
            raise ValueError(
                f"Startup preflight failed: passengers[{idx}].master_list_name cannot be empty."
            )
        if _is_placeholder_passenger_name(name):
            raise ValueError(
                f"Startup preflight failed: passengers[{idx}].master_list_name looks like a "
                f"placeholder ({name!r}). Update config.json with your exact saved IRCTC Master List name."
            )
        if pref not in VALID_SEAT_PREFS:
            raise ValueError(
                f"passengers[{idx}].seat_preference must be one of {sorted(VALID_SEAT_PREFS)}, got '{pref}'"
            )
        passengers_list.append(PassengerConfig(master_list_name=name, seat_preference=pref))
    if not passengers_list:
        raise ValueError("At least one passenger is required in config.passengers.")

    # Non-negotiable Zero WL/RAC guard enforcement at config load time
    r = raw.get("rules", {})
    rules = RulesConfig(
        allow_wl=bool(r.get("allow_wl", False)),
        allow_rac=bool(r.get("allow_rac", False)),
        require_all_confirmed=bool(r.get("require_all_confirmed", True)),
        auto_upgradation=bool(r.get("auto_upgradation", True)),
    )
    if rules.allow_wl or rules.allow_rac or not rules.require_all_confirmed:
        raise ValueError(
            "ZERO WL/RAC GUARD VIOLATION: allow_wl must be false, allow_rac must be false, "
            "and require_all_confirmed must be true."
        )

    pay = raw.get("payment", {})
    payment = PaymentConfig(
        method=str(pay.get("method", "BHIM_UPI_QR")).strip().upper(),
        preferred_qr_gateway=str(
            pay.get("preferred_qr_gateway", "IRCTC_IPAY_OR_PAYTM_UPI_QR")
        ).strip().upper(),
    )

    mon = raw.get("monitoring", {})
    monitoring = MonitoringConfig(
        heartbeat_interval_sec=float(mon.get("heartbeat_interval_sec", 3.0)),
        stuck_spinner_timeout_sec=float(mon.get("stuck_spinner_timeout_sec", 7.0)),
        page_load_timeout_sec=float(mon.get("page_load_timeout_sec", 12.0)),
        selector_timeout_sec=float(mon.get("selector_timeout_sec", 5.0)),
        min_passenger_dwell_sec=max(0.0, float(mon.get("min_passenger_dwell_sec", 3.0))),
        max_passenger_dwell_sec=max(0.0, float(mon.get("max_passenger_dwell_sec", 4.5))),
        pnr_timeout_sec=float(mon.get("pnr_timeout_sec", 300.0)),
        alert_channel=str(
            mon.get("alert_channel", "CONSOLE + DESKTOP_NOTIFICATION + SOUND")
        ),
        arp_hash_retry_interval_sec=max(1.0, float(mon.get("arp_hash_retry_interval_sec", 10.0))),
        arp_hash_max_retries=max(1, int(mon.get("arp_hash_max_retries", 30))),
    )

    stop_at_qr = (
        stop_at_qr_override
        if stop_at_qr_override is not None
        else _parse_bool_env("STOP_AT_QR_MODE", False)
    )
    dry_run = (
        False
        if stop_at_qr
        else (
            dry_run_override
            if dry_run_override is not None
            else _parse_bool_env("DRY_RUN_MODE", True)
        )
    )
    profile_dir = Path(os.getenv("CHROME_USER_DATA_DIR", "./chrome_profile")).expanduser()
    channel = os.getenv("CHROME_CHANNEL", "chrome").strip() or "chrome"
    rt = raw.get("runtime", {})
    keystroke_min_ms = max(0, int(rt.get("keystroke_min_ms", 20)))
    keystroke_max_ms = max(keystroke_min_ms, int(rt.get("keystroke_max_ms", 45)))
    click_jitter_min_ms = max(0, int(rt.get("click_jitter_min_ms", 25)))
    click_jitter_max_ms = max(click_jitter_min_ms, int(rt.get("click_jitter_max_ms", 60)))

    runtime = RuntimeConfig(
        dry_run_mode=dry_run,
        chrome_user_data_dir=profile_dir,
        chrome_channel=channel,
        enable_desktop_notifications=_parse_bool_env("ENABLE_DESKTOP_NOTIFICATIONS", True),
        enable_sound_alerts=_parse_bool_env("ENABLE_SOUND_ALERTS", True),
        stop_at_qr_mode=stop_at_qr,
        keystroke_min_ms=keystroke_min_ms,
        keystroke_max_ms=keystroke_max_ms,
        click_jitter_min_ms=click_jitter_min_ms,
        click_jitter_max_ms=click_jitter_max_ms,
    )

    return AppConfig(
        auth=AuthConfig(username=username, password=password),
        journey=journey,
        passengers=tuple(passengers_list),
        payment=payment,
        rules=rules,
        monitoring=monitoring,
        runtime=runtime,
    )
