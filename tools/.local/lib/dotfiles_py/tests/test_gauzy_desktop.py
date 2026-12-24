from __future__ import annotations

import json
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from dotfiles_tools import gauzy_desktop
from dotfiles_tools.cli import ToolError

GRAB = b"grabFrame(stream) { /* ~1 KB of code */ " + b"x" * 900 + b" "


def fake_appimage(folder: Path, name: str, asar: bytes, *, fail: bool = False) -> Path:
    """A shell script that unpacks like an AppImage: --appimage-extract writes squashfs-root/."""
    payload = folder / f"{name}.payload"
    payload.write_bytes(asar)
    script = folder / name
    body = "exit 3" if fail else (
        "mkdir -p squashfs-root/resources squashfs-root/usr/share/icons/hicolor/512x512/apps\n"
        f"cp '{payload}' squashfs-root/resources/app.asar\n"
        "printf icon > squashfs-root/usr/share/icons/hicolor/512x512/apps/gauzy-desktop-timer.png\n"
    )
    script.write_text(f'#!/bin/sh\n[ "$1" = --appimage-extract ] || exit 2\n{body}\n', encoding="utf-8")
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    return script


class GauzyDesktopTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        env = {
            "HOME": str(self.home),
            "XDG_DATA_HOME": str(self.home / "data"),
            "XDG_CONFIG_HOME": str(self.home / "config"),
            "XDG_STATE_HOME": str(self.home / "state"),
        }
        self.env = patch.dict(os.environ, env)
        self.env.start()
        os.environ.pop("GAUZY_APPIMAGE", None)
        (self.home / "Applications").mkdir()

    def tearDown(self) -> None:
        self.env.stop()
        self.tmp.cleanup()

    def test_replacement_keeps_the_byte_length(self) -> None:
        self.assertEqual(len(gauzy_desktop.PATCHED), len(gauzy_desktop.NEEDLE))
        self.assertIn(b"setTimeout(r, 50)", gauzy_desktop.PATCHED)

    def test_patch_replaces_every_grabframe_wait_in_place(self) -> None:
        asar = self.home / "app.asar"
        original = b"head" + GRAB + gauzy_desktop.NEEDLE + b"mid" + GRAB + gauzy_desktop.NEEDLE + b"tail"
        asar.write_bytes(original)
        self.assertEqual(gauzy_desktop.patch_asar(asar), 2)
        patched = asar.read_bytes()
        self.assertEqual(len(patched), len(original))
        self.assertNotIn(gauzy_desktop.NEEDLE, patched)
        self.assertEqual(gauzy_desktop.patch_asar(asar), 2)  # running it again is harmless

    def test_patch_refuses_a_target_outside_grabframe(self) -> None:
        asar = self.home / "app.asar"
        asar.write_bytes(b"x" * 5000 + gauzy_desktop.NEEDLE)
        with self.assertRaises(ToolError):
            gauzy_desktop.patch_asar(asar)
        self.assertIn(gauzy_desktop.NEEDLE, asar.read_bytes())

    def test_missing_target_patches_nothing(self) -> None:
        asar = self.home / "app.asar"
        asar.write_bytes(b"fixed upstream")
        self.assertEqual(gauzy_desktop.patch_asar(asar), 0)

    def test_newest_appimage_wins(self) -> None:
        apps = self.home / "Applications"
        for name in ("gauzy-desktop-timer-x86_64-111.9.0.AppImage", "gauzy-desktop-timer-x86_64-111.332.2_ec20.AppImage", "other.AppImage"):
            (apps / name).write_text("x")
        self.assertEqual(gauzy_desktop.find_appimage().name, "gauzy-desktop-timer-x86_64-111.332.2_ec20.AppImage")

    def test_build_unpacks_patches_and_cleans_its_scratch_folder(self) -> None:
        appimage = fake_appimage(self.home / "Applications", "gauzy-desktop-timer-x86_64-1.2.3.AppImage", GRAB + gauzy_desktop.NEEDLE)
        target = gauzy_desktop.build(appimage, log=lambda _line: None)
        self.assertEqual(target.parent, self.home / "data" / "gauzy-desktop-timer")
        self.assertTrue(target.name.startswith("1.2.3-"))
        self.assertIn(gauzy_desktop.PATCHED, (target / "resources" / "app.asar").read_bytes())
        self.assertTrue(gauzy_desktop.is_patched_build(target))
        self.assertEqual([p.name for p in target.parent.iterdir()], [target.name])  # no .building-* left
        self.assertTrue((self.home / "data" / "icons" / "hicolor" / "512x512" / "apps" / "gauzy-desktop-timer.png").is_file())
        self.assertEqual(gauzy_desktop.build(appimage, log=lambda _line: None), target)  # reused, not rebuilt

    def test_signin_patch_keeps_length_and_drops_the_refresh_token_check(self) -> None:
        self.assertEqual(len(gauzy_desktop.SIGNIN_PATCHED), len(gauzy_desktop.SIGNIN_NEEDLE))
        asar = self.home / "app.asar"
        check = b"map(({ token, refreshToken " + gauzy_desktop.SIGNIN_NEEDLE + b", distinct"
        asar.write_bytes(b"a" + check + b"b" + check + b"c")
        self.assertEqual(gauzy_desktop.patch_signin(asar), 2)
        data = asar.read_bytes()
        self.assertNotIn(b"!!refreshToken", data)
        self.assertIn(b"}) => !!token" + b" " * 18 + b"), distinct", data)
        self.assertEqual(gauzy_desktop.patch_signin(asar), 2)  # running it again is harmless

    def test_older_build_gets_new_patches_in_place(self) -> None:
        body = GRAB + gauzy_desktop.NEEDLE + b"|" + gauzy_desktop.SIGNIN_NEEDLE
        appimage = fake_appimage(self.home / "Applications", "gauzy-desktop-timer-x86_64-1.2.3.AppImage", body)
        target = gauzy_desktop.build(appimage, log=lambda _line: None)
        asar = target / "resources" / "app.asar"
        self.assertIn(gauzy_desktop.SIGNIN_PATCHED, asar.read_bytes())
        # Pretend it was built before the sign-in patch existed.
        asar.write_bytes(asar.read_bytes().replace(gauzy_desktop.SIGNIN_PATCHED, gauzy_desktop.SIGNIN_NEEDLE))
        (target / gauzy_desktop.MARKER).write_text('{"patched": 1}', encoding="utf-8")
        with patch.object(gauzy_desktop, "runs_from", return_value=True):
            gauzy_desktop.build(appimage, log=lambda _line: None)
        self.assertIn(gauzy_desktop.SIGNIN_NEEDLE, asar.read_bytes())  # never under a running Gauzy
        with patch.object(gauzy_desktop, "runs_from", return_value=False):
            self.assertEqual(gauzy_desktop.build(appimage, log=lambda _line: None), target)
        self.assertIn(gauzy_desktop.SIGNIN_PATCHED, asar.read_bytes())
        self.assertEqual(gauzy_desktop.read_marker(target)["level"], gauzy_desktop.PATCH_LEVEL)

    def test_appimagelauncher_entries_for_gauzy_are_hidden_not_deleted(self) -> None:
        apps = self.home / "data" / "applications"
        apps.mkdir(parents=True)
        gauzy = apps / "appimagekit_abc-Gauzy_Desktop_Timer.desktop"
        gauzy.write_text(
            "[Desktop Entry]\nName=Gauzy Desktop Timer\nExec=/h/Applications/gauzy-desktop-timer-x86_64-1.2.3_ab.AppImage --no-sandbox %U\n"
            "NoDisplay=false\n\n[Desktop Action Remove]\nExec=/usr/bin/ail-cli unintegrate x\n",
            encoding="utf-8",
        )
        other = apps / "appimagekit_def-Other.desktop"
        other.write_text("[Desktop Entry]\nName=Other\nExec=/h/Applications/other-1.0.AppImage\n", encoding="utf-8")
        mine = apps / "gauzy-desktop-patched.desktop"
        mine.write_text("[Desktop Entry]\nName=Gauzy Timer (patched)\nExec=gauzy-desktop\n", encoding="utf-8")
        self.assertEqual(gauzy_desktop.hide_unpatched_entries(), 1)
        text = gauzy.read_text(encoding="utf-8")
        self.assertEqual(text.splitlines()[:2], ["[Desktop Entry]", "NoDisplay=true"])
        self.assertNotIn("NoDisplay=false", text)
        self.assertIn("[Desktop Action Remove]", text)
        self.assertNotIn("NoDisplay", other.read_text(encoding="utf-8"))
        self.assertNotIn("NoDisplay", mine.read_text(encoding="utf-8"))
        self.assertEqual(gauzy_desktop.hide_unpatched_entries(), 0)  # already hidden

    def test_failed_unpack_leaves_nothing_behind(self) -> None:
        appimage = fake_appimage(self.home / "Applications", "gauzy-desktop-timer-x86_64-1.2.3.AppImage", b"", fail=True)
        with self.assertRaises(ToolError):
            gauzy_desktop.build(appimage, log=lambda _line: None)
        self.assertEqual(list((self.home / "data" / "gauzy-desktop-timer").iterdir()), [])

    def test_scratch_cleanup_refuses_other_folders(self) -> None:
        keep = self.home / "data" / "gauzy-desktop" / "1.2.3-99"
        keep.mkdir(parents=True)
        for folder in (keep, self.home, self.home / "data" / "gauzy-desktop" / f".building-x-{os.getpid() + 1}"):
            with self.assertRaises(ToolError):
                gauzy_desktop.remove_work_dir(folder)
        self.assertTrue(keep.is_dir())

    def test_signed_in_reads_the_session_from_config(self) -> None:
        config = self.home / "config" / "gauzy-desktop-timer" / "config.json"
        config.parent.mkdir(parents=True)
        self.assertFalse(gauzy_desktop.signed_in())
        config.write_text(json.dumps({"auth": {"token": "t", "isLogout": False}}))
        self.assertTrue(gauzy_desktop.signed_in())
        config.write_text(json.dumps({"auth": {"token": "t", "isLogout": True}}))
        self.assertFalse(gauzy_desktop.signed_in())

    def test_launch_pins_cwd_to_xdg_state_dir(self) -> None:
        build_dir = self.home / "data" / "gauzy-desktop-timer" / "1.2.3-99"
        expected_cwd = self.home / "state" / "gauzy-desktop-timer"
        with patch.object(gauzy_desktop.process, "background") as background:
            gauzy_desktop.launch(build_dir, "--flag")
        self.assertTrue(expected_cwd.is_dir())
        background.assert_called_once_with([build_dir / "AppRun", "--no-sandbox", "--flag"], cwd=expected_cwd)



def _prop(value):
    return {"type": "s" if isinstance(value, str) else "b", "data": value}


def _item(item_id, label, **extra):
    props = {"label": _prop(label), **{key: _prop(value) for key, value in extra.items()}}
    return {"type": "(ia{sv}av)", "data": [item_id, props, []]}


# Shaped like Gauzy's real GetLayout reply (busctl --json=short), English labels.
TRAY_LAYOUT = [3, [0, {}, [
    _item(254, "Now tracking time - 02h 52m", visible=False),
    _item(256, "Start Tracking Time"),
    _item(257, "Stop Tracking Time", enabled=False),
    _item(258, "Open Time Tracker"),
    _item(266, "Exit"),
]]]


class TrayToggleTests(unittest.TestCase):
    def test_menu_items_flattens_layout_with_defaults(self):
        items = {item["id"]: item for item in gauzy_desktop.menu_items(TRAY_LAYOUT)}
        self.assertEqual(items[256], {"id": 256, "label": "Start Tracking Time", "enabled": True, "visible": True})
        self.assertFalse(items[257]["enabled"])
        self.assertFalse(items[254]["visible"])

    def test_pick_toggle_takes_the_enabled_item(self):
        self.assertEqual(gauzy_desktop.pick_toggle(gauzy_desktop.menu_items(TRAY_LAYOUT))["id"], 256)
        tracking = [
            {"id": 256, "label": "Start Tracking Time", "enabled": False, "visible": True},
            {"id": 257, "label": "Stop Tracking Time", "enabled": True, "visible": True},
        ]
        self.assertEqual(gauzy_desktop.pick_toggle(tracking)["id"], 257)

    def test_pick_toggle_none_when_both_disabled(self):
        items = [
            {"id": 256, "label": "Start Tracking Time", "enabled": False, "visible": True},
            {"id": 257, "label": "Stop Tracking Time", "enabled": False, "visible": True},
            {"id": 258, "label": "Open Time Tracker", "enabled": True, "visible": True},
        ]
        self.assertIsNone(gauzy_desktop.pick_toggle(items))

    def test_toggle_starts_gauzy_when_not_running(self):
        with patch.object(gauzy_desktop, "gauzy_processes", return_value=[]), \
             patch.object(gauzy_desktop.notify, "notify"), \
             patch.object(gauzy_desktop, "start", return_value=0) as start, \
             patch.object(gauzy_desktop.process, "run") as run:
            self.assertEqual(gauzy_desktop.toggle_timer(), 0)
        start.assert_called_once_with(show=False)
        run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
