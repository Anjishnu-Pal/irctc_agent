"""Deterministic 8-state Finite State Machine (FSM) orchestrator for IRCTC booking."""

from __future__ import annotations

import asyncio
import base64
import random
import re
import time
from contextlib import suppress
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit

from patchright.async_api import Locator, Page

from . import selectors
from .browser import BrowserController
from .config import AppConfig, PassengerConfig, quota_to_dropdown_label
from .guards import (
    enforce_confirmed_gate,
    extract_availability_candidate,
    format_date_badge_token,
    is_arp_hash_locked,
    is_fallback_warning_dialog,
    map_berth_preference,
    normalize_quota_label,
)
from .monitor import LiveMonitor
from .states import (
    AbortNoConfirmedSeatsError,
    BookingSummary,
    CriticalEscalationError,
    DryRunSummary,
    FSMState,
    PassengerConfirmation,
    PaymentLockedError,
)
from .time_sync import ISTClock


def _strip_row_prefix(selector: str, prefix: str = "app-passenger ") -> str:
    """Remove leading container prefix so selectors work when scoped via row.locator(...)."""
    parts = [p.strip() for p in selector.split(",")]
    cleaned = [p[len(prefix):].strip() if p.startswith(prefix) else p for p in parts]
    return ", ".join(cleaned)


def _safe_url_location(url: str) -> str:
    """Return scheme://host/path only (strips query params/fragments that may carry tokens)."""
    try:
        parts = urlsplit(url)
        if parts.scheme and parts.netloc:
            return f"{parts.scheme}://{parts.netloc}{parts.path}"
        return parts.path or url[:80]
    except Exception:
        return url[:80]


async def _probe_visible(locator: Locator, timeout_ms: int = 1500) -> bool:
    """Wait up to timeout_ms for locator visibility (unlike is_visible, actually waits)."""
    try:
        await locator.wait_for(state="visible", timeout=timeout_ms)
        return True
    except Exception:
        return False


class IRCTCBookingFSM:
    """Executes States 0..7 sequentially with strict guardrails and telemetry."""

    def __init__(self, config: AppConfig) -> None:
        self.config = config
        self.clock = ISTClock()
        self.monitor = LiveMonitor(
            self.clock,
            secrets=(config.auth.username, config.auth.password),
            enable_desktop_notifications=config.runtime.enable_desktop_notifications,
            enable_sound_alerts=config.runtime.enable_sound_alerts,
            heartbeat_interval_sec=config.monitoring.heartbeat_interval_sec,
            dry_run_mode=config.runtime.dry_run_mode,
        )
        self.browser = BrowserController(config, self.monitor, self.clock)
        self._qr_ready_monotonic: float | None = None
        self._fare_amount: str = "N/A"
        self._gate1_label: str = "PENDING"
        self._gate1_count: int = 0
        self._gate2_verified: bool = False
        self._gate3_label: str = "PENDING"
        self._gate3_count: int = 0
        self._applied_passengers: list[str] = []
        self._bhim_upi_selected: bool = False
        self._selected_gateway: str = "N/A"
        self.last_dry_run_summary: DryRunSummary | None = None
        self.last_qr_handoff_summary: dict[str, object] | None = None

    async def run(self, *, keep_open_on_exit: bool = True) -> BookingSummary | None:
        """Run the deterministic FSM end-to-end (or halt at State 4 in DRY_RUN_MODE)."""
        self.monitor.start()
        try:
            await self._state_0_pre_warm_and_sync()
            await self._state_1_login_and_session_verify()
            await self._state_2_search_setup_and_trigger()
            await self._state_3_passenger_master_list_fill()
            halted_dry_run = await self._state_4_review_and_captcha()
            if halted_dry_run:
                return None

            next_step = await self._race_post_review_continue()
            if next_step == "otp":
                await self._state_5_aadhaar_otp_gate()
            await self._state_6_upi_qr_payment_handoff()
            if self.config.runtime.stop_at_qr_mode:
                base = self.monitor.window_trigger_monotonic or self.monitor.start_monotonic
                elapsed_to_qr = (
                    self._qr_ready_monotonic - base if self._qr_ready_monotonic is not None else None
                )
                self.last_qr_handoff_summary = {
                    "elapsed_to_qr_sec": elapsed_to_qr,
                    "gateway": self._selected_gateway,
                    "fare": self._fare_amount,
                    "payment_status": "LOCKED",
                }
                elapsed_str = f"{elapsed_to_qr:.2f}s" if elapsed_to_qr is not None else "N/A"
                self.monitor.log(
                    f"[STOP_AT_QR] Halting before State 7 | Elapsed to QR: {elapsed_str} | "
                    f"Gateway: {self._selected_gateway} | Fare: {self._fare_amount} | Payment Status: LOCKED"
                )
                return None
            return await self._state_7_pnr_confirmation_monitor()

        except AbortNoConfirmedSeatsError as exc:
            failed_state = self.monitor.state
            self.monitor.alert(
                "[ABORT_NO_CONFIRMED_SEATS]",
                f"[{failed_state.value}] {exc}",
                critical=True,
            )
            self.monitor.state = FSMState.ABORTED
            return None
        except CriticalEscalationError as exc:
            failed_state = exc.state
            self.monitor.critical_escalation(
                detected_issue=exc.detected_issue,
                last_action=exc.last_action,
                action_needed=exc.action_needed,
                stuck_state=failed_state,
            )
            self.monitor.state = FSMState.ABORTED
            return None
        except PaymentLockedError as exc:
            failed_state = self.monitor.state
            self.monitor.critical_escalation(
                detected_issue=str(exc),
                last_action=self.browser.last_action,
                action_needed=(
                    "Payment is already LOCKED. Do NOT retry or refresh. "
                    "Verify status passively in Chrome or your UPI app."
                ),
                stuck_state=failed_state,
            )
            return None
        except Exception as exc:
            failed_state = self.monitor.state
            self.monitor.critical_escalation(
                detected_issue=f"Unhandled error: {type(exc).__name__}: {exc}",
                last_action=self.browser.last_action,
                action_needed=(
                    "Inspect the browser window and terminal log. "
                    "Do NOT retry if payment was initiated."
                ),
                stuck_state=failed_state,
            )
            self.monitor.state = FSMState.ABORTED
            return None
        finally:
            await self.monitor.stop()
            if not keep_open_on_exit:
                await self.browser.close()

    async def shutdown(self) -> None:
        await self.browser.close()

    @property
    def page(self) -> Page:
        if self.browser.page is None:
            raise RuntimeError("Browser page is not initialized.")
        return self.browser.page

    # ------------------------------------------------------------------
    # STATE 0: PRE_WARM_AND_SYNC
    # ------------------------------------------------------------------
    async def _state_0_pre_warm_and_sync(self) -> None:
        self.monitor.set_state(
            FSMState.PRE_WARM_AND_SYNC,
            "Launching headed Chrome profile & syncing IST clock...",
        )
        synced, _ = await asyncio.gather(
            asyncio.to_thread(self.clock.sync_via_head),
            self.browser.launch(),
        )
        if synced:
            self.monitor.log(
                f"Initial IST sync via HEAD (offset {self.clock.offset_sec:+.2f}s)"
            )
        else:
            self.monitor.log(
                "HEAD Date sync skipped/unavailable; will sync from first IRCTC response header."
            )

        await self.browser.navigate(selectors.IRCTC_HOME_URL)
        with suppress(Exception):
            await self.page.bring_to_front()
        await self._dismiss_info_alert_if_present()
        await self._ensure_english_locale()
        with suppress(Exception):
            await self.page.bring_to_front()
        self.monitor.log("Ready for login.")

    # ------------------------------------------------------------------
    # STATE 1: LOGIN_AND_SESSION_VERIFY
    # ------------------------------------------------------------------
    async def _state_1_login_and_session_verify(self) -> None:
        self.monitor.set_state(
            FSMState.LOGIN_AND_SESSION_VERIFY,
            "Checking existing session or opening login modal...",
        )
        if await self._is_logged_in(timeout_ms=600):
            self.monitor.log("Persistent profile is already authenticated.")
            return

        agent_login_re = re.compile(r"agent\s+login", re.I)

        async def _find_visible_login_trigger(
            candidates: list[str], *, timeout_ms: int
        ) -> Locator | None:
            deadline = time.monotonic() + (timeout_ms / 1000.0)
            while True:
                for sel in candidates:
                    loc = self.page.locator(sel).filter(has_not_text=agent_login_re)
                    cnt = 0
                    with suppress(Exception):
                        cnt = await loc.count()
                    for idx in range(min(cnt, 10)):
                        cand = loc.nth(idx)
                        with suppress(Exception):
                            if await cand.is_visible():
                                return cand
                if time.monotonic() >= deadline:
                    return None
                await asyncio.sleep(0.1)

        async def _collect_header_controls() -> list[str]:
            controls: list[str] = []
            loc = self.page.locator("app-header button, app-header a")
            cnt = 0
            with suppress(Exception):
                cnt = await loc.count()
            for idx in range(min(cnt, 40)):
                el = loc.nth(idx)
                with suppress(Exception):
                    if await el.is_visible():
                        txt = " ".join((await el.inner_text()).split()).strip()
                        if txt:
                            tag = await el.evaluate("e => e.tagName.toLowerCase()")
                            controls.append(f"<{tag}>{txt!r}")
            return controls

        login_candidates = [
            "button:has-text('LOGIN / REGISTER')",
            "a:has-text('LOGIN / REGISTER')",
            "button:has-text('LOGIN')",
        ]
        for part in selectors.OPEN_LOGIN_MODAL_BUTTON.split(","):
            cleaned = part.strip()
            if cleaned and cleaned not in login_candidates:
                login_candidates.append(cleaned)

        user_input = self.page.locator(selectors.LOGIN_USERNAME_INPUT).first
        pass_input = self.page.locator(selectors.LOGIN_PASSWORD_INPUT).first
        captcha_input = self.page.locator(selectors.LOGIN_CAPTCHA_INPUT).first

        try:
            # Single fast pass across top bar AND any already-open sidebar (never toggle-close)
            open_btn = await _find_visible_login_trigger(login_candidates, timeout_ms=600)

            # Immediately open the compact header hamburger menu if none are visible
            if open_btn is None:
                menu_btn = self.page.locator(selectors.COMPACT_HEADER_MENU_BUTTON).first
                menu_visible = False
                with suppress(Exception):
                    menu_visible = await menu_btn.is_visible()
                if menu_visible:
                    self.monitor.log(
                        "[STATE 1] Login button not visible — opening compact header menu..."
                    )
                    await self.browser.human_click(menu_btn, "compact header menu")
                    await asyncio.sleep(0.25)
                    open_btn = await _find_visible_login_trigger(login_candidates, timeout_ms=2500)

            if open_btn is None:
                controls = await _collect_header_controls()
                raise TimeoutError(
                    f"No visible login button found (checked {login_candidates}). "
                    f"Visible app-header controls: {controls}"
                )

            await self.browser.human_click(open_btn, "open login modal")

            # Verify LOGIN_USERNAME_INPUT actually opened; retry click once if needed
            if not await _probe_visible(user_input, timeout_ms=3000):
                self.monitor.log(
                    "[STATE 1] Login modal did not open within 3s — retrying login button click once..."
                )
                retry_btn = await _find_visible_login_trigger(login_candidates, timeout_ms=1500)
                if retry_btn is not None:
                    await self.browser.human_click(retry_btn, "open login modal (retry)")
                if not await _probe_visible(user_input, timeout_ms=3000):
                    controls = await _collect_header_controls()
                    raise TimeoutError(
                        "LOGIN_USERNAME_INPUT did not become visible after clicking login button. "
                        f"Visible app-header controls: {controls}"
                    )
        except Exception as exc:
            raise CriticalEscalationError(
                state=FSMState.LOGIN_AND_SESSION_VERIFY,
                detected_issue=f"Could not open login modal: {exc}",
                last_action=self.browser.last_action,
                action_needed="Check selectors.OPEN_LOGIN_MODAL_BUTTON in irctc_bot/selectors.py.",
            ) from exc

        await self.browser.human_type(user_input, self.config.auth.username)
        await self.browser.human_type(pass_input, self.config.auth.password)

        # Conditional Login CAPTCHA probe (1500 ms visibility timeout)
        if not await _probe_visible(captcha_input, timeout_ms=1500):
            self.monitor.log("[STATE 1] No Login CAPTCHA rendered — submitting directly")
            submit_btn = await self.browser.wait_first_visible(selectors.LOGIN_SUBMIT_BUTTON)
            await self.browser.human_click(submit_btn, "SIGN IN (no CAPTCHA)")
        else:
            await captcha_input.scroll_into_view_if_needed()
            await captcha_input.focus()
            self.monitor.alert(
                "[ACTION_REQUIRED: SOLVE_LOGIN_CAPTCHA]",
                "Type the Login CAPTCHA and click SIGN IN in Chrome.",
            )
            self.monitor.set_waiting("Waiting for manual Login CAPTCHA & session verification...")

        # Verify session using state="attached" (profile dropdown may be collapsed)
        deadline = time.monotonic() + 180.0
        while time.monotonic() < deadline:
            self.browser.check_fatal_http_error()
            await self.browser.check_red_error_toast_or_session_kick(expect_logged_in=False)
            if await self._is_logged_in(timeout_ms=350):
                self.monitor.clear_alert()
                self.monitor.log("Authenticated session verified (logout link attached).")
                await self._dismiss_info_alert_if_present()
                return
            await asyncio.sleep(0.35)

        raise CriticalEscalationError(
            state=FSMState.LOGIN_AND_SESSION_VERIFY,
            detected_issue="Timed out waiting for authenticated IRCTC session (180s).",
            last_action="login submit / CAPTCHA wait",
            action_needed="Complete login manually and restart the run.",
        )

    # ------------------------------------------------------------------
    # STATE 2: SEARCH_SETUP_AND_TRIGGER (GATE 1)
    # ------------------------------------------------------------------
    async def _state_2_search_setup_and_trigger(self) -> None:
        self.monitor.set_state(
            FSMState.SEARCH_SETUP_AND_TRIGGER,
            "Pre-filling journey route, date, and quota...",
        )
        j = self.config.journey

        await self._select_station(selectors.FROM_STATION_INPUT, j.from_station_code, "from_station")
        await self._select_station(selectors.TO_STATION_INPUT, j.to_station_code, "to_station")

        # Date Input: focus, Control+A, type DD/MM/YYYY, dismiss PrimeNG overlay (Escape/Tab)
        date_input = self.page.locator(selectors.JOURNEY_DATE_INPUT).first
        await self.browser.human_type(date_input, j.journey_date, clear_first=True)
        await date_input.press("Escape")
        with suppress(Exception):
            datepicker_panel = self.page.locator(".ui-datepicker:visible, .p-datepicker:visible").first
            if await datepicker_panel.is_visible(timeout=200):
                await date_input.press("Tab")

        # Quota normalization (e.g. 'PREMIUM_TATKAL' -> 'PREMIUM TATKAL')
        quota_label = normalize_quota_label(quota_to_dropdown_label(j.quota))
        quota_dd = self.page.locator(selectors.QUOTA_DROPDOWN).first
        await self.browser.human_click(quota_dd, "quota dropdown")
        quota_opt = self.page.locator(
            selectors.QUOTA_DROPDOWN_OPTION_TEMPLATE.format(quota_label=quota_label)
        ).first
        await self.browser.human_click(quota_opt, f"quota option {quota_label}")

        # Respect server-synced target window open + 0.5s (no spam refresh!)
        wait_sec = self.clock.seconds_until_window(j.target_window_open_ist, post_open_delay_sec=0.5)
        if wait_sec > 0:
            self.monitor.log(
                f"Holding for booking window {j.target_window_open_ist} IST + 0.5s ({wait_sec:.1f}s left)..."
            )
            while True:
                remaining = self.clock.seconds_until_window(
                    j.target_window_open_ist, post_open_delay_sec=0.5
                )
                if remaining <= 0:
                    break
                self.monitor.set_waiting(
                    f"Waiting for window open {j.target_window_open_ist} IST + 0.5s ({remaining:.1f}s)..."
                )
                await asyncio.sleep(min(0.25, remaining))

        # Trigger Search ONCE and await train-list XHR
        self.browser.train_list_event.clear()
        self.monitor.mark_booking_window_triggered()
        search_btn = await self.browser.wait_first_visible(selectors.SEARCH_BUTTON)
        await self.browser.human_click(search_btn, "Search (single request)")

        self.monitor.set_waiting("Waiting for train-list XHR response...")
        got_train_list = await self._wait_event_or_http_block(
            self.browser.train_list_event,
            timeout_sec=self.config.monitoring.page_load_timeout_sec,
        )
        if not got_train_list:
            self.monitor.log("No matching XHR pattern observed; checking train cards directly.")
        await self.browser.wait_spinner_clear()
        await self.browser.check_red_error_toast_or_session_kick()

        # Wait on inner .train-heading (NEVER call wait_for(visible) on bare <app-train-avl-enq> — 0x0 trap)
        heading_selector = f"{selectors.TRAIN_CARD_CONTAINER} .train-heading"
        train_card = (
            self.page.locator(selectors.TRAIN_CARD_CONTAINER)
            .filter(has=self.page.locator(".train-heading", has_text=str(j.train_number)))
            .first
        )

        async def _collect_train_lookup_diagnostics() -> str:
            card_count = 0
            headings: list[str] = []
            all_cards = self.page.locator(selectors.TRAIN_CARD_CONTAINER)
            with suppress(Exception):
                card_count = await all_cards.count()
            all_headings = self.page.locator(heading_selector)
            h_count = 0
            with suppress(Exception):
                h_count = await all_headings.count()
            for idx in range(min(h_count, 30)):
                with suppress(Exception):
                    txt = " ".join((await all_headings.nth(idx).inner_text()).split()).strip()
                    if txt:
                        headings.append(txt)
            return (
                f"url={self.page.url} | "
                f"app-train-avl-enq count={card_count} | "
                f"train-headings={headings}"
            )

        try:
            await self.page.locator(heading_selector).first.wait_for(
                state="visible",
                timeout=self.config.monitoring.page_load_timeout_sec * 1000,
            )
            if await train_card.count() == 0:
                raise LookupError("filter() returned 0 matching cards")
            heading_el = train_card.locator(".train-heading").first
            await heading_el.wait_for(state="visible", timeout=5000)
            heading_text = " ".join((await heading_el.inner_text()).split()).strip()
            self.monitor.log(f"[STATE 2] Matched train card: {heading_text}")
        except Exception as exc:
            diag = await _collect_train_lookup_diagnostics()
            raise CriticalEscalationError(
                state=FSMState.SEARCH_SETUP_AND_TRIGGER,
                detected_issue=f"Train {j.train_number} not found in search results. ({diag})",
                last_action="click Search",
                action_needed="Verify train_number/date/stations or TRAIN_CARD_CONTAINER selector.",
            ) from exc

        async def _collect_card_class_texts(card: Locator) -> list[str]:
            found: list[str] = []
            for sel in ("p-tabmenu li[role='tab']", "div.pre-avl"):
                loc = card.locator(sel)
                cnt = 0
                with suppress(Exception):
                    cnt = await loc.count()
                for idx in range(min(cnt, 20)):
                    el = loc.nth(idx)
                    with suppress(Exception):
                        if await el.is_visible():
                            txt = " ".join((await el.inner_text(timeout=500)).split()).strip()
                            if txt:
                                found.append(f"{sel}: {txt!r}")
            return found

        date_token = format_date_badge_token(j.journey_date)

        async def _open_class_and_wait_date_cell(card: Locator) -> Locator:
            """Expand travel_class inside card and wait until date_cell is visible."""
            self.browser.availability_event.clear()
            target_cell = card.locator(
                selectors.AVAILABILITY_DATE_CELL_TEMPLATE.format(date_token=date_token)
            ).first

            expanded_tab = card.locator(
                selectors.TRAIN_CLASS_EXPANDED_TAB_TEMPLATE.format(travel_class=j.travel_class)
            ).first
            collapsed_tile_used: Locator | None = None

            if await _probe_visible(expanded_tab, timeout_ms=150):
                tab_text = " ".join((await expanded_tab.inner_text(timeout=500)).split()).strip()
                aria_selected = (await expanded_tab.get_attribute("aria-selected")) or ""
                if aria_selected.lower() == "true":
                    self.monitor.log(
                        f"Expanded tab {j.travel_class} already active: {tab_text!r}"
                    )
                else:
                    self.monitor.log(f"Clicking expanded tab for {j.travel_class}: {tab_text!r}")
                    await self.browser.human_click(expanded_tab, f"expanded class tab {j.travel_class}")
            else:
                tile = card.locator(
                    selectors.TRAIN_CLASS_COLLAPSED_TILE_TEMPLATE.format(travel_class=j.travel_class)
                ).first
                if not await _probe_visible(tile, timeout_ms=300):
                    tile = (
                        card.locator(f"div:has-text('({j.travel_class})')")
                        .filter(has_text=re.compile(r"Refresh", re.I))
                        .last
                    )
                if not await _probe_visible(tile, timeout_ms=300):
                    tile = (
                        card.locator("div.pre-avl")
                        .filter(has_text=re.compile(rf"\b{re.escape(j.travel_class)}\b", re.I))
                        .first
                    )
                if not await _probe_visible(tile, timeout_ms=300):
                    rendered = await _collect_card_class_texts(card)
                    raise CriticalEscalationError(
                        state=FSMState.SEARCH_SETUP_AND_TRIGGER,
                        detected_issue=(
                            f"Class '{j.travel_class}' tab/tile not found inside train {j.train_number}. "
                            f"Visible card elements: {rendered}"
                        ),
                        last_action="locate travel_class inside train card",
                        action_needed=(
                            f"Confirm train {j.train_number} offers class '{j.travel_class}' and compare "
                            "against the visible card elements listed above."
                        ),
                    )

                tile_text = " ".join((await tile.inner_text(timeout=500)).split()).strip()
                self.monitor.log(f"Clicking collapsed class tile for {j.travel_class}: {tile_text!r}")
                await self.browser.human_click(tile, f"collapsed class tile {j.travel_class}")
                collapsed_tile_used = tile

            # Wait for date tiles in DOM (NOT XHR-only — cached results may skip XHR)
            self.monitor.set_waiting(
                f"Waiting for date tile '{date_token}' ({j.train_number} / {j.travel_class})..."
            )
            wait_deadline = time.monotonic() + self.config.monitoring.page_load_timeout_sec
            click_time = time.monotonic()
            retried_inner_strong = False
            date_tile_ready = False

            while time.monotonic() < wait_deadline:
                self.browser.check_fatal_http_error()
                await self.browser.check_red_error_toast_or_session_kick()
                await self._decline_any_fallback_warning_dialog()

                if await _probe_visible(target_cell, timeout_ms=120):
                    date_tile_ready = True
                    break

                # If class tile didn't expand within 3s (no spinner/toast/dialog), click inner <strong> once
                if (
                    not retried_inner_strong
                    and collapsed_tile_used is not None
                    and (time.monotonic() - click_time) >= 3.0
                ):
                    spinner_on = await self.browser.is_any_visible(
                        selectors.LOADING_SPINNER, timeout_ms=150
                    )
                    tabmenu_on = await _probe_visible(
                        card.locator("p-tabmenu").first, timeout_ms=150
                    )
                    if not spinner_on and not tabmenu_on:
                        inner_strong = collapsed_tile_used.locator("strong").first
                        if await _probe_visible(inner_strong, timeout_ms=300):
                            self.monitor.log(
                                f"Class tile '{j.travel_class}' did not expand in 3s — retrying inner <strong> click once."
                            )
                            await self.browser.human_click(
                                inner_strong, f"inner <strong> retry for {j.travel_class}"
                            )
                        retried_inner_strong = True

                await asyncio.sleep(0.12)

            await self.browser.wait_spinner_clear()

            if not date_tile_ready and not await _probe_visible(target_cell, timeout_ms=500):
                rendered = await _collect_card_class_texts(card)
                raise CriticalEscalationError(
                    state=FSMState.SEARCH_SETUP_AND_TRIGGER,
                    detected_issue=(
                        f"Date tile '{date_token}' did not appear for train {j.train_number}/{j.travel_class}. "
                        f"Visible card elements: {rendered}"
                    ),
                    last_action=self.browser.last_action,
                    action_needed="Check journey_date, AVAILABILITY_DATE_CELL_TEMPLATE, and rendered card tiles.",
                )

            return target_cell

        async def _read_date_cell_availability(target_cell: Locator) -> str:
            """Fast bounded read strictly inside visible date_cell (never hangs 5-15s)."""
            if not await _probe_visible(target_cell, timeout_ms=400):
                return ""
            badge_texts: list[str] = []
            with suppress(Exception):
                badges = target_cell.locator(selectors.AVAILABILITY_STATUS_BADGE)
                badge_count = await badges.count()
                for i in range(min(badge_count, 10)):
                    with suppress(Exception):
                        t = (await badges.nth(i).inner_text(timeout=500)).strip()
                        if t:
                            badge_texts.append(t)

            if not badge_texts:
                with suppress(Exception):
                    cell_text = await target_cell.inner_text(timeout=500)
                    badge_texts.extend(cell_text.splitlines())

            cand = extract_availability_candidate(badge_texts, date_token=date_token)
            if not cand:
                with suppress(Exception):
                    cand = extract_availability_candidate(
                        (await target_cell.inner_text(timeout=500)).splitlines(),
                        date_token=date_token,
                    )
            return cand

        async def _find_visible_inside_card(
            card: Locator, selector: str, *, reverse: bool = False
        ) -> Locator | None:
            loc = card.locator(selector)
            cnt = 0
            with suppress(Exception):
                cnt = await loc.count()
            indices = range(min(cnt, 15) - 1, -1, -1) if reverse else range(min(cnt, 15))
            for idx in indices:
                cand = loc.nth(idx)
                with suppress(Exception):
                    if await cand.is_visible():
                        return cand
            return None

        async def _read_updated_text(card: Locator) -> str:
            with suppress(Exception):
                upd_loc = card.locator(":text-matches('Updated\\\\b', 'i')").first
                if await upd_loc.count() > 0 and await upd_loc.is_visible():
                    txt = " ".join((await upd_loc.inner_text(timeout=500)).split()).strip()
                    if txt:
                        return txt[:80]
            return "N/A"

        def _recent_eticketing_xhrs(limit: int = 3) -> list[str]:
            api_xhrs = [
                f"{st} {method} {path}"
                for st, method, path in self.browser.recent_irctc_xhrs
                if "/eticketing/" in path.lower()
            ]
            return api_xhrs[-limit:] if api_xhrs else ["none"]

        date_cell = await _open_class_and_wait_date_cell(train_card)
        raw_avl = await _read_date_cell_availability(date_cell)

        # Respectful 10s wait-and-retry loop when ARP '#' lock is active (never full-page reload)
        retry_sec = self.config.monitoring.arp_hash_retry_interval_sec
        max_retries = self.config.monitoring.arp_hash_max_retries
        attempt = 0
        while is_arp_hash_locked(raw_avl):
            last_hash_status = raw_avl
            attempt += 1
            if attempt > max_retries:
                raise CriticalEscalationError(
                    state=FSMState.SEARCH_SETUP_AND_TRIGGER,
                    detected_issue=(
                        f"ARP '#' lock ('{last_hash_status}') did not clear after {max_retries} retries "
                        f"(~{max_retries * retry_sec:.0f}s waited)."
                    ),
                    last_action=f"ARP '#' lock wait on {j.train_number}/{j.travel_class}",
                    action_needed=(
                        "Booking window may still be closed. Re-run closer to 08:00 AM IST "
                        "or inspect availability in Chrome."
                    ),
                )

            self.monitor.gate1_status = f"WAIT ({last_hash_status[:24]})"
            self.monitor.log(
                f"[STATE 2] ARP '#' lock detected ('{last_hash_status}') — waiting {retry_sec:.0f}s "
                f"before re-checking (attempt {attempt}/{max_retries})..."
            )

            sleep_deadline = time.monotonic() + retry_sec
            while time.monotonic() < sleep_deadline:
                self.browser.check_fatal_http_error()
                await self.browser.check_red_error_toast_or_session_kick()
                remaining = max(0.0, sleep_deadline - time.monotonic())
                self.monitor.set_waiting(
                    f"Status '{last_hash_status}' (# locked) — retrying in {remaining:.1f}s "
                    f"(attempt {attempt}/{max_retries})..."
                )
                await asyncio.sleep(min(0.25, remaining))

            self.browser.availability_event.clear()
            got_avl_xhr = False
            got_train_list_xhr = False

            # Attempt A: Card refresh ↻ icon inside 'Updated' row of train_card
            refresh_icon = await _find_visible_inside_card(
                train_card,
                selectors.TRAIN_CARD_AVAILABILITY_REFRESH_BUTTON,
                reverse=True,
            )
            if refresh_icon is not None:
                with suppress(Exception):
                    await self.browser.human_click(
                        refresh_icon, f"card refresh icon ({j.train_number}/{j.travel_class})"
                    )
                self.monitor.log(
                    f"[STATE 2] ARP retry {attempt}: clicked card refresh icon — waiting for live XHR..."
                )
                got_avl_xhr = await self._wait_event_or_http_block(
                    self.browser.availability_event, timeout_sec=3.5
                )

            # Attempt B (Guaranteed Fallback): Click 'Modify Search' for a fresh SPA search
            if not got_avl_xhr:
                self.browser.train_list_event.clear()
                self.browser.availability_event.clear()
                modify_btn: Locator | None = None
                with suppress(TimeoutError):
                    modify_btn = await self.browser.wait_first_visible(
                        selectors.MODIFY_SEARCH_BUTTON, timeout_ms=1500
                    )
                if modify_btn is None:
                    with suppress(TimeoutError):
                        modify_btn = await self.browser.wait_first_visible(
                            selectors.SEARCH_BUTTON, timeout_ms=1500
                        )
                if modify_btn is not None:
                    await self.browser.human_click(modify_btn, "Modify Search (ARP refresh)")
                    self.monitor.log(
                        f"[STATE 2] ARP retry {attempt}: clicked 'Modify Search' for fresh server availability..."
                    )
                    got_train_list_xhr = await self._wait_event_or_http_block(
                        self.browser.train_list_event, timeout_sec=12.0
                    )
                    await self.browser.wait_spinner_clear()
                    with suppress(Exception):
                        await self.page.locator(heading_selector).first.wait_for(
                            state="visible",
                            timeout=self.config.monitoring.page_load_timeout_sec * 1000,
                        )
                    train_card = (
                        self.page.locator(selectors.TRAIN_CARD_CONTAINER)
                        .filter(
                            has=self.page.locator(".train-heading", has_text=str(j.train_number))
                        )
                        .first
                    )
                    with suppress(Exception):
                        date_cell = await _open_class_and_wait_date_cell(train_card)
                        got_avl_xhr = self.browser.availability_event.is_set()

            await self.browser.wait_spinner_clear()
            await self.browser.check_red_error_toast_or_session_kick()
            await asyncio.sleep(0.3)

            # Ensure date_cell is visible before reading (bounded 4.0s)
            await _probe_visible(date_cell, timeout_ms=4000)
            new_avl = await _read_date_cell_availability(date_cell)
            updated_text = await _read_updated_text(train_card)
            xhr_ok = got_avl_xhr or got_train_list_xhr
            result_line = (
                f"[STATE 2] ARP retry {attempt} result: "
                f"xhr_received={xhr_ok} | status='{new_avl}' | updated='{updated_text}'"
            )
            if not xhr_ok:
                result_line += f" | api_xhrs={_recent_eticketing_xhrs()}"
            self.monitor.log(result_line)

            # Never exit the '#' loop on an empty/re-rendering status!
            if not new_avl.strip():
                self.monitor.log(
                    f"[STATE 2] ARP retry {attempt}: date tile not ready/empty — "
                    f"keeping '{last_hash_status}' and retrying..."
                )
                raw_avl = last_hash_status
                continue

            raw_avl = new_avl
            if bool(raw_avl.strip()) and not is_arp_hash_locked(raw_avl):
                self.monitor.log(
                    f"[STATE 2] '#' cleared! Live status is now '{raw_avl}' — proceeding to Gate 1."
                )
                break

        # GATE 1 — Strict Zero WL/RAC pre-check BEFORE clicking Book Now
        required = len(self.config.passengers)
        try:
            g1 = enforce_confirmed_gate("GATE_1_SEARCH_RESULTS", raw_avl, required)
        except AbortNoConfirmedSeatsError:
            self.monitor.gate1_status = f"FAIL ({raw_avl[:28]})"
            raise

        self._gate1_label = g1.status_label
        self._gate1_count = g1.confirmed_count
        self.monitor.gate1_status = f"PASS ({g1.status_label})"
        self.monitor.log(f"GATE 1 PASS: {g1.status_label} (>= {required} required)")

        # Click the matched date tile FIRST so IRCTC removes .disable-book from Book Now
        await self.browser.human_click(date_cell, f"availability date tile {date_token}")
        book_btn = train_card.locator(selectors.BOOK_NOW_BUTTON).first
        try:
            await book_btn.wait_for(
                state="visible",
                timeout=self.config.monitoring.selector_timeout_sec * 1000,
            )
        except Exception as exc:
            raise CriticalEscalationError(
                state=FSMState.SEARCH_SETUP_AND_TRIGGER,
                detected_issue="Book Now button remained disabled/hidden after selecting date tile.",
                last_action=f"click date tile {date_token}",
                action_needed="Check whether booking window is open and verify BOOK_NOW_BUTTON selector.",
            ) from exc

        await self.browser.human_click(book_btn, "Book Now")
        await self._handle_post_book_dialog()
        await self.browser.wait_spinner_clear()

    # ------------------------------------------------------------------
    # STATE 3: PASSENGER_MASTER_LIST_FILL (GATE 2)
    # ------------------------------------------------------------------
    async def _state_3_passenger_master_list_fill(self) -> None:
        self.monitor.set_state(
            FSMState.PASSENGER_MASTER_LIST_FILL,
            "Waiting for Passenger Details form to hydrate...",
        )
        form_entered_at = time.monotonic()

        form = self.page.locator(selectors.PASSENGER_FORM_CONTAINER).first
        try:
            await self._wait_visible_or_http_block(
                form,
                timeout_ms=int(self.config.monitoring.page_load_timeout_sec * 1000),
            )
        except CriticalEscalationError:
            raise
        except Exception as exc:
            raise CriticalEscalationError(
                state=FSMState.PASSENGER_MASTER_LIST_FILL,
                detected_issue=f"Passenger Details form did not load: {exc}",
                last_action=self.browser.last_action,
                action_needed="Check PASSENGER_FORM_CONTAINER selector or IRCTC browser state.",
            ) from exc

        # Let Angular layout (Boarding Station, Card Benefits, Notes) settle before Passenger 1
        await asyncio.sleep(0.4)

        name_sel = _strip_row_prefix(selectors.PASSENGER_NAME_AUTOCOMPLETE_INPUT)
        age_sel = _strip_row_prefix(selectors.PASSENGER_AGE_INPUT)
        berth_sel = _strip_row_prefix(selectors.PASSENGER_BERTH_DROPDOWN)
        self._applied_passengers = []

        for idx, pax in enumerate(self.config.passengers):
            if idx > 0:
                # Close any leftover autocomplete overlay before clicking + Add Passenger
                with suppress(Exception):
                    open_panel = self.page.locator(selectors.AUTOCOMPLETE_VISIBLE_PANEL).first
                    if await open_panel.count() > 0 and await open_panel.is_visible():
                        await self.page.keyboard.press("Escape")
                        await asyncio.sleep(0.15)

                add_btn = self.page.locator(selectors.ADD_PASSENGER_BUTTON).first
                await self.browser.human_click(add_btn, "+ Add Passenger")

                # Wait explicitly for the new passenger row to mount in DOM
                row_deadline = time.monotonic() + self.config.monitoring.selector_timeout_sec
                while time.monotonic() < row_deadline:
                    cnt = 0
                    with suppress(Exception):
                        cnt = await self.page.locator(selectors.PASSENGER_ROW_BLOCK).count()
                    if cnt >= idx + 1:
                        break
                    await asyncio.sleep(0.1)

            row = self.page.locator(selectors.PASSENGER_ROW_BLOCK).nth(idx)
            await row.wait_for(
                state="visible",
                timeout=self.config.monitoring.selector_timeout_sec * 1000,
            )
            row_name_input = row.locator(name_sel).first
            await row_name_input.wait_for(
                state="visible",
                timeout=self.config.monitoring.selector_timeout_sec * 1000,
            )

            populated_age = await self._fill_master_list_passenger(
                row=row,
                idx=idx,
                pax=pax,
                name_sel=name_sel,
                age_sel=age_sel,
            )

            # Berth preference: strictly scoped to row with option validation
            target_pref = map_berth_preference(pax.seat_preference)
            berth_dd = row.locator(berth_sel).first
            await berth_dd.wait_for(state="visible")
            available_values = await berth_dd.evaluate(
                "sel => Array.from(sel.options).map(o => o.value)"
            )
            if target_pref and target_pref not in available_values:
                self.monitor.log(
                    f"Warning: berth preference '{target_pref}' unavailable for passenger {idx + 1} "
                    f"(options={available_values}); leaving No Preference ('')."
                )
                target_pref = ""

            await self.browser.human_jitter()
            if "" in available_values or target_pref in available_values:
                await berth_dd.select_option(target_pref)

            pref_display = target_pref or "No Preference"
            self._applied_passengers.append(f"{pax.master_list_name} ({pref_display})")
            self.monitor.log(
                f"Passenger {idx + 1}/{len(self.config.passengers)} selected via Master List "
                f"(age={populated_age or '?'}, pref={pref_display})."
            )

        # Hidden CSS checkbox: Consider for Auto Upgradation
        if self.config.rules.auto_upgradation:
            auto_up = self.page.locator(selectors.AUTO_UPGRADATION_CHECKBOX).first
            with suppress(Exception):
                if await auto_up.count() > 0 and not await auto_up.is_checked():
                    auto_up_label = self.page.locator("label[for='autoUpgradation']").first
                    if await auto_up_label.count() > 0:
                        await self.browser.human_click(auto_up_label, "Auto Upgradation label")
                    else:
                        await self.browser.human_click(auto_up, "Auto Upgradation checkbox")
                    rechecked = await auto_up.is_checked()
                    self.monitor.log(f"Auto Upgradation checked={rechecked}")

        # GATE 2 — MANDATORY: Check & strictly verify 'Book only if confirm berths are allotted'
        await self._enforce_gate_2_confirm_berth_checkbox()

        # Payment Mode: BHIM/UPI selection + active-state verification
        await self._select_and_verify_bhim_upi()
        self.monitor.set_waiting("BHIM/UPI verified — preparing to submit Passenger Details...")

        # Enforce configured dwell target since entering /psgninput (never double-sleep)
        min_dwell = max(0.0, self.config.monitoring.min_passenger_dwell_sec)
        max_dwell = max(min_dwell, self.config.monitoring.max_passenger_dwell_sec)
        dwell_target = random.uniform(min_dwell, max_dwell)
        elapsed_form = time.monotonic() - form_entered_at
        if elapsed_form < dwell_target:
            remaining = dwell_target - elapsed_form
            self.monitor.set_waiting(
                f"Meeting {dwell_target:.1f}s total dwell on Passenger Details ({remaining:.1f}s left)..."
            )
            await asyncio.sleep(remaining)
        else:
            self.monitor.log(
                f"[STATE 3] Form elapsed {elapsed_form:.1f}s (>= {dwell_target:.1f}s dwell) — proceeding immediately."
            )

        # Match visible Continue submit button fast, falling back to selector constant
        cont_btn: Locator | None = None
        with suppress(TimeoutError):
            cont_btn = await self.browser.wait_first_visible(
                "app-passenger-input button.train_Search.btnDefault:has-text('Continue'):visible",
                timeout_ms=1500,
            )
        if cont_btn is None:
            cont_btn = await self.browser.wait_first_visible(selectors.PASSENGER_CONTINUE_BUTTON)

        self.monitor.log("[STATE 3] Clicking Passenger Continue...")
        self.monitor.set_waiting("Submitting Passenger Details...")
        await self.browser.human_click(cont_btn, "Passenger Continue")
        await self._wait_for_review_transition(form_entered_at=form_entered_at)

    # ------------------------------------------------------------------
    # STATE 4: REVIEW_AND_CAPTCHA (GATE 3 + DRY_RUN_MODE exit)
    # ------------------------------------------------------------------
    async def _state_4_review_and_captcha(self) -> bool:
        """Return True if halted cleanly for DRY_RUN_MODE."""
        self.monitor.set_state(
            FSMState.REVIEW_AND_CAPTCHA,
            "Waiting for Review Journey page...",
        )
        review_box = self.page.locator(selectors.REVIEW_PAGE_CONTAINER).first
        await self._wait_visible_or_http_block(
            review_box,
            timeout_ms=int(self.config.monitoring.page_load_timeout_sec * 1000),
        )
        await self._decline_any_fallback_warning_dialog()
        await self.browser.check_red_error_toast_or_session_kick()

        # GATE 3 — Pre-Payment Live Availability Re-Check (desktop header .first only)
        avl_el = self.page.locator(selectors.REVIEW_AVAILABILITY_HEADER).first
        live_avl_text = ""
        try:
            avl_deadline = time.monotonic() + max(5.0, self.config.monitoring.selector_timeout_sec)
            while time.monotonic() < avl_deadline:
                self.browser.check_fatal_http_error()
                await self._decline_any_fallback_warning_dialog()
                await self.browser.check_red_error_toast_or_session_kick()
                if await _probe_visible(avl_el, timeout_ms=150):
                    candidate_text = " ".join((await avl_el.inner_text()).split()).strip()
                    if candidate_text:
                        live_avl_text = candidate_text
                        break
                await asyncio.sleep(0.1)
            if not live_avl_text:
                raise TimeoutError("REVIEW_AVAILABILITY_HEADER remained empty or hidden.")
        except (CriticalEscalationError, AbortNoConfirmedSeatsError):
            raise
        except Exception as exc:
            raise CriticalEscalationError(
                state=FSMState.REVIEW_AND_CAPTCHA,
                detected_issue=f"Could not read Review Journey availability header: {exc}",
                last_action="load Review Journey page",
                action_needed=(
                    "Verify REVIEW_AVAILABILITY_HEADER selector in selectors.py. "
                    "Do NOT proceed without confirming seats."
                ),
            ) from exc

        required = len(self.config.passengers)
        try:
            g3 = enforce_confirmed_gate("GATE_3_REVIEW_JOURNEY", live_avl_text, required)
        except AbortNoConfirmedSeatsError:
            self.monitor.gate3_status = f"FAIL ({live_avl_text[:28]})"
            raise

        self._gate3_label = g3.status_label
        self._gate3_count = g3.confirmed_count
        self.monitor.gate3_status = f"PASS ({g3.status_label})"
        self.monitor.log(f"GATE 3 PASS: {g3.status_label} (>= {required} required)")

        # Extract total fare for telemetry
        with suppress(Exception):
            fare_el = self.page.locator(selectors.REVIEW_FARE_AMOUNT).first
            if await fare_el.count() > 0:
                self._fare_amount = " ".join((await fare_el.inner_text()).split())

        # DRY_RUN_MODE Exit Point — stop cleanly BEFORE Review Continue or payment
        if self.config.runtime.dry_run_mode:
            elapsed = self.monitor.elapsed_sec
            self.last_dry_run_summary = DryRunSummary(
                gate1_status=self._gate1_label,
                gate1_count=self._gate1_count,
                gate2_verified=self._gate2_verified,
                gate3_status=self._gate3_label,
                gate3_count=self._gate3_count,
                passengers=list(self._applied_passengers),
                bhim_upi_selected=self._bhim_upi_selected,
                fare_amount=self._fare_amount,
                elapsed_sec=elapsed,
            )
            self.monitor.set_state(
                FSMState.DRY_RUN_HALTED,
                "DRY_RUN_MODE complete: stopped safely before Review Continue / payment.",
            )
            self.monitor.alert(
                "[DRY_RUN_COMPLETE]",
                f"All 3 gates verified! Fare: {self._fare_amount} | Elapsed: {elapsed:.1f}s",
            )
            return True

        # Normal mode conditional Review CAPTCHA probe (1500 ms visibility timeout)
        captcha_input = self.page.locator(selectors.REVIEW_CAPTCHA_INPUT).first
        if not await _probe_visible(captcha_input, timeout_ms=1500):
            self.monitor.log("[STATE 4] No Review CAPTCHA rendered — clicking Continue")
            review_cont = await self.browser.wait_first_visible(selectors.REVIEW_CONTINUE_BUTTON)
            await self.browser.human_click(review_cont, "Review Continue (no CAPTCHA)")
            return False

        await captcha_input.scroll_into_view_if_needed()
        await captcha_input.focus()
        self.monitor.alert(
            "[ACTION_REQUIRED: SOLVE_BOOKING_CAPTCHA]",
            "Enter the Review CAPTCHA and click Continue in Chrome.",
        )
        self.monitor.set_waiting("Waiting for manual Review CAPTCHA submission...")
        return False

    # ------------------------------------------------------------------
    # STATE 4 -> STATE 5 / 6 CONCURRENT RACE (ZERO WASTED WAIT)
    # ------------------------------------------------------------------
    async def _race_post_review_continue(self) -> str:
        """Concurrently wait for Payment, OTP, Confirm Dialog, or Error Toast."""
        timeout_sec = 120.0
        deadline = time.monotonic() + timeout_sec

        while time.monotonic() < deadline:
            self.browser.check_fatal_http_error()
            remaining_ms = max(500, int((deadline - time.monotonic()) * 1000))

            async def _wait_payment() -> tuple[str, str]:
                await self.page.locator(selectors.PAYMENT_PAGE_CONTAINER).first.wait_for(
                    state="visible", timeout=remaining_ms
                )
                return ("payment", "")

            async def _wait_otp() -> tuple[str, str]:
                await self.page.locator(selectors.OTP_MODAL_CONTAINER).first.wait_for(
                    state="visible", timeout=remaining_ms
                )
                return ("otp", "")

            async def _wait_dialog() -> tuple[str, str]:
                while True:
                    text = await self.browser.get_visible_non_empty_text(
                        selectors.CONFIRM_DIALOG, timeout_ms=200
                    )
                    if text:
                        return ("dialog", text)
                    await asyncio.sleep(0.2)

            async def _wait_error() -> tuple[str, str]:
                while True:
                    text = await self.browser.get_visible_non_empty_text(
                        selectors.ERROR_TOAST, timeout_ms=200
                    )
                    if text:
                        return ("error", text)
                    await asyncio.sleep(0.2)

            async def _wait_http_block() -> tuple[str, str]:
                await self.browser.http_block_event.wait()
                return ("http_block", "")

            tasks = [
                asyncio.create_task(_wait_payment(), name="race_payment"),
                asyncio.create_task(_wait_otp(), name="race_otp"),
                asyncio.create_task(_wait_dialog(), name="race_dialog"),
                asyncio.create_task(_wait_error(), name="race_error"),
                asyncio.create_task(_wait_http_block(), name="race_http_block"),
            ]
            done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)

            # Always cancel and cleanly await losing tasks (suppress CancelledError)
            for t in pending:
                t.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)

            # Retrieve winning result cleanly
            winner_outcome: tuple[str, str] | None = None
            for t in done:
                if t.cancelled():
                    continue
                exc = t.exception()
                if exc is None:
                    winner_outcome = t.result()
                    break

            if winner_outcome is None:
                await asyncio.sleep(0.2)
                continue

            kind, payload = winner_outcome
            if kind == "http_block":
                self.browser.check_fatal_http_error()
            if kind == "payment":
                self.monitor.clear_alert()
                self.monitor.log("Payment Gateway screen loaded directly (0s wasted).")
                return "payment"
            if kind == "otp":
                self.monitor.clear_alert()
                return "otp"
            if kind == "error":
                raise CriticalEscalationError(
                    state=FSMState.REVIEW_AND_CAPTCHA,
                    detected_issue=f"IRCTC error toast after Review Continue: {payload}",
                    last_action=self.browser.last_action,
                    action_needed="Check the error message in Chrome and handle manually.",
                )
            if kind == "dialog":
                if is_fallback_warning_dialog(payload, selectors.CONFIRM_FALLBACK_WARNING_KEYWORDS):
                    no_btn = self.page.locator(selectors.CONFIRM_DIALOG_NO_BUTTON).first
                    if await no_btn.count() > 0:
                        await self.browser.human_click(no_btn, "MANDATORY NO/CANCEL (post-Review)")
                    raise AbortNoConfirmedSeatsError(
                        gate="POST_REVIEW_CONFIRM_DIALOG",
                        raw_status=payload[:140],
                        required_seats=len(self.config.passengers),
                    )
                yes_btn = self.page.locator(selectors.CONFIRM_DIALOG_YES_BUTTON).first
                if await yes_btn.count() > 0:
                    await self.browser.human_click(yes_btn, "accept benign post-Review dialog")
                continue

        raise CriticalEscalationError(
            state=FSMState.REVIEW_AND_CAPTCHA,
            detected_issue=f"Timed out waiting for Payment/OTP transition ({timeout_sec:.0f}s).",
            last_action=self.browser.last_action,
            action_needed="Inspect Chrome manually for CAPTCHA errors or modals.",
        )

    # ------------------------------------------------------------------
    # STATE 5: AADHAAR_OTP_GATE (Conditional)
    # ------------------------------------------------------------------
    async def _state_5_aadhaar_otp_gate(self) -> None:
        self.monitor.set_state(
            FSMState.AADHAAR_OTP_GATE,
            "OTP verification modal detected — awaiting manual OTP entry...",
        )
        otp_input = self.page.locator(selectors.OTP_INPUT).first
        with suppress(Exception):
            await otp_input.scroll_into_view_if_needed()
            await otp_input.focus()

        self.monitor.alert(
            "[ACTION_REQUIRED: ENTER_OTP]",
            "Enter the 6-digit OTP and click Verify / Proceed in Chrome.",
        )
        self.monitor.set_waiting("Waiting for manual OTP verification...")

        deadline = time.monotonic() + 180.0
        while time.monotonic() < deadline:
            self.browser.check_fatal_http_error()
            await self.browser.check_red_error_toast_or_session_kick()
            if await _probe_visible(
                self.page.locator(selectors.PAYMENT_PAGE_CONTAINER).first, timeout_ms=350
            ):
                self.monitor.clear_alert()
                self.monitor.log("OTP verified; Payment Gateway screen loaded.")
                return
            await asyncio.sleep(0.25)

        raise CriticalEscalationError(
            state=FSMState.AADHAAR_OTP_GATE,
            detected_issue="Timed out waiting for OTP verification (180s).",
            last_action="focused OTP input",
            action_needed="Complete OTP verification manually in Chrome.",
        )

    # ------------------------------------------------------------------
    # STATE 6: UPI_QR_PAYMENT_HANDOFF (Engages PAYMENT_LOCKED)
    # ------------------------------------------------------------------
    async def _state_6_upi_qr_payment_handoff(self) -> None:
        self.monitor.set_state(
            FSMState.UPI_QR_PAYMENT_HANDOFF,
            "Waiting for Payment Gateway selection screen...",
        )

        async def _collect_visible_payment_controls() -> list[str]:
            items: list[str] = []
            seen: set[str] = set()
            for sel in (
                "div.bank-type",
                "div.bank-box",
                "label",
                "input[type='radio']",
                "button",
                "a.btn",
            ):
                loc = self.page.locator(sel)
                cnt = 0
                with suppress(Exception):
                    cnt = await loc.count()
                for idx in range(min(cnt, 25)):
                    el = loc.nth(idx)
                    with suppress(Exception):
                        if not await el.is_visible():
                            continue
                        txt = " ".join((await el.inner_text()).split()).strip()
                        if not txt:
                            txt = (await el.get_attribute("aria-label") or "").strip()
                        if txt and txt not in seen:
                            seen.add(txt)
                            items.append(txt[:60])
                            if len(items) >= 35:
                                return items
            return items

        async def _collect_frame_buttons() -> list[str]:
            found: list[str] = []
            for frame in self.page.frames:
                loc = frame.locator("button, a")
                cnt = 0
                with suppress(Exception):
                    cnt = await loc.count()
                for idx in range(min(cnt, 20)):
                    el = loc.nth(idx)
                    with suppress(Exception):
                        if await el.is_visible():
                            txt = " ".join((await el.inner_text()).split()).strip()
                            if txt:
                                found.append(f"[{_safe_url_location(frame.url)}] {txt[:50]!r}")
                                if len(found) >= 30:
                                    return found
            return found

        try:
            pay_container = self.page.locator(selectors.PAYMENT_PAGE_CONTAINER).first
            await self._wait_visible_or_http_block(
                pay_container,
                timeout_ms=int(self.config.monitoring.page_load_timeout_sec * 1000),
            )
            await self.browser.wait_spinner_clear()

            # 1. Select BHIM / UPI category
            self.monitor.log("[STATE 6] Clicking BHIM/UPI category...")
            cat = await self.browser.wait_first_visible(selectors.PAYMENT_CATEGORY_BHIM_UPI)
            await self.browser.human_click(cat, "BHIM / UPI category")

            # 2. Select preferred UPI QR gateway
            pref = self.config.payment.preferred_qr_gateway
            gateway_loc: Locator | None = None
            gateway_name = "IRCTC iPay UPI"
            if "PAYTM" in pref and "IPAY" not in pref:
                gateway_name = "Paytm UPI"
                gateway_loc = await self.browser.wait_first_visible(selectors.PAYMENT_GATEWAY_PAYTM)
            else:
                with suppress(TimeoutError):
                    gateway_loc = await self.browser.wait_first_visible(
                        selectors.PAYMENT_GATEWAY_IPAY, timeout_ms=2500
                    )
                if gateway_loc is None:
                    gateway_name = "Paytm UPI"
                    gateway_loc = await self.browser.wait_first_visible(
                        selectors.PAYMENT_GATEWAY_PAYTM
                    )

            self._selected_gateway = gateway_name
            self.monitor.log(f"[STATE 6] Selecting gateway: {gateway_name}...")
            await self.browser.human_click(gateway_loc, f"gateway {gateway_name}")

            # 3. Locate visible Pay & Book button BEFORE engaging lock, then lock BEFORE clicking
            pay_btn = await self.browser.wait_first_visible(selectors.PAY_AND_BOOK_BUTTON)
        except (CriticalEscalationError, PaymentLockedError):
            raise
        except Exception as exc:
            controls = await _collect_visible_payment_controls()
            raise CriticalEscalationError(
                state=FSMState.UPI_QR_PAYMENT_HANDOFF,
                detected_issue=(
                    f"Payment selector failure: {exc} | "
                    f"url={_safe_url_location(self.page.url)} | "
                    f"visible_controls={controls}"
                ),
                last_action=self.browser.last_action,
                action_needed=(
                    "Update the mismatched STATE 6 selector in irctc_bot/selectors.py "
                    "using the visible controls listed above."
                ),
            ) from exc

        # ENGAGE PERMANENT PAYMENT LOCK *BEFORE* clicking Pay & Book!
        self.browser.engage_payment_lock()
        self.monitor.log("[STATE 6] PAYMENT_LOCKED engaged — clicking Pay & Book...")
        await self.browser.human_click(pay_btn, "Pay & Book")

        def _is_external_payment_frame(frame_obj: object) -> bool:
            f_url = getattr(frame_obj, "url", "") or ""
            if frame_obj is self.page.main_frame or not f_url.startswith("http"):
                return False
            host = urlsplit(f_url).netloc.lower()
            return bool(host) and "irctc.co.in" not in host

        def _is_on_irctc_payment_options() -> bool:
            return "bkgPaymentOptions" in (self.page.url or "")

        # 1. Wait up to 25s for redirect off bkgPaymentOptions OR non-IRCTC payment iframe
        self.monitor.set_waiting("Waiting for redirect off IRCTC payment options page (max 25s)...")
        redirect_deadline = time.monotonic() + 25.0
        redirected_logged = False
        while time.monotonic() < redirect_deadline:
            has_ext_frame = any(_is_external_payment_frame(f) for f in self.page.frames)
            if not _is_on_irctc_payment_options() or has_ext_frame:
                if not _is_on_irctc_payment_options():
                    self.monitor.log(
                        f"[STATE 6] Redirected to gateway: {_safe_url_location(self.page.url)}"
                    )
                else:
                    ext = next(f for f in self.page.frames if _is_external_payment_frame(f))
                    self.monitor.log(
                        f"[STATE 6] External payment iframe attached: {_safe_url_location(ext.url)}"
                    )
                redirected_logged = True
                break
            await asyncio.sleep(0.2)

        if not redirected_logged:
            frame_locs = [_safe_url_location(f.url) for f in self.page.frames]
            raise CriticalEscalationError(
                state=FSMState.UPI_QR_PAYMENT_HANDOFF,
                detected_issue=(
                    f"Did not redirect off bkgPaymentOptions within 25s after Pay & Book. "
                    f"url={_safe_url_location(self.page.url)} | frames={frame_locs}"
                ),
                last_action="click Pay & Book (DO NOT RETRY)",
                action_needed=(
                    "PAYMENT IS LOCKED — do NOT retry Pay & Book. "
                    "Inspect the payment screen manually in Chrome."
                ),
            )

        async def _find_genuine_qr(frame_obj: object) -> Locator | None:
            """Return a visible, roughly square >=100x100px QR element (skips small logos/icons)."""
            loc = frame_obj.locator(selectors.QR_CODE_ELEMENT)
            cnt = 0
            with suppress(Exception):
                cnt = await loc.count()
            for idx in range(min(cnt, 20)):
                cand = loc.nth(idx)
                with suppress(Exception):
                    if not await cand.is_visible():
                        continue
                    box = await cand.bounding_box()
                    if not box:
                        continue
                    w = float(box.get("width", 0.0))
                    h = float(box.get("height", 0.0))
                    if w >= 100.0 and h >= 100.0:
                        ratio = w / h
                        if 0.7 <= ratio <= 1.4:
                            return cand
            return None

        async def _extract_gateway_countdown(qr_frame_obj: object | None) -> str:
            """Match countdown MM:SS (0:00–9:59) outside brackets on hosted payment page only."""
            countdown_re = re.compile(r"\b(0?\d:[0-5]\d)\b")
            bracket_re = re.compile(r"\[[^\]]*\]")
            candidates = []
            if qr_frame_obj is not None:
                candidates.append(qr_frame_obj)
            for f in self.page.frames:
                if f not in candidates:
                    candidates.append(f)

            for frame_obj in candidates:
                f_url = getattr(frame_obj, "url", "") or ""
                if "bkgPaymentOptions" in f_url:
                    continue
                with suppress(Exception):
                    t_loc = frame_obj.locator(selectors.PAYMENT_TIMER_TEXT)
                    t_cnt = await t_loc.count()
                    for idx in range(min(t_cnt, 10)):
                        el = t_loc.nth(idx)
                        if not await el.is_visible():
                            continue
                        raw_txt = " ".join((await el.inner_text()).split()).strip()
                        cleaned = bracket_re.sub(" ", raw_txt)
                        m = countdown_re.search(cleaned)
                        if m:
                            return m.group(1)
            return "check gateway screen"

        # 2. Interact with hosted gateway (iPay UPI accordion -> QR option -> Pay Now -> Show QR)
        #    and only accept a genuine >=100x100 square QR once any "Click here to show QR" overlay is gone.
        noisy_frame_substrings = ("doubleclick.net", "googlesyndication", "recaptcha", "gstatic")
        qr_found = False
        qr_frame = None
        qr_el: Locator | None = None
        seen_locations: set[str] = set()
        clicked_upi_accordion_locs: set[str] = set()
        clicked_ipay_qr_option = False
        clicked_ipay_pay_now = False
        clicked_show_qr_locs: set[str] = set()
        deadline = time.monotonic() + 30.0
        self.monitor.set_waiting("Selecting UPI QR option & waiting for unblurred scannable QR (max 30s)...")

        async def _find_show_qr_overlay(frame_obj: object) -> Locator | None:
            for sel in (selectors.IPAY_SHOW_QR_BUTTON, selectors.SHOW_QR_BUTTON):
                btn = frame_obj.locator(sel).first
                if await _probe_visible(btn, timeout_ms=120):
                    return btn
            return None

        while time.monotonic() < deadline:
            for frame in self.page.frames:
                f_url = frame.url or ""
                loc_str = _safe_url_location(f_url)
                is_noisy = any(sub in f_url.lower() for sub in noisy_frame_substrings)
                if loc_str and not is_noisy and loc_str not in seen_locations:
                    seen_locations.add(loc_str)
                    self.monitor.log(f"[STATE 6] Gateway/frame loaded: {loc_str}")

                # Never accept a QR match from IRCTC's bkgPaymentOptions page or ad/CAPTCHA frames
                if "bkgPaymentOptions" in f_url or is_noisy:
                    continue

                # ALWAYS check for "Click here to show QR" overlay BEFORE accepting QR_CODE_ELEMENT
                show_qr_overlay = await _find_show_qr_overlay(frame)
                if show_qr_overlay is not None:
                    if loc_str not in clicked_show_qr_locs:
                        clicked_show_qr_locs.add(loc_str)
                        self.monitor.log(
                            "[STATE 6] Clicked 'Click here to show QR' to unblur UPI QR..."
                        )
                        with suppress(Exception):
                            await self.browser.human_click(show_qr_overlay, "Click here to show QR")
                        # Wait up to 10s for the overlay button to disappear/detach
                        hide_deadline = time.monotonic() + 10.0
                        while time.monotonic() < hide_deadline:
                            still_visible = False
                            with suppress(Exception):
                                still_visible = await show_qr_overlay.is_visible()
                            if not still_visible:
                                break
                            await asyncio.sleep(0.2)
                    # Do not accept a blurred placeholder QR while the overlay is still visible
                    continue

                # Check for genuine >=100x100 square QR code (only reached when overlay is gone)
                candidate_qr = await _find_genuine_qr(frame)
                if candidate_qr is not None:
                    qr_el = candidate_qr
                    qr_frame = frame
                    qr_found = True
                    break

                # IRCTC iPay hosted page: select "Click Here To Pay Using QR" (expand "UPI" if collapsed)
                if not clicked_ipay_qr_option:
                    ipay_qr = frame.locator(selectors.IPAY_QR_OPTION).first
                    if await _probe_visible(ipay_qr, timeout_ms=150):
                        with suppress(Exception):
                            await self.browser.human_click(ipay_qr, "Click Here To Pay Using QR")
                            clicked_ipay_qr_option = True
                            self.monitor.log("[STATE 6] Selected 'Click Here To Pay Using QR'")
                            await asyncio.sleep(0.6)
                            # Re-check overlay first — if present, let the next tick unblur it
                            if await _find_show_qr_overlay(frame) is not None:
                                continue
                            candidate_qr = await _find_genuine_qr(frame)
                            if candidate_qr is not None:
                                qr_el = candidate_qr
                                qr_frame = frame
                                qr_found = True
                                break
                    elif loc_str not in clicked_upi_accordion_locs:
                        acc_loc = frame.locator(selectors.IPAY_UPI_ACCORDION)
                        acc_cnt = 0
                        with suppress(Exception):
                            acc_cnt = await acc_loc.count()
                        for idx in range(min(acc_cnt, 10)):
                            acc_el = acc_loc.nth(idx)
                            with suppress(Exception):
                                if not await acc_el.is_visible():
                                    continue
                                txt = " ".join((await acc_el.inner_text()).split()).strip()
                                if txt and len(txt) <= 40 and "qr" not in txt.lower() and "pay now" not in txt.lower():
                                    clicked_upi_accordion_locs.add(loc_str)
                                    await self.browser.human_click(acc_el, f"expand UPI accordion ({txt})")
                                    await asyncio.sleep(0.4)
                                    break

                # Click gateway "Pay Now" ONCE if QR option is selected and QR not yet shown
                if clicked_ipay_qr_option and not clicked_ipay_pay_now and not qr_found:
                    pay_now = frame.locator(selectors.IPAY_PAY_NOW_BUTTON).first
                    if await _probe_visible(pay_now, timeout_ms=150):
                        is_enabled = False
                        with suppress(Exception):
                            is_enabled = await pay_now.is_enabled()
                        if is_enabled:
                            clicked_ipay_pay_now = True
                            self.monitor.log("[STATE 6] Clicked gateway 'Pay Now' to generate UPI QR...")
                            with suppress(Exception):
                                await self.browser.human_click(pay_now, "gateway Pay Now")
                            await asyncio.sleep(0.5)
                            continue

            if qr_found:
                break
            await asyncio.sleep(0.25)

        if not qr_found or qr_el is None:
            frame_locs = [_safe_url_location(f.url) for f in self.page.frames]
            frame_btns = await _collect_frame_buttons()
            raise CriticalEscalationError(
                state=FSMState.UPI_QR_PAYMENT_HANDOFF,
                detected_issue=(
                    f"No scannable QR (>=100x100 square) matched within 30s on gateway. "
                    f"url={_safe_url_location(self.page.url)} | "
                    f"frames={frame_locs} | "
                    f"visible_buttons={frame_btns}"
                ),
                last_action="gateway UPI QR selection (DO NOT RETRY)",
                action_needed=(
                    "PAYMENT IS LOCKED — do NOT retry Pay & Book. "
                    "Inspect the QR screen manually in Chrome."
                ),
            )

        with suppress(Exception):
            await qr_el.scroll_into_view_if_needed()
            await qr_el.evaluate(
                "el => { el.scrollIntoView({block: 'center'}); "
                "el.style.outline = '4px solid #00e676'; "
                "el.style.outlineOffset = '6px'; }"
            )

        self._qr_ready_monotonic = time.monotonic()
        timer_text = await _extract_gateway_countdown(qr_frame)

        self.monitor.alert(
            "[QR_READY — SCAN NOW]",
            f"Fare: {self._fare_amount} | Timer: {timer_text} | DO NOT refresh or press Back!",
            critical=True,
        )

    # ------------------------------------------------------------------
    # STATE 7: PNR_CONFIRMATION_MONITOR (Passive Only)
    # ------------------------------------------------------------------
    async def _state_7_pnr_confirmation_monitor(self) -> BookingSummary:
        self.monitor.set_state(
            FSMState.PNR_CONFIRMATION_MONITOR,
            "Passively waiting for UPI approval & IRCTC Booking Confirmation (max 5m)...",
        )
        deadline = time.monotonic() + self.config.monitoring.pnr_timeout_sec
        conf = self.page.locator(selectors.CONFIRMATION_PAGE_CONTAINER).first
        pnr_re = re.compile(r"\b\d{10}\b")
        marker_re = re.compile(r"(transaction\s*id|booking\s*confirmation|passenger)", re.I)
        redirect_text_re = re.compile(
            r"(redirecting\s+to\s+merchant\s+site|payment\s+is\s+successful+)", re.I
        )
        redirect_screen_seen_at: float | None = None
        redirect_link_clicked: bool = False

        async def _is_on_gateway_redirect_screen() -> bool:
            current_url = self.page.url or ""
            if "statusCheckRedirect" in current_url:
                return True
            if "irctc.co.in" in urlsplit(current_url).netloc.lower():
                return False
            with suppress(Exception):
                body_text = await self.page.evaluate(
                    "() => (document.body && document.body.innerText) || ''"
                )
                if body_text and redirect_text_re.search(body_text):
                    return True
            return False

        async def _is_confirmation_detected() -> bool:
            if await _probe_visible(conf, timeout_ms=250):
                return True
            current_url = self.page.url or ""
            on_irctc = "irctc.co.in" in urlsplit(current_url).netloc.lower()
            if on_irctc and any(sub in current_url for sub in selectors.CONFIRMATION_URL_SUBSTRINGS):
                return True
            if on_irctc:
                with suppress(Exception):
                    body_text = await self.page.evaluate(
                        "() => (document.body && document.body.innerText) || ''"
                    )
                    if (
                        body_text
                        and "pnr" in body_text.lower()
                        and pnr_re.search(body_text)
                        and marker_re.search(body_text)
                    ):
                        return True
            return False

        while time.monotonic() < deadline:
            await self._alert_post_payment_fallback_if_present()
            if await _is_confirmation_detected():
                # Record exact confirmation timestamp BEFORE waiting ~2s for Angular render
                pnr_confirmed_monotonic = time.monotonic()
                self.monitor.log(
                    "[STATE 7] Booking confirmation detected — allowing 2.0s for full ticket render..."
                )
                await asyncio.sleep(2.0)
                return await self._extract_booking_summary(
                    pnr_confirmed_monotonic=pnr_confirmed_monotonic
                )

            # Safe one-shot recovery if iPay stalls on statusCheckRedirect
            if await _is_on_gateway_redirect_screen():
                if redirect_screen_seen_at is None:
                    redirect_screen_seen_at = time.monotonic()
                    self.monitor.set_waiting(
                        "Payment succeeded on iPay — waiting for redirect to IRCTC..."
                    )
                    self.monitor.log(
                        "[STATE 7] Payment succeeded on gateway; awaiting redirect to IRCTC..."
                    )
                elif (
                    not redirect_link_clicked
                    and (time.monotonic() - redirect_screen_seen_at) >= 5.0
                ):
                    fallback_link = self.page.locator(
                        selectors.PAYMENT_REDIRECT_FALLBACK_LINK
                    ).first
                    if await _probe_visible(fallback_link, timeout_ms=300):
                        redirect_link_clicked = True
                        with suppress(Exception):
                            await self.browser.human_click(
                                fallback_link, "gateway redirect 'click here' link"
                            )
                        self.monitor.log(
                            "[STATE 7] Auto-redirect stalled > 5s — clicked 'click here' to return to IRCTC."
                        )

            await asyncio.sleep(0.5)

        raise CriticalEscalationError(
            state=FSMState.PNR_CONFIRMATION_MONITOR,
            detected_issue="Passive PNR monitor timed out (5 minutes).",
            last_action="waiting for redirect to Booking Confirmation",
            action_needed=(
                "PAYMENT IS LOCKED. Do NOT retry payment. Check your UPI app "
                "and IRCTC 'Booked Ticket History' manually."
            ),
        )

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------
    async def _wait_event_or_http_block(
        self, event: asyncio.Event, *, timeout_sec: float
    ) -> bool:
        """Wait for event up to timeout_sec, aborting immediately on HTTP 403/429."""
        self.browser.check_fatal_http_error()
        if self.browser.payment_locked:
            try:
                await asyncio.wait_for(event.wait(), timeout=timeout_sec)
                return True
            except asyncio.TimeoutError:
                return False

        ev_task = asyncio.create_task(event.wait(), name="wait_event")
        block_task = asyncio.create_task(
            self.browser.http_block_event.wait(), name="wait_http_block"
        )
        done, pending = await asyncio.wait(
            [ev_task, block_task],
            timeout=timeout_sec,
            return_when=asyncio.FIRST_COMPLETED,
        )
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)

        self.browser.check_fatal_http_error()
        return ev_task in done

    async def _wait_visible_or_http_block(
        self, locator: Locator, *, timeout_ms: int
    ) -> None:
        """Wait for locator visibility, aborting immediately on HTTP 403/429."""
        self.browser.check_fatal_http_error()
        if self.browser.payment_locked:
            await locator.wait_for(state="visible", timeout=timeout_ms)
            return

        vis_task = asyncio.create_task(
            locator.wait_for(state="visible", timeout=timeout_ms),
            name="wait_visible",
        )
        block_task = asyncio.create_task(
            self.browser.http_block_event.wait(), name="wait_http_block"
        )
        done, pending = await asyncio.wait(
            [vis_task, block_task], return_when=asyncio.FIRST_COMPLETED
        )
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)

        self.browser.check_fatal_http_error()
        if vis_task in done:
            exc = vis_task.exception()
            if exc is not None:
                raise exc

    async def _is_logged_in(self, *, timeout_ms: int = 350) -> bool:
        """Check logout link with state='attached' (may sit inside collapsed profile menu)."""
        try:
            await self.page.locator(selectors.LOGGED_IN_USERNAME_BADGE).first.wait_for(
                state="attached", timeout=timeout_ms
            )
            return True
        except Exception:
            return False

    async def _wait_for_review_transition(self, *, form_entered_at: float) -> None:
        """Wait up to 60s for /reviewBooking transition (covers IRCTC ~30s passenger timer)."""
        timeout_sec = max(60.0, self.config.monitoring.page_load_timeout_sec)
        start = time.monotonic()
        deadline = start + timeout_sec
        review_box = self.page.locator(selectors.REVIEW_PAGE_CONTAINER).first

        while time.monotonic() < deadline:
            now = time.monotonic()
            elapsed = now - start
            total_psgn = now - form_entered_at
            self.monitor.set_waiting(
                f"Waiting for IRCTC Review Journey transition... {elapsed:.1f}s "
                f"(total on passenger page: {total_psgn:.1f}s)"
            )

            # 1. Fail-fast on HTTP 403/429/5xx
            self.browser.check_fatal_http_error()

            # 2. Success condition (even if a fading spinner node briefly lingers)
            if "/reviewBooking" in self.page.url or await _probe_visible(review_box, timeout_ms=150):
                self.monitor.log(
                    f"[STATE 3] Review Journey loaded in {elapsed:.1f}s "
                    f"(total on passenger page: {total_psgn:.1f}s)"
                )
                return

            # 3. Enforce Gate 2 NO/CANCEL on any WL/RAC fallback warning dialog
            await self._decline_any_fallback_warning_dialog()

            # 4. Abort immediately on any red IRCTC error banner or session kick
            await self.browser.check_red_error_toast_or_session_kick()

            if not self.browser.payment_locked:
                with suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(self.browser.http_block_event.wait(), timeout=0.2)
                self.browser.check_fatal_http_error()
            else:
                await asyncio.sleep(0.2)

        diag = self.browser.build_stuck_diagnostics()
        raise CriticalEscalationError(
            state=FSMState.PASSENGER_MASTER_LIST_FILL,
            detected_issue=(
                f"Timed out waiting for /reviewBooking after {timeout_sec:.0f}s. ({diag})"
            ),
            last_action=self.browser.last_action,
            action_needed=(
                f"IRCTC did not navigate to Review Journey within {timeout_sec:.0f}s. "
                "Inspect the browser window and XHR diagnostics above."
            ),
        )

    async def _dismiss_info_alert_if_present(self) -> None:
        btn = self.page.locator(selectors.INFO_ALERT_OK_BUTTON).first
        if await _probe_visible(btn, timeout_ms=800):
            with suppress(Exception):
                await self.browser.human_click(btn, "dismiss informational alert")
                with suppress(Exception):
                    await self.page.bring_to_front()

    async def _ensure_english_locale(self) -> None:
        """Detect Hindi UI reliably and switch to English using ONLY a no-href toggle."""
        devanagari_re = re.compile(r"[\u0900-\u097F]")
        english_re = re.compile(r"^\s*english\s*$", re.I)

        async def _collect_text(selector: str) -> str:
            parts: list[str] = []
            loc = self.page.locator(selector)
            count = 0
            with suppress(Exception):
                count = await loc.count()
            for idx in range(min(count, 6)):
                with suppress(Exception):
                    txt = (await loc.nth(idx).inner_text()).strip()
                    if txt:
                        parts.append(txt)
            return " ".join(parts)

        async def _find_visible_no_href_english(selector: str) -> Locator | None:
            toggles = self.page.locator(selector).filter(has_text=english_re)
            count = 0
            with suppress(Exception):
                count = await toggles.count()
            for idx in range(count):
                cand = toggles.nth(idx)
                with suppress(Exception):
                    if await cand.is_visible():
                        return cand
            return None

        async def _has_visible_english_toggle() -> bool:
            return await _find_visible_no_href_english("app-header a:not([href])") is not None

        async def _is_hindi_ui() -> bool:
            jp_text = await _collect_text("app-jp-input")
            login_text = await _collect_text("a.loginText")
            if devanagari_re.search(jp_text) or devanagari_re.search(login_text):
                return True
            if await _has_visible_english_toggle():
                return True
            logged_in = await self._is_logged_in(timeout_ms=250)
            if not logged_in and login_text and "LOGIN" not in login_text.upper():
                return True
            return False

        async def _is_english_confirmed() -> bool:
            jp_upper = (await _collect_text("app-jp-input")).upper()
            login_upper = (await _collect_text("a.loginText")).upper()
            if "BOOK TICKET" in jp_upper or "SEARCH" in jp_upper:
                return True
            if "LOGIN" in login_upper:
                return True
            return False

        # Wait for Angular to hydrate app-jp-input or a.loginText before checking locale
        hydrate_deadline = time.monotonic() + self.config.monitoring.page_load_timeout_sec
        hydrated = False
        while time.monotonic() < hydrate_deadline:
            self.browser.check_fatal_http_error()
            alert_btn = self.page.locator(selectors.INFO_ALERT_OK_BUTTON).first
            if await _probe_visible(alert_btn, timeout_ms=150):
                with suppress(Exception):
                    await self.browser.human_click(alert_btn, "dismiss informational alert")
            jp_text = await _collect_text("app-jp-input")
            login_text = await _collect_text("a.loginText")
            if jp_text or login_text or await _has_visible_english_toggle():
                hydrated = True
                break
            await asyncio.sleep(0.15)

        if not hydrated:
            self.monitor.log(
                "[PRE_WARM_AND_SYNC] Timed out waiting for Angular header hydration; checking locale anyway."
            )

        is_hindi = await _is_hindi_ui()
        if not is_hindi:
            # Re-check once after ~0.2s in case Hindi translations apply right after initial render
            await asyncio.sleep(0.2)
            is_hindi = await _is_hindi_ui()
        if not is_hindi:
            return

        self.monitor.log("[PRE_WARM_AND_SYNC] Hindi UI detected — switching IRCTC to English...")

        # 1. Try top bar no-href ENGLISH link first
        toggle_found: Locator | None = await _find_visible_no_href_english(
            selectors.ENGLISH_LANGUAGE_TOGGLE
        )
        if toggle_found is None:
            toggle_found = await _find_visible_no_href_english("app-header a:not([href])")

        # 2. Fallback: open compact header hamburger menu and click visible no-href ENGLISH link
        if toggle_found is None:
            menu_btn = self.page.locator(selectors.COMPACT_HEADER_MENU_BUTTON).first
            with suppress(Exception):
                if await menu_btn.is_visible():
                    await self.browser.human_click(menu_btn, "compact header menu")
                    await asyncio.sleep(0.3)
            toggle_found = await _find_visible_no_href_english(selectors.SIDEBAR_ENGLISH_TOGGLE)
            if toggle_found is None:
                toggle_found = await _find_visible_no_href_english("a:not([href])")

        if toggle_found is not None:
            await self.browser.human_click(toggle_found, "ENGLISH language toggle (no href)")
            deadline = time.monotonic() + 6.0
            while time.monotonic() < deadline:
                self.browser.check_fatal_http_error()
                if await _is_english_confirmed() and not await _is_hindi_ui():
                    self.monitor.log("[PRE_WARM_AND_SYNC] Confirmed IRCTC switched to English UI.")
                    return
                await asyncio.sleep(0.15)

        # Still Hindi (or toggle missing) — inspect app-header toggle links and escalate
        header_toggles: list[str] = []
        raw_links = self.page.locator("app-header a")
        raw_count = 0
        with suppress(Exception):
            raw_count = await raw_links.count()
        for idx in range(min(raw_count, 30)):
            with suppress(Exception):
                el = raw_links.nth(idx)
                txt = " ".join((await el.inner_text()).split()).strip()
                href = await el.get_attribute("href")
                if txt and (href is None or "english" in txt.lower() or "हिंदी" in txt):
                    header_toggles.append(f"{txt!r} (href={href!r})")

        raise CriticalEscalationError(
            state=FSMState.PRE_WARM_AND_SYNC,
            detected_issue=(
                "IRCTC stayed in Hindi UI after attempting ENGLISH toggle. "
                f"Header toggle candidates found: {header_toggles}"
            ),
            last_action=self.browser.last_action,
            action_needed=(
                "Switch IRCTC language manually to ENGLISH before restarting "
                "(Gates 1-3 require English status and checkbox labels)."
            ),
        )

    async def _select_station(self, selector: str, code: str, label: str) -> None:
        inp = self.page.locator(selector).first
        await self.browser.human_type(inp, code)
        opt = self.page.locator(
            f"{selectors.AUTOCOMPLETE_OPTION_ITEM}:has-text('{code}')"
        ).first
        try:
            await self.browser.human_click(opt, f"{label} option {code}")
        except Exception:
            await inp.press("ArrowDown")
            await inp.press("Enter")

    async def _fill_master_list_passenger(
        self,
        *,
        row: Locator,
        idx: int,
        pax: PassengerConfig,
        name_sel: str,
        age_sel: str,
    ) -> str:
        """Focus passenger name safely (no global Ctrl+A) and pick visible Master List option."""
        name_input = row.locator(name_sel).first
        target_norm = " ".join(pax.master_list_name.lower().split())
        prefix_len = min(max(3, len(pax.master_list_name.split()[0])), 6)
        typed_prefix = pax.master_list_name[:prefix_len]
        prefix_lower = typed_prefix.lower()

        async def _clear_page_selection() -> None:
            with suppress(Exception):
                await self.page.evaluate("() => window.getSelection()?.removeAllRanges()")

        async def _focus_and_type_prefix() -> bool:
            for attempt in range(1, 4):  # initial + up to 2 retries
                await _clear_page_selection()
                with suppress(Exception):
                    await name_input.scroll_into_view_if_needed()
                await self.browser.human_click(name_input, f"passenger {idx + 1} name input")

                is_focused = False
                with suppress(Exception):
                    is_focused = bool(
                        await name_input.evaluate("el => document.activeElement === el")
                    )
                if not is_focused:
                    with suppress(Exception):
                        await name_input.focus()

                # NEVER use human_type(clear_first=True) — global Ctrl+A selects the whole webpage
                existing = ""
                with suppress(Exception):
                    existing = (await name_input.input_value()).strip()
                if existing:
                    with suppress(Exception):
                        await name_input.fill("")
                        await name_input.focus()

                await self.browser.human_type(name_input, typed_prefix, clear_first=False)

                typed_val = ""
                with suppress(Exception):
                    typed_val = (await name_input.input_value()).strip().lower()
                if typed_val.startswith(prefix_lower) or prefix_lower in typed_val:
                    return True

                self.monitor.log(
                    f"[STATE 3] Passenger {idx + 1} name input value mismatch after typing "
                    f"(got {typed_val!r}, expected prefix {prefix_lower!r}) — retry {attempt}/2..."
                )
                await asyncio.sleep(0.2)
            return False

        async def _collect_visible_autocomplete_options() -> list[tuple[Locator, str]]:
            results: list[tuple[Locator, str]] = []
            seen_texts: set[str] = set()
            scopes = (
                row.locator("li[role='option'], .ui-autocomplete-panel li, .p-autocomplete-panel li"),
                self.page.locator(selectors.AUTOCOMPLETE_VISIBLE_OPTION_ITEM),
            )
            for loc in scopes:
                cnt = 0
                with suppress(Exception):
                    cnt = await loc.count()
                for i in range(min(cnt, 25)):
                    cand = loc.nth(i)
                    with suppress(Exception):
                        if not await cand.is_visible():
                            continue
                        txt = " ".join((await cand.inner_text(timeout=400)).split()).strip()
                        if txt and txt not in seen_texts:
                            seen_texts.add(txt)
                            results.append((cand, txt))
            return results

        async def _wait_for_visible_match(timeout_sec: float) -> tuple[Locator | None, list[str]]:
            deadline = time.monotonic() + timeout_sec
            last_seen: list[str] = []
            while time.monotonic() < deadline:
                options = await _collect_visible_autocomplete_options()
                last_seen = [txt for _, txt in options]
                for cand, txt in options:
                    norm_txt = " ".join(txt.lower().split())
                    if target_norm in norm_txt:
                        return cand, last_seen
                await asyncio.sleep(0.15)
            return None, last_seen

        typed_ok = await _focus_and_type_prefix()
        if not typed_ok:
            raise CriticalEscalationError(
                state=FSMState.PASSENGER_MASTER_LIST_FILL,
                detected_issue=(
                    f"Passenger {idx + 1} name input did not accept prefix '{typed_prefix}' after retries."
                ),
                last_action=f"focus & type prefix for passenger {idx + 1}",
                action_needed="Check PASSENGER_NAME_AUTOCOMPLETE_INPUT focus in Chrome.",
            )

        # Wait up to 2.5s for visible Master List option; re-trigger once via Backspace+last char
        opt, seen_items = await _wait_for_visible_match(2.5)
        if opt is None and typed_prefix:
            self.monitor.log(
                f"[STATE 3] Master List dropdown not visible after 2.5s for passenger {idx + 1} "
                "— re-triggering autocomplete once (Backspace + last char)..."
            )
            with suppress(Exception):
                await name_input.focus()
                await self.page.keyboard.press("Backspace")
                await asyncio.sleep(0.1)
                await self.page.keyboard.type(typed_prefix[-1])
            opt, seen_items = await _wait_for_visible_match(3.0)

        if opt is None:
            raise CriticalEscalationError(
                state=FSMState.PASSENGER_MASTER_LIST_FILL,
                detected_issue=(
                    f"Master List entry '{pax.master_list_name}' not found in visible "
                    f"autocomplete dropdown for passenger {idx + 1}. "
                    f"Visible options: {seen_items}"
                ),
                last_action=f"type Master List prefix '{typed_prefix}' for passenger {idx + 1}",
                action_needed=(
                    "Compare config.json master_list_name against the visible options listed above."
                ),
            )

        await self.browser.human_click(opt, f"Master List '{pax.master_list_name}'")
        await asyncio.sleep(0.25)

        # Verify Age (and Name) populated cleanly (do NOT overwrite readonly fields)
        age_input = row.locator(age_sel).first
        populated_age = ""
        with suppress(Exception):
            if await age_input.count() > 0:
                populated_age = (await age_input.input_value()).strip()
        populated_name = ""
        with suppress(Exception):
            populated_name = (await name_input.input_value()).strip()
        if not populated_age and not populated_name:
            self.monitor.log(
                f"Warning: passenger {idx + 1} fields appear empty after Master List selection."
            )
        elif not populated_age:
            self.monitor.log(
                f"Warning: passenger {idx + 1} age field appears empty after Master List selection."
            )
        return populated_age

    async def _enforce_gate_2_confirm_berth_checkbox(self) -> None:
        cb = self.page.locator(selectors.CONFIRM_BERTH_ONLY_CHECKBOX).first
        lbl = self.page.locator(selectors.CONFIRM_BERTH_ONLY_LABEL).first
        try:
            if await cb.count() == 0:
                raise RuntimeError("CONFIRM_BERTH_ONLY_CHECKBOX not found in DOM.")
            if not await cb.is_checked():
                if await lbl.count() > 0:
                    await self.browser.human_click(lbl, "GATE 2 confirm-berth-only label")
                else:
                    await self.browser.human_click(cb, "GATE 2 confirm-berth-only checkbox")
            # Strict assertion — NEVER proceed to Review without Gate 2 locked
            if await cb.is_checked() is not True:
                raise RuntimeError("bookOnlyIfCnf checkbox is still unchecked after click.")
        except Exception as exc:
            self._gate2_verified = False
            self.monitor.gate2_status = "FAIL"
            raise CriticalEscalationError(
                state=FSMState.PASSENGER_MASTER_LIST_FILL,
                detected_issue=f"GATE 2 FAILED: {exc}",
                last_action="verify 'Book only if confirm berths are allotted' checkbox",
                action_needed=(
                    "Do NOT proceed without Gate 2 locked. Check CONFIRM_BERTH_ONLY_CHECKBOX "
                    "and CONFIRM_BERTH_ONLY_LABEL in irctc_bot/selectors.py."
                ),
            ) from exc

        self._gate2_verified = True
        self.monitor.gate2_status = "LOCKED"
        self.monitor.log("GATE 2 LOCKED: bookOnlyIfCnf is_checked() == True.")

    async def _select_and_verify_bhim_upi(self) -> None:
        upi_radio = self.page.locator(selectors.PAYMENT_MODE_BHIM_UPI_RADIO).first
        await self.browser.human_click(upi_radio, "Pay through BHIM/UPI")

        async def _is_bhim_active() -> bool:
            raw_input = self.page.locator("input[name='paymentType'][value='2']").first
            with suppress(Exception):
                if await raw_input.count() > 0 and await raw_input.is_checked():
                    return True
            box_el = self.page.locator("p-radiobutton[id='2'] .ui-radiobutton-box").first
            with suppress(Exception):
                if await box_el.count() > 0:
                    classes = (await box_el.get_attribute("class")) or ""
                    if "ui-state-active" in classes:
                        return True
            return False

        if not await _is_bhim_active():
            fallback_box = self.page.locator("p-radiobutton[id='2'] .ui-radiobutton-box").first
            if await fallback_box.count() > 0:
                await self.browser.human_click(fallback_box, "BHIM/UPI radiobutton box retry")

        if not await _is_bhim_active():
            self._bhim_upi_selected = False
            raise CriticalEscalationError(
                state=FSMState.PASSENGER_MASTER_LIST_FILL,
                detected_issue="BHIM/UPI payment radio did not become active after click.",
                last_action="click PAYMENT_MODE_BHIM_UPI_RADIO",
                action_needed="Select 'Pay through BHIM/UPI' manually in Chrome.",
            )
        self._bhim_upi_selected = True
        self.monitor.log("Payment mode verified: BHIM/UPI active.")

    async def _handle_post_book_dialog(self) -> None:
        text = await self.browser.get_visible_non_empty_text(
            selectors.CONFIRM_DIALOG, timeout_ms=900
        )
        if not text:
            return
        if is_fallback_warning_dialog(text, selectors.CONFIRM_FALLBACK_WARNING_KEYWORDS):
            no_btn = self.page.locator(selectors.CONFIRM_DIALOG_NO_BUTTON).first
            if await no_btn.count() > 0:
                await self.browser.human_click(no_btn, "NO on fallback warning dialog")
            raise AbortNoConfirmedSeatsError(
                gate="POST_BOOK_DIALOG",
                raw_status=text[:120],
                required_seats=len(self.config.passengers),
            )
        yes_btn = self.page.locator(selectors.CONFIRM_DIALOG_YES_BUTTON).first
        if await yes_btn.count() > 0:
            await self.browser.human_click(yes_btn, "accept benign notice dialog")

    async def _decline_any_fallback_warning_dialog(self) -> None:
        """GATE 2 enforcement: mandatorily click NO/CANCEL on any visible non-empty warning prompt."""
        text = await self.browser.get_visible_non_empty_text(
            selectors.CONFIRM_DIALOG, timeout_ms=200
        )
        if not text:
            return
        if is_fallback_warning_dialog(text, selectors.CONFIRM_FALLBACK_WARNING_KEYWORDS):
            no_btn = self.page.locator(selectors.CONFIRM_DIALOG_NO_BUTTON).first
            if await no_btn.count() > 0:
                await self.browser.human_click(no_btn, "MANDATORY NO/CANCEL (Gate 2)")
            raise AbortNoConfirmedSeatsError(
                gate="GATE_2_MODAL_GUARD",
                raw_status=text[:140],
                required_seats=len(self.config.passengers),
            )

    async def _alert_post_payment_fallback_if_present(self) -> None:
        text = await self.browser.get_visible_non_empty_text(
            selectors.CONFIRM_DIALOG, timeout_ms=200
        )
        if not text:
            return
        if is_fallback_warning_dialog(text, selectors.CONFIRM_FALLBACK_WARNING_KEYWORDS):
            self.monitor.alert(
                "[CRITICAL_POST_PAYMENT_DIALOG]",
                f"DO NOT approve RAC/WL fallback! Dialog says: {text[:180]}",
                critical=True,
            )

    async def _download_booked_ticket(self, pnr: str) -> tuple[str | None, str | None]:
        """Safely save booked ticket (Tier 1 download, Tier 2 CDP PDF/print, Tier 3 PNG backup).

        Read-only/non-destructive: NEVER reloads, refreshes, or navigates back.
        Wrapped in try/except so download errors can never hide a confirmed PNR.
        """
        pdf_path_str: str | None = None
        png_path_str: str | None = None

        try:
            tickets_dir = Path("tickets").resolve()
            tickets_dir.mkdir(parents=True, exist_ok=True)
            safe_pnr = re.sub(r"[^A-Za-z0-9_-]", "", pnr or "UNKNOWN") or "UNKNOWN"
            stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            prefix = f"IRCTC_Ticket_{safe_pnr}_{stamp}"

            # Tier 1: Direct file download button if visible
            try:
                dl_btn = self.page.locator(selectors.TICKET_DOWNLOAD_BUTTON).first
                if await _probe_visible(dl_btn, timeout_ms=1000):
                    async with self.page.expect_download(timeout=10000) as dl_info:
                        await self.browser.human_click(dl_btn, "Download Ticket")
                    download = await dl_info.value
                    ext = Path(download.suggested_filename or "ticket.pdf").suffix or ".pdf"
                    target = tickets_dir / f"{prefix}{ext}"
                    await download.save_as(str(target))
                    pdf_path_str = str(target.resolve())
                    self.monitor.log(f"[STATE 7] Saved ticket (Tier 1 download): {pdf_path_str}")
            except Exception as exc:
                self.monitor.log(f"[STATE 7] Tier 1 direct download skipped/failed: {exc}")

            # Tier 2: Print/ERS download (with window.print stubbed) + CDP Page.printToPDF fallback
            if pdf_path_str is None:
                try:
                    cdp_target = tickets_dir / f"{prefix}.pdf"
                    if self.browser.context is not None:
                        cdp = await self.browser.context.new_cdp_session(self.page)
                        try:
                            pdf_res = await cdp.send(
                                "Page.printToPDF",
                                {"printBackground": True, "preferCSSPageSize": True},
                            )
                            raw_b64 = pdf_res.get("data", "")
                            if raw_b64:
                                cdp_target.write_bytes(base64.b64decode(raw_b64))
                                pdf_path_str = str(cdp_target.resolve())
                                self.monitor.log(
                                    f"[STATE 7] Saved ticket PDF (Tier 2 CDP printToPDF): {pdf_path_str}"
                                )
                        finally:
                            with suppress(Exception):
                                await cdp.detach()
                except Exception as exc:
                    self.monitor.log(f"[STATE 7] Tier 2 CDP printToPDF failed: {exc}")

                # Also capture ERS PDF if Print button triggers a direct file download (non-blocking)
                try:
                    print_btn = self.page.locator(selectors.TICKET_PRINT_BUTTON).first
                    if await _probe_visible(print_btn, timeout_ms=500):
                        await self.page.evaluate("() => { window.print = () => {}; }")
                        async with self.page.expect_download(timeout=5000) as ers_info:
                            await self.browser.human_click(print_btn, "Print / ERS Ticket")
                        ers_dl = await ers_info.value
                        ers_ext = Path(ers_dl.suggested_filename or "ers.pdf").suffix or ".pdf"
                        ers_target = tickets_dir / f"{prefix}_ERS{ers_ext}"
                        await ers_dl.save_as(str(ers_target))
                        if pdf_path_str is None:
                            pdf_path_str = str(ers_target.resolve())
                        self.monitor.log(
                            f"[STATE 7] Saved ERS ticket download: {ers_target.resolve()}"
                        )
                except Exception:
                    pass

            # Tier 3: Guaranteed full-page PNG screenshot backup
            try:
                png_target = tickets_dir / f"{prefix}.png"
                await self.page.screenshot(path=str(png_target), full_page=True)
                png_path_str = str(png_target.resolve())
                self.monitor.log(f"[STATE 7] Saved ticket PNG backup: {png_path_str}")
            except Exception as exc:
                self.monitor.log(f"[STATE 7] Tier 3 PNG screenshot failed: {exc}")
        except Exception as exc:
            self.monitor.log(f"[STATE 7] Ticket save encountered unexpected error: {exc}")

        return pdf_path_str, png_path_str

    async def _extract_booking_summary(
        self, *, pnr_confirmed_monotonic: float | None = None
    ) -> BookingSummary:
        confirmed_at = pnr_confirmed_monotonic or time.monotonic()

        pnr = "UNKNOWN"
        with suppress(Exception):
            pnr_el = self.page.locator(selectors.PNR_VALUE).first
            if await pnr_el.count() > 0:
                raw = (await pnr_el.inner_text()).strip()
                match = re.search(r"\b(\d{10})\b", raw)
                if match:
                    pnr = match.group(1)

        # Fallback regex on full body text so PNR never comes back UNKNOWN on markup tweaks
        if pnr == "UNKNOWN":
            with suppress(Exception):
                body_text = await self.page.evaluate(
                    "() => (document.body && document.body.innerText) || ''"
                )
                m = re.search(r"PNR[^0-9]{0,20}(\d{10})", body_text, re.I)
                if m:
                    pnr = m.group(1)

        passengers: list[PassengerConfirmation] = []
        with suppress(Exception):
            rows = self.page.locator(selectors.CONFIRMATION_PASSENGER_ROW)
            count = await rows.count()
            for i in range(count):
                row_text = " ".join((await rows.nth(i).inner_text()).split())
                if row_text:
                    passengers.append(
                        PassengerConfirmation(
                            name=f"Passenger {i + 1}",
                            status=row_text,
                            coach_berth="see status",
                        )
                    )

        ticket_pdf_path, ticket_png_path = await self._download_booked_ticket(pnr)

        base = self.monitor.window_trigger_monotonic or self.monitor.start_monotonic
        elapsed_to_qr = (
            self._qr_ready_monotonic - base if self._qr_ready_monotonic is not None else None
        )
        elapsed_to_pnr = confirmed_at - base
        total_runtime = confirmed_at - self.monitor.start_monotonic
        payment_approval = (
            elapsed_to_pnr - elapsed_to_qr
            if elapsed_to_qr is not None
            else None
        )

        summary = BookingSummary(
            pnr=pnr,
            passengers=passengers,
            fare_amount=self._fare_amount,
            elapsed_to_qr_sec=elapsed_to_qr,
            elapsed_to_pnr_sec=elapsed_to_pnr,
            total_runtime_sec=total_runtime,
            payment_approval_sec=payment_approval,
            ticket_pdf_path=ticket_pdf_path,
            ticket_screenshot_path=ticket_png_path,
        )
        self.monitor.set_state(
            FSMState.BOOKING_COMPLETE,
            f"[BOOKING_COMPLETE] PNR: {pnr} | To QR: {elapsed_to_qr or 0:.1f}s | "
            f"To PNR: {elapsed_to_pnr:.1f}s | Total: {total_runtime:.1f}s",
        )
        self.monitor.alert("[BOOKING_COMPLETE]", f"Ticket confirmed! PNR: {pnr}")
        return summary