"""Centralized IRCTC Angular UI selector registry.

Screens 1-4 (Home, Login, Train Results, Passenger Details, Review Journey)
verified against live IRCTC DOM on 2026-12-29.
Remaining `# VERIFY_LIVE_DOM` tags are only on conditional OTP, Payment Options,
and post-payment PNR Confirmation screens.
"""

from __future__ import annotations

IRCTC_HOME_URL = "https://www.irctc.co.in/nget/train-search"  # VERIFIED 2026-12-29

# Optional third-party ad/tracker URL patterns ONLY.
# NEVER add irctc.co.in, Akamai sensor scripts (/DYOVteW0L/...), CAPTCHA endpoints, or payment gateways.
AD_BLOCK_URL_SUBSTRINGS: tuple[str, ...] = (
    "doubleclick.net",
    "googlesyndication.com",
    "google-analytics.com",
    "googletagmanager.com",  # VERIFIED 2026-12-29
    "adservice.google.",
    "truereachAdRender.js",  # VERIFIED 2026-12-29
)

# API/XHR substrings watched passively for telemetry & timing (never tampered with)
XHR_TRAIN_LIST_SUBSTRINGS: tuple[str, ...] = (
    "altAvlEnq",  # VERIFY_LIVE_DOM
    "booking/train-list",  # VERIFIED 2026-12-29
    "boardingStationEnq",  # VERIFY_LIVE_DOM
)
XHR_AVAILABILITY_SUBSTRINGS: tuple[str, ...] = (
    "avlFarenquiry",  # VERIFY_LIVE_DOM
    "allLapAvlFareEnq",  # VERIFIED 2026-12-30
    "seatAvailability",  # VERIFY_LIVE_DOM
)

# ---------------------------------------------------------------------------
# Common modals, loaders, errors, and session state
# ---------------------------------------------------------------------------
INFO_ALERT_OK_BUTTON = (
    "p-dialog .ui-dialog:visible button.btn.btn-primary, "
    "p-dialog .ui-dialog:visible button:has-text('OK')"  # VERIFIED 2026-12-29
)
LOADING_SPINNER = (
    "#preloader, #loader, .loading_div, .ui-blockui, .loading-bg, app-loader .loader, .loader_box"  # VERIFIED 2026-12-29
)
ERROR_TOAST = (
    "p-toast .ui-toast-message-error, "
    "app-login .loginError:not(:empty), "
    "p-dialog[header='ERROR!!!'] .ui-dialog:visible, "
    ".ui-toast-message-error, .alert-danger"  # VERIFIED 2026-12-29
)
# Note: href='/nget/logout' is attached in DOM immediately after login even when profile menu is collapsed.
# Check with state="attached" rather than state="visible".
LOGGED_IN_USERNAME_BADGE = (
    "a[href='/nget/logout'], a[routerlink='/logout'], a.a:has-text('Logout')"  # VERIFIED 2026-12-29
)
SESSION_KICK_LOGIN_BUTTON = (
    "a[aria-label='Click here to Login in application'], a.loginText:has-text('LOGIN')"  # VERIFIED 2026-12-29
)
CONFIRM_DIALOG = (
    "p-confirmdialog .ui-confirmdialog:visible, p-dialog .ui-dialog:visible"  # VERIFIED 2026-12-29
)
CONFIRM_DIALOG_YES_BUTTON = (
    "p-confirmdialog .ui-confirmdialog:visible button:has-text('Yes'), "
    "p-confirmdialog .ui-confirmdialog:visible button:has-text('YES'), "
    "p-confirmdialog .ui-confirmdialog:visible button:has-text('OK')"  # VERIFIED 2026-12-29
)
CONFIRM_DIALOG_NO_BUTTON = (
    "p-confirmdialog .ui-confirmdialog:visible button:has-text('No'), "
    "p-confirmdialog .ui-confirmdialog:visible button:has-text('NO'), "
    "p-confirmdialog .ui-confirmdialog:visible button:has-text('Cancel'), "
    "p-confirmdialog .ui-confirmdialog:visible button:has-text('CANCEL')"  # VERIFIED 2026-12-29
)
CONFIRM_FALLBACK_WARNING_KEYWORDS: tuple[str, ...] = (
    "confirm berths cannot be allotted",
    "confirmed berths cannot be allotted",
    "requested choice",
    "waitlist",
    "condition not met",
    "rac",
)

# ---------------------------------------------------------------------------
# STATE 1: Login Modal & Conditional Login CAPTCHA — VERIFIED 2026-12-29
# ---------------------------------------------------------------------------
OPEN_LOGIN_MODAL_BUTTON = (
    "button:has-text('LOGIN / REGISTER'), "
    "a:has-text('LOGIN / REGISTER'), "
    "a[aria-label='Click here to Login in application'], "
    "div.h_container_sm a:has(i.fa-user), "
    "a.loginText, "
    "app-header button:has-text('LOGIN')"  # VERIFIED 2026-12-30 (desktop + compact sidebar; AGENT LOGIN excluded in orchestrator)
)
# CRITICAL: Never use a[aria-label="Click here to set English language"] — IRCTC put that
# aria-label on its "Explore New Beta Website" external link (opens /eticket/ tab).
ENGLISH_LANGUAGE_TOGGLE = (
    "app-header a:not([href])"  # VERIFIED 2026-12-29 (filtered by ^\s*english\s*$ case-insensitive in orchestrator)
)
COMPACT_HEADER_MENU_BUTTON = (
    "div.h_container_sm a:has(i.fa-align-justify):visible"  # VERIFIED 2026-12-29
)
SIDEBAR_ENGLISH_TOGGLE = (
    "a:not([href]):visible"  # VERIFIED 2026-12-29 (filtered by ^\s*english\s*$ case-insensitive in orchestrator)
)
LOGIN_MODAL_CONTAINER = (
    "app-login p-dialog#login_header_disable .ui-dialog:visible, app-login .modal-content"  # VERIFIED 2026-12-29
)
LOGIN_USERNAME_INPUT = (
    "app-login input[formcontrolname='userid']"  # VERIFIED 2026-12-29
)
LOGIN_PASSWORD_INPUT = (
    "app-login input[formcontrolname='password']"  # VERIFIED 2026-12-29
)
LOGIN_CAPTCHA_INPUT = (
    "app-login input#captcha, app-login input[formcontrolname='captcha'], app-login input[placeholder='Enter Captcha']"  # VERIFY_LIVE_DOM (conditional)
)
LOGIN_SUBMIT_BUTTON = (
    "app-login form button[type='submit'], app-login button[type='submit']"  # VERIFIED 2026-12-29 (language-safe)
)

# ---------------------------------------------------------------------------
# STATE 2: Search Form & Results (Gate 1) — VERIFIED 2026-12-29
# ---------------------------------------------------------------------------
FROM_STATION_INPUT = (
    "p-autocomplete[formcontrolname='origin'] input#origin, input#origin"  # VERIFIED 2026-12-29
)
TO_STATION_INPUT = (
    "p-autocomplete[formcontrolname='destination'] input#destination, input#destination"  # VERIFIED 2026-12-29
)
AUTOCOMPLETE_OPTION_ITEM = (
    "ul.ui-autocomplete-items li[role='option'], li[role='option']"  # VERIFIED 2026-12-29
)
JOURNEY_DATE_INPUT = (
    "p-calendar[formcontrolname='journeyDate'] input#jDate, input#jDate"  # VERIFIED 2026-12-29
)
QUOTA_DROPDOWN = (
    "p-dropdown#journeyQuota, p-dropdown[formcontrolname='journeyQuota']"  # VERIFIED 2026-12-29
)
QUOTA_DROPDOWN_OPTION_TEMPLATE = (
    "p-dropdown#journeyQuota li[role='option'][aria-label='{quota_label}']"  # VERIFIED 2026-12-29 (e.g. 'GENERAL', 'TATKAL', 'PREMIUM TATKAL')
)
SEARCH_BUTTON = (
    "app-jp-input button.search_btn.train_Search[type='submit']"  # VERIFIED 2026-12-29
)
MODIFY_SEARCH_BUTTON = (
    "button.search_btn:has-text('Modify Search'), button:has-text('Modify Search')"  # VERIFY_LIVE_DOM
)
TRAIN_CARD_CONTAINER = (
    "app-train-avl-enq"  # VERIFIED 2026-12-29 (train number is in .train-heading strong)
)
TRAIN_CLASS_EXPANDED_TAB_TEMPLATE = (
    "p-tabmenu li[role='tab']:has-text('({travel_class})')"  # VERIFIED 2026-12-30 (expanded card tab)
)
TRAIN_CLASS_COLLAPSED_TILE_TEMPLATE = (
    "div.pre-avl:has-text('({travel_class})')"  # VERIFIED 2026-12-30 (collapsed card tile, NO td ancestor)
)
AVAILABILITY_DATE_CELL_TEMPLATE = (
    "div.pre-avl:has-text('{date_token}')"  # VERIFIED 2026-12-29 (format: 'Thu, 28 Jan')
)
AVAILABILITY_STATUS_BADGE = (
    "div.col-xs-12 strong, div[class*='AVAILABLE'] strong, div[class*='WL'] strong, div[class*='RAC'] strong"  # VERIFIED 2026-12-29 (query inside matched date cell)
)
TRAIN_CARD_AVAILABILITY_REFRESH_BUTTON = (
    "div:has-text('Updated') i.fa-repeat, div:has-text('Updated') i.fa-refresh, "
    "span:has-text('Updated') i, i.fa-repeat, i.fa-refresh"  # VERIFY_LIVE_DOM (refresh icon inside 'Updated' row)
)
TRAIN_CARD_CLOSE_TABS_BUTTON = (
    "p-tabmenu ~ i.fa-times, p-tabmenu ~ span.fa-times, "
    ".fa-times, .fa-close, i.pi-times"  # VERIFY_LIVE_DOM (collapse button on expanded class tab bar)
)
BOOK_NOW_BUTTON = (
    "button.btnDefault.train_Search:not(.disable-book):has-text('Book Now')"  # VERIFIED 2026-12-29
)

# ---------------------------------------------------------------------------
# STATE 3: Passenger Details Form (Master List + Gate 2) — VERIFIED 2026-12-29
# ---------------------------------------------------------------------------
PASSENGER_FORM_CONTAINER = (
    "app-passenger-input, div#psgn-form"  # VERIFIED 2026-12-29
)
PASSENGER_ROW_BLOCK = (
    "app-passenger"  # VERIFIED 2026-12-29
)
PASSENGER_NAME_AUTOCOMPLETE_INPUT = (
    "app-passenger p-autocomplete[formcontrolname='passengerName'] input, "
    "input[placeholder='Full Name as per Govt. ID']"  # VERIFIED 2026-12-29
)
PASSENGER_MASTER_LIST_OPTION_TEMPLATE = (
    "ul.ui-autocomplete-items li[role='option']:has-text('{name}'), "
    "li[role='option']:has-text('{name}')"  # VERIFY_LIVE_DOM
)
AUTOCOMPLETE_VISIBLE_PANEL = (
    ".ui-autocomplete-panel:visible, .p-autocomplete-panel:visible"  # VERIFY_LIVE_DOM
)
AUTOCOMPLETE_VISIBLE_OPTION_ITEM = (
    ".ui-autocomplete-panel:visible li, .p-autocomplete-panel:visible li, "
    "ul.ui-autocomplete-items li[role='option']:visible"  # VERIFY_LIVE_DOM
)
PASSENGER_AGE_INPUT = (
    "app-passenger input[formcontrolname='passengerAge']"  # VERIFIED 2026-12-29
)
PASSENGER_BERTH_DROPDOWN = (
    "app-passenger select[formcontrolname='passengerBerthChoice']"  # VERIFIED 2026-12-29 (values: '', 'LB', 'MB', 'UB', 'SL', 'SU')
)
ADD_PASSENGER_BUTTON = (
    "app-passenger-input a:has(span.prenext:has-text('+ Add Passenger')), "
    "span.prenext:has-text('+ Add Passenger')"  # VERIFIED 2026-12-29
)
AUTO_UPGRADATION_CHECKBOX = (
    "input#autoUpgradation, input[formcontrolname='autoUpgradationSelected']"  # VERIFIED 2026-12-29 (click label[for='autoUpgradation'] if hidden)
)
# GATE 2 — MANDATORY confirmation lock checkbox
CONFIRM_BERTH_ONLY_CHECKBOX = (
    "input#confirmberths, input[formcontrolname='bookOnlyIfCnf']"  # VERIFIED 2026-12-29 (assert .is_checked() here)
)
CONFIRM_BERTH_ONLY_LABEL = (
    "label[for='confirmberths'], label:has-text('Book only if confirm berths are allotted')"  # VERIFIED 2026-12-29 (click this label)
)
PAYMENT_MODE_BHIM_UPI_RADIO = (
    "label[for='2']:has-text('BHIM/UPI'), "
    "p-radiobutton[id='2'] .ui-radiobutton-box"  # VERIFIED 2026-12-29
)
PASSENGER_CONTINUE_BUTTON = (
    "app-passenger-input button.train_Search.btnDefault[type='submit']"  # VERIFIED 2026-12-29 (desktop container-scoped)
)

# ---------------------------------------------------------------------------
# STATE 4: Review Journey Page & Conditional CAPTCHA (Gate 3) — VERIFIED 2026-12-29
# ---------------------------------------------------------------------------
REVIEW_PAGE_CONTAINER = (
    "app-review-booking, div#review"  # VERIFIED 2026-12-29
)
# Scoped strictly to desktop app-train-header to avoid the permanent empty <div class="WL"> trap
# and the hidden mobile duplicate.
REVIEW_AVAILABILITY_HEADER = (
    "app-review-booking app-train-header span.hidden-xs > span"  # VERIFIED 2026-12-29 (e.g. 'AVAILABLE-0539')
)
REVIEW_FARE_AMOUNT = (
    "app-review-booking .hidden-xs app-fare-summary .top-header .pull-right strong"  # VERIFIED 2026-12-29
)
REVIEW_CAPTCHA_INPUT = (
    "app-review-booking input#captcha, "
    "app-review-booking input[formcontrolname='captcha'], "
    "app-review-booking input[placeholder='Enter Captcha']"  # VERIFY_LIVE_DOM (conditional)
)
REVIEW_CAPTCHA_IMAGE = (
    "app-review-booking img.captcha-img, img.captcha-img"  # VERIFY_LIVE_DOM (conditional)
)
REVIEW_CONTINUE_BUTTON = (
    "app-review-booking button.btnDefault.train_Search[type='submit']"  # VERIFIED 2026-12-29 (desktop container-scoped)
)

# ---------------------------------------------------------------------------
# STATE 5: Conditional Aadhaar / Mobile OTP Gate
# ---------------------------------------------------------------------------
OTP_MODAL_CONTAINER = (
    "p-dialog:has-text('OTP') .ui-dialog:visible, div.otp-modal, app-otp-verification"  # VERIFY_LIVE_DOM
)
OTP_INPUT = (
    "input[formcontrolname='otp'], input[placeholder*='OTP' i], input#otp"  # VERIFY_LIVE_DOM
)
OTP_VERIFY_BUTTON = (
    "button:has-text('Verify'), button:has-text('Proceed'), button:has-text('Submit OTP')"  # VERIFY_LIVE_DOM
)

# ---------------------------------------------------------------------------
# STATE 6: Payment Selection & UPI QR Handoff
# ---------------------------------------------------------------------------
PAYMENT_PAGE_CONTAINER = (
    "app-payment-options, div#pay-type, div.bank-type"  # VERIFY_LIVE_DOM
)
PAYMENT_CATEGORY_BHIM_UPI = (
    "div.bank-type:has-text('BHIM/ UPI'), div:has-text('BHIM / UPI / USSD')"  # VERIFY_LIVE_DOM
)
PAYMENT_GATEWAY_IPAY = (
    "span:has-text('IRCTC iPay'), div.bank-box:has-text('IRCTC iPay')"  # VERIFY_LIVE_DOM
)
PAYMENT_GATEWAY_PAYTM = (
    "span:has-text('Paytm'), div.bank-box:has-text('Paytm')"  # VERIFY_LIVE_DOM
)
PAY_AND_BOOK_BUTTON = (
    "button.btn.btn-primary:has-text('Pay & Book'), button:has-text('Pay & Book')"  # VERIFY_LIVE_DOM
)
IPAY_SHOW_QR_BUTTON = (
    "button:has-text('show QR'), a:has-text('show QR'), "
    ":text-matches('Click here\\\\s+to\\\\s+show\\\\s+QR', 'i')"  # VERIFY_LIVE_DOM
)
SHOW_QR_BUTTON = (
    "button:has-text('show QR'), a:has-text('show QR'), "
    ":text-matches('Click here\\\\s+to\\\\s+show\\\\s+QR', 'i'), "
    "button:has-text('Show QR'), a:has-text('Show QR'), "
    "div:has-text('Scan & Pay'), button:has-text('UPI QR')"  # VERIFY_LIVE_DOM
)
# IRCTC iPay hosted gateway (pg.irctcpayments.com)
IPAY_UPI_ACCORDION = (
    "button:has-text('UPI'), a:has-text('UPI'), div[role='button']:has-text('UPI'), "
    "h2:has-text('UPI'), h3:has-text('UPI'), h4:has-text('UPI')"  # VERIFY_LIVE_DOM
)
IPAY_QR_OPTION = (
    "label:has-text('Click Here To Pay Using QR'), "
    ":text-matches('Click Here To Pay Using QR', 'i'), "
    "input[type='radio'][value*='qr' i]"  # VERIFY_LIVE_DOM
)
IPAY_PAY_NOW_BUTTON = (
    "button:has-text('Pay Now'), input[type='submit'][value*='Pay Now' i]"  # VERIFY_LIVE_DOM
)
QR_CODE_ELEMENT = (
    "canvas[class*='qr' i], img[src*='qr' i], img[alt*='QR' i], svg[class*='qr' i], "
    "div[class*='qr-code' i], div[class*='qr' i] canvas, div[class*='qr' i] img, "
    "div[class*='qr' i] svg, canvas"  # VERIFY_LIVE_DOM (filtered >=100x100 square in orchestrator)
)
PAYMENT_TIMER_TEXT = (
    "span[class*='timer' i], div[class*='timer' i], :text-matches('\\\\d{1,2}:\\\\d{2}')"  # VERIFY_LIVE_DOM
)

# ---------------------------------------------------------------------------
# STATE 7: PNR Confirmation Page
# ---------------------------------------------------------------------------
PAYMENT_REDIRECT_FALLBACK_LINK = (
    "a:has-text('click here'), button:has-text('click here'), "
    ":text-matches('click here', 'i')"  # VERIFY_LIVE_DOM
)
CONFIRMATION_URL_SUBSTRINGS: tuple[str, ...] = (
    "booking-confirm",
    "bookingConfirm",
    "psgnconfirm",
    "ticket-confirm",
)
CONFIRMATION_PAGE_CONTAINER = (
    "app-booking-confirmation, div.booking-confirmation, :text('PNR No')"  # VERIFY_LIVE_DOM
)
PNR_VALUE = (
    ".pnr-no, span:has-text('PNR') + span, strong:text-matches('\\\\b\\\\d{10}\\\\b')"  # VERIFY_LIVE_DOM
)
CONFIRMATION_PASSENGER_ROW = (
    "app-booking-confirmation table tr, div.psgn-row"  # VERIFY_LIVE_DOM
)
TICKET_DOWNLOAD_BUTTON = (
    "a[download], button:has-text('Download'), a:has-text('Download'), "
    "button:has(i.fa-download), a:has(i.fa-download)"  # VERIFY_LIVE_DOM
)
TICKET_PRINT_BUTTON = (
    "button:has-text('Print'), a:has-text('Print'), i.fa-print, "
    "img[title*='Print' i], [title*='Print Ticket' i]"  # VERIFY_LIVE_DOM
)