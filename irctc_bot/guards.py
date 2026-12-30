"""Pure Zero WL/RAC guard logic and payment-lock helpers (Triple-Layer Gate)."""

from __future__ import annotations

import re
from datetime import datetime

from .states import AbortNoConfirmedSeatsError, AvailabilityResult

# Normalize Unicode dashes/spaces commonly emitted by Angular/PrimeNG templates
_UNICODE_DASHES_RE = re.compile(r"[\u2010\u2011\u2012\u2013\u2014\u2015\u2212]")
_WHITESPACE_RE = re.compile(r"\s+")

# Strict forbidden status tokens (handles both 'WL 14', 'WL14', 'GNWL15/WL9', 'RAC 5', 'TRAIN DEPARTED')
_FORBIDDEN_PATTERN = re.compile(
    r"(?<![A-Z])(?:GNWL|RLWL|PQWL|TQWL|RQWL|WL|RAC|REGRET|"
    r"NOT\s+AVAILABLE|TRAIN\s+DEPARTED|DEPARTED|CANCELLED|NO\s+SEAT)(?![A-Z])",
    re.IGNORECASE,
)

# Strict allowed confirmed availability pattern (anchored full match after normalization)
_CONFIRMED_PATTERN = re.compile(
    r"^(AVAILABLE|CURR_AVBL)[\s\-]+0*(\d+)$",
    re.IGNORECASE,
)

# ARP pre-opening locked status (e.g. 'AVAILABLE-16#', 'AVAILABLE-0016#', 'AVL-16#', 'CURR_AVBL-5#')
_ARP_HASH_LOCKED_PATTERN = re.compile(
    r"^(AVAILABLE|AVL|CURR_AVBL)[\s\-]+0*\d+\s*#$",
    re.IGNORECASE,
)


def normalize_availability_text(raw_text: str) -> str:
    """Normalize Unicode spaces/hyphens and collapse whitespace for availability parsing."""
    text = (raw_text or "").replace("\u00a0", " ").replace("\u202f", " ")
    text = _UNICODE_DASHES_RE.sub("-", text)
    text = _WHITESPACE_RE.sub(" ", text).strip()
    return text


def is_arp_hash_locked(raw_status: str) -> bool:
    """Return True for available-but-locked ARP statuses ending with '#' (e.g. AVAILABLE-16#)."""
    cleaned = normalize_availability_text(raw_status)
    if not cleaned or _FORBIDDEN_PATTERN.search(cleaned):
        return False
    return bool(_ARP_HASH_LOCKED_PATTERN.match(cleaned))


def parse_availability(raw_text: str, required_seats: int) -> AvailabilityResult:
    """Parse an IRCTC availability badge strictly for confirmed seats (Gate 1 & Gate 3).

    PASS ONLY IF:
      - Badge contains NO WL/GNWL/RLWL/PQWL/TQWL/RAC/REGRET/NOT AVAILABLE/TRAIN DEPARTED token, AND
      - Normalized badge strictly matches ^(AVAILABLE|CURR_AVBL)[\\s\\-]+0*(\\d+)$, AND
      - int(count) >= required_seats (and > 0).
    """
    cleaned = normalize_availability_text(raw_text)
    if required_seats < 1:
        raise ValueError("required_seats must be >= 1")

    if not cleaned:
        return AvailabilityResult(
            raw_text="",
            passed=False,
            status_label="EMPTY",
            confirmed_count=0,
            reason="Availability text was empty.",
        )

    forbidden_match = _FORBIDDEN_PATTERN.search(cleaned)
    if forbidden_match:
        label = _WHITESPACE_RE.sub(" ", forbidden_match.group(0).upper()).strip()
        return AvailabilityResult(
            raw_text=cleaned,
            passed=False,
            status_label=label,
            confirmed_count=0,
            reason=f"Forbidden non-confirmed status detected: {label}",
        )

    if is_arp_hash_locked(cleaned):
        return AvailabilityResult(
            raw_text=cleaned,
            passed=False,
            status_label="ARP_HASH_LOCKED",
            confirmed_count=0,
            reason="ARP pre-opening '#' lock is active; seats are not yet bookable.",
        )

    confirmed_match = _CONFIRMED_PATTERN.match(cleaned)
    if not confirmed_match:
        return AvailabilityResult(
            raw_text=cleaned,
            passed=False,
            status_label="UNRECOGNIZED",
            confirmed_count=0,
            reason=(
                "Status does not strictly match ^(AVAILABLE|CURR_AVBL)[\\s\\-]+0*(\\d+)$."
            ),
        )

    prefix = confirmed_match.group(1).upper()
    count = int(confirmed_match.group(2))
    label = f"{prefix}-{count}"

    if count < required_seats:
        return AvailabilityResult(
            raw_text=cleaned,
            passed=False,
            status_label=label,
            confirmed_count=count,
            reason=(
                f"Only {count} confirmed seat(s) available; "
                f"need at least {required_seats}."
            ),
        )

    return AvailabilityResult(
        raw_text=cleaned,
        passed=True,
        status_label=label,
        confirmed_count=count,
        reason=f"PASS ({label} >= {required_seats} required).",
    )


def extract_availability_candidate(texts: list[str], date_token: str = "") -> str:
    """Pick the actual availability status text from a list of candidate strings inside a date cell.

    Skips empty strings and the date header line (e.g. 'Thu, 28 Jan') so the first
    <strong> in an IRCTC tile is never mistaken for the availability badge.
    """
    date_norm = normalize_availability_text(date_token).lower()
    cleaned_candidates: list[str] = []
    for raw in texts:
        norm = normalize_availability_text(raw)
        if not norm:
            continue
        if date_norm and norm.lower() == date_norm:
            continue
        cleaned_candidates.append(norm)

    # Prefer explicit forbidden, ARP '#' locked, or confirmed status matches first
    for cand in cleaned_candidates:
        if (
            _FORBIDDEN_PATTERN.search(cand)
            or _ARP_HASH_LOCKED_PATTERN.match(cand)
            or _CONFIRMED_PATTERN.match(cand)
        ):
            return cand

    # Fallback: skip anything that looks like a date label ('Thu, 28 Jan') or currency fare
    date_like_re = re.compile(r"^[A-Za-z]{3},\s+\d{2}\s+[A-Za-z]{3}$")
    for cand in cleaned_candidates:
        if not date_like_re.match(cand) and not cand.startswith("₹"):
            return cand

    return cleaned_candidates[0] if cleaned_candidates else ""


def enforce_confirmed_gate(gate_name: str, raw_text: str, required_seats: int) -> AvailabilityResult:
    """Evaluate a Zero WL/RAC gate and raise AbortNoConfirmedSeatsError on failure."""
    result = parse_availability(raw_text, required_seats)
    if not result.passed:
        raise AbortNoConfirmedSeatsError(
            gate=gate_name,
            raw_status=result.raw_text or result.status_label,
            required_seats=required_seats,
        )
    return result


def is_fallback_warning_dialog(dialog_text: str, keywords: tuple[str, ...]) -> bool:
    """Return True if a confirmation dialog warns about non-confirmed berth fallback."""
    lowered = normalize_availability_text(dialog_text).lower()
    return bool(lowered) and any(kw.lower() in lowered for kw in keywords)


def format_date_badge_token(journey_date_ddmmyyyy: str) -> str:
    """Convert '28/01/2027' -> 'Thu, 28 Jan' (IRCTC's exact %a, %d %b date tile token)."""
    dt = datetime.strptime(journey_date_ddmmyyyy, "%d/%m/%Y")
    return dt.strftime("%a, %d %b")


def normalize_quota_label(quota: str) -> str:
    """Normalize config quota to IRCTC dropdown aria-label (e.g. 'PREMIUM_TATKAL' -> 'PREMIUM TATKAL')."""
    return " ".join((quota or "").replace("_", " ").strip().upper().split())


def map_berth_preference(pref: str | None) -> str:
    """Map config berth preference ('NC', '', None) -> '' (No Preference)."""
    cleaned = (pref or "").strip().upper()
    if cleaned in {"", "NC", "NONE"}:
        return ""
    return cleaned
