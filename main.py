"""CLI entry point for the IRCTC Deterministic FSM Agent."""

from __future__ import annotations

import argparse
import asyncio
import sys
from contextlib import suppress

from irctc_bot.config import load_config
from irctc_bot.orchestrator import IRCTCBookingFSM


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Modular async Playwright IRCTC booking FSM (human-in-the-loop)."
    )
    parser.add_argument(
        "--config",
        default="config.json",
        help="Path to config.json (default: config.json)",
    )
    parser.add_argument(
        "--env",
        default=".env",
        help="Path to .env file (default: .env)",
    )
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument(
        "--dry-run",
        action="store_true",
        help="Force DRY_RUN_MODE=true (stops safely after State 4 before payment).",
    )
    mode_group.add_argument(
        "--live",
        action="store_true",
        help="Force DRY_RUN_MODE=false (proceeds to UPI QR handoff).",
    )
    mode_group.add_argument(
        "--stop-at-qr",
        action="store_true",
        help="Proceed past Gate 3 to UPI QR handoff, print summary, and stop before State 7.",
    )
    parser.add_argument(
        "--check-config",
        action="store_true",
        help="Validate .env and config.json without launching a browser.",
    )
    return parser


async def _run_async(args: argparse.Namespace) -> int:
    dry_run_override: bool | None = None
    stop_at_qr_override: bool | None = None
    if args.dry_run:
        dry_run_override = True
        stop_at_qr_override = False
    elif args.live:
        dry_run_override = False
        stop_at_qr_override = False
    elif args.stop_at_qr:
        dry_run_override = False
        stop_at_qr_override = True

    config = load_config(
        config_path=args.config,
        env_path=args.env,
        dry_run_override=dry_run_override,
        stop_at_qr_override=stop_at_qr_override,
    )

    if args.check_config:
        print(
            "Config OK | "
            f"Route: {config.journey.from_station_code} -> {config.journey.to_station_code} | "
            f"Date: {config.journey.journey_date} | Train: {config.journey.train_number} "
            f"({config.journey.travel_class}, {config.journey.quota}) | "
            f"Passengers: {len(config.passengers)} | "
            f"DRY_RUN_MODE: {config.runtime.dry_run_mode} | "
            f"STOP_AT_QR_MODE: {config.runtime.stop_at_qr_mode}"
        )
        return 0

    fsm = IRCTCBookingFSM(config)
    try:
        summary = await fsm.run(keep_open_on_exit=True)
    except (KeyboardInterrupt, asyncio.CancelledError):
        with suppress(Exception):
            await fsm.monitor.stop()
        if fsm.browser.payment_locked:
            print(
                "\n[PAYMENT_LOCKED] Interrupted by user! Do NOT retry payment. "
                "Check Chrome and IRCTC 'Booked Ticket History' manually."
            )
        else:
            print("\nInterrupted by user.")
        # Cleanly close browser/driver transport so Python 3.13 on Windows exits without pipe warnings
        with suppress(Exception):
            await fsm.shutdown()
        return 130

    if fsm.last_dry_run_summary is not None:
        dr = fsm.last_dry_run_summary
        print("\n=== DRY RUN SUMMARY (STOPPED SAFELY BEFORE PAYMENT) ===")
        print(f"Gate 1 (Search)         : {dr.gate1_status} (count={dr.gate1_count})")
        print(f"Gate 2 (bookOnlyIfCnf)  : {dr.gate2_verified}")
        print(f"Gate 3 (Review)         : {dr.gate3_status} (count={dr.gate3_count})")
        print(f"Passengers Applied      : {', '.join(dr.passengers)}")
        print(f"BHIM/UPI Selected       : {dr.bhim_upi_selected}")
        print(f"Total Fare              : {dr.fare_amount}")
        print(f"Total Elapsed Time      : {dr.elapsed_sec:.2f}s")
        await fsm.shutdown()
        return 0

    if fsm.last_qr_handoff_summary is not None:
        qs = fsm.last_qr_handoff_summary
        elapsed_qr = qs.get("elapsed_to_qr_sec")
        elapsed_str = f"{elapsed_qr:.2f}s" if isinstance(elapsed_qr, (int, float)) else "N/A"
        print("\n=== STOP-AT-QR SUMMARY (STOPPED BEFORE STATE 7 PNR WAIT) ===")
        print(f"Elapsed to QR    : {elapsed_str}")
        print(f"Gateway          : {qs.get('gateway', 'N/A')}")
        print(f"Fare             : {qs.get('fare', 'N/A')}")
        print(f"Payment Status   : {qs.get('payment_status', 'LOCKED')}")

    if summary is not None:
        print("\n=== BOOKING SUMMARY ===")
        print(f"PNR Number                    : {summary.pnr}")
        print(f"Total Fare                    : {summary.fare_amount}")
        if summary.passengers:
            print("Passengers & Coach/Berth      :")
            for p in summary.passengers:
                print(f"  - {p.name}: {p.status}")
        else:
            print("Passengers & Coach/Berth      : (check ticket PDF / browser)")
        if summary.elapsed_to_qr_sec is not None:
            print(f"Time to UPI QR (from Search)  : {summary.elapsed_to_qr_sec:.2f}s")
        if summary.payment_approval_sec is not None:
            print(f"UPI Approval Time (QR -> PNR) : {summary.payment_approval_sec:.2f}s")
        if summary.elapsed_to_pnr_sec is not None:
            print(f"Booking Time (Search -> PNR)  : {summary.elapsed_to_pnr_sec:.2f}s")
        if summary.total_runtime_sec is not None:
            print(f"Total Runtime (Start -> PNR)  : {summary.total_runtime_sec:.2f}s")
        print(f"Saved Ticket PDF              : {summary.ticket_pdf_path or 'N/A'}")
        print(f"Saved Ticket PNG Backup       : {summary.ticket_screenshot_path or 'N/A'}")

    # Keep browser open so user can inspect or take over manually
    with_msg = "\nPress Enter to close the browser window..."
    try:
        await asyncio.to_thread(input, with_msg)
    except (EOFError, KeyboardInterrupt, asyncio.CancelledError):
        if fsm.browser.payment_locked:
            print(
                "\n[PAYMENT_LOCKED] Interrupted — do NOT retry payment. "
                "Verify status in Chrome / IRCTC 'Booked Ticket History'."
            )
    with suppress(Exception):
        await fsm.shutdown()
    return 0


def _drain_pending_tasks(loop: asyncio.AbstractEventLoop) -> None:
    pending = [t for t in asyncio.all_tasks(loop) if not t.done()]
    if not pending:
        return
    for task in pending:
        task.cancel()
    with suppress(Exception):
        loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))


def cli() -> None:
    parser = build_parser()
    args = parser.parse_args()
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        code = loop.run_until_complete(_run_async(args))
    except KeyboardInterrupt:
        print(
            "\nInterrupted by user. If payment was locked/initiated, do NOT retry — "
            "check Chrome and IRCTC 'Booked Ticket History'."
        )
        _drain_pending_tasks(loop)
        code = 130
    except Exception as exc:
        print(f"Startup error: {exc}", file=sys.stderr)
        _drain_pending_tasks(loop)
        code = 1
    finally:
        with suppress(Exception):
            _drain_pending_tasks(loop)
        with suppress(Exception):
            loop.run_until_complete(loop.shutdown_asyncgens())
        with suppress(Exception):
            loop.run_until_complete(loop.shutdown_default_executor())
        asyncio.set_event_loop(None)
        loop.close()
    raise SystemExit(code)


if __name__ == "__main__":
    cli()
