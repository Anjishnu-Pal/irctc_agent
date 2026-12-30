"""Real-time Rich terminal dashboard, secret redaction, heartbeat, and alerts."""

from __future__ import annotations

import asyncio
import sys
import time
from collections import deque
from contextlib import suppress
from typing import Iterable

from rich import box
from rich.console import Group
from rich.live import Live
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from .states import FSMState, PaymentLockStatus
from .time_sync import ISTClock


def redact_secrets(message: str, secrets: Iterable[str]) -> str:
    """Replace any configured secret strings with '***' before logging or alerting."""
    sanitized = message
    for secret in secrets:
        if secret and len(secret) >= 2:
            sanitized = sanitized.replace(secret, "***")
    return sanitized


def _send_sound_alert(critical: bool = False) -> None:
    """Play console bell and Windows tone (best-effort, non-blocking fallback)."""
    sys.stdout.write("\a")
    sys.stdout.flush()
    if sys.platform == "win32":
        with suppress(Exception):
            import winsound

            if critical:
                for _ in range(3):
                    winsound.Beep(1200, 220)
            else:
                winsound.Beep(880, 180)
                winsound.Beep(1175, 180)


def _send_desktop_notification(title: str, message: str) -> None:
    """Send desktop notification via plyer if available (best-effort)."""
    with suppress(Exception):
        from plyer import notification

        notification.notify(
            title=title,
            message=message[:240],
            app_name="IRCTC FSM Agent",
            timeout=8,
        )


class LiveMonitor:
    """Rich Live dashboard + structured log stream + heartbeat + escalations."""

    def __init__(
        self,
        clock: ISTClock,
        *,
        secrets: Iterable[str] = (),
        enable_desktop_notifications: bool = True,
        enable_sound_alerts: bool = True,
        heartbeat_interval_sec: float = 3.0,
        dry_run_mode: bool = True,
        max_log_lines: int = 16,
    ) -> None:
        self.clock = clock
        self._secrets = tuple(s for s in secrets if s)
        self.enable_desktop_notifications = enable_desktop_notifications
        self.enable_sound_alerts = enable_sound_alerts
        self.heartbeat_interval_sec = heartbeat_interval_sec
        self.dry_run_mode = dry_run_mode

        self.start_monotonic = time.monotonic()
        self.window_trigger_monotonic: float | None = None
        self.state: FSMState = FSMState.PRE_WARM_AND_SYNC
        self.payment_status: PaymentLockStatus = PaymentLockStatus.NOT_INITIATED
        self.waiting_on: str = "Initializing..."
        self.gate1_status: str = "PENDING"
        self.gate2_status: str = "PENDING"
        self.gate3_status: str = "PENDING"
        self.active_alert: str = ""
        self._logs: deque[str] = deque(maxlen=max_log_lines)
        self._live: Live | None = None
        self._heartbeat_task: asyncio.Task[None] | None = None
        self._state_entered_monotonic = time.monotonic()
        self._last_progress_monotonic = time.monotonic()

    @property
    def elapsed_sec(self) -> float:
        base = self.window_trigger_monotonic or self.start_monotonic
        return max(0.0, time.monotonic() - base)

    def mark_booking_window_triggered(self) -> None:
        self.window_trigger_monotonic = time.monotonic()

    def set_state(self, state: FSMState, status: str) -> None:
        self.state = state
        self._state_entered_monotonic = time.monotonic()
        self.waiting_on = status
        self.log(status, state=state)

    def set_waiting(self, description: str) -> None:
        self.waiting_on = self._clean(description)
        self._refresh()

    def set_payment_locked(self) -> None:
        self.payment_status = PaymentLockStatus.PAYMENT_LOCKED_DO_NOT_RETRY
        self.log("PAYMENT_LOCKED = true (all retries/reloads/back navigation disabled)")

    def _clean(self, text: str) -> str:
        return redact_secrets(text, self._secrets)

    def log(self, message: str, *, state: FSMState | None = None) -> None:
        ts = self.clock.format_timestamp()
        st = (state or self.state).value
        line = f"[{ts}] [ELAPSED: {self.elapsed_sec:5.1f}s] [{st}] -> {self._clean(message)}"
        self._logs.append(line)
        self._last_progress_monotonic = time.monotonic()
        if self._live is None:
            print(line)
        else:
            self._refresh()

    def alert(self, tag: str, message: str, *, critical: bool = False) -> None:
        cleaned_msg = self._clean(message)
        self.active_alert = f"{tag}: {cleaned_msg}"
        self.log(f"{tag} {cleaned_msg}")
        if self.enable_sound_alerts:
            _send_sound_alert(critical=critical)
        if self.enable_desktop_notifications:
            _send_desktop_notification(tag, cleaned_msg)
        self._refresh()

    def clear_alert(self) -> None:
        self.active_alert = ""
        self._refresh()

    def critical_escalation(
        self,
        *,
        detected_issue: str,
        last_action: str,
        action_needed: str,
        stuck_state: FSMState | None = None,
    ) -> str:
        ts = self.clock.format_timestamp()
        state_name = (stuck_state or self.state).value
        block = "\n".join(
            [
                f"[{ts}] [CRITICAL_ALERT]",
                f"- Stuck State     : {state_name}",
                f"- Detected Issue  : {self._clean(detected_issue)}",
                f"- Last Action     : {self._clean(last_action)}",
                f"- Payment Status  : {self.payment_status.value}",
                f"- Action Needed   : {self._clean(action_needed)}",
            ]
        )
        self.active_alert = self._clean(detected_issue)
        self._logs.append(block)
        if self.enable_sound_alerts:
            _send_sound_alert(critical=True)
        if self.enable_desktop_notifications:
            _send_desktop_notification("IRCTC CRITICAL ALERT", self._clean(action_needed))
        if self._live is None:
            print(block)
        else:
            self._refresh()
        return block

    def _render(self) -> Group:
        status_table = Table(box=box.SIMPLE_HEAVY, expand=True, show_header=False)
        status_table.add_column("Key", style="bold cyan", width=20)
        status_table.add_column("Value")

        mode_text = "[bold yellow]DRY_RUN (stops before payment)[/]" if self.dry_run_mode else "[bold red]LIVE[/]"
        pay_color = "bold red" if self.payment_status != PaymentLockStatus.NOT_INITIATED else "green"

        status_table.add_row("Mode", mode_text)
        status_table.add_row("IST Clock", f"{self.clock.format_timestamp()} (offset {self.clock.offset_sec:+.2f}s via {self.clock.synced_source})")
        status_table.add_row("Current State", f"[bold white]{self.state.value}[/]  |  Elapsed: [bold]{self.elapsed_sec:5.1f}s[/]")
        status_table.add_row("Waiting On", self.waiting_on)
        status_table.add_row(
            "Zero WL/RAC Gates",
            f"G1: [bold]{self.gate1_status}[/]  |  G2: [bold]{self.gate2_status}[/]  |  G3: [bold]{self.gate3_status}[/]",
        )
        status_table.add_row("Payment Status", f"[{pay_color}]{self.payment_status.value}[/]")
        if self.active_alert:
            status_table.add_row("Active Alert", f"[bold yellow]{self.active_alert}[/]")

        log_text = Text("\n".join(self._logs) if self._logs else "Waiting for events...")
        header_panel = Panel(status_table, title="[bold]IRCTC Deterministic FSM Agent[/]", border_style="cyan")
        log_panel = Panel(log_text, title="[bold]Live Telemetry Log[/]", border_style="blue")
        return Group(header_panel, log_panel)

    def _refresh(self) -> None:
        if self._live is not None:
            self._live.update(self._render())

    async def _heartbeat_loop(self) -> None:
        try:
            while True:
                await asyncio.sleep(self.heartbeat_interval_sec)
                idle = time.monotonic() - self._last_progress_monotonic
                if idle >= self.heartbeat_interval_sec:
                    state_elapsed = time.monotonic() - self._state_entered_monotonic
                    self.log(f"[HEARTBEAT] {self.waiting_on} ({state_elapsed:.1f}s in state)")
        except asyncio.CancelledError:
            return

    def start(self) -> None:
        if self._live is None:
            self._live = Live(self._render(), refresh_per_second=4, transient=False)
            self._live.start()
        if self._heartbeat_task is None:
            self._heartbeat_task = asyncio.create_task(self._heartbeat_loop())

    async def stop(self) -> None:
        if self._heartbeat_task is not None:
            self._heartbeat_task.cancel()
            with suppress(asyncio.CancelledError):
                await self._heartbeat_task
            self._heartbeat_task = None
        if self._live is not None:
            self._refresh()
            self._live.stop()
            self._live = None
