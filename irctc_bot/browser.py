"""Async Patchright headed persistent Chrome controller & passive network telemetry."""

from __future__ import annotations

import asyncio
import math
import random
import re
import time
from collections import deque
from contextlib import suppress
from urllib.parse import urlsplit

from patchright.async_api import (
    BrowserContext,
    Locator,
    Page,
    Playwright,
    Request,
    Response,
    async_playwright,
)

from . import selectors
from .config import AppConfig
from .monitor import LiveMonitor
from .states import (
    CriticalEscalationError,
    FSMState,
    PaymentLockedError,
    PaymentLockStatus,
)
from .time_sync import ISTClock

_BLOCKED_HTTP_CODES = {403, 429}
_FATAL_HTTP_CODES = _BLOCKED_HTTP_CODES | {500, 502, 503, 504}
_SENSITIVE_BODY_RE = re.compile(
    r'("(?:password|passwd|pwd|token|access_token|refresh_token|authorization|bearer|secret|apiKey)"\s*:\s*")[^"]*(")',
    re.IGNORECASE,
)


def _url_path(url: str) -> str:
    try:
        parts = urlsplit(url)
        return parts.path or "/"
    except Exception:
        return url[:80]


def _sanitize_body_snippet(body: str, limit: int = 250) -> str:
    cleaned = " ".join((body or "").split()).strip()
    cleaned = _SENSITIVE_BODY_RE.sub(r"\1***\2", cleaned)
    return cleaned[:limit]


class BrowserController:
    """Manages a single genuine headed Chrome session with strict safety invariants.

    - NO headless mode
    - NO viewport/DPR/locale/header overrides or JS stealth shims
    - NO request interception (page.route)
    - NO parallel tabs or concurrent contexts
    """

    def __init__(self, config: AppConfig, monitor: LiveMonitor, clock: ISTClock) -> None:
        self.config = config
        self.monitor = monitor
        self.clock = clock
        self._pw: Playwright | None = None
        self.context: BrowserContext | None = None
        self.page: Page | None = None

        self.payment_locked: bool = False
        self.fatal_http_error: str | None = None
        self.http_block_info: str | None = None
        self.http_block_event: asyncio.Event = asyncio.Event()
        self.last_action: str = "init"
        self.last_network_activity_monotonic: float = time.monotonic()
        self.recent_responses: deque[tuple[float, int, str]] = deque(maxlen=50)
        self.recent_irctc_xhrs: deque[tuple[int, str, str]] = deque(maxlen=15)
        self.inflight_xhrs: dict[int, tuple[float, str, str]] = {}
        self.recent_failures: deque[str] = deque(maxlen=10)
        self.recent_page_errors: deque[str] = deque(maxlen=10)
        self._bg_tasks: set[asyncio.Task[None]] = set()
        self.train_list_event: asyncio.Event = asyncio.Event()
        self.availability_event: asyncio.Event = asyncio.Event()

        # Tracked virtual cursor position for continuous mouse paths
        self._mouse_x: float = random.uniform(260.0, 480.0)
        self._mouse_y: float = random.uniform(180.0, 340.0)

    def engage_payment_lock(self) -> None:
        """Permanently disable retries, reloads, and back-navigation for this session."""
        self.payment_locked = True
        self.monitor.set_payment_locked()

    def assert_not_payment_locked(self, operation: str) -> None:
        if self.payment_locked or self.monitor.payment_status != PaymentLockStatus.NOT_INITIATED:
            raise PaymentLockedError(
                f"Blocked '{operation}' because PAYMENT_LOCKED == true."
            )

    async def launch(self) -> Page:
        """Launch a single persistent headed Chrome window using clean Patchright defaults."""
        base_profile_dir = self.config.runtime.chrome_user_data_dir
        profile_dir = base_profile_dir.with_name(f"{base_profile_dir.name}_patchright")
        profile_dir.mkdir(parents=True, exist_ok=True)
        self._pw = await async_playwright().start()

        launch_kwargs: dict[str, object] = {
            "user_data_dir": str(profile_dir.resolve()),
            "headless": False,
            "no_viewport": True,
            "args": ["--start-maximized"],
        }
        channel = self.config.runtime.chrome_channel or "chrome"
        if channel.lower() != "chromium":
            launch_kwargs["channel"] = channel

        try:
            self.context = await self._pw.chromium.launch_persistent_context(**launch_kwargs)
        except Exception as exc:
            self.monitor.log(
                f"Channel '{channel}' unavailable ({exc}); falling back to bundled Chromium."
            )
            launch_kwargs.pop("channel", None)
            self.context = await self._pw.chromium.launch_persistent_context(**launch_kwargs)

        # Single active tab only
        self.page = self.context.pages[0] if self.context.pages else await self.context.new_page()
        self.page.set_default_timeout(self.config.monitoring.selector_timeout_sec * 1000)

        self.page.on("request", self._on_request)
        self.page.on("requestfinished", self._on_request_finished)
        self.page.on("requestfailed", self._on_request_failed)
        self.page.on("response", self._on_response)
        self.page.on("pageerror", self._on_page_error)
        return self.page

    def _mark_network_activity(self) -> None:
        self.last_network_activity_monotonic = time.monotonic()

    def _is_irctc_xhr(self, request: Request) -> bool:
        return (
            "irctc.co.in" in request.url.lower()
            and request.resource_type in {"xhr", "fetch"}
        )

    def _on_request(self, request: Request) -> None:
        self._mark_network_activity()
        if self._is_irctc_xhr(request):
            self.inflight_xhrs[id(request)] = (
                time.monotonic(),
                request.method,
                _url_path(request.url),
            )

    def _on_request_finished(self, request: Request) -> None:
        self._mark_network_activity()
        self.inflight_xhrs.pop(id(request), None)

    def _on_request_failed(self, request: Request) -> None:
        self._mark_network_activity()
        self.inflight_xhrs.pop(id(request), None)
        if "irctc.co.in" in request.url.lower():
            reason = str(request.failure or "unknown failure")
            path = _url_path(request.url)
            msg = f"REQUEST FAILED {request.method} {path}: {reason}"
            self.recent_failures.append(msg)
            self.monitor.log(f"[NET_FAIL] {msg}")

    def _on_page_error(self, error: Exception) -> None:
        msg = f"PAGEERROR: {type(error).__name__}: {str(error)[:220]}"
        self.recent_page_errors.append(msg)
        self.monitor.log(f"[JS_ERROR] {msg}")

    async def _log_error_response_body(self, response: Response, path: str) -> None:
        snippet = ""
        with suppress(Exception):
            body = await response.text()
            snippet = _sanitize_body_snippet(body, limit=250)
        msg = f"HTTP {response.status} {response.request.method} {path}"
        if snippet:
            msg += f" | body={snippet}"
        self.recent_failures.append(msg)
        self.monitor.log(f"[NET_ERR] {msg}")

    def _on_response(self, response: Response) -> None:
        self._mark_network_activity()
        url = response.url
        status = response.status
        self.recent_responses.append((time.monotonic(), status, url))

        if "irctc.co.in" in url.lower():
            req = response.request
            path = _url_path(url)
            if req.resource_type in {"xhr", "fetch"}:
                self.recent_irctc_xhrs.append((status, req.method, path))
                if status >= 400:
                    try:
                        task = asyncio.create_task(
                            self._log_error_response_body(response, path)
                        )
                        self._bg_tasks.add(task)
                        task.add_done_callback(self._bg_tasks.discard)
                    except RuntimeError:
                        pass

            date_header = response.headers.get("date") or response.headers.get("Date")
            if date_header and self.clock.synced_source != "irctc_http_date":
                if self.clock.sync_from_http_date(date_header, source="irctc_http_date"):
                    self.monitor.log(
                        f"Synced IST clock via IRCTC HTTP Date (offset {self.clock.offset_sec:+.2f}s)"
                    )

            # Watch for fatal HTTP errors on IRCTC endpoints (never brute-force retry!)
            if status in _FATAL_HTTP_CODES and not self.payment_locked:
                self.fatal_http_error = f"HTTP {status} from {path}"
                if status in _BLOCKED_HTTP_CODES:
                    self.http_block_info = f"HTTP {status} {req.method} {path}"
                    self.http_block_event.set()
                    self.monitor.log(
                        f"[HTTP_BLOCK_{status}] Fail-fast triggered on {req.method} {path}"
                    )

        if any(sub in url for sub in selectors.XHR_TRAIN_LIST_SUBSTRINGS):
            self.train_list_event.set()
        if any(sub in url for sub in selectors.XHR_AVAILABILITY_SUBSTRINGS):
            self.availability_event.set()

    def build_stuck_diagnostics(self) -> str:
        """Assemble URL, last 5 IRCTC XHR responses, pending in-flight XHRs, and recent errors."""
        current_url = self.page.url if self.page is not None else "N/A"
        last_5 = [
            f"{st} {method} {path}"
            for st, method, path in list(self.recent_irctc_xhrs)[-5:]
        ]
        now = time.monotonic()
        pending = [
            f"{method} {path} ({now - started:.1f}s)"
            for started, method, path in self.inflight_xhrs.values()
        ]
        errs = list(self.recent_page_errors)[-3:] + list(self.recent_failures)[-3:]
        return (
            f"url={current_url} | "
            f"last_5_xhrs={last_5 or ['none']} | "
            f"inflight_xhrs={pending or ['none']} | "
            f"errors={errs or ['none']}"
        )

    def check_fatal_http_error(self) -> None:
        if (self.fatal_http_error or self.http_block_info) and not self.payment_locked:
            issue = self.http_block_info or self.fatal_http_error or "HTTP error"
            raise CriticalEscalationError(
                state=self.monitor.state,
                detected_issue=issue,
                last_action=self.last_action,
                action_needed=(
                    "Stop automation immediately. Do NOT brute-force retry. "
                    "Complete the booking manually in a regular browser."
                ),
            )

    async def get_visible_non_empty_text(self, selector: str, *, timeout_ms: int = 150) -> str:
        """Return stripped inner text of the first visible, non-empty element matching selector."""
        assert self.page is not None
        loc = self.page.locator(selector)
        count = 0
        with suppress(Exception):
            count = await loc.count()
        for idx in range(min(count, 8)):
            item = loc.nth(idx)
            with suppress(Exception):
                if await item.is_visible(timeout=timeout_ms):
                    text = " ".join((await item.inner_text()).split()).strip()
                    if text:
                        return text
        return ""

    async def is_any_visible(self, selector: str, *, timeout_ms: int = 150) -> bool:
        """Return True if at least one element matching selector is currently visible."""
        assert self.page is not None
        loc = self.page.locator(selector)
        count = 0
        with suppress(Exception):
            count = await loc.count()
        for idx in range(min(count, 8)):
            with suppress(Exception):
                if await loc.nth(idx).is_visible(timeout=timeout_ms):
                    return True
        return False

    async def check_red_error_toast_or_session_kick(self, *, expect_logged_in: bool = True) -> None:
        assert self.page is not None
        if self.payment_locked:
            return
        toast_text = await self.get_visible_non_empty_text(selectors.ERROR_TOAST, timeout_ms=150)
        if toast_text:
            raise CriticalEscalationError(
                state=self.monitor.state,
                detected_issue=f"IRCTC error toast: {toast_text}",
                last_action=self.last_action,
                action_needed="Check the red error banner in Chrome and continue manually.",
            )
        if expect_logged_in:
            kicked = False
            login_btn = self.page.locator(selectors.SESSION_KICK_LOGIN_BUTTON).first
            with suppress(Exception):
                kicked = await login_btn.is_visible(timeout=150)
            if kicked:
                raise CriticalEscalationError(
                    state=self.monitor.state,
                    detected_issue="Unexpected redirect/session kick back to LOGIN state.",
                    last_action=self.last_action,
                    action_needed="Session was logged out. Log in manually — automation halted.",
                )

    async def navigate(self, url: str) -> None:
        self.assert_not_payment_locked(f"navigate({url})")
        assert self.page is not None
        self.last_action = f"goto {url}"
        try:
            await self.page.goto(
                url,
                wait_until="domcontentloaded",
                timeout=self.config.monitoring.page_load_timeout_sec * 1000,
            )
        except Exception as exc:
            raise CriticalEscalationError(
                state=self.monitor.state,
                detected_issue=f"Page load failed/timed out (> {self.config.monitoring.page_load_timeout_sec}s): {exc}",
                last_action=self.last_action,
                action_needed="Check network/IRCTC responsiveness in the browser window.",
            ) from exc
        self.check_fatal_http_error()

    async def human_jitter(self) -> None:
        lo = self.config.runtime.click_jitter_min_ms / 1000.0
        hi = self.config.runtime.click_jitter_max_ms / 1000.0
        await asyncio.sleep(random.uniform(lo, hi))

    async def _scroll_into_view_smooth(self, locator: Locator) -> None:
        """Scroll off-screen elements into view using realistic mouse-wheel increments."""
        assert self.page is not None
        viewport_h = 800
        with suppress(Exception):
            viewport_h = int(await self.page.evaluate("window.innerHeight"))

        margin = max(80, int(viewport_h * 0.12))
        for _ in range(18):
            box = await locator.bounding_box()
            if not box:
                with suppress(Exception):
                    await locator.scroll_into_view_if_needed()
                return
            center_y = box["y"] + box["height"] / 2.0
            if margin <= center_y <= (viewport_h - margin):
                return
            direction = 1 if center_y > (viewport_h - margin) else -1
            step = direction * random.uniform(140.0, 260.0)
            await self.page.mouse.wheel(0, step)
            await asyncio.sleep(random.uniform(0.045, 0.095))

        # Fallback for elements inside nested scrollable panels/modals
        with suppress(Exception):
            await locator.scroll_into_view_if_needed()
            await asyncio.sleep(random.uniform(0.06, 0.12))

    async def _move_mouse_bezier(self, target_x: float, target_y: float) -> None:
        """Move pointer from current coordinates to target along a smooth cubic Bezier curve."""
        assert self.page is not None
        x0, y0 = self._mouse_x, self._mouse_y
        dist = math.hypot(target_x - x0, target_y - y0)
        steps = max(10, min(24, int(dist / 35.0) + random.randint(6, 10)))

        spread = min(140.0, max(25.0, dist * 0.25))
        cx1 = x0 + (target_x - x0) * random.uniform(0.25, 0.45) + random.uniform(-spread, spread)
        cy1 = y0 + (target_y - y0) * random.uniform(0.25, 0.45) + random.uniform(-spread, spread)
        cx2 = x0 + (target_x - x0) * random.uniform(0.55, 0.80) + random.uniform(-spread, spread)
        cy2 = y0 + (target_y - y0) * random.uniform(0.55, 0.80) + random.uniform(-spread, spread)

        for i in range(1, steps + 1):
            u = i / steps
            t = u * u * (3.0 - 2.0 * u)  # ease-in-out
            mt = 1.0 - t

            px = (mt**3) * x0 + 3.0 * (mt**2) * t * cx1 + 3.0 * mt * (t**2) * cx2 + (t**3) * target_x
            py = (mt**3) * y0 + 3.0 * (mt**2) * t * cy1 + 3.0 * mt * (t**2) * cy2 + (t**3) * target_y

            if i < steps:
                px += random.uniform(-1.5, 1.5)
                py += random.uniform(-1.5, 1.5)

            await self.page.mouse.move(max(1.0, px), max(1.0, py))
            await asyncio.sleep(random.uniform(0.008, 0.022))

        self._mouse_x = target_x
        self._mouse_y = target_y

    async def _click_naturally(self, locator: Locator) -> None:
        """Scroll smoothly, traverse a curved mouse path to a randomized box offset, and click."""
        assert self.page is not None
        await self._scroll_into_view_smooth(locator)
        box = await locator.bounding_box()
        if not box or box["width"] <= 0 or box["height"] <= 0:
            await locator.click()
            return

        tx = box["x"] + box["width"] * random.uniform(0.25, 0.75)
        ty = box["y"] + box["height"] * random.uniform(0.25, 0.75)

        await self._move_mouse_bezier(tx, ty)
        await asyncio.sleep(random.uniform(0.04, 0.10))
        await self.page.mouse.down()
        await asyncio.sleep(random.uniform(0.045, 0.095))
        await self.page.mouse.up()

    async def human_dwell(self, min_sec: float = 5.5, max_sec: float = 7.5) -> None:
        """Pause briefly with gentle pointer drift (useful before major form submissions)."""
        assert self.page is not None
        viewport_w, viewport_h = 1200, 800
        with suppress(Exception):
            dims = await self.page.evaluate("[window.innerWidth, window.innerHeight]")
            viewport_w, viewport_h = int(dims[0]), int(dims[1])

        end_at = time.monotonic() + random.uniform(min_sec, max_sec)
        while time.monotonic() < end_at:
            nx = min(viewport_w - 60.0, max(60.0, self._mouse_x + random.uniform(-60.0, 60.0)))
            ny = min(viewport_h - 60.0, max(60.0, self._mouse_y + random.uniform(-35.0, 35.0)))
            await self._move_mouse_bezier(nx, ny)
            await asyncio.sleep(random.uniform(0.6, 1.3))

    async def human_type(self, locator: Locator, text: str, *, clear_first: bool = True) -> None:
        """Focus via natural mouse movement and type with variable per-character cadence."""
        assert self.page is not None
        await locator.wait_for(state="visible", timeout=self.config.monitoring.selector_timeout_sec * 1000)
        await self.human_jitter()
        await self._click_naturally(locator)
        await asyncio.sleep(random.uniform(0.05, 0.12))
        if clear_first:
            await self.page.keyboard.press("Control+a")
            await asyncio.sleep(random.uniform(0.03, 0.07))
            await self.page.keyboard.press("Backspace")
            await asyncio.sleep(random.uniform(0.05, 0.12))
        lo = max(40, self.config.runtime.keystroke_min_ms)
        hi = max(lo + 30, self.config.runtime.keystroke_max_ms)
        for ch in text:
            await self.page.keyboard.type(ch)
            await asyncio.sleep(random.randint(lo, hi) / 1000.0)

    async def wait_first_visible(self, selector: str, *, timeout_ms: float | None = None) -> Locator:
        """Return the first actually visible element matching selector (skips hidden mobile duplicates)."""
        assert self.page is not None
        budget_ms = (
            timeout_ms
            if timeout_ms is not None
            else self.config.monitoring.selector_timeout_sec * 1000
        )
        deadline = time.monotonic() + (budget_ms / 1000.0)
        loc = self.page.locator(selector)
        while time.monotonic() < deadline:
            count = 0
            with suppress(Exception):
                count = await loc.count()
            for idx in range(count):
                candidate = loc.nth(idx)
                with suppress(Exception):
                    if await candidate.is_visible():
                        return candidate
            await asyncio.sleep(0.15)
        raise TimeoutError(
            f"No visible element matched '{selector}' within {budget_ms:.0f}ms "
            f"(matched {await loc.count()} total hidden/detached node(s))."
        )

    async def human_click(self, locator: Locator, description: str) -> None:
        """Click via natural mouse path + dwell and record last action."""
        self.last_action = f"click {description}"
        await locator.wait_for(state="visible", timeout=self.config.monitoring.selector_timeout_sec * 1000)
        await self.human_jitter()
        await self._click_naturally(locator)
        await asyncio.sleep(random.uniform(0.06, 0.15))
        self.check_fatal_http_error()

    async def wait_spinner_clear(self) -> None:
        """Watchdog: escalate immediately on HTTP 403/429 or frozen IRCTC spinner."""
        assert self.page is not None
        timeout = self.config.monitoring.stuck_spinner_timeout_sec
        max_inflight_timeout = max(timeout, self.config.monitoring.page_load_timeout_sec)
        start = time.monotonic()
        while True:
            self.check_fatal_http_error()
            visible = await self.is_any_visible(selectors.LOADING_SPINNER, timeout_ms=150)
            if not visible:
                return
            idle_net = time.monotonic() - self.last_network_activity_monotonic
            elapsed = time.monotonic() - start
            has_inflight = bool(self.inflight_xhrs)
            if has_inflight:
                self.monitor.set_waiting(
                    f"Waiting on {len(self.inflight_xhrs)} in-flight IRCTC request(s)... {elapsed:.1f}s"
                )
            else:
                self.monitor.set_waiting(f"Waiting for IRCTC spinner to clear... {elapsed:.1f}s")

            stuck_no_net = (not has_inflight) and elapsed > timeout and idle_net > timeout
            stuck_inflight = has_inflight and elapsed > max_inflight_timeout
            if stuck_no_net or stuck_inflight:
                diag = self.build_stuck_diagnostics()
                reason = (
                    f"IRCTC request stayed in-flight > {max_inflight_timeout:.0f}s."
                    if stuck_inflight
                    else f"Frozen loading spinner > {timeout:.0f}s with no network progress."
                )
                raise CriticalEscalationError(
                    state=self.monitor.state,
                    detected_issue=f"{reason} ({diag})",
                    last_action=self.last_action,
                    action_needed=(
                        "IRCTC spinner appears stuck. Inspect Chrome DevTools Network/Console "
                        "(do NOT reload if payment was initiated)."
                    ),
                )
            if not self.payment_locked:
                with suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(self.http_block_event.wait(), timeout=0.3)
                self.check_fatal_http_error()
            else:
                await asyncio.sleep(0.3)

    async def close(self) -> None:
        """Close browser resources cleanly (never called automatically while user is scanning QR)."""
        if self.context is not None:
            with suppress(Exception):
                await self.context.close()
            self.context = None
        if self._pw is not None:
            with suppress(Exception):
                await self._pw.stop()
            self._pw = None