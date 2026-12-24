"""Hyprland startup orchestration."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

from . import notify, process
from .paths import home, xdg_cache_home


class Startup:
    def __init__(self, dry_run: bool = False) -> None:
        self.dry_run = dry_run
        self.log_dir = xdg_cache_home() / "hypr"
        self.log_file = self.log_dir / "startup.log"
        self.title = "Hyprland startup"
        self.notify_relay = Path(__file__).resolve().parents[3] / "bin" / "notify-relay"
        self.bt_autoconnect = Path(__file__).resolve().parents[3] / "bin" / "bt-autoconnect"
        self.default_wallpaper = Path(os.environ.get("DEFAULT_WALLPAPER", str(home() / "Wallpapers" / "default.png"))).expanduser()
        self.openrgb_script = Path(os.environ.get("OPENRGB_SCRIPT", str(home() / ".config/OpenRGB/scripts/wallust-colors.sh"))).expanduser()
        self.polkit_agent = Path(os.environ.get("POLKIT_AGENT", "/usr/lib/polkit-gnome/polkit-gnome-authentication-agent-1"))
        self.openwhispr_bin = Path(os.environ.get("OPENWHISPR_BIN", "/opt/openwhispr/open-whispr"))
        self.gauzy_desktop = Path(__file__).resolve().parents[3] / "bin" / "gauzy-desktop"
        self.ibus_wayland_panel = Path(os.environ.get("IBUS_WAYLAND_PANEL", "/usr/lib/ibus/ibus-ui-gtk3"))

    def setup_log(self) -> None:
        if self.dry_run:
            print(f"+ truncate {self.log_file}")
            return
        self.log_dir.mkdir(parents=True, exist_ok=True)
        self.log_file.write_text("", encoding="utf-8")

    def log(self, message: str) -> None:
        line = f"[{datetime.now():%F %T}] [INFO] {message}"
        if self.dry_run:
            print(line)
            return
        with self.log_file.open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")

    def notify(self, message: str, urgency: str = "normal") -> None:
        notify.notify(self.title, message, urgency=urgency, dry_run=self.dry_run)

    def have(self, command: str, label: str) -> bool:
        if process.command_exists(command):
            return True
        self.log(f"Skipped {label}: missing command '{command}'.")
        self.notify(f"Skipped {label}: missing command '{command}'.", "critical")
        return False

    def run_logged(self, label: str, command: list[str]) -> bool:
        if not self.have(command[0], label):
            return False
        self.log(f"Running {label}: {process.printable(command)}")
        completed = process.run(command, dry_run=self.dry_run, log_file=self.log_file)
        if completed.returncode != 0:
            self.notify(f"{label} failed. See {self.log_file}.", "critical")
            return False
        return True

    def spawn(self, label: str, process_name: str, command: list[str]) -> None:
        if not self.have(command[0], label):
            return
        if process.pgrep("-x", process_name):
            self.log(f"{label} already running; skipping.")
            return
        self.log(f"Starting {label}: {process.printable(command)}")
        process.background(command, dry_run=self.dry_run, log_file=self.log_file)

    def spawn_path(self, label: str, path: Path, *args: str) -> None:
        if not path.is_file() or not os.access(path, os.X_OK):
            self.log(f"Skipped {label}: executable not found at {path}.")
            self.notify(f"Skipped {label}: executable not found at {path}.", "critical")
            return
        if process.pgrep("-f", str(path)):
            self.log(f"{label} already running; skipping.")
            return
        command = [str(path), *args]
        self.log(f"Starting {label}: {process.printable(command)}")
        process.background(command, dry_run=self.dry_run, log_file=self.log_file)

    def start_dunst(self) -> None:
        if not self.have("dunst", "notification daemon"):
            return
        if process.pgrep("-x", "dunst"):
            return
        self.log("Starting notification daemon: dunst")
        process.background(["dunst"], dry_run=self.dry_run, log_file=self.log_file)
        if not self.dry_run:
            time.sleep(0.3)

    def set_wallpaper(self) -> None:
        if not self.have("awww-daemon", "wallpaper daemon"):
            return
        if not self.have("awww", "wallpaper"):
            return
        self.spawn("wallpaper daemon", "awww-daemon", ["awww-daemon"])
        if not self.dry_run:
            time.sleep(0.3)
        if self.default_wallpaper.is_file():
            self.run_logged("wallpaper", ["awww", "img", str(self.default_wallpaper)])
        else:
            self.notify(f"Skipped wallpaper: missing file {self.default_wallpaper}.", "critical")

    def start_ibus(self) -> None:
        if not self.have("ibus", "IBus"):
            return
        os.environ["GTK_IM_MODULE"] = "ibus"
        os.environ["QT_IM_MODULE"] = "ibus"
        os.environ["XMODIFIERS"] = "@im=ibus"

        if not self.ibus_wayland_panel.is_file() or not os.access(self.ibus_wayland_panel, os.X_OK):
            self.notify(f"Skipped IBus Wayland panel: executable not found at {self.ibus_wayland_panel}.", "critical")
            return

        if process.pgrep("-x", "ibus-ui-gtk3"):
            self.log("IBus Wayland panel already running; skipping.")
        else:
            command = [
                str(self.ibus_wayland_panel),
                "--enable-wayland-im",
                "--exec-daemon",
                "--daemon-args",
                "--xim --panel disable",
            ]
            env = os.environ.copy()
            env.pop("GTK_IM_MODULE", None)
            env.pop("QT_IM_MODULE", None)
            self.log(f"Starting IBus Wayland panel: {process.printable(command)}")
            process.background(command, env=env, dry_run=self.dry_run, log_file=self.log_file)

        for _ in range(30):
            if self.dry_run:
                print("+ ibus list-engine")
                return
            completed = process.run(["ibus", "list-engine"], capture=True)
            if completed.returncode == 0:
                self.log("IBus daemon is ready.")
                return
            time.sleep(0.1)
        self.notify(f"IBus daemon did not become ready. See {self.log_file}.", "critical")

    def sync_openrgb_theme(self) -> None:
        if not self.openrgb_script.is_file():
            self.notify(f"Skipped OpenRGB theme sync: missing script {self.openrgb_script}.")
            return
        if self.have("openrgb", "OpenRGB theme sync"):
            self.run_logged("OpenRGB theme sync", ["bash", str(self.openrgb_script)])

    def move_window_later(
        self,
        label: str,
        workspace: str,
        delay: float,
        selectors: list[str],
        *,
        timeout: float = 6,
        interval: float = 0.25,
        ready: list[str] | None = None,
        skip_title: str = "",
    ) -> None:
        """Move a window once it appears. With `ready`, only after that command exits 0,
        so a sign-in or update dialog is never hidden on a special workspace.

        Selectors are `class:REGEX` or `title:REGEX`, matched against `hyprctl clients`;
        titles matching `skip_title` (splash screens) are ignored. A move only counts once
        the window is seen on `workspace`: `hyprctl eval` says ok even when nothing matched."""
        if not self.have("hyprctl", f"{label} window move"):
            return
        code = r"""
import json
import re
import subprocess
import sys
import time
from pathlib import Path

label, workspace, delay, timeout, interval, log_file, ready_json, skip_title, *selectors = sys.argv[1:]
ready = json.loads(ready_json)
skip = re.compile(skip_title) if skip_title else None
rules = [(s.split(":", 1)[0], re.compile(s.split(":", 1)[1])) for s in selectors]


def log(line):
    with Path(log_file).open("a", encoding="utf-8") as handle:
        handle.write(line + "\n")


def clients():
    try:
        out = subprocess.run(["hyprctl", "clients", "-j"], capture_output=True, text=True, timeout=5).stdout
        return json.loads(out or "[]")
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return []


def matches(client):
    if skip and skip.search(client.get("title", "")):
        return False
    return any(rule.search(client.get(key, "")) for key, rule in rules)


time.sleep(float(delay))
deadline = time.monotonic() + float(timeout)
while time.monotonic() <= deadline:
    if ready:
        try:
            is_ready = subprocess.run(ready, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10).returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            is_ready = False
        if not is_ready:
            time.sleep(max(float(interval), 2.0))
            continue
    found = [c for c in clients() if matches(c)]
    pending = [c for c in found if c.get("workspace", {}).get("name") != workspace]
    for client in pending:
        window = "address:" + client["address"]
        code = (
            "hl.dispatch(hl.dsp.window.move({ "
            f"workspace = {json.dumps(workspace)}, follow = false, window = {json.dumps(window)} "
            "}))"
        )
        subprocess.run(["hyprctl", "eval", code], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if found and not pending:
        log(f"Moved {label} window to {workspace}.")
        sys.exit(0)
    time.sleep(float(interval))
reason = "not ready (left visible)" if ready else "no window appeared (started hidden?)"
log(f"Did not move {label} window: {reason}.")
"""
        command = [
            sys.executable,
            "-c",
            code,
            label,
            workspace,
            str(delay),
            str(timeout),
            str(interval),
            str(self.log_file),
            json.dumps(ready),
            skip_title,
            *selectors,
        ]
        process.background(command, dry_run=self.dry_run)

    def run(self) -> int:
        self.setup_log()
        self.start_dunst()
        self.spawn_path("queued notifications", self.notify_relay, "--wait", "10")
        self.spawn_path("polkit authentication agent", self.polkit_agent)
        self.set_wallpaper()
        self.spawn("NetworkManager applet", "nm-applet", ["nm-applet", "--indicator"])
        self.spawn("Waybar", "waybar", ["waybar"])
        if not self.dry_run:
            time.sleep(1)
        self.spawn("NetBird tray", "netbird-ui", ["netbird-ui"])
        # Earbuds pick where to connect and BlueZ never initiates, so the PC asks.
        self.spawn_path("Bluetooth auto-connect", self.bt_autoconnect)
        self.start_ibus()
        self.sync_openrgb_theme()
        self.spawn("Slack", "slack", ["slack", "-u"])
        # Both start in the tray. If a window shows up anyway (tray disabled in the
        # app's settings), it is parked; Discord's updater splash is not the main window.
        self.spawn("Discord", "Discord", ["discord", "--start-minimized"])
        self.move_window_later(
            "Discord",
            "special:magic",
            1,
            ["class:^(discord|discordcanary|discordptb)$"],
            timeout=45,
            skip_title="(?i)updater",
        )
        self.spawn("LocalSend", "localsend", ["localsend", "--hidden"])
        self.move_window_later(
            "LocalSend",
            "special:magic",
            1,
            ["class:^(org\\.localsend\\.localsend_app|localsend_app|localsend)$"],
            timeout=20,
        )
        self.spawn_path("OpenWhispr", self.openwhispr_bin, "--no-sandbox")
        # The Gauzy Timer App runs through gauzy-desktop, which patches its screenshot bug
        # (and builds the patched copy first after an update, which takes a while). It has
        # no start-minimized flag; park its timer window like Discord. The tray icon, the
        # always-on widget (untitled, so skipped) and the Waybar timer stay available.
        self.spawn_path("Gauzy", self.gauzy_desktop, "start")
        self.move_window_later(
            "Gauzy",
            "special:magic",
            3,
            ["class:^(gauzy-desktop-timer)$"],
            timeout=180,
            skip_title="^$",
            # Signed out, its only window is the sign-in screen: keep that visible.
            ready=[str(self.gauzy_desktop), "signed-in"],
        )
        return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="hypr-startup", description="Start optional Hyprland desktop services.")
    parser.add_argument("--dry-run", action="store_true", help="print intended actions without starting services")
    args = parser.parse_args(argv)
    return Startup(dry_run=args.dry_run).run()
