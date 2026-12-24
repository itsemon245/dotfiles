"""Run the Gauzy Timer App (Gauzy Desktop Timer) with its Linux bugs patched.

Gauzy takes screenshots in its hidden timer window. After the video loads, its
`grabFrame` waits for one `requestAnimationFrame` tick before drawing, but a hidden
window never gets animation frames, so every capture times out ("video metadata
never loaded"). This unpacks the AppImage once per version, swaps that one wait
for a 50 ms timer (same byte length, so the archive is edited in place), and runs
the unpacked copy. Running from a real folder also fixes Gauzy's self-restart, which
fails from an AppImage because its program file lives in a temporary mount.

  gauzy-desktop            show Gauzy, starting it first if it is not running
  gauzy-desktop start      start Gauzy if it is not running (login autostart)
  gauzy-desktop build      only unpack and patch the newest AppImage
  gauzy-desktop status     print which AppImage, build and process are in use
  gauzy-desktop signed-in  exit 0 when Gauzy is signed in (config has a session)
  gauzy-desktop toggle     start or stop the timer through Gauzy's tray menu (D-Bus)

The AppImage is the newest `gauzy-desktop-timer-*.AppImage` in ~/Applications, or
$GAUZY_APPIMAGE. Builds live in $XDG_DATA_HOME/gauzy-desktop-timer/<version>-<size>/;
old builds are never deleted automatically.
"""

from __future__ import annotations

import argparse
import json
import mmap
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

from . import notify, process
from .cli import ToolError
from .paths import home, xdg_config_home, xdg_data_home, xdg_state_home

# The wait inside grabFrame, and its same-length replacement.
NEEDLE = b"yield new Promise(r => requestAnimationFrame(r));"
_PATCH_HEAD = b"yield new Promise(r => setTimeout(r, 50)"
PATCHED = _PATCH_HEAD + b" " * (len(NEEDLE) - len(_PATCH_HEAD) - 2) + b");"
# Every NEEDLE we patch must sit inside grabFrame: its start is ~1 KB before.
CONTEXT = b"grabFrame(stream) {"
CONTEXT_WINDOW = 4096
# Gauzy counts a session as signed in only with a refresh token, and a Google sign-in on
# some servers leaves none, so every start logged out. The access token alone counts here;
# Gauzy still sends you to sign in once the server refuses it (a day after sign-in).
SIGNIN_NEEDLE = b"}) => !!token && !!refreshToken)"
SIGNIN_PATCHED = b"}) => !!token" + b" " * (len(SIGNIN_NEEDLE) - len(b"}) => !!token") - 1) + b")"
# Bump when a patch is added: existing builds get the new patches applied in place.
PATCH_LEVEL = 2
# The Timer App: its program, window class, icon and AppImage names all use APP.
APP = "gauzy-desktop-timer"
MARKER = ".gauzy-desktop.json"
WINDOW_CLASS = APP
VERSION_RE = re.compile(r"gauzy-desktop-timer-(?:x86_64-)?(\d+(?:\.\d+)+)")
# A second instance hands links to the running one, which focuses its window.
OPEN_LINK = "gauzy-timer://open"
# Gauzy's tray menu, published over D-Bus. Its labels are translated: these are the English ones.
MENU_PATH = "/com/canonical/dbusmenu"
MENU_IFACE = "com.canonical.dbusmenu"
TOGGLE_LABELS = ("Start Tracking Time", "Stop Tracking Time")


def data_dir() -> Path:
    return xdg_data_home() / APP


def config_dir() -> Path:
    return xdg_config_home() / APP


def state_dir() -> Path:
    return xdg_state_home() / APP


def version_of(path: Path) -> tuple[int, ...] | None:
    match = VERSION_RE.search(path.name)
    return tuple(int(part) for part in match.group(1).split(".")) if match else None


def find_appimage() -> Path:
    override = os.environ.get("GAUZY_APPIMAGE")
    if override:
        path = Path(override).expanduser()
        if not path.is_file():
            raise ToolError(f"GAUZY_APPIMAGE does not exist: {path}")
        return path
    folder = home() / "Applications"
    candidates = [p for p in folder.glob(f"{APP}-*.AppImage") if p.is_file() and version_of(p)]
    if not candidates:
        raise ToolError(f"no {APP}-*.AppImage in {folder}; download one from github.com/ever-co/gauzy-desktop-timer/releases")
    return max(candidates, key=lambda p: (version_of(p), p.stat().st_mtime))


def build_dir_for(appimage: Path) -> Path:
    version = ".".join(map(str, version_of(appimage) or (0,)))
    return data_dir() / f"{version}-{appimage.stat().st_size}"


def patch_asar(asar: Path) -> int:
    """Patch every grabFrame wait in place. Returns how many are patched now (0 = target not found)."""
    with asar.open("r+b") as handle, mmap.mmap(handle.fileno(), 0) as data:
        offsets = []
        start = data.find(NEEDLE)
        while start != -1:
            if data.rfind(CONTEXT, max(0, start - CONTEXT_WINDOW), start) == -1:
                raise ToolError(f"unexpected copy of the patch target at byte {start} of {asar}; not patching")
            offsets.append(start)
            start = data.find(NEEDLE, start + 1)
        for offset in offsets:
            data[offset:offset + len(NEEDLE)] = PATCHED
        data.flush()
        already = 0
        start = data.find(PATCHED)
        while start != -1:
            already += 1
            start = data.find(PATCHED, start + 1)
        return already


def patch_signin(asar: Path) -> int:
    """Make the access token alone count as signed in. Returns how many checks are patched now."""
    with asar.open("r+b") as handle, mmap.mmap(handle.fileno(), 0) as data:
        start = data.find(SIGNIN_NEEDLE)
        while start != -1:
            data[start:start + len(SIGNIN_NEEDLE)] = SIGNIN_PATCHED
            start = data.find(SIGNIN_NEEDLE, start + 1)
        data.flush()
        count, start = 0, data.find(SIGNIN_PATCHED)
        while start != -1:
            count += 1
            start = data.find(SIGNIN_PATCHED, start + 1)
        return count


def apply_patches(folder: Path, appimage: Path) -> dict:
    """Patch `folder`'s app.asar and write its marker. Returns the marker."""
    asar = folder / "resources" / "app.asar"
    marker = {
        "appimage": str(appimage),
        "size": appimage.stat().st_size,
        "patched": patch_asar(asar),
        "signin": patch_signin(asar),
        "level": PATCH_LEVEL,
    }
    (folder / MARKER).write_text(json.dumps(marker, indent=1) + "\n", encoding="utf-8")
    return marker


def runs_from(folder: Path) -> bool:
    root = folder.resolve()
    return any(Path(program).resolve().parent == root for _, program in gauzy_processes())


def read_marker(build: Path) -> dict | None:
    try:
        return json.loads((build / MARKER).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def build(appimage: Path, *, log=print) -> Path:
    """Unpack and patch `appimage` unless its build exists. Returns the build folder."""
    target = build_dir_for(appimage)
    marker = read_marker(target)
    if marker is not None:
        # An older build gets the newer patches in place, but never under a running Gauzy.
        if marker.get("level", 1) < PATCH_LEVEL and not runs_from(target):
            apply_patches(target, appimage)
            log(f"Updated the patches in {target}.")
        return target
    if target.exists():
        raise ToolError(f"{target} exists but has no {MARKER} (an interrupted build?); remove it and run again")
    root = data_dir()
    root.mkdir(parents=True, exist_ok=True)
    work = root / f".building-{target.name}-{os.getpid()}"
    work.mkdir()
    try:
        log(f"Unpacking {appimage.name} (about 600 MB)...")
        env = dict(os.environ, APPIMAGELAUNCHER_DISABLE="1")
        completed = subprocess.run(
            [str(appimage), "--appimage-extract"], cwd=work, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True
        )
        unpacked = work / "squashfs-root"
        asar = unpacked / "resources" / "app.asar"
        if completed.returncode != 0 or not asar.is_file():
            raise ToolError(f"could not unpack {appimage}: {completed.stderr.strip()[-300:]}")
        apply_patches(unpacked, appimage)
        unpacked.rename(target)
    finally:
        remove_work_dir(work)
    install_icon(target)
    log(f"Built {target} ({'patched' if is_patched_build(target) else 'patch target NOT found, unpatched'}).")
    return target


def hide_unpatched_entries() -> int:
    """Hide AppImageLauncher's menu entries for the Gauzy AppImage, which run it unpatched.

    Entries are hidden (NoDisplay=true), not deleted: AppImageLauncher re-adds a missing
    entry, while a hidden one still counts as integrated. Returns how many were hidden.
    """
    hidden = 0
    for entry in sorted((xdg_data_home() / "applications").glob("appimagekit_*.desktop")):
        if entry.is_symlink() or not entry.is_file():
            continue
        try:
            text = entry.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        lines = text.splitlines()
        main_end = next((i for i, line in enumerate(lines) if i > 0 and line.startswith("[")), len(lines))
        main = lines[:main_end]
        if not main or main[0].strip() != "[Desktop Entry]":
            continue
        execs = [line.split("=", 1)[1] for line in main if line.startswith(("Exec=", "TryExec="))]
        if not any(Path(cmd.split()[0]).name.startswith(f"{APP}-") for cmd in execs if cmd.split()):
            continue
        if "NoDisplay=true" in main:
            continue
        main = [line for line in main if not line.startswith("NoDisplay=")]
        main.insert(1, "NoDisplay=true")
        temp = entry.with_name(f".{entry.name}.{os.getpid()}.tmp")
        temp.write_text("\n".join(main + lines[main_end:]) + "\n", encoding="utf-8")
        temp.replace(entry)
        hidden += 1
    return hidden


def install_icon(build_dir: Path) -> None:
    """Give the menu entry (Icon=gauzy-desktop-timer) an icon; an existing one is left alone."""
    source = build_dir / "usr" / "share" / "icons" / "hicolor" / "512x512" / "apps" / f"{APP}.png"
    icon = xdg_data_home() / "icons" / "hicolor" / "512x512" / "apps" / f"{APP}.png"
    if source.is_file() and not icon.exists():
        icon.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, icon)


def is_patched_build(build_dir: Path) -> bool:
    return bool((read_marker(build_dir) or {}).get("patched"))


def remove_work_dir(work: Path) -> None:
    """Delete this run's scratch folder, and refuse anything that is not one."""
    root = data_dir().resolve()
    resolved = work.resolve()
    if resolved.parent != root or not resolved.name.startswith(".building-") or not resolved.name.endswith(f"-{os.getpid()}"):
        raise ToolError(f"refusing to delete {resolved}: not this run's build folder under {root}")
    shutil.rmtree(resolved, ignore_errors=True)


def gauzy_processes() -> list[tuple[int, str]]:
    """(pid, program) of running Gauzy main processes, without the Chromium helpers."""
    found = []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            program = os.readlink(entry / "exe")
            # Chromium rewrites its argv into one space-joined string, so search it whole.
            cmdline = (entry / "cmdline").read_bytes()
        except OSError:
            continue
        if not program.endswith(f"/{APP}"):
            continue
        if b"--type=" in cmdline:
            continue
        found.append((int(entry.name), program))
    return found


def is_patched_program(program: str) -> bool:
    return Path(program).resolve().parent.parent == data_dir().resolve()


def hypr_json(*args: str):
    try:
        out = subprocess.run(["hyprctl", *args, "-j"], capture_output=True, text=True, timeout=5).stdout
        return json.loads(out or "null")
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return None


def main_window() -> dict | None:
    """Gauzy's largest titled window (the untitled one is its small always-on widget)."""
    windows = [c for c in hypr_json("clients") or [] if c.get("class") == WINDOW_CLASS and c.get("title")]
    return max(windows, key=lambda c: c["size"][0] * c["size"][1], default=None)


def show_window(window: dict) -> None:
    address = json.dumps("address:" + window["address"])
    active = (hypr_json("activeworkspace") or {}).get("name")
    if active and window.get("workspace", {}).get("name") != active:
        process.run(["hyprctl", "eval", f"hl.dispatch(hl.dsp.window.move({{ workspace = {json.dumps(active)}, follow = false, window = {address} }}))"], capture=True)
    process.run(["hyprctl", "eval", f"hl.dispatch(hl.dsp.focus({{ window = {address} }}))"], capture=True)


def launch(build_dir: Path, *args: str) -> None:
    # Output is discarded, never logged: Gauzy prints its session token to stdout.
    # It writes its own logs to ~/.config/gauzy-desktop-timer/logs/, and TypeORM
    # writes ormlogs.log into cwd, so pin cwd under XDG state.
    cwd = state_dir()
    cwd.mkdir(parents=True, exist_ok=True)
    process.background([build_dir / "AppRun", "--no-sandbox", *args], cwd=cwd)


def warn_unpatched(program: str) -> None:
    message = f"Gauzy is running unpatched ({program}), so screenshots fail. Quit it from its tray icon and run gauzy-desktop again."
    print(message, file=sys.stderr)
    notify.notify("Gauzy", message, urgency="critical")


def start(*, show: bool) -> int:
    hide_unpatched_entries()
    running = gauzy_processes()
    if running:
        if not any(is_patched_program(program) for _, program in running):
            warn_unpatched(running[0][1])
        if show:
            window = main_window()
            if window:
                show_window(window)
            else:
                # A second instance hands this link to the running one, which then
                # focuses its main window; unknown links are ignored, and passing one
                # skips Gauzy's "already running" dialog.
                launch(build(find_appimage()), OPEN_LINK)
        return 0
    target = build(find_appimage(), log=lambda line: notify.notify("Gauzy", line))
    if not is_patched_build(target):
        notify.notify("Gauzy", "Screenshot patch target not found in this Gauzy version; starting it unpatched.", urgency="critical")
    launch(target)
    return 0


def tray_service(pid: int) -> str | None:
    """The D-Bus name of the tray icon (StatusNotifierItem) Gauzy's process `pid` publishes."""
    prefix = f"org.freedesktop.StatusNotifierItem-{pid}-"
    result = process.run(["busctl", "--user", "--no-pager", "--no-legend", "list"], capture=True, quiet=True)
    for line in result.stdout.splitlines():
        name = line.split(maxsplit=1)[0] if line.strip() else ""
        if name.startswith(prefix):
            return name
    return None


def menu_items(layout: list) -> list[dict]:
    """Flatten a dbusmenu GetLayout reply ([revision, [id, props, children]]) into {id, label, enabled, visible}."""
    items = []

    def walk(node: list) -> None:
        item_id, props, children = node
        value = {key: prop.get("data") for key, prop in props.items()}
        items.append({
            "id": item_id,
            "label": value.get("label", ""),
            "enabled": value.get("enabled", True),
            "visible": value.get("visible", True),
        })
        for child in children:
            walk(child["data"])

    walk(layout[1])
    return items


def pick_toggle(items: list[dict]) -> dict | None:
    """The tray item that starts or stops the timer: whichever of the two Gauzy currently enables."""
    for item in items:
        if item["label"] in TOGGLE_LABELS and item["enabled"] and item["visible"]:
            return item
    return None


def toggle_timer(on_click=None) -> int:
    """Start or stop the timer by clicking Gauzy's own tray menu item over D-Bus.

    This is the same path as the tray menu, so the desktop app starts the timer with
    screenshots and activity tracking; the server API would record time without either.
    `on_click(started)` runs right after a successful click with the state it asked for.
    """
    running = gauzy_processes()
    if not running:
        notify.notify("Gauzy", "Gauzy is not running; starting it. Click again once it is signed in.")
        return start(show=False)
    if not any(is_patched_program(program) for _, program in running):
        warn_unpatched(running[0][1])
    service = next((name for name in (tray_service(pid) for pid, _ in running) if name), None)
    if service is None:
        notify.notify("Gauzy", "Gauzy's tray icon is not available yet.", urgency="critical")
        return 1
    reply = process.run(
        ["busctl", "--user", "--no-pager", "--json=short", "call", service, MENU_PATH, MENU_IFACE, "GetLayout", "iias", "--", "0", "-1", "0"],
        capture=True,
        quiet=True,
    )
    try:
        item = pick_toggle(menu_items(json.loads(reply.stdout)["data"]))
    except (ValueError, KeyError, IndexError, TypeError):
        item = None
    if item is None:
        notify.notify("Gauzy", "Gauzy cannot start or stop the timer right now (signed out, or still loading).", urgency="critical")
        return 1
    clicked = process.run(
        ["busctl", "--user", "--no-pager", "call", service, MENU_PATH, MENU_IFACE, "Event", "isvu", "--", str(item["id"]), "clicked", "s", "", "0"],
        capture=True,
        quiet=True,
    )
    if clicked.returncode != 0:
        return 1
    if on_click is not None:
        on_click(item["label"] == TOGGLE_LABELS[0])
    return 0


def signed_in() -> bool:
    try:
        auth = json.loads((config_dir() / "config.json").read_text(encoding="utf-8")).get("auth") or {}
    except (OSError, ValueError):
        return False
    return bool(auth.get("token")) and not auth.get("isLogout")


def status() -> int:
    try:
        appimage = find_appimage()
        target = build_dir_for(appimage)
        marker = read_marker(target)
        if marker is None:
            state = "missing"
        else:
            state = "patched" if is_patched_build(target) else "unpatched"
            state += f", sign-in check {'patched' if marker.get('signin') else 'not patched'}"
        print(f"AppImage:  {appimage}")
        print(f"Build:     {target} ({state})")
    except ToolError as error:
        print(f"AppImage:  {error}")
    others = sorted(p.name for p in data_dir().glob("*") if p.is_dir() and not p.name.startswith("."))
    print(f"Builds:    {', '.join(others) or 'none'} (in {data_dir()})")
    for pid, program in gauzy_processes():
        print(f"Running:   pid {pid} {program} ({'patched' if is_patched_program(program) else 'UNPATCHED'})")
    print(f"Signed in: {'yes' if signed_in() else 'no'}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="gauzy-desktop", description="Run the Gauzy Timer App with its Linux bugs patched.")
    parser.add_argument("action", nargs="?", choices=("open", "start", "build", "status", "signed-in", "toggle"), default="open")
    args = parser.parse_args(argv)
    if args.action == "build":
        build(find_appimage())
        hide_unpatched_entries()
        return 0
    if args.action == "status":
        return status()
    if args.action == "signed-in":
        return 0 if signed_in() else 1
    if args.action == "toggle":
        return toggle_timer()
    return start(show=args.action == "open")
