"""Waybar module for the Gauzy timer.

Gauzy has no CLI, so this asks the Gauzy server for today's tracked time and whether
a timer is running (`/api/timesheet/timer/status`, the call the app itself makes),
using the server URL and session token Gauzy keeps in
~/.config/gauzy-desktop-timer/config.json. The token is only sent to that server.

  gauzy-waybar watch      run continuously: one JSON line per second while tracking
  gauzy-waybar            print one JSON line and exit
  gauzy-waybar toggle     start or stop the timer (left-click)
  gauzy-waybar open       show Gauzy (middle-click)
  gauzy-waybar dashboard  open the Gauzy web dashboard (right-click)

`toggle` clicks Start/Stop Tracking Time in Gauzy's own tray menu over D-Bus, so the
desktop app starts the timer with screenshots and activity. It never uses the server
API for that: a timer started there would have neither.

`watch` resyncs every RESYNC_SECONDS and soon after Gauzy writes config.json (it
does when the timer starts or stops), counting seconds locally in between. It warns
when Gauzy and the server disagree about the timer for STUCK_SECONDS: Gauzy
sometimes shows a started timer that never reached the server. The module is
hidden while Gauzy is not running.
"""

from __future__ import annotations

import argparse
import base64
import datetime
import json
import os
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, replace
from pathlib import Path

from . import bar_tone, gauzy_desktop

TIMEOUT = 5
RESYNC_SECONDS = 30
CONFIG_DEBOUNCE_SECONDS = 3  # Gauzy writes config.json in bursts; resync once it settles
# Gauzy tells the server about a stop ~15 s after it stops (it sends a last screenshot first).
STUCK_SECONDS = 45
TONE_SECONDS = 2
# After a click (SIGUSR1: started, SIGUSR2: stopped, from `toggle`), resync this often for this long.
FAST_RESYNC_SECONDS = 2
FAST_WINDOW_SECONDS = 20
# Show the clicked state at once, for at most this long, until Gauzy's config says the same.
EXPECT_SECONDS = 10
# Where the pill sits, as fractions of the monitor width (first in modules-right,
# measured from a screenshot). Update it if the module moves.
TONE_SPAN = (0.62, 0.72)


@dataclass
class Snapshot:
    """One read of Gauzy's state. `error` is set when the server could not be asked."""

    app_running: bool
    signed_in: bool = False
    local_started: bool = False  # Gauzy's own idea of the timer (appSetting.timerStarted)
    server_running: bool = False
    today_seconds: int = 0
    error: str = ""


def format_duration(seconds: int) -> str:
    hours, rest = divmod(max(seconds, 0), 3600)
    minutes, secs = divmod(rest, 60)
    return f"{hours}:{minutes:02d}:{secs:02d}"


def read_config() -> dict | None:
    try:
        return json.loads((gauzy_desktop.config_dir() / "config.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def read_window_state() -> dict | None:
    """Read Gauzy's persisted UI store, where TokenRefreshService writes refreshed tokens."""
    try:
        return json.loads((gauzy_desktop.config_dir() / "window-state.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def jwt_expiry(token: str) -> tuple[int, int]:
    """Return `(exp, iat)` from a JWT payload, or `(0, 0)` if it cannot be decoded."""
    parts = token.split(".")
    if len(parts) != 3:
        return (0, 0)
    try:
        padding = "=" * (-len(parts[1]) % 4)
        payload = json.loads(base64.urlsafe_b64decode(parts[1] + padding))
        if not isinstance(payload, dict):
            return (0, 0)
        return (int(payload.get("exp") or 0), int(payload.get("iat") or 0))
    except (ValueError, TypeError):
        return (0, 0)


def active_token(config: dict, window_state: dict | None = None) -> str:
    """Return the freshest access token between config.json and window-state.json.

    Gauzy writes the initial login token to config.json, but proactive refreshes
    update `_gauzyStore.persist.token` in window-state.json without updating config.json.
    """
    config_token = (config.get("auth") or {}).get("token") or ""
    state_token = (((window_state or {}).get("_gauzyStore") or {}).get("persist") or {}).get("token") or ""
    if config_token and state_token:
        return state_token if jwt_expiry(state_token) >= jwt_expiry(config_token) else config_token
    return state_token or config_token


def config_mtime() -> float:
    try:
        return (gauzy_desktop.config_dir() / "config.json").stat().st_mtime
    except OSError:
        return 0.0


def server_get(config: dict, path: str, params: dict) -> dict:
    """GET one Gauzy API path with Gauzy's own session; only ever sent to its server."""
    auth = config.get("auth") or {}
    base = ((config.get("configs") or {}).get("serverUrl") or "").rstrip("/")
    if not base.startswith("https://") and not base.startswith("http://"):
        raise ValueError("no server URL in Gauzy's config")
    query = urllib.parse.urlencode({"tenantId": auth.get("tenantId", ""), "organizationId": auth.get("organizationId", ""), **params})
    request = urllib.request.Request(
        f"{base}/api{path}?{query}",
        headers={
            "Authorization": f"Bearer {auth.get('token', '')}",
            "Tenant-Id": auth.get("tenantId", ""),
            "Organization-Id": auth.get("organizationId", ""),
        },
    )
    with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
        data = json.load(response)
    if not isinstance(data, dict):
        raise ValueError("unexpected reply from the Gauzy server")
    return data


def fetch_status(config: dict) -> dict:
    return server_get(config, "/timesheet/timer/status", {})


def server_time(text: str) -> str:
    """A local time in the form Gauzy's statistics take: UTC, 'YYYY-MM-DD HH:MM:SS'."""
    return datetime.datetime.fromisoformat(text).astimezone(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def fetch_today_total(config: dict, day_start: datetime.datetime, now: datetime.datetime) -> int:
    """Seconds logged since local midnight, as the Timer App shows them (its own call).

    The timer status total counts "today" in the organisation's timezone, which can
    start hours away from local midnight.
    """
    employee = (((config.get("auth") or {}).get("user") or {}).get("employee") or {}).get("id")
    if not employee:
        raise ValueError("no employee in Gauzy's config")
    data = server_get(
        config,
        "/timesheet/statistics/counts",
        {"employeeIds[0]": employee, "todayStart": server_time(day_start.isoformat()), "todayEnd": server_time(now.isoformat())},
    )
    return int(data.get("todayDuration") or 0)


def parse_time(text) -> datetime.datetime | None:
    try:
        return datetime.datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except ValueError:
        return None


def today_seconds(logged: int, status: dict, day_start: datetime.datetime, now: datetime.datetime) -> int:
    """`logged` counts the running log only up to the server's last update of it; count it to now."""
    last = status.get("lastLog") or {}
    started, stopped = parse_time(last.get("startedAt")), parse_time(last.get("stoppedAt"))
    if not status.get("running") or not last.get("isRunning") or started is None:
        return max(logged, 0)
    started = max(started, day_start)
    synced = max((stopped - started).total_seconds(), 0) if stopped else 0
    return max(int(logged - synced + (now - started).total_seconds()), 0)


def read_local(snap: Snapshot) -> Snapshot:
    """`snap` with Gauzy's own state re-read from its config (no server call)."""
    config = read_config() or {}
    auth = config.get("auth") or {}
    token = active_token(config, read_window_state())
    return replace(
        snap,
        signed_in=bool(token) and not auth.get("isLogout"),
        local_started=bool((config.get("appSetting") or {}).get("timerStarted")),
    )


def read_snapshot() -> Snapshot:
    if not gauzy_desktop.gauzy_processes():
        return Snapshot(app_running=False)
    config = read_config() or {}
    auth = config.get("auth") or {}
    token = active_token(config, read_window_state())
    snap = Snapshot(
        app_running=True,
        signed_in=bool(token) and not auth.get("isLogout"),
        local_started=bool((config.get("appSetting") or {}).get("timerStarted")),
    )
    if not snap.signed_in:
        return snap
    config = {**config, "auth": {**auth, "token": token}}
    try:
        data = fetch_status(config)
    except urllib.error.HTTPError as error:
        snap.error = "signed out (the server refused the session)" if error.code in (401, 403) else f"server error {error.code}"
        return snap
    except (urllib.error.URLError, OSError, ValueError) as error:
        snap.error = f"server unreachable ({getattr(error, 'reason', error)})"
        return snap
    snap.server_running = bool(data.get("running"))
    now = datetime.datetime.now().astimezone()
    day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    try:
        # While Gauzy has stopped but not yet told the server, do not count the stale running log.
        status = data if snap.local_started else {**data, "running": False}
        snap.today_seconds = today_seconds(fetch_today_total(config, day_start, now), status, day_start, now)
    except (urllib.error.URLError, OSError, ValueError, TypeError):
        # Fall back to the status total, which counts "today" in the organisation's timezone.
        try:
            snap.today_seconds = max(int(data.get("duration") or 0), 0)
        except (TypeError, ValueError):
            snap.today_seconds = 0
    return snap


def render(snap: Snapshot, extra_seconds: int = 0, tone: str = "dark", stuck: bool = False) -> dict:
    """Waybar JSON. `extra_seconds` is time counted locally since `snap` was read."""
    hint = "Left-click: start/stop · Middle-click: open Gauzy · Right-click: web dashboard"
    tone_class = f"bg-{tone}"
    if not snap.app_running:
        return {"text": "", "tooltip": "Gauzy is not running", "class": ["offline", tone_class]}
    if not snap.signed_in:
        return {"text": "󰏤 sign in", "tooltip": f"Gauzy is not signed in\n{hint}", "class": ["stopped", tone_class]}
    if snap.error:
        return {"text": "󰀦 Gauzy", "tooltip": f"Gauzy: {snap.error}\n{hint}", "class": ["stopped", "error", tone_class]}
    # Gauzy's own state shows at once; the server lags (a stop reaches it ~15 s later).
    tracking = snap.local_started
    today = format_duration(snap.today_seconds + (extra_seconds if tracking else 0))
    if stuck:
        if snap.local_started:
            problem = "Gauzy shows the timer running, but the server has no running timer,\nso nothing is recorded. Stop and start the timer in Gauzy."
        else:
            problem = "The server has a running timer, but Gauzy's timer is stopped.\nStart and stop the timer in Gauzy to settle it."
        return {"text": f"󰀦 {today}", "tooltip": f"{problem}\nToday: {today}\n{hint}", "class": ["stopped", "stuck", tone_class]}
    icon = "󱎫" if tracking else "󰏤"
    return {
        "text": f"{icon} {today}",
        "tooltip": f"{'Tracking' if tracking else 'Stopped'}\nToday: {today}\n{hint}",
        "class": ["tracking" if tracking else "stopped", tone_class],
    }


def disagrees(snap: Snapshot) -> bool:
    return snap.app_running and snap.signed_in and not snap.error and snap.local_started != snap.server_running


def emit(payload: dict) -> None:
    sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
    sys.stdout.flush()


class Display:
    """What the module shows between server reads: Gauzy's state, counted locally.

    A click's expected state shows at once, until Gauzy's config agrees (about a
    second later) or EXPECT_SECONDS pass. When the shown state flips, the shown time
    is frozen as the new base so the clock neither jumps nor runs backwards.
    """

    def __init__(self, now: float) -> None:
        self.snap = Snapshot(app_running=False)
        self.base = 0
        self.base_at = now
        self.shown_tracking = False
        self.expected: bool | None = None
        self.expected_until = float("-inf")

    def seconds(self, now: float) -> int:
        return self.base + (int(now - self.base_at) if self.shown_tracking else 0)

    def tracking(self, now: float) -> bool:
        if self.expected is not None and now < self.expected_until:
            return self.expected
        return self.snap.local_started

    def _settle(self, now: float) -> None:
        if self.expected is not None and (self.snap.local_started == self.expected or now >= self.expected_until):
            self.expected = None
        tracking = self.tracking(now)
        if tracking != self.shown_tracking:
            self.base, self.base_at, self.shown_tracking = self.seconds(now), now, tracking

    def click(self, expect: bool, now: float) -> None:
        self.expected, self.expected_until = expect, now + EXPECT_SECONDS
        self._settle(now)

    def local(self, snap: Snapshot, now: float) -> None:
        self.snap = snap
        self._settle(now)

    def synced(self, snap: Snapshot, now: float) -> None:
        stop_pending = snap.server_running and not snap.local_started and not snap.error
        self.snap = snap
        # Until Gauzy's stop reaches the server, its total only counts the running log up to
        # its last update (minutes ago): keep the frozen total instead of jumping back.
        if not stop_pending:
            self.base, self.base_at = snap.today_seconds, now
        self.shown_tracking = self.tracking(now)
        self._settle(now)

    def view(self, now: float) -> tuple[Snapshot, int]:
        """A snapshot to render (Gauzy's state, the base total) and the seconds counted since."""
        self._settle(now)
        shown = replace(self.snap, local_started=self.shown_tracking, today_seconds=self.base)
        return shown, int(now - self.base_at)


def watch() -> int:
    wake = threading.Event()
    clicks: list[bool] = []

    def on_click(expect: bool):
        def handler(*_):
            clicks.append(expect)
            wake.set()

        return handler

    signal.signal(signal.SIGUSR1, on_click(True))
    signal.signal(signal.SIGUSR2, on_click(False))
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    display = Display(time.monotonic())
    fast_until = float("-inf")
    synced_at = float("-inf")
    seen_mtime = config_mtime()
    changed_at: float | None = None
    disagree_since: float | None = None
    tone = "dark"
    toned_at = float("-inf")
    last_line = None
    while True:
        wake.clear()
        now = time.monotonic()
        while clicks:
            display.click(clicks.pop(0), now)
            fast_until = now + FAST_WINDOW_SECONDS
        mtime = config_mtime()
        if mtime != seen_mtime:
            seen_mtime, changed_at = mtime, now
            if display.snap.app_running:
                display.local(read_local(display.snap), now)  # Gauzy's own start/stop shows at once
        settled = changed_at is not None and now - changed_at >= CONFIG_DEBOUNCE_SECONDS
        fast = now < fast_until and now - synced_at >= FAST_RESYNC_SECONDS
        if settled or fast or now - synced_at >= RESYNC_SECONDS:
            changed_at = None
            snap = read_snapshot()
            synced_at = now = time.monotonic()
            display.synced(snap, now)
            if disagrees(snap):
                disagree_since = disagree_since if disagree_since is not None else now
                if now - disagree_since < STUCK_SECONDS:
                    synced_at = now - RESYNC_SECONDS + 10  # check again in 10s, not 30s
            else:
                disagree_since = None
        if now - toned_at >= TONE_SECONDS:
            tone = bar_tone.current(TONE_SPAN)
            toned_at = now
        stuck = disagree_since is not None and now - disagree_since >= STUCK_SECONDS
        shown, extra = display.view(now)
        payload = render(shown, extra, tone, stuck)
        line = json.dumps(payload, ensure_ascii=False)
        if line != last_line:
            try:
                emit(payload)
            except BrokenPipeError:
                return 0  # Waybar went away
            last_line = line
        # Wake on the next whole second of the clock, or at once on a click; poll config.json 4x a second.
        wake.wait(min(0.25, 1 - (time.monotonic() - display.base_at) % 1))


def wake_watchers(started: bool) -> None:
    """Tell running `gauzy-waybar watch` processes about a click: show `started` now, resync quickly."""
    me = os.getpid()
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit() or int(entry.name) == me:
            continue
        try:
            if entry.stat().st_uid != os.getuid():
                continue
            argv = (entry / "cmdline").read_bytes().split(b"\0")
        except OSError:
            continue
        if any(arg.endswith(b"gauzy-waybar") for arg in argv) and b"watch" in argv:
            try:
                os.kill(int(entry.name), signal.SIGUSR1 if started else signal.SIGUSR2)
            except OSError:
                pass


def open_dashboard() -> int:
    base = (((read_config() or {}).get("configs") or {}).get("serverUrl") or "").rstrip("/")
    if not base.startswith(("https://", "http://")):
        return 1
    subprocess.Popen(["xdg-open", base], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="gauzy-waybar", description="Show the Gauzy timer in Waybar.")
    parser.add_argument("action", nargs="?", choices=("status", "watch", "toggle", "open", "dashboard"), default="status")
    args = parser.parse_args(argv)
    if args.action == "watch":
        return watch()
    if args.action == "toggle":
        result = gauzy_desktop.toggle_timer(on_click=wake_watchers)
        return result
    if args.action == "open":
        return gauzy_desktop.start(show=True)
    if args.action == "dashboard":
        return open_dashboard()
    emit(render(read_snapshot(), tone=bar_tone.current(TONE_SPAN)))
    return 0
