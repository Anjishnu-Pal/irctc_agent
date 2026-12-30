"""FSM states, typed domain records, and explicit abort/escalation exceptions."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum


class FSMState(str, Enum):
    PRE_WARM_AND_SYNC = "PRE_WARM_AND_SYNC"
    LOGIN_AND_SESSION_VERIFY = "LOGIN_AND_SESSION_VERIFY"
    SEARCH_SETUP_AND_TRIGGER = "SEARCH_SETUP_AND_TRIGGER"
    PASSENGER_MASTER_LIST_FILL = "PASSENGER_MASTER_LIST_FILL"
    REVIEW_AND_CAPTCHA = "REVIEW_AND_CAPTCHA"
    AADHAAR_OTP_GATE = "AADHAAR_OTP_GATE"
    UPI_QR_PAYMENT_HANDOFF = "UPI_QR_PAYMENT_HANDOFF"
    PNR_CONFIRMATION_MONITOR = "PNR_CONFIRMATION_MONITOR"
    DRY_RUN_HALTED = "DRY_RUN_HALTED"
    ABORTED = "ABORTED"
    BOOKING_COMPLETE = "BOOKING_COMPLETE"


class PaymentLockStatus(str, Enum):
    NOT_INITIATED = "NOT_INITIATED"
    PAYMENT_LOCKED_DO_NOT_RETRY = "PAYMENT_LOCKED_DO_NOT_RETRY"


class BotError(Exception):
    """Base exception for orchestrator-managed halts."""


class AbortNoConfirmedSeatsError(BotError):
    """Raised when Gate 1 or Gate 3 detects WL/RAC/REGRET or insufficient seats."""

    def __init__(self, gate: str, raw_status: str, required_seats: int) -> None:
        self.gate = gate
        self.raw_status = raw_status
        self.required_seats = required_seats
        super().__init__(
            f"[ABORT_NO_CONFIRMED_SEATS] {gate}: '{raw_status}' "
            f"(required {required_seats} confirmed seats)"
        )


class CriticalEscalationError(BotError):
    """Raised on HTTP 403/429/5xx, stuck spinners, session kick, or DOM mismatch."""

    def __init__(
        self,
        *,
        state: FSMState,
        detected_issue: str,
        last_action: str,
        action_needed: str,
    ) -> None:
        self.state = state
        self.detected_issue = detected_issue
        self.last_action = last_action
        self.action_needed = action_needed
        super().__init__(detected_issue)


class PaymentLockedError(BotError):
    """Raised if any code path tries to retry/reload/navigate after PAYMENT_LOCKED."""


@dataclass(slots=True)
class AvailabilityResult:
    raw_text: str
    passed: bool
    status_label: str
    confirmed_count: int
    reason: str


@dataclass(slots=True)
class PassengerConfirmation:
    name: str
    status: str
    coach_berth: str


@dataclass(slots=True)
class BookingSummary:
    pnr: str
    passengers: list[PassengerConfirmation] = field(default_factory=list)
    fare_amount: str = "N/A"
    elapsed_to_qr_sec: float | None = None
    elapsed_to_pnr_sec: float | None = None
    total_runtime_sec: float | None = None
    payment_approval_sec: float | None = None
    ticket_pdf_path: str | None = None
    ticket_screenshot_path: str | None = None


@dataclass(slots=True)
class DryRunSummary:
    gate1_status: str
    gate1_count: int
    gate2_verified: bool
    gate3_status: str
    gate3_count: int
    passengers: list[str] = field(default_factory=list)
    bhim_upi_selected: bool = False
    fare_amount: str = "N/A"
    elapsed_sec: float = 0.0
