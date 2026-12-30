from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import base64
import datetime
import json

from dotfiles_tools.gauzy_waybar import Display, Snapshot, active_token, disagrees, format_duration, render, server_time, today_seconds


def tracking(**overrides) -> Snapshot:
    fields = dict(app_running=True, signed_in=True, local_started=True, server_running=True, today_seconds=9794)
    fields.update(overrides)
    return Snapshot(**fields)


class RenderTest(unittest.TestCase):
    def test_tracking_counts_local_seconds(self) -> None:
        out = render(tracking(today_seconds=10798), 3)
        self.assertEqual(out["class"], ["tracking", "bg-dark"])
        self.assertTrue(out["text"].endswith(" 3:00:01"))
        self.assertIn("Tracking", out["tooltip"])
        self.assertIn("open Gauzy", out["tooltip"])

    def test_stopped_does_not_count(self) -> None:
        out = render(tracking(local_started=False, server_running=False), 30)
        self.assertEqual(out["class"], ["stopped", "bg-dark"])
        self.assertTrue(out["text"].endswith(" 2:43:14"))

    def test_hidden_when_gauzy_is_not_running(self) -> None:
        self.assertEqual(render(Snapshot(app_running=False))["text"], "")

    def test_signed_out_and_errors_are_shown(self) -> None:
        self.assertIn("sign in", render(Snapshot(app_running=True))["text"])
        out = render(tracking(error="server unreachable (timed out)"))
        self.assertIn("error", out["class"])
        self.assertIn("unreachable", out["tooltip"])

    def test_stuck_start_is_flagged(self) -> None:
        snap = tracking(server_running=False)
        self.assertTrue(disagrees(snap))
        out = render(snap, stuck=True)
        self.assertIn("stuck", out["class"])
        self.assertIn("Stop and start", out["tooltip"])

    def test_agreement_and_errors_are_not_disagreement(self) -> None:
        self.assertFalse(disagrees(tracking()))
        self.assertFalse(disagrees(tracking(server_running=False, error="server error 500")))

    def test_tone_class_follows_the_wallpaper(self) -> None:
        self.assertEqual(render(tracking(), tone="light")["class"], ["tracking", "bg-light"])

    def test_durations(self) -> None:
        self.assertEqual(format_duration(9794), "2:43:14")
        self.assertEqual(format_duration(36005), "10:00:05")
        self.assertEqual(format_duration(-5), "0:00:00")


TZ = datetime.timezone(datetime.timedelta(hours=6))
DAY = datetime.datetime(2026, 1, 5, 0, 0, tzinfo=TZ)


class TodayTotalTest(unittest.TestCase):
    def test_running_log_counts_up_to_now(self) -> None:
        now = DAY.replace(hour=20, minute=7)
        status = {"running": True, "lastLog": {"isRunning": True, "startedAt": "2026-01-05T13:54:00Z", "stoppedAt": "2026-01-05T14:02:00Z"}}
        # 8 synced minutes of the running log are inside `logged`; it really runs 13 minutes.
        self.assertEqual(today_seconds(3600 + 480, status, DAY, now), 3600 + 13 * 60)

    def test_stopped_timer_uses_the_logged_total(self) -> None:
        status = {"running": False, "lastLog": {"isRunning": False, "startedAt": "2026-01-05T13:54:00Z", "stoppedAt": "2026-01-05T14:02:00Z"}}
        self.assertEqual(today_seconds(4000, status, DAY, DAY.replace(hour=21)), 4000)

    def test_log_started_before_midnight_counts_from_midnight(self) -> None:
        now = DAY.replace(hour=0, minute=30)
        status = {"running": True, "lastLog": {"isRunning": True, "startedAt": "2026-01-04T17:00:00Z", "stoppedAt": "2026-01-04T18:20:00Z"}}
        self.assertEqual(today_seconds(20 * 60, status, DAY, now), 30 * 60)

    def test_server_time_is_utc(self) -> None:
        self.assertEqual(server_time(DAY.isoformat()), "2026-01-04 18:00:00")


def fake_jwt(exp: int, iat: int = 0) -> str:
    header = base64.urlsafe_b64encode(b'{"alg":"HS256"}').rstrip(b"=").decode("ascii")
    payload = base64.urlsafe_b64encode(json.dumps({"exp": exp, "iat": iat}).encode()).rstrip(b"=").decode("ascii")
    return f"{header}.{payload}.sig"


class TokenTest(unittest.TestCase):
    def test_prefers_newer_token_from_window_state(self) -> None:
        stale = fake_jwt(exp=1000, iat=100)
        fresh = fake_jwt(exp=2000, iat=1100)
        config = {"auth": {"token": stale}}
        window_state = {"_gauzyStore": {"persist": {"token": fresh}}}
        self.assertEqual(active_token(config, window_state), fresh)

    def test_keeps_config_token_when_newer_than_window_state(self) -> None:
        older = fake_jwt(exp=1000, iat=100)
        newer = fake_jwt(exp=3000, iat=2000)
        config = {"auth": {"token": newer}}
        window_state = {"_gauzyStore": {"persist": {"token": older}}}
        self.assertEqual(active_token(config, window_state), newer)

    def test_falls_back_to_config_token_without_window_state(self) -> None:
        tok = fake_jwt(exp=1000, iat=100)
        self.assertEqual(active_token({"auth": {"token": tok}}, None), tok)

    def test_uses_window_state_token_when_config_token_missing(self) -> None:
        tok = fake_jwt(exp=2000, iat=1000)
        self.assertEqual(active_token({}, {"_gauzyStore": {"persist": {"token": tok}}}), tok)


class DisplayTest(unittest.TestCase):
    def shown(self, display: Display, now: float) -> str:
        snap, extra = display.view(now)
        out = render(snap, extra)
        return out["class"][0] + " " + out["text"].split()[-1]

    def test_click_shows_at_once_and_keeps_counting_smoothly(self) -> None:
        display = Display(0)
        display.synced(tracking(local_started=False, server_running=False, today_seconds=100), 0)
        self.assertEqual(self.shown(display, 5), "stopped 0:01:40")
        display.click(True, 5)
        self.assertEqual(self.shown(display, 5), "tracking 0:01:40")
        self.assertEqual(self.shown(display, 8), "tracking 0:01:43")
        # The server has not seen the start yet; the count carries on from the shown time.
        display.synced(tracking(local_started=True, server_running=False, today_seconds=100), 8)
        self.assertEqual(self.shown(display, 9), "tracking 0:01:41")

    def test_unconfirmed_click_gives_way_to_gauzy(self) -> None:
        display = Display(0)
        display.synced(tracking(local_started=False, server_running=False, today_seconds=100), 0)
        display.click(True, 1)
        self.assertEqual(self.shown(display, 2)[:8], "tracking")
        self.assertEqual(self.shown(display, 12), "stopped 0:01:51")  # Gauzy never started: frozen

    def test_stop_freezes_until_the_server_catches_up(self) -> None:
        display = Display(0)
        display.synced(tracking(today_seconds=1000), 0)
        display.local(tracking(today_seconds=1000, local_started=False), 10)  # Gauzy stopped
        self.assertEqual(self.shown(display, 10), "stopped 0:16:50")
        # Server still running with a stale total (last update minutes ago): not shown.
        display.synced(tracking(local_started=False, server_running=True, today_seconds=700), 12)
        self.assertEqual(self.shown(display, 20), "stopped 0:16:50")
        display.synced(tracking(local_started=False, server_running=False, today_seconds=1008), 25)
        self.assertEqual(self.shown(display, 30), "stopped 0:16:48")

    def test_follows_gauzy_not_the_lagging_server(self) -> None:
        out = render(tracking(server_running=False), 0)
        self.assertEqual(out["class"][0], "tracking")


if __name__ == "__main__":
    unittest.main()

