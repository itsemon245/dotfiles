"""Tests for `warpgate-ssh passwd`.

No real server or real sudo is ever reached. Every "server" is a temp directory with a JSON
state file, and the ssh call is replaced by running the exact remote command string locally
with fake sudo, id, uname, getent and chpasswd first on PATH. So the real remote shell script
runs end to end, under bash and zsh in sh mode. All names are made up (this repo is public).
"""

from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from dotfiles_tools import warpgate_passwd, warpgate_ssh
from dotfiles_tools.cli import ToolError

REAL_HOME = Path(os.path.realpath(Path.home()))

CONFIG = """
[gateway]
host = "gate.example.com"
port = 2222
user = "alice"
identity_file = "~/.ssh/gate_key"

[projects]
acme = { name = "acmecorp", match = ["acme-corp"] }
shop = {}

[targets]
all = [
  "acme-corp-backend-01",
  "acme-corp-backend-02",
  "acme-corp-db-stage",
  "shop-backend-01",
]
"""

# One fake program for every command the remote script runs; it looks at its own name.
FAKE = r'''
import json, os, secrets, subprocess, sys

state_path = os.path.join(os.environ["FAKE_STATE"], "state.json")
with open(state_path) as handle:
    state = json.load(handle)

def save():
    with open(state_path, "w") as handle:
        json.dump(state, handle)

def matches(stored, password):
    return stored.startswith("$fake$") and stored.split("$", 3)[3] == password

name = os.path.basename(sys.argv[0])
args = sys.argv[1:]
state.setdefault("argv", []).append([name, *args])
save()

if name == "id":
    if args == ["-un"]:
        print(state["login"]); sys.exit(0)
    if args[:1] == ["-u"] and args[1] in state["users"]:
        print(state["users"][args[1]]); sys.exit(0)
    print(f"id: '{args[-1]}': no such user", file=sys.stderr); sys.exit(1)

if name == "uname":
    print(state["host"]); sys.exit(0)

if name == "su":
    if os.environ.get("FAKE_ROOT") != "1":
        print("su: Authentication failure", file=sys.stderr); sys.exit(1)
    if state.get("su_broken"):
        sys.exit(1)
    shell_flag, shell, user, c_flag, command = args  # su -s /bin/sh USER -c COMMAND
    env = {**os.environ, "FAKE_ROOT": "0", "FAKE_USER": user}
    sys.exit(subprocess.run(["sh", "-c", command], env=env).returncode)

if name in ("getent", "chpasswd"):
    if os.environ.get("FAKE_ROOT") != "1":
        print(f"{name}: permission denied", file=sys.stderr); sys.exit(1)
    if name == "getent":
        user = args[1]
        if args[0] != "shadow" or user not in state["shadow"]:
            sys.exit(2)
        print(f"{user}:{state['shadow'][user]}:19000:0:99999:7:::"); sys.exit(0)
    if state.get("chpasswd_fails"):
        sys.exit(1)
    for line in sys.stdin.read().splitlines():
        user, password = line.split(":", 1)
        state["shadow"][user] = password if "-e" in args else f"$fake${secrets.token_hex(4)}${password}"
        state.setdefault("changes", []).append(user)
    save(); sys.exit(0)

# sudo
k = n = S = v = False
i = 0
while i < len(args) and args[i].startswith("-"):
    if args[i] == "--":
        i += 1; break
    if args[i] == "-p":
        i += 2; continue
    for flag in args[i][1:]:
        k |= flag == "k"; n |= flag == "n"; S |= flag == "S"; v |= flag == "v"
    i += 1
command = args[i:]
if state.get("requiretty"):
    print("sudo: sorry, you must have a tty to run sudo", file=sys.stderr); sys.exit(1)
invoker = os.environ.get("FAKE_USER", state["login"])
cached = state.get("cache") == os.getppid()  # sudoers keys the cache on the parent pid without a tty
if k and not command and not v:
    state["cache"] = None; save(); sys.exit(0)
if not state.get("nopasswd") and not (cached and not k):
    if n:
        print("sudo: a password is required", file=sys.stderr); sys.exit(1)
    line = b""
    while True:  # byte by byte, like sudo, so the rest of stdin is left for the command
        byte = os.read(0, 1)
        if not byte or byte == b"\n":
            break
        line += byte
    password = line.decode()
    if not matches(state["shadow"][invoker], password) or (k and command and state.get("verify_broken")):
        state["failures"] = state.get("failures", 0) + 1; save()
        print("Sorry, try again.\nsudo: 1 incorrect password attempt", file=sys.stderr); sys.exit(1)
    if invoker != state["login"] or not state.get("sudoer", True):
        print(f"{state['login']} is not in the sudoers file.", file=sys.stderr); sys.exit(1)
    if not k:
        state["cache"] = os.getppid(); save()
if v and not command:
    sys.exit(0)
sys.exit(subprocess.run(command, env={**os.environ, "FAKE_ROOT": "1"}).returncode)
'''


def server(login: str = "alice", password: str = "old-alice-1", host: str = "web1", **extra) -> dict:
    state = {
        "login": login,
        "host": host,
        "boot": host + "-boot-id",
        "users": {login: 1000, "bob": 1001, "daemon": 2, "locked": 1002},
        "shadow": {login: f"$fake$aa${password}", "bob": "$fake$bb$bob-old-pass", "daemon": "*", "locked": "!$fake$cc$x"},
    }
    state.update(extra)
    return state


class FakeServers(unittest.TestCase):
    shell = "bash"  # what `sh` is on the fake servers; subclassed for zsh

    def setUp(self) -> None:
        shell = shutil.which(self.shell)
        if not shell:
            self.skipTest(f"{self.shell} not installed")
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(os.path.realpath(temp.name))
        self.assertFalse(self.base.is_relative_to(REAL_HOME))
        env = patch.dict(os.environ, {"HOME": str(self.base), "XDG_STATE_HOME": str(self.base / "state")})
        env.start()
        self.addCleanup(env.stop)

        config = warpgate_ssh.default_config_path()
        self.assertTrue(config.is_relative_to(self.base))
        config.parent.mkdir(parents=True)
        config.write_text(CONFIG)

        self.bin = self.base / "fakebin"
        self.bin.mkdir()
        program = self.bin / "fake.py"
        program.write_text(f"#!{sys.executable}\n{FAKE}")
        program.chmod(0o755)
        for name in ("sudo", "id", "uname", "getent", "chpasswd", "su"):
            (self.bin / name).symlink_to(program)
        (self.bin / "sh").symlink_to(shell)

        self.servers: dict[str, Path] = {}
        self.calls: list[tuple[list[str], str]] = []
        self.ssh_down: set[str] = set()

    def add(self, target: str, state: dict) -> None:
        directory = self.base / "servers" / target
        directory.mkdir(parents=True)
        (directory / "boot_id").write_text(state.pop("boot") + "\n")
        (directory / "state.json").write_text(json.dumps(state))
        self.servers[f"alice:{target}@gate.example.com"] = directory

    def state(self, target: str) -> dict:
        return json.loads((self.base / "servers" / target / "state.json").read_text())

    def run_remote(self, argv: list[str], stdin: str) -> subprocess.CompletedProcess:
        """Stands in for ssh: runs the remote command the way sshd would, with `$SHELL -c`."""
        self.calls.append((argv, stdin))
        destination, remote = argv[argv.index("--") + 1 :]
        if destination in self.ssh_down:
            return subprocess.CompletedProcess(argv, 255, "", "ssh: connect to host gate.example.com port 2222: Connection refused\n")
        directory = self.servers[destination]
        state = json.loads((directory / "state.json").read_text())
        state["cache"] = None  # sudo's login cache belongs to one ssh session
        (directory / "state.json").write_text(json.dumps(state))
        self.assertEqual(remote.count("/proc/sys/kernel/random/boot_id"), 1)
        remote = remote.replace("/proc/sys/kernel/random/boot_id", str(directory / "boot_id"))
        env = {"PATH": f"{self.bin}:{os.environ['PATH']}", "FAKE_STATE": str(directory), "LANG": "C"}
        return subprocess.run(["bash", "-c", remote], input=stdin, capture_output=True, text=True, env=env, timeout=60)

    def passwd(self, args: list[str], secrets: list[str], confirm: str = "alice", go_ahead: str = "y") -> tuple[int, str]:
        """secrets answers the password prompts in order: the new password twice (unless --check),
        then each current password the command asks for. An empty string skips a server."""
        answers = iter(secrets)
        prompts: list[str] = []
        self.secret_prompts: list[str] = []

        def ask_secret(prompt: str) -> str:
            self.secret_prompts.append(prompt)
            return next(answers)

        def ask(prompt: str) -> str:
            prompts.append(prompt)
            return go_ahead if prompt == "Go ahead? [y/N] " else confirm

        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(io.StringIO()):
            code = warpgate_passwd.main(args, run=self.run_remote, ask_secret=ask_secret, ask=ask)
        self.prompts = prompts
        return code, out.getvalue()

    def assert_no_secret_in_any_argv(self, *secrets: str) -> None:
        argvs = [argv for argv, _ in self.calls]
        for directory in self.servers.values():
            argvs += json.loads((directory / "state.json").read_text()).get("argv", [])
        for argv in argvs:
            for secret in secrets:
                self.assertFalse(any(secret in arg for arg in argv), f"{secret!r} found in {argv}")


NEW = "Universal-Pass-2026"
FIRST, SECOND, THIRD = "first-pass-1", "second-pass-2", "third-pass-3"
PROD_ACME = ["-p", "acme", "-e", "prod"]  # acme-corp-backend-01 and -02


class ChangeTests(FakeServers):
    def modes(self) -> list[str]:
        return [argv[-1].split(" wgpw ")[1].split()[0] for argv, _ in self.calls]

    def test_asks_for_a_shared_current_password_once(self) -> None:
        self.add("acme-corp-backend-01", server(password=FIRST))
        self.add("acme-corp-backend-02", server(password=FIRST, host="web2"))
        self.add("shop-backend-01", server(password=FIRST, host="shop1"))
        code, out = self.passwd(["-u", "alice", "--env", "prod"], [NEW, NEW, FIRST])
        self.assertEqual(code, 0, out)
        self.assertEqual(len(self.secret_prompts), 3)  # new, new again, current once
        self.assertIn("asked once", self.secret_prompts[2])
        self.assertEqual(out.count("changed (checked with sudo)"), 3)
        for target in ("acme-corp-backend-01", "acme-corp-backend-02", "shop-backend-01"):
            self.assertEqual(self.state(target).get("failures", 0), 0)

    def test_says_what_it_will_do_and_asks_before_anything_else(self) -> None:
        self.add("acme-corp-backend-01", server(password=FIRST, nopasswd=True))
        code, out = self.passwd(["-u", "alice", "acme-corp-backend-01"], [], go_ahead="")
        self.assertEqual(code, 1)
        self.assertIn("About to SET THE PASSWORD of user 'alice' on 1 server(s):", out)
        self.assertIn("acme-prod1  (acme-corp-backend-01)", out)
        self.assertIn("Nothing done.", out)
        self.assertEqual(self.prompts, ["Go ahead? [y/N] "])
        self.assertEqual(self.secret_prompts, [])  # no password asked
        self.assertEqual(self.calls, [])  # no server contacted, even one with passwordless sudo
        self.assertNotIn("changes", self.state("acme-corp-backend-01"))

    def test_both_confirmations_are_asked_in_order(self) -> None:
        self.add("acme-corp-backend-01", server(password=FIRST))
        code, out = self.passwd(["-u", "alice", "acme-corp-backend-01"], [NEW, NEW, FIRST])
        self.assertEqual(code, 0, out)
        self.assertEqual(self.prompts, ["Go ahead? [y/N] ", "Type the user name (alice) to change it: "])
        self.assertIn("About to SET THE PASSWORD", out)
        self.assertIn("Ready to set the password of 'alice' on 1 server(s).", out)

    def test_check_reports_which_password_works_and_changes_nothing(self) -> None:
        self.add("acme-corp-backend-01", server(password=FIRST))
        self.add("acme-corp-backend-02", server(password=SECOND, host="web2"))
        config = str(warpgate_ssh.default_config_path())
        code, out = self.passwd(["-u", "alice", *PROD_ACME, "--check", "--config", config], [FIRST, SECOND])
        self.assertEqual(code, 0, out)
        self.assertIn("ready, current password #1 works", out)
        self.assertIn("ready, current password #2 works", out)
        self.assertIn("None of your 1 password(s) worked on acme-prod2 (1 attempt(s) left)", self.secret_prompts[1])
        self.assertEqual(self.prompts, ["Go ahead? [y/N] "])
        self.assertIn("About to CHECK (change nothing)", out)
        self.assertEqual(set(self.modes()), {"check"})
        self.assertNotIn("changes", self.state("acme-corp-backend-01"))
        self.assertEqual(self.state("acme-corp-backend-02")["failures"], 1)

    def test_sets_one_password_across_servers_with_different_ones(self) -> None:
        self.add("acme-corp-backend-01", server(password=FIRST))
        self.add("acme-corp-backend-02", server(password=SECOND, host="web2"))
        self.add("shop-backend-01", server(password=NEW, host="shop1"))
        args = ["-u", "alice", "acme-corp-backend-0*", "shop-*", "--max-failures", "3"]
        code, out = self.passwd(args, [NEW, NEW, FIRST, SECOND, NEW])
        self.assertEqual(code, 0, out)
        self.assertIn("already set", out)
        self.assertEqual(out.count("changed (checked with sudo)"), 2)
        for target in ("acme-corp-backend-01", "acme-corp-backend-02"):
            state = self.state(target)
            self.assertTrue(state["shadow"]["alice"].endswith("$" + NEW))
            self.assertEqual(state["changes"], ["alice"])
        self.assertNotIn("changes", self.state("shop-backend-01"))
        self.assert_no_secret_in_any_argv(FIRST, SECOND, NEW)

    def test_the_password_that_last_worked_in_the_project_goes_first(self) -> None:
        passwords = warpgate_passwd.Passwords(lambda _: "")
        passwords.known = ["a-pass", "b-pass", "c-pass"]
        passwords.worked("b-pass", "acme")
        passwords.worked("c-pass", "shop")
        self.assertEqual(passwords.order("acme"), ["b-pass", "c-pass", "a-pass"])
        self.assertEqual(passwords.order("shop"), ["c-pass", "b-pass", "a-pass"])
        passwords.worked("c-pass", "other")
        self.assertEqual(passwords.order("new-project"), ["c-pass", "b-pass", "a-pass"])

    def test_change_sends_only_the_password_that_worked(self) -> None:
        self.add("acme-corp-backend-02", server(password=SECOND))
        self.passwd(["-u", "alice", "acme-corp-backend-02"], [NEW, NEW, FIRST, SECOND])
        self.assertEqual(self.modes(), ["check", "check", "check", "change"])
        self.assertEqual(self.calls[-1][1], f"1\n{SECOND}\n{NEW}\n")
        self.assertEqual(self.state("acme-corp-backend-02")["failures"], 1)  # only the check tried FIRST

    def test_stops_after_max_failures_wrong_passwords(self) -> None:
        self.add("acme-corp-backend-01", server(password=THIRD))
        self.add("acme-corp-backend-02", server(password=FIRST, host="web2"))
        # FIRST and SECOND both fail on acme-prod1, so they are dropped and acme-prod2 asks again
        code, out = self.passwd(["-u", "alice", *PROD_ACME], [NEW, NEW, FIRST, SECOND, FIRST])
        self.assertEqual(code, 1)
        self.assertIn("none of the current passwords worked (2 wrong attempt(s)", out)
        self.assertEqual(self.state("acme-corp-backend-01")["failures"], 2)
        self.assertTrue(self.state("acme-corp-backend-01")["shadow"]["alice"].endswith("$" + THIRD))
        self.assertTrue(self.state("acme-corp-backend-02")["shadow"]["alice"].endswith("$" + NEW))
        self.assertIn("1 failed the check and will be left alone", out)

    def test_server_itself_stops_after_max_failures(self) -> None:
        """Even if more passwords were sent than allowed, the remote script stops guessing."""
        self.add("acme-corp-backend-01", server(password=THIRD))
        config = warpgate_ssh.load_config(warpgate_ssh.default_config_path())
        host = warpgate_passwd.host_for(config, warpgate_ssh.resolve(config)[0])
        result = warpgate_passwd.talk(self.run_remote, host, "check", "alice", 2, [FIRST, SECOND, THIRD], "")
        self.assertEqual((result.reason, result.args), ("wrong-password", ["2"]))
        self.assertEqual(self.state("acme-corp-backend-01")["failures"], 2)

    def test_a_mistyped_password_is_not_tried_on_other_servers(self) -> None:
        self.add("acme-corp-backend-01", server(password=FIRST))
        self.add("acme-corp-backend-02", server(password=SECOND, host="web2"))
        self.add("shop-backend-01", server(password=SECOND, host="shop1"))
        code, out = self.passwd(["-u", "alice", "-e", "prod", "--check"], [FIRST, "typo-pass-2", SECOND])
        self.assertEqual(code, 1)
        self.assertIn("none of the current passwords worked (2 wrong attempt(s)", out)  # acme-02: FIRST, then the typo
        self.assertIn("won't be tried on other servers", out)
        self.assertEqual(self.state("shop-backend-01")["failures"], 1)  # FIRST only, never the typo
        self.assertIn("ready, current password #2 works", out)

    def test_after_a_typo_it_asks_again_while_attempts_are_left(self) -> None:
        self.add("acme-corp-backend-01", server(password=FIRST))
        self.add("acme-corp-backend-02", server(password=SECOND, host="web2"))
        code, out = self.passwd(["-u", "alice", *PROD_ACME, "--max-failures", "3"], [NEW, NEW, FIRST, "typo-pass-2", SECOND])
        self.assertEqual(code, 0, out)
        self.assertIn("None of your 2 password(s) worked on acme-prod2 (1 attempt(s) left)", self.secret_prompts[-1])
        self.assertEqual(self.state("acme-corp-backend-02")["failures"], 2)
        self.assertTrue(self.state("acme-corp-backend-02")["shadow"]["alice"].endswith("$" + NEW))

    def test_two_password_sets_need_no_extra_prompts_once_both_are_known(self) -> None:
        self.add("acme-corp-backend-01", server(password=FIRST))
        self.add("acme-corp-backend-02", server(password=SECOND, host="web2"))
        self.add("acme-corp-db-stage", server(password=FIRST, host="db1"))
        code, out = self.passwd(["-u", "alice", "-p", "acme", "--check"], [FIRST, SECOND])
        self.assertEqual(code, 0, out)
        self.assertEqual(len(self.secret_prompts), 2)  # FIRST once, SECOND once; the third server asks nothing

    def test_enter_skips_a_server(self) -> None:
        self.add("acme-corp-backend-01", server(password=FIRST))
        self.add("acme-corp-backend-02", server(password=SECOND, host="web2"))
        code, out = self.passwd(["-u", "alice", *PROD_ACME], [NEW, NEW, FIRST, ""])
        self.assertEqual(code, 1)
        self.assertIn("skipped: no current password given for it", out)
        self.assertNotIn("changes", self.state("acme-corp-backend-02"))
        self.assertTrue(self.state("acme-corp-backend-01")["shadow"]["alice"].endswith("$" + NEW))

    def test_a_password_already_tried_on_the_server_is_not_sent_again(self) -> None:
        self.add("acme-corp-backend-01", server(password=SECOND))
        code, out = self.passwd(["-u", "alice", "acme-corp-backend-01", "--max-failures", "3"], [NEW, NEW, FIRST, FIRST, SECOND])
        self.assertEqual(code, 0, out)
        self.assertIn("already tried on this server", out)
        self.assertEqual(self.state("acme-corp-backend-01")["failures"], 1)

    def test_wrong_confirmation_changes_nothing(self) -> None:
        self.add("acme-corp-backend-01", server(password=FIRST))
        code, out = self.passwd(["-u", "alice", "acme-corp-backend-01"], [NEW, NEW, FIRST], confirm="yes")
        self.assertEqual(code, 1)
        self.assertIn("Nothing changed.", out)
        self.assertNotIn("changes", self.state("acme-corp-backend-01"))
        self.assertEqual(set(self.modes()), {"check"})

    def test_teammate_password_is_set_and_checked_by_hash(self) -> None:
        self.add("acme-corp-backend-01", server(password=FIRST))
        code, out = self.passwd(["-u", "bob", "acme-corp-backend-01"], [NEW, NEW, FIRST], confirm="bob")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.prompts, ["Go ahead? [y/N] ", "Type the user name (bob) to change it: "])
        self.assertIn("changed (password entry updated)", out)
        state = self.state("acme-corp-backend-01")
        self.assertTrue(state["shadow"]["bob"].endswith("$" + NEW))
        self.assertTrue(state["shadow"]["alice"].endswith("$" + FIRST))

    def test_refuses_system_missing_and_locked_accounts(self) -> None:
        self.add("acme-corp-backend-01", server(password=FIRST))
        for user, message in (("daemon", "uid 2 is a system account"), ("nobody-here", "does not exist"), ("locked", "account is locked")):
            with self.subTest(user=user):
                code, out = self.passwd(["-u", user, "acme-corp-backend-01"], [NEW, NEW, FIRST], confirm=user)
                self.assertEqual(code, 1)
                self.assertIn(message, out)
                self.assertNotIn("changes", self.state("acme-corp-backend-01"))

    def test_rolls_back_when_sudo_rejects_the_new_password(self) -> None:
        self.add("acme-corp-backend-01", server(password=FIRST, verify_broken=True))
        before = self.state("acme-corp-backend-01")["shadow"]["alice"]
        code, out = self.passwd(["-u", "alice", "acme-corp-backend-01"], [NEW, NEW, FIRST])
        self.assertEqual(code, 1)
        self.assertIn("old password was put back", out)
        self.assertEqual(self.state("acme-corp-backend-01")["shadow"]["alice"], before)

    def test_refuses_own_user_when_the_new_password_cannot_be_checked(self) -> None:
        self.add("acme-corp-backend-01", server(password=FIRST, su_broken=True))
        code, out = self.passwd(["-u", "alice", "acme-corp-backend-01"], [NEW, NEW, FIRST])
        self.assertEqual(code, 1)
        self.assertIn("cannot `su` to the user", out)
        self.assertNotIn("changes", self.state("acme-corp-backend-01"))

    def test_nopasswd_sudo_needs_no_current_password(self) -> None:
        self.add("acme-corp-backend-01", server(password=FIRST, nopasswd=True))
        code, out = self.passwd(["-u", "alice", "acme-corp-backend-01"], [NEW, NEW])
        self.assertEqual(code, 0, out)
        self.assertEqual(len(self.secret_prompts), 2)
        self.assertIn("sudo needs no password", out)
        self.assertTrue(self.state("acme-corp-backend-01")["shadow"]["alice"].endswith("$" + NEW))

    def test_not_sudoer_and_requiretty_stop_without_more_guesses(self) -> None:
        self.add("acme-corp-backend-01", server(password=FIRST, sudoer=False))
        self.add("acme-corp-backend-02", server(password=FIRST, host="web2", requiretty=True))
        code, out = self.passwd(["-u", "alice", *PROD_ACME, "--check"], [FIRST])
        self.assertEqual(code, 1)
        self.assertIn("may not use sudo", out)
        self.assertIn("requires a terminal", out)
        self.assertEqual(self.state("acme-corp-backend-01").get("failures", 0), 0)

    def test_vms_cloned_from_one_template_are_not_taken_for_one_machine(self) -> None:
        """Clones share /etc/machine-id; only the boot id tells them apart. The script must not use machine-id."""
        self.assertNotIn("machine-id", warpgate_passwd.LOGIN_SCRIPT + warpgate_passwd.ROOT_SCRIPT)
        self.add("acme-corp-backend-01", server(password=FIRST))
        self.add("acme-corp-backend-02", server(password=FIRST, host="web2"))
        self.add("shop-backend-01", server(password=FIRST, host="shop1"))
        code, out = self.passwd(["-u", "alice", "-e", "prod"], [NEW, NEW, FIRST])
        self.assertEqual(code, 0, out)
        self.assertNotIn("same machine", out)
        self.assertEqual(out.count("changed (checked with sudo)"), 3)

    def test_two_targets_on_one_machine_change_once(self) -> None:
        self.add("acme-corp-backend-01", server(password=FIRST))
        self.add("acme-corp-backend-02", server(password=FIRST, boot="web1-boot-id"))
        code, out = self.passwd(["-u", "alice", "acme-corp-backend-0[12]"], [NEW, NEW, FIRST])
        self.assertEqual(code, 0, out)
        self.assertIn("skipped: same machine as acme-prod1", out)
        self.assertNotIn("changes", self.state("acme-corp-backend-02"))

    def test_stops_after_a_failed_change_unless_keep_going(self) -> None:
        for keep_going in (False, True):
            with self.subTest(keep_going=keep_going):
                shutil.rmtree(self.base / "servers", ignore_errors=True)
                self.add("acme-corp-backend-01", server(password=FIRST, chpasswd_fails=True))
                self.add("acme-corp-backend-02", server(password=FIRST, host="web2"))
                code, out = self.passwd(["-u", "alice", *PROD_ACME] + (["--keep-going"] if keep_going else []), [NEW, NEW, FIRST])
                self.assertEqual(code, 1)
                self.assertIn("chpasswd failed", out)
                self.assertEqual("changes" in self.state("acme-corp-backend-02"), keep_going)
                if not keep_going:
                    self.assertIn("1 server(s) not touched", out)

    def test_unreachable_server_is_reported_and_left_alone(self) -> None:
        self.add("acme-corp-backend-01", server(password=FIRST))
        self.add("acme-corp-backend-02", server(password=FIRST, host="web2"))
        self.ssh_down.add("alice:acme-corp-backend-02@gate.example.com")
        code, out = self.passwd(["-u", "alice", *PROD_ACME], [NEW, NEW, FIRST])
        self.assertEqual(code, 1)
        self.assertIn("ssh failed: ssh: connect to host", out)
        self.assertTrue(self.state("acme-corp-backend-01")["shadow"]["alice"].endswith("$" + NEW))


class ZshChangeTests(ChangeTests):
    """The same flows with zsh as the server's sh."""

    shell = "zsh"


class OptionTests(FakeServers):
    def test_user_is_required(self) -> None:
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            self.passwd(["--all"], [])
        self.assertEqual(self.calls, [])

    def test_servers_must_be_picked(self) -> None:
        with self.assertRaisesRegex(ToolError, "pick the servers"):
            self.passwd(["-u", "alice"], [])
        with self.assertRaisesRegex(ToolError, "matches no server: acme-corp-backnd-01"):
            self.passwd(["-u", "alice", "acme-corp-backnd-01"], [])
        with self.assertRaisesRegex(ToolError, "do not go together"):
            self.passwd(["-u", "alice", "--all", "shop-*"], [])
        with self.assertRaisesRegex(ToolError, "unknown project 'acm'"):
            self.passwd(["-u", "alice", "-p", "acm"], [])
        with self.assertRaisesRegex(ToolError, "no server has env 'production'"):
            self.passwd(["-u", "alice", "-e", "production"], [])
        with self.assertRaisesRegex(ToolError, "no server matches all"):
            self.passwd(["-u", "alice", "-p", "shop", "-e", "stage"], [])
        self.assertEqual(self.calls, [])

    def test_selection_by_alias_target_project_and_env(self) -> None:
        config = warpgate_ssh.load_config(warpgate_ssh.default_config_path())
        servers = warpgate_ssh.resolve(config)

        def picked(**kwargs) -> list[str]:
            options = {"patterns": [], "projects": [], "envs": [], "everything": False, **kwargs}
            return [s.target for s in warpgate_passwd.select(config, servers, **options)]

        self.assertEqual(picked(patterns=["acme-prod2"]), ["acme-corp-backend-02"])
        self.assertEqual(picked(patterns=["acmecorp-stage-db"]), ["acme-corp-db-stage"])
        self.assertEqual(picked(projects=["acme"], envs=["stage"]), ["acme-corp-db-stage"])
        self.assertEqual(picked(envs=["prod"]), ["acme-corp-backend-01", "acme-corp-backend-02", "shop-backend-01"])
        self.assertEqual(len(picked(everything=True)), 4)

    def test_except_leaves_out_projects_and_servers(self) -> None:
        config = warpgate_ssh.load_config(warpgate_ssh.default_config_path())
        servers = warpgate_ssh.resolve(config)
        everything = warpgate_passwd.select(config, servers, [], [], [], True)

        def kept(*excepts: str) -> list[str]:
            return [s.target for s in warpgate_passwd.leave_out(config, servers, everything, list(excepts))[0]]

        self.assertEqual(kept("acme"), ["shop-backend-01"])
        self.assertEqual(kept("acme-prod2", "shop"), ["acme-corp-backend-01", "acme-corp-db-stage"])
        self.assertEqual(kept("acme-corp-db-*"), ["acme-corp-backend-01", "acme-corp-backend-02", "shop-backend-01"])
        self.assertEqual(kept("acmecorp-prod*"), ["acme-corp-db-stage", "shop-backend-01"])

    def test_except_refuses_typos_and_values_that_change_nothing(self) -> None:
        with self.assertRaisesRegex(ToolError, "--except acm: no project or server"):
            self.passwd(["-u", "alice", "--all", "--except", "acm"], [])
        with self.assertRaisesRegex(ToolError, "--except shop: matches none of the chosen servers"):
            self.passwd(["-u", "alice", "-p", "acme", "--except", "shop"], [])
        with self.assertRaisesRegex(ToolError, "--except leaves no server"):
            self.passwd(["-u", "alice", "-p", "shop", "--except", "shop-*"], [])
        self.assertEqual(self.calls, [])

    def test_left_out_servers_are_listed_and_never_contacted(self) -> None:
        self.add("acme-corp-backend-01", server(password="first-pass-1"))
        self.add("acme-corp-backend-02", server(password="first-pass-1", host="web2"))
        code, out = self.passwd(["-u", "alice", "-e", "prod", "--except", "shop", "-x", "acme-prod2"], ["Universal-Pass-2026"] * 2 + ["first-pass-1"])
        self.assertEqual(code, 0, out)
        self.assertIn("About to SET THE PASSWORD of user 'alice' on 1 server(s):", out)
        self.assertIn("Left out by --except (2): acme-prod2, shop-prod1", out)
        destinations = {argv[argv.index("--") + 1] for argv, _ in self.calls}
        self.assertEqual(destinations, {"alice:acme-corp-backend-01@gate.example.com"})
        self.assertNotIn("changes", self.state("acme-corp-backend-02"))

    def test_bad_user_names_and_root_are_refused(self) -> None:
        for user in ("root", "-rf", "Alice", "a b", "x;rm"):
            with self.subTest(user=user), self.assertRaises(ToolError):
                self.passwd([f"--user={user}", "--all"], [])
        self.assertEqual(self.calls, [])

    def test_new_password_rules(self) -> None:
        self.add("acme-corp-backend-01", server(password="first-pass-1"))
        cases = [
            (["short-1", "short-1"], "at least 12"),
            (["tab\tinside-pass", "tab\tinside-pass"], "control characters"),
            ([" spaced-password", " spaced-password"], "starts or ends with a space"),
            (["my-alice-password", "my-alice-password"], "contains the user name"),
            ([NEW, NEW + "x"], "differ"),
        ]
        for new, message in cases:
            with self.subTest(message=message), self.assertRaisesRegex(ToolError, message):
                self.passwd(["-u", "alice", "acme-corp-backend-01"], new)
        self.assertEqual(self.calls, [])

    def test_max_failures_is_bounded(self) -> None:
        for value in ("0", "6"):
            with self.subTest(value=value), self.assertRaisesRegex(ToolError, "between 1 and 5"):
                self.passwd(["-u", "alice", "--all", "--max-failures", value], [])

    def test_needs_a_terminal_for_passwords(self) -> None:
        with patch.object(sys, "stdin", io.StringIO("secret\n")), self.assertRaisesRegex(ToolError, "terminal"):
            warpgate_passwd.main(["-u", "alice", "--all"], run=self.run_remote)

    def test_ssh_command_is_locked_down_and_holds_no_secret(self) -> None:
        config = warpgate_ssh.load_config(warpgate_ssh.default_config_path())
        host = warpgate_passwd.host_for(config, warpgate_ssh.resolve(config)[0])
        argv = warpgate_passwd.ssh_command(host, "change", "alice", 2)
        for option in ("BatchMode=yes", "ControlPath=none", "PermitLocalCommand=no", "IdentitiesOnly=yes"):
            self.assertIn(option, argv)
        self.assertEqual(argv[:2], ["ssh", "-T"])
        self.assertEqual(argv[argv.index("--") + 1], "alice:acme-corp-backend-01@gate.example.com")
        self.assertEqual(argv[argv.index("-p") + 1], "2222")
        self.assertIn(" wgpw change alice 2 ", argv[-1])
        self.assertTrue(argv[-1].startswith("sh -c "))

    def test_warpgate_ssh_dispatches_passwd(self) -> None:
        with patch.object(warpgate_passwd, "main", return_value=7) as passwd_main:
            self.assertEqual(warpgate_ssh.main(["passwd", "-u", "alice", "--all"]), 7)
        passwd_main.assert_called_once_with(["-u", "alice", "--all"])


if __name__ == "__main__":
    unittest.main()
