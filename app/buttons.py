#!/usr/bin/env python3
"""Watches the front-panel buttons of a SANE scanner and runs action.sh for each press.

Most scanners report a button only while it is held down, so the device stays open and its
button "sensors" are polled every POLL seconds. The scanner can be shared with a web UI
(e.g. scanservjs) through saned: on a SANE connection saned-wrap.sh sends SIGUSR1, this daemon
closes the device and writes /run/scanner-released, then reopens it on SIGUSR2.

Environment:
  SANE_DEVICE_PREFIX  device name prefix to use (default: first device found, e.g. "genesys:")
  BUTTONS             comma-separated SANE button option names (default "scan,file,email,copy")
  POLL_SECONDS        polling interval (default 0.15)
  WATCHDOG_SECONDS    exit (so the container restarts) if a SANE call hangs this long (default 120, 0 = off)

A SANE call can block forever when the scanner drops off the USB bus and comes back with a new
address (seen with genesys after a USB reset). The watchdog thread then ends the process: the
container restart policy starts it again with a fresh libusb/SANE state.
"""

import os
import signal
import subprocess
import sys
import threading
import time

BUTTONS = tuple(b.strip() for b in os.environ.get("BUTTONS", "scan,file,email,copy").split(",") if b.strip())
POLL = float(os.environ.get("POLL_SECONDS") or 0.15)
DEVICE_PREFIX = os.environ.get("SANE_DEVICE_PREFIX", "")
PID_FILE = "/run/scanner-buttons.pid"
RELEASED_FLAG = "/run/scanner-released"
ACTION = os.environ.get("ACTION_SCRIPT", "/app/action.sh")
WATCHDOG = float(os.environ.get("WATCHDOG_SECONDS") or 120)

released = False
heartbeat: float | None = time.monotonic()  # None while action.sh runs (a scan can take long)


def log(msg: str) -> None:
    print(time.strftime("%Y-%m-%d %H:%M:%S"), msg, flush=True)


def newly_pressed(last: dict, current: dict) -> list:
    """Buttons that are down now and were up at the previous poll (one action per press)."""
    return [b for b in current if current[b] and not last.get(b)]


def pick_device(devices: list, prefix: str = "") -> str | None:
    names = [d[0] for d in devices]
    matching = [n for n in names if n.startswith(prefix)] if prefix else names
    return matching[0] if matching else None


def stalled(beat: float | None, now: float, limit: float) -> bool:
    """True when the main loop has not ticked for `limit` seconds (None = paused, limit 0 = off)."""
    return limit > 0 and beat is not None and now - beat > limit


def _watchdog() -> None:
    while True:
        time.sleep(5)
        if stalled(heartbeat, time.monotonic(), WATCHDOG):
            log(f"main loop stuck for more than {WATCHDOG:.0f}s (scanner hung?), exiting to restart")
            os._exit(1)


def _on_release(*_):
    global released
    released = True


def _on_resume(*_):
    global released
    released = False


def main() -> int:
    import sane  # python3-sane, only available in the image

    signal.signal(signal.SIGUSR1, _on_release)
    signal.signal(signal.SIGUSR2, _on_resume)
    with open(PID_FILE, "w") as f:
        f.write(str(os.getpid()))
    global heartbeat
    threading.Thread(target=_watchdog, daemon=True).start()
    sane.init()
    dev = name = None
    missing_logged = False
    last = dict.fromkeys(BUTTONS, 0)
    while True:
        heartbeat = time.monotonic()
        if released:
            if dev:
                dev.close()
                dev = None
                open(RELEASED_FLAG, "w").close()
                log("scanner handed over to saned")
            time.sleep(0.2)
            continue
        if os.path.exists(RELEASED_FLAG):
            os.remove(RELEASED_FLAG)
        if dev is None:
            try:
                sane.exit()
                sane.init()
                name = pick_device(sane.get_devices(), DEVICE_PREFIX)
                if not name:
                    if not missing_logged:
                        log("scanner not found, waiting for it (in Docker, /dev/bus/usb must be a bind mount)")
                        missing_logged = True
                    time.sleep(5)
                    continue
                missing_logged = False
                dev = sane.open(name)
                missing = [b for b in BUTTONS if b not in dev.opt]
                if missing:
                    log(f"warning: {name} has no button option(s) {missing}; check BUTTONS (scanimage -A lists them)")
                log(f"watching buttons {list(BUTTONS)} on {name}")
            except Exception as e:
                log(f"cannot open the scanner ({e}), retrying")
                dev = None
                time.sleep(2)
                continue
        try:
            current = {b: dev.dev.get_option(dev.opt[b].index) for b in BUTTONS if b in dev.opt}
        except Exception as e:
            log(f"read failed ({e}), reopening")
            try:
                dev.close()
            except Exception:
                pass
            dev = None
            time.sleep(1)
            continue
        pressed = newly_pressed(last, current)
        last = current
        if pressed:
            button = pressed[0]
            log(f"button {button}")
            dev.close()  # action.sh needs the scanner for scanimage
            dev = None
            heartbeat = None
            subprocess.run([ACTION], env=dict(os.environ, SCANBD_ACTION=button, SCANBD_DEVICE=name))
            heartbeat = time.monotonic()
            last = dict.fromkeys(BUTTONS, 0)
            continue
        time.sleep(POLL)


if __name__ == "__main__":
    sys.exit(main())
