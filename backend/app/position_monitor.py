"""Worker that applies Testnet exit plans: python -m app.position_monitor"""
from __future__ import annotations

import os
import signal
import sys
import threading
from pathlib import Path

from . import alerts
from .binance_spot import BinanceSpotClient
from .plan_runner import run_testnet_plans

HEARTBEAT = Path(os.getenv("M1_MONITOR_HEARTBEAT", "/tmp/m1-monitor-heartbeat"))


def main() -> int:
    interval = max(5, int(os.getenv("M1_MONITOR_INTERVAL_SECONDS", "15")))
    stop = threading.Event()
    for number in (signal.SIGTERM, signal.SIGINT):
        signal.signal(number, lambda *_: stop.set())
    while not stop.is_set():
        try:
            for result in run_testnet_plans(BinanceSpotClient):
                if result.get("sold") not in (None, "0") or result["status"] != "ACTIVE":
                    print(result, flush=True)
            HEARTBEAT.touch()
            alerts.record_heartbeat()
        except Exception as exc:  # keep protecting positions on the next pass
            print(f"monitor_pass_failed {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)
        try:  # alerts go out even when a monitoring pass failed
            alerts.dispatch()
        except Exception as exc:
            print(f"alert_dispatch_failed {type(exc).__name__}", file=sys.stderr, flush=True)
        stop.wait(interval)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
