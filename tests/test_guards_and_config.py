"""Unit tests for Zero WL/RAC gates, config validation, secret redaction, and IST sync."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from irctc_bot.config import MonitoringConfig, load_config, quota_to_dropdown_label
from irctc_bot.guards import (
    enforce_confirmed_gate,
    extract_availability_candidate,
    format_date_badge_token,
    is_arp_hash_locked,
    is_fallback_warning_dialog,
    map_berth_preference,
    normalize_quota_label,
    parse_availability,
)
from irctc_bot.monitor import redact_secrets
from irctc_bot.orchestrator import _strip_row_prefix
from irctc_bot.states import AbortNoConfirmedSeatsError
from irctc_bot.time_sync import ISTClock


@pytest.mark.parametrize(
    ("text", "req", "expected_label", "expected_count"),
    [
        ("AVAILABLE-0042", 2, "AVAILABLE-42", 42),
        ("AVAILABLE-0539", 1, "AVAILABLE-539", 539),
        ("AVAILABLE-2", 2, "AVAILABLE-2", 2),
        ("AVAILABLE 4", 4, "AVAILABLE-4", 4),
        ("AVAILABLE\u00a0-\u20110010", 3, "AVAILABLE-10", 10),
        ("CURR_AVBL-0005", 1, "CURR_AVBL-5", 5),
        ("curr_avbl - 3", 3, "CURR_AVBL-3", 3),
    ],
)
def test_availability_pass(text: str, req: int, expected_label: str, expected_count: int) -> None:
    res = parse_availability(text, req)
    assert res.passed is True
    assert res.status_label == expected_label
    assert res.confirmed_count == expected_count


@pytest.mark.parametrize(
    ("text", "req"),
    [
        ("", 1),
        ("AVAILABLE-0", 1),
        ("AVAILABLE-1", 2),
        ("CURR_AVBL-1", 2),
        ("RAC 5", 1),
        ("RAC 12", 1),
        ("RAC-4", 1),
        ("RAC5", 1),
        ("GNWL15/WL9", 1),
        ("RLWL4/WL2", 1),
        ("PQWL8/WL3", 1),
        ("TQWL2/WL1", 1),
        ("WL 14", 1),
        ("WL14", 1),
        ("WL-5", 1),
        ("REGRET", 1),
        ("NOT AVAILABLE", 1),
        ("TRAIN DEPARTED", 1),
        ("AVAILABLE-1 / WL-3", 1),
        ("AVAILABLE-0539 extra text", 1),
        ("CANCELLED", 1),
        ("Thu, 28 Jan", 1),
        ("UNKNOWN TEXT", 1),
    ],
)
def test_availability_hard_abort(text: str, req: int) -> None:
    res = parse_availability(text, req)
    assert res.passed is False
    with pytest.raises(AbortNoConfirmedSeatsError):
        enforce_confirmed_gate("GATE_TEST", text, req)


def test_extract_availability_candidate_skips_date_and_fare() -> None:
    assert (
        extract_availability_candidate(["Thu, 28 Jan", "AVAILABLE-0539"], "Thu, 28 Jan")
        == "AVAILABLE-0539"
    )
    assert (
        extract_availability_candidate(["Mon, 01 Feb", "WL 14"], "Mon, 01 Feb")
        == "WL 14"
    )
    assert (
        extract_availability_candidate(["Thu, 28 Jan", "₹ 1,245", "RAC 5"], "Thu, 28 Jan")
        == "RAC 5"
    )
    assert (
        extract_availability_candidate(["Thu, 28 Jan", "TRAIN DEPARTED"], "Thu, 28 Jan")
        == "TRAIN DEPARTED"
    )


def test_date_badge_token_matches_irctc_format() -> None:
    assert format_date_badge_token("28/01/2027") == "Thu, 28 Jan"
    assert format_date_badge_token("01/02/2027") == "Mon, 01 Feb"


def test_quota_and_berth_helpers() -> None:
    assert normalize_quota_label("PREMIUM_TATKAL") == "PREMIUM TATKAL"
    assert normalize_quota_label("GENERAL") == "GENERAL"
    assert normalize_quota_label("TATKAL") == "TATKAL"
    assert quota_to_dropdown_label("PREMIUM_TATKAL") == "PREMIUM TATKAL"
    assert map_berth_preference("NC") == ""
    assert map_berth_preference("") == ""
    assert map_berth_preference(None) == ""
    assert map_berth_preference("lb") == "LB"


def test_strip_row_prefix() -> None:
    assert (
        _strip_row_prefix("app-passenger input[formcontrolname='passengerAge']")
        == "input[formcontrolname='passengerAge']"
    )
    assert (
        _strip_row_prefix(
            "app-passenger p-autocomplete[formcontrolname='passengerName'] input, input[placeholder='Full Name as per Govt. ID']"
        )
        == "p-autocomplete[formcontrolname='passengerName'] input, input[placeholder='Full Name as per Govt. ID']"
    )


def test_fallback_warning_dialog_detection() -> None:
    kws = ("confirm berths cannot be allotted", "confirmed berths cannot be allotted", "condition not met", "waitlist")
    assert is_fallback_warning_dialog(
        "Requested choice/confirmed berths cannot be allotted. Continue?",
        kws,
    )
    assert is_fallback_warning_dialog("Condition not met for booking", kws)
    assert not is_fallback_warning_dialog("", kws)
    assert not is_fallback_warning_dialog("Do you want to proceed to alternate station?", kws)


def test_secret_redaction() -> None:
    msg = "Login failed for myuser using supersecretpw"
    assert redact_secrets(msg, ("myuser", "supersecretpw")) == "Login failed for *** using ***"


def test_ist_clock_http_date_parse() -> None:
    clock = ISTClock()
    ok = clock.sync_from_http_date("Mon, 29 Dec 2026 09:50:00 GMT")
    assert ok is True
    assert clock.synced_source == "irctc_http_date"
    assert clock.seconds_until_window("IMMEDIATE") == 0.0


def test_config_loader_and_wl_guard(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("IRCTC_USERNAME", "test_user")
    monkeypatch.setenv("IRCTC_PASSWORD", "test_pass")
    monkeypatch.setenv("DRY_RUN_MODE", "true")

    cfg_path = tmp_path / "config.json"
    cfg_data = {
        "auth": {"username": "${IRCTC_USERNAME}", "password": "${IRCTC_PASSWORD}"},
        "journey": {
            "from_station_code": "ndls",
            "to_station_code": "hwh",
            "journey_date": "15/02/2027",
            "quota": "PREMIUM_TATKAL",
            "train_number": "12302",
            "travel_class": "3A",
            "target_window_open_ist": "10:00:00",
        },
        "passengers": [{"master_list_name": "Test Person", "seat_preference": "SL"}],
        "payment": {"method": "BHIM_UPI_QR", "preferred_qr_gateway": "IRCTC_IPAY_OR_PAYTM_UPI_QR"},
        "rules": {
            "allow_wl": False,
            "allow_rac": False,
            "require_all_confirmed": True,
            "auto_upgradation": True,
        },
    }
    cfg_path.write_text(json.dumps(cfg_data), encoding="utf-8")

    cfg = load_config(config_path=cfg_path, env_path=tmp_path / ".env")
    assert cfg.journey.from_station_code == "NDLS"
    assert cfg.journey.quota == "PREMIUM_TATKAL"
    assert cfg.runtime.dry_run_mode is True
    assert "test_pass" not in repr(cfg.auth)

    # Violating Zero WL rule must fail immediately at config load time
    cfg_data["rules"]["allow_wl"] = True
    cfg_path.write_text(json.dumps(cfg_data), encoding="utf-8")
    with pytest.raises(ValueError, match="ZERO WL/RAC"):
        load_config(config_path=cfg_path, env_path=tmp_path / ".env")


def test_http_block_event_triggers_fail_fast_abort() -> None:
    import asyncio
    from types import SimpleNamespace

    from irctc_bot.browser import BrowserController
    from irctc_bot.config import (
        AppConfig,
        AuthConfig,
        JourneyConfig,
        MonitoringConfig,
        PassengerConfig,
        PaymentConfig,
        RulesConfig,
        RuntimeConfig,
    )
    from irctc_bot.monitor import LiveMonitor
    from irctc_bot.states import CriticalEscalationError

    cfg = AppConfig(
        auth=AuthConfig(username="u", password="p"),
        journey=JourneyConfig("NDLS", "HWH", "15/02/2027", "GENERAL", "12302", "3A", "IMMEDIATE"),
        passengers=(PassengerConfig("Test Person", "SL"),),
        payment=PaymentConfig("BHIM_UPI_QR", "IRCTC_IPAY_OR_PAYTM_UPI_QR"),
        rules=RulesConfig(False, False, True, True),
        monitoring=MonitoringConfig(),
        runtime=RuntimeConfig(True, Path("."), "chrome", False, False),
    )
    clock = ISTClock()
    monitor = LiveMonitor(clock, enable_desktop_notifications=False, enable_sound_alerts=False)
    ctrl = BrowserController(cfg, monitor, clock)

    async def _run() -> None:
        fake_req = SimpleNamespace(resource_type="xhr", method="POST")
        fake_resp = SimpleNamespace(
            url="https://www.irctc.co.in/eticketing/protected/mapps1/allLapAvlFareEnq/Y",
            status=403,
            request=fake_req,
            headers={},
        )
        assert not ctrl.http_block_event.is_set()
        ctrl._on_response(fake_resp)
        assert ctrl.http_block_event.is_set()
        assert ctrl.http_block_info == "HTTP 403 POST /eticketing/protected/mapps1/allLapAvlFareEnq/Y"

        with pytest.raises(CriticalEscalationError, match="HTTP 403 POST"):
            ctrl.check_fatal_http_error()

    asyncio.run(_run())


def test_http_block_event_respects_payment_lock() -> None:
    import asyncio
    from types import SimpleNamespace

    from irctc_bot.browser import BrowserController
    from irctc_bot.config import (
        AppConfig,
        AuthConfig,
        JourneyConfig,
        MonitoringConfig,
        PassengerConfig,
        PaymentConfig,
        RulesConfig,
        RuntimeConfig,
    )
    from irctc_bot.monitor import LiveMonitor

    cfg = AppConfig(
        auth=AuthConfig(username="u", password="p"),
        journey=JourneyConfig("NDLS", "HWH", "15/02/2027", "GENERAL", "12302", "3A", "IMMEDIATE"),
        passengers=(PassengerConfig("Test Person", "SL"),),
        payment=PaymentConfig("BHIM_UPI_QR", "IRCTC_IPAY_OR_PAYTM_UPI_QR"),
        rules=RulesConfig(False, False, True, True),
        monitoring=MonitoringConfig(),
        runtime=RuntimeConfig(True, Path("."), "chrome", False, False),
    )
    clock = ISTClock()
    monitor = LiveMonitor(clock, enable_desktop_notifications=False, enable_sound_alerts=False)
    ctrl = BrowserController(cfg, monitor, clock)
    ctrl.engage_payment_lock()

    async def _run() -> None:
        fake_req = SimpleNamespace(resource_type="xhr", method="POST")
        fake_resp = SimpleNamespace(
            url="https://www.irctc.co.in/eticketing/protected/mapps1/allLapAvlFareEnq/Y",
            status=429,
            request=fake_req,
            headers={},
        )
        ctrl._on_response(fake_resp)
        assert not ctrl.http_block_event.is_set()
        ctrl.check_fatal_http_error()  # Must not raise once payment is locked

    asyncio.run(_run())


@pytest.mark.parametrize(
    "bad_name",
    [
        "",
        "   ",
        "EXACT SAVED NAME IN MASTER LIST",
        "Your Name",
        "Passenger 1",
        "{{EXACT_SAVED_NAME_IN_MASTER_LIST}}",
    ],
)
def test_startup_preflight_rejects_placeholder_or_blank_passenger(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_name: str
) -> None:
    monkeypatch.setenv("IRCTC_USERNAME", "test_user")
    monkeypatch.setenv("IRCTC_PASSWORD", "test_pass")
    cfg_path = tmp_path / "config.json"
    cfg_data = {
        "auth": {"username": "${IRCTC_USERNAME}", "password": "${IRCTC_PASSWORD}"},
        "journey": {
            "from_station_code": "NDLS",
            "to_station_code": "HWH",
            "journey_date": "15/02/2027",
            "quota": "GENERAL",
            "train_number": "12302",
            "travel_class": "3A",
            "target_window_open_ist": "IMMEDIATE",
        },
        "passengers": [{"master_list_name": bad_name, "seat_preference": "SL"}],
        "rules": {
            "allow_wl": False,
            "allow_rac": False,
            "require_all_confirmed": True,
            "auto_upgradation": True,
        },
    }
    cfg_path.write_text(json.dumps(cfg_data), encoding="utf-8")
    with pytest.raises(ValueError, match="Startup preflight failed"):
        load_config(config_path=cfg_path, env_path=tmp_path / ".env")


@pytest.mark.parametrize("field", ["from_station_code", "to_station_code", "train_number"])
def test_startup_preflight_rejects_blank_journey_fields(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, field: str
) -> None:
    monkeypatch.setenv("IRCTC_USERNAME", "test_user")
    monkeypatch.setenv("IRCTC_PASSWORD", "test_pass")
    cfg_path = tmp_path / "config.json"
    journey = {
        "from_station_code": "NDLS",
        "to_station_code": "HWH",
        "journey_date": "15/02/2027",
        "quota": "GENERAL",
        "train_number": "12302",
        "travel_class": "3A",
        "target_window_open_ist": "IMMEDIATE",
    }
    journey[field] = "   "
    cfg_data = {
        "auth": {"username": "${IRCTC_USERNAME}", "password": "${IRCTC_PASSWORD}"},
        "journey": journey,
        "passengers": [{"master_list_name": "Test Person", "seat_preference": "SL"}],
        "rules": {
            "allow_wl": False,
            "allow_rac": False,
            "require_all_confirmed": True,
            "auto_upgradation": True,
        },
    }
    cfg_path.write_text(json.dumps(cfg_data), encoding="utf-8")
    with pytest.raises(ValueError, match="Startup preflight failed"):
        load_config(config_path=cfg_path, env_path=tmp_path / ".env")


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("AVAILABLE-16#", True),
        ("AVAILABLE-0016#", True),
        ("AVL-16#", True),
        ("CURR_AVBL-5#", True),
        ("AVAILABLE 16 #", True),
        ("AVAILABLE-16", False),
        ("WL 34", False),
        ("WL 34#", False),
        ("RAC 5", False),
        ("REGRET", False),
        ("NOT AVAILABLE", False),
        ("", False),
    ],
)
def test_is_arp_hash_locked(raw: str, expected: bool) -> None:
    assert is_arp_hash_locked(raw) is expected


def test_enforce_confirmed_gate_rejects_arp_hash_locked() -> None:
    res = parse_availability("AVAILABLE-16#", 1)
    assert res.passed is False
    assert res.status_label == "ARP_HASH_LOCKED"
    with pytest.raises(AbortNoConfirmedSeatsError):
        enforce_confirmed_gate("GATE_1_SEARCH_RESULTS", "AVAILABLE-16#", 1)
    assert (
        extract_availability_candidate(["Sat, 02 Jan", "AVAILABLE-16#"], "Sat, 02 Jan")
        == "AVAILABLE-16#"
    )
    mon = MonitoringConfig()
    assert mon.arp_hash_retry_interval_sec == 10.0
    assert mon.arp_hash_max_retries == 30
