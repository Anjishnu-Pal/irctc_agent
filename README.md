# IRCTC Deterministic FSM Agent (`irctc_agent`)

![Python](https://img.shields.io/badge/Python-3.11%2B-3776AB?logo=python&logoColor=white)
![Patchright](https://img.shields.io/badge/Automation-Patchright%20Async-2EAD33?logo=googlechrome&logoColor=white)
![UI](https://img.shields.io/badge/Dashboard-Rich%20TUI-FF6F00)
![Architecture](https://img.shields.io/badge/Architecture-8--State%20FSM-4B5563)

A modular, human-in-the-loop Python automation framework for personal Indian Railways (IRCTC) ticket booking. Built as a deterministic **8-state Finite State Machine (FSM)** using async **Patchright** over a persistent headed Chrome profile, featuring a **Triple-Layer Zero WL/RAC Guard**, server-synced IST clock alignment, a live **Rich** terminal telemetry dashboard, and automatic post-booking ticket PDF/PNG archiving.

> [!IMPORTANT]
> **Human-in-the-Loop Design:** This agent strictly orchestrates genuine browser interactions. It does **not** bypass or auto-solve CAPTCHAs, intercept OTPs, or brute-force endpoints. You personally complete Login CAPTCHA, Booking CAPTCHA, Aadhaar/OTP verification (when prompted), and authorize payment by scanning the UPI QR code on your phone.

---

## Key Features

- **Triple-Layer Zero WL/RAC Guard:** Enforces confirmed-only seating at three independent checkpoints—search results (**Gate 1**), native `"Book only if confirm berths are allotted"` checkbox verification (**Gate 2**), and live pre-payment availability re-check on the Review Journey screen (**Gate 3**). Immediately aborts on `WL`, `RAC`, or `REGRET`.
- **60-Day ARP `#` Lock Handling:** Detects Advance Reservation Period pre-opening statuses (e.g., `AVAILABLE-16#`) and polls cleanly at a configurable 10-second interval until the `#` lock clears at 8:00 AM IST, then transitions straight into Gate 1.
- **IST Server Clock Sync:** Aligns local execution with IRCTC's HTTP `Date` header so booking window triggers (e.g., `08:00:00` / `10:00:00` / `11:00:00` IST) fire accurately without spam-refreshing.
- **Multi-Passenger Master List Support:** Autocompletes saved IRCTC Master List entries across multiple passengers with per-row berth preference validation and automatic fallback when a preference isn't offered in the selected class.
- **Irreversible Payment Lock (`PAYMENT_LOCKED`):** Permanently disables retries, page reloads, and back navigation *before* clicking `Pay & Book`, preventing duplicate charges.
- **End-to-End UPI QR & Ticket Archiving:** Navigates IRCTC iPay (`pg.irctcpayments.com`) to unblur and highlight the scannable UPI QR code, handles stalled post-payment redirects, extracts the 10-digit PNR, saves the booked ticket (PDF + full-page PNG backup) to `tickets/`, and reports a full latency breakdown.
- **Live Telemetry & Alerts:** Real-time **Rich** terminal dashboard displaying state progress, IST clock offset, gate statuses, heartbeat timers, credential redaction, and desktop/audio notifications.

---

## 8-State FSM Architecture

| State | Name | Responsibility & Guardrails |
| :---: | :---: | :---: |
| **0** | `PRE_WARM_AND_SYNC` | Launches persistent headed Chrome, syncs IST clock via HTTP `Date`, waits for Angular hydration, dismisses alerts, and switches Hindi UI to English if needed. |
| **1** | `LOGIN_AND_SESSION_VERIFY` | Checks existing session or opens the Login modal (supports both desktop header and compact sidebar layouts), types credentials, pauses for manual Login CAPTCHA if rendered, and verifies session attachment. |
| **2** | `SEARCH_SETUP_AND_TRIGGER` | Fills route, date, and quota; holds until `target_window_open_ist`; matches train card & class; handles ARP `#` retries; enforces **Gate 1** (`AVAILABLE >= passengers`) before clicking `Book Now`. |
| **3** | `PASSENGER_MASTER_LIST_FILL` | Selects all passengers from Master List, validates berth preferences, checks Auto Upgradation, asserts **Gate 2** (`bookOnlyIfCnf == True`), verifies `BHIM/UPI`, and awaits IRCTC's transition to Review Journey. |
| **4** | `REVIEW_AND_CAPTCHA` | Enforces **Gate 3** on live availability, reads total fare, halts cleanly in `--dry-run` mode, handles conditional Review CAPTCHA, and concurrently races transitions to Payment, OTP, dialogs, or errors. |
| **5** | `AADHAAR_OTP_GATE` | Conditional state triggered only if IRCTC presents an OTP verification modal; alerts user for manual OTP entry. |
| **6** | `UPI_QR_PAYMENT_HANDOFF` | Selects `BHIM/UPI` gateway (`IRCTC iPay` / `Paytm`), engages permanent `PAYMENT_LOCKED`, clicks `Pay & Book`, unblurs `"Click here to show QR"`, highlights QR, and optionally halts in `--stop-at-qr` mode. |
| **7** | `PNR_CONFIRMATION_MONITOR` | Passively monitors for booking confirmation (with safe fallback on stalled gateway redirects), extracts PNR, downloads ticket PDF + PNG into `tickets/`, and prints total booking time. |

---

## Project Structure

```text
irctc_agent/
├── .env.example                 # Credentials & environment variable template
├── .gitignore                   # Excludes secrets, browser profile, venv, and tickets
├── config.example.json          # Journey, passenger, rules, and monitoring template
├── main.py                      # CLI entry point (--check-config, --dry-run, --stop-at-qr, --live)
├── pyproject.toml
├── requirements.txt
├── irctc_bot/
│   ├── config.py                # Strict .env + config.json loader & preflight validator
│   ├── selectors.py             # Centralized IRCTC & gateway locators (# VERIFY_LIVE_DOM)
│   ├── states.py                # FSM states, custom exceptions, and summary dataclasses
│   ├── guards.py                # Pure Triple-Layer Zero WL/RAC & ARP '#' validation logic
│   ├── time_sync.py             # IST clock offset sync via HTTP Date header
│   ├── monitor.py               # Rich live dashboard, heartbeats, desktop/audio alerts, redaction
│   ├── browser.py               # Persistent headed Chrome controller, input pacing & network hooks
│   └── orchestrator.py          # Deterministic 8-state FSM orchestrator (States 0..7)
├── tests/
│   └── test_guards_and_config.py
└── tickets/                     # Auto-created on live booking (git-ignored PDF/PNG receipts)

Setup:
Prerequisites:
Python 3.11+Google Chrome installed locallyAn IRCTC account with passengers pre-saved under My Master ListInstallationPowerShell
# Clone the repository
git clone [https://github.com/](https://github.com/)Anjishnu-Pal/irctc_agent.git
cd irctc_agent

# Create and activate a virtual environment
python -m venv .venv
.\.venv\Scripts\Activate.ps1        # Windows PowerShell
# source .venv/bin/activate         # Linux / macOS

# Install dependencies and Chrome driver
pip install -r requirements.txt
patchright install chrome

Configuration:
Copy the template files and populate your details (both .env and config.json are git-ignored):PowerShellCopy-Item .env.example .env
Copy-Item config.example.json config.json
.env: Set IRCTC_USERNAME and IRCTC_PASSWORD.config.json:Set from_station_code, to_station_code, journey_date (DD/MM/YYYY), train_number, travel_class, and quota.Set target_window_open_ist to "IMMEDIATE" for open dates, or "08:00:00" / "10:00:00" / "11:00:00" for scheduled openings.Add passengers under passengers with master_list_name matching your IRCTC My Master List spelling exactly.

Usage:
Always start with --check-config and --dry-run before running live.CommandModeDescriptionpython main.py --check-configPreflightValidates .env, config.json, passenger placeholders, and guard rules without opening Chrome.python main.py --dry-runSafe Dry RunRuns States 0..4, verifies Gates 1–3 and fare, and halts cleanly before clicking Review Continue or touching payment.python main.py --stop-at-qrQR Handoff TestRuns States 0..6 up to displaying the unblurred UPI QR code, then exits without entering the 5-minute PNR wait (close Chrome without scanning for ₹0 test verification).python main.py --liveLive BookingFull end-to-end execution through UPI QR scan, PNR confirmation, automatic ticket PDF/PNG download to tickets/, and timing summary.

Updating Selectors:
All CSS, XPath, and ARIA locators are isolated inside irctc_bot/selectors.py and tagged with # VERIFY_LIVE_DOM. If IRCTC updates its Angular markup or payment gateway layout, inspect the element in Chrome DevTools and update the locator in selectors.py without modifying FSM orchestration logic.Running Unit TestsPowerShellpip install pytest
pytest -v

Security & Disclaimer: Ensure .env, config.json, chrome_profile_patchright/, and tickets/ remain listed in .gitignore before pushing commits.No automated retries after payment: Once PAYMENT_LOCKED activates in State 6, never manually refresh or press Back—verify status passively in Chrome, your UPI app, or IRCTC Booked Ticket History.Disclaimer: Provided strictly for personal and educational use to demonstrate deterministic browser state machines and human-in-the-loop automation. Users are solely responsible for complying with IRCTC's Terms of Service and applicable railway booking rules.