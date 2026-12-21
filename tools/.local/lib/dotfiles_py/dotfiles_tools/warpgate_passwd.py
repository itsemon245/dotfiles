"""Set a user's password on Warpgate servers: `warpgate-ssh passwd`.

Servers come from the same hosts.toml as the aliases and are picked explicitly: alias or
target names (globs allowed), --project, --env, or --all. Nothing is picked by default.
--except leaves out a project key or servers (names or globs) from that pick, e.g. the
ones already done: --all --except hub --except 'wg-cv-*'.

  warpgate-ssh passwd --user mojahid --all --check     only check which current password works where
  warpgate-ssh passwd --user mojahid --all             set one password for mojahid everywhere
  warpgate-ssh passwd --user teammate wg-cv-prod1      reset a teammate's password on one server
  warpgate-ssh passwd --user mojahid --all --except art --except wg-hub-stage

You always log in as yourself (the Warpgate user in hosts.toml). --user, which is required,
names the account whose password changes: your own, or a teammate's.

Before anything else it prints, in yellow, what it is about to do and asks to go ahead, so
even servers whose sudo needs no password are never touched without a yes.

How it works, per server, over one `ssh -T` connection to 'gateway-user:target@gateway':
  1. sudo is unlocked with your current sudo password. It is asked for once, on the first
     server that needs it, and reused on the rest. Only when no password you have given
     works on a server are you asked for that server's one (Enter skips the server). The
     password that last worked in the same project is tried first. A server stops after
     --max-failures wrong ones (default 2), since each is a failed sudo attempt that the
     server logs and may count toward an account lockout.
  2. The user must exist, be a regular account (uid >= 1000) and not be locked.
  3. Only with every server checked and the user name typed back as confirmation:
     `chpasswd` sets the new password. When the user is your own login user, sudo is then
     tried with the new password (as that user, through `su`); if sudo refuses it, the old
     password hash, kept only in the root shell's memory, is put back.

Passwords are read from the terminal only and sent on ssh's stdin, never as arguments, so
they show up in no process list, shell history or log here or on the server.
"""

from __future__ import annotations

import argparse
import fnmatch
import getpass
import os
import re
import shlex
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from .cli import ToolError
from .paths import expand
from .warpgate_ssh import Config, Server, default_config_path, full_alias, load_config, resolve

USER_PATTERN = re.compile(r"^[a-z_][a-z0-9_.-]{0,31}$")
MIN_LENGTH = 12
SSH_TIMEOUT = 90
MARK = "WGPW"

# Runs on the server as your login user: `sh -c LOGIN_SCRIPT wgpw MODE USER MAX_FAILURES
# ROOT_SCRIPT`. It reads from stdin: the number of candidate passwords, one candidate per
# line, then the new password. It prints one `WGPW ok|done|fail ...` line. Secrets only pass
# through `read`, variables and the `printf` builtin, so they never appear in any process's
# arguments.
#
# Without a terminal, sudo keeps its login per parent process. So every sudo here is a plain
# command or pipeline of this shell, never inside $(...) or { ...; } (those run in a subshell
# and would not see the login). Everything that needs root then runs in one root shell.
LOGIN_SCRIPT = r"""
mode=$1 user=$2 maxfail=$3 root=$4
export LC_ALL=C
say() { printf 'WGPW %s\n' "$*"; }
fail() { say fail "$@"; exit 3; }
IFS= read -r count || fail input
case $count in ''|*[!0-9]*) fail input ;; esac
i=0
while [ "$i" -lt "$count" ]; do
  IFS= read -r line || fail input
  eval "pw_$i=\$line"
  i=$((i + 1))
done
IFS= read -r new || fail input
login=$(id -un) || fail id
host=$(uname -n)
boot=$(cat /proc/sys/kernel/random/boot_id 2>/dev/null) || boot=unknown
uid=$(id -u "$user" 2>/dev/null) || fail no-such-user
case $uid in ''|*[!0-9]*) fail no-such-user ;; esac
[ "$uid" -ge 1000 ] && [ "$uid" -ne 65534 ] || fail system-user "$uid"
command -v sudo >/dev/null 2>&1 || fail no-sudo
errors=$(mktemp) || fail mktemp
trap 'rm -f -- "$errors"' EXIT
auth=
if sudo -k -n true >/dev/null 2>&1; then
  auth=nopasswd
else
  failed=0 i=0
  while [ "$i" -lt "$count" ] && [ "$failed" -lt "$maxfail" ]; do
    eval "pw=\$pw_$i"
    if printf '%s\n' "$pw" | sudo -S -p '' -v >/dev/null 2>"$errors"; then auth=$((i + 1)); break; fi
    case $(cat "$errors") in
      *sudoers*|*"may not run sudo"*|*"can't do that"*) fail not-sudoer ;;
      *tty*) fail needs-tty ;;
      *incorrect*|*"try again"*) failed=$((failed + 1)) i=$((i + 1)) ;;
      *) fail sudo-error ;;
    esac
  done
  [ -n "$auth" ] || fail wrong-password "$failed"
fi
sudo -n true >/dev/null 2>&1 || fail no-sudo-cache
verify=hash
[ "$user" = "$login" ] && [ "$auth" != nopasswd ] && verify=sudo
printf '%s\n' "$new" | sudo -n sh -c "$root" wgpw-root "$mode" "$user" "$verify"
status=$?
[ "$status" -eq 3 ] && exit 3
[ "$status" -eq 0 ] || fail root-error "$status"
[ "$mode" = check ] && say ok "login=$login" "user=$user" "host=$host" "boot=$boot" "uid=$uid" "auth=$auth"
exit 0
"""

# Runs as root (`sudo -n sh -c ROOT_SCRIPT wgpw-root MODE USER VERIFY`), with the new password
# on stdin. Checks the account and, with MODE=change, sets the password. The old hash stays
# in this shell's memory for the rollback. VERIFY=sudo (your own user) tries sudo as the user
# with the new password, through `su`, and puts the old hash back if sudo refuses it.
ROOT_SCRIPT = r"""
mode=$1 user=$2 verify=$3
export LC_ALL=C
say() { printf 'WGPW %s\n' "$*"; }
fail() { say fail "$@"; exit 3; }
IFS= read -r new || fail input
entry=$(getent shadow "$user") || fail no-shadow-entry
old=${entry#*:}
old=${old%%:*}
case $old in ''|'!'*|'*'*) fail locked ;; esac
if [ "$verify" = sudo ]; then
  su -s /bin/sh "$user" -c true </dev/null >/dev/null 2>&1 || fail no-su
fi
[ "$mode" = check ] && exit 0
[ "$mode" = change ] || fail input
printf '%s:%s\n' "$user" "$new" | chpasswd >/dev/null 2>&1 || fail chpasswd
entry=$(getent shadow "$user") || fail unverified
now=${entry#*:}
now=${now%%:*}
case $now in ''|'!'*|'*'*) fail unverified ;; esac
[ "$now" != "$old" ] || fail unchanged
if [ "$verify" = sudo ]; then
  if printf '%s\n' "$new" | su -s /bin/sh "$user" -c "sudo -k -S -p '' true" >/dev/null 2>&1; then
    :
  elif printf '%s:%s\n' "$user" "$old" | chpasswd -e >/dev/null 2>&1; then
    fail rolled-back
  else
    fail rollback-failed
  fi
fi
say done "verified=$verify"
exit 0
"""

REASONS = {
    "input": "internal error: the server got malformed input",
    "id": "could not run `id` on the server",
    "no-such-user": "the user does not exist there",
    "system-user": "uid {0} is a system account; refusing",
    "no-sudo": "sudo is not installed",
    "not-sudoer": "your login user may not use sudo there",
    "needs-tty": "sudo there requires a terminal (requiretty)",
    "sudo-error": "sudo failed for a reason other than a wrong password; stopped trying",
    "wrong-password": "none of the current passwords worked ({0} wrong attempt(s); --max-failures sets the limit)",
    "mktemp": "could not create a temp file on the server",
    "no-sudo-cache": "sudo does not keep the login between commands there (timestamp_timeout=0?)",
    "root-error": "the root part failed to start (sudo exit {0}); nothing changed",
    "no-su": "cannot `su` to the user as root, so the new password could not be checked with sudo; refusing",
    "no-shadow-entry": "could not read the user's password entry (no shadow entry, or sudo does not allow getent)",
    "locked": "the account is locked or has no password; refusing, a new password would unlock it",
    "chpasswd": "chpasswd failed; the password is unchanged",
    "unverified": "chpasswd ran but the new entry looks wrong; CHECK THIS SERVER BY HAND",
    "unchanged": "chpasswd ran but the password entry did not change",
    "rolled-back": "sudo did not accept the new password, so the old password was put back",
    "skipped-by-you": "skipped: no current password given for it",
    "rollback-failed": "sudo did not accept the new password and the old one could NOT be restored; FIX THIS SERVER NOW",
}


@dataclass
class Result:
    status: str  # ok, done, fail, error
    reason: str = ""
    args: list[str] = field(default_factory=list)
    info: dict[str, str] = field(default_factory=dict)

    def message(self) -> str:
        if self.status == "error":
            return self.reason
        text = REASONS.get(self.reason, self.reason)
        try:
            return text.format(*self.args)
        except IndexError:
            return text


@dataclass
class Host:
    server: Server
    name: str  # the alias shown to the user
    destination: str  # user:target@gateway
    port: int
    identity_file: str
    check: Result | None = None
    password: str | None = None  # the current password that worked; None when sudo needs none
    skip: str = ""


Runner = Callable[[list[str], str], subprocess.CompletedProcess]


# ── Choosing servers ─────────────────────────────────────────────────────────


def select(config: Config, servers: list[Server], patterns: list[str], projects: list[str], envs: list[str], everything: bool) -> list[Server]:
    if not (patterns or projects or envs or everything):
        raise ToolError("pick the servers: alias or target names (globs work), --project, --env, or --all")
    if everything and patterns:
        raise ToolError("--all and server names do not go together")
    known_projects = {project.key for project in config.projects}
    for key in projects:
        if key not in known_projects:
            raise ToolError(f"unknown project {key!r} (known: {', '.join(sorted(known_projects)) or 'none'})")
    known_envs = {server.env for server in servers if server.env}
    for env in envs:
        if env not in known_envs:
            raise ToolError(f"no server has env {env!r} (known: {', '.join(sorted(known_envs)) or 'none'})")

    def names(server: Server) -> list[str]:
        return server_names(config, server)

    chosen = servers
    if patterns:
        unmatched = [p for p in patterns if not any(fnmatch.fnmatchcase(n, p) for s in servers for n in names(s))]
        if unmatched:
            raise ToolError(f"matches no server: {', '.join(unmatched)} (see warpgate-ssh --list)")
        chosen = [s for s in chosen if any(fnmatch.fnmatchcase(n, p) for n in names(s) for p in patterns)]
    if projects:
        chosen = [s for s in chosen if s.project and s.project.key in projects]
    if envs:
        chosen = [s for s in chosen if s.env in envs]
    if not chosen:
        raise ToolError("no server matches all of the given filters")
    return chosen


def server_names(config: Config, server: Server) -> list[str]:
    return [server.target, *server.aliases, *(full_alias(alias, config) for alias in server.aliases)]


def leave_out(config: Config, servers: list[Server], chosen: list[Server], excepts: list[str]) -> tuple[list[Server], list[Server]]:
    """Split the chosen servers by --except values: each is a project key or a server name/glob."""
    project_keys = {project.key for project in config.projects}

    def excluded_by(value: str, server: Server) -> bool:
        if server.project and server.project.key == value:
            return True
        return any(fnmatch.fnmatchcase(name, value) for name in server_names(config, server))

    for value in excepts:
        if value not in project_keys and not any(excluded_by(value, server) for server in servers):
            raise ToolError(f"--except {value}: no project or server by that name (see warpgate-ssh --list)")
        if not any(excluded_by(value, server) for server in chosen):
            raise ToolError(f"--except {value}: matches none of the chosen servers")
    excluded = [server for server in chosen if any(excluded_by(value, server) for value in excepts)]
    kept = [server for server in chosen if server not in excluded]
    if not kept:
        raise ToolError("--except leaves no server")
    return kept, excluded


def host_for(config: Config, server: Server) -> Host:
    return Host(
        server=server,
        name=full_alias(server.aliases[0], config),
        destination=f"{server.user}:{server.target}@{config.host}",
        port=server.port or config.port,
        identity_file=server.identity_file or config.identity_file,
    )


# ── Passwords ────────────────────────────────────────────────────────────────


def check_new_password(password: str, user: str) -> None:
    if len(password) < MIN_LENGTH:
        raise ToolError(f"the new password must be at least {MIN_LENGTH} characters")
    if any(ord(char) < 32 or ord(char) == 127 for char in password):
        raise ToolError("the new password may not contain control characters")
    if password != password.strip():
        raise ToolError("the new password starts or ends with a space; that is almost always a typo")
    if user.lower() in password.lower():
        raise ToolError("the new password contains the user name")


def check_candidate(password: str) -> None:
    if any(char in password for char in "\n\r\0"):
        raise ToolError("a password cannot contain a line break")


def ask_new_password(name: str, ask_secret: Callable[[str], str]) -> str:
    new = ask_secret(f"New password for {name}: ")
    check_new_password(new, name)
    if ask_secret(f"New password for {name} again: ") != new:
        raise ToolError("the two new passwords differ; nothing changed")
    return new


class Passwords:
    """The current sudo passwords given so far, asked for only when none of them works."""

    def __init__(self, ask_secret: Callable[[str], str]) -> None:
        self.ask_secret = ask_secret
        self.known: list[str] = []
        self.last: str | None = None
        self.last_in_project: dict[str, str] = {}
        self.wins: dict[str, int] = {}

    def order(self, project: str) -> list[str]:
        """The password that last worked in this project first, then the last one anywhere, then the most used."""
        preferred = [self.last_in_project.get(project), self.last]
        by_use = sorted(self.known, key=lambda password: -self.wins.get(password, 0))
        return list(dict.fromkeys([password for password in preferred if password] + by_use))

    def worked(self, password: str, project: str) -> None:
        self.last = self.last_in_project[project] = password
        self.wins[password] = self.wins.get(password, 0) + 1

    def forget_unproven(self, failed: list[str]) -> bool:
        """Drop passwords that just failed and never worked anywhere (typos), so other servers don't spend guesses on them."""
        dropped = [password for password in failed if not self.wins.get(password)]
        self.known = [password for password in self.known if password not in dropped]
        return bool(dropped)

    def ask(self, prompt: str, tried: set[str]) -> str | None:
        while True:
            value = self.ask_secret(prompt)
            if not value:
                return None
            check_candidate(value)
            if value in tried:
                print("  That one was already tried on this server.")
                continue
            if value not in self.known:
                self.known.append(value)
            return value


# ── Talking to a server ──────────────────────────────────────────────────────


def ssh_command(host: Host, mode: str, user: str, max_failures: int) -> list[str]:
    words = ["sh", "-c", shlex.quote(LOGIN_SCRIPT), "wgpw", shlex.quote(mode), shlex.quote(user), str(int(max_failures)), shlex.quote(ROOT_SCRIPT)]
    remote = " ".join(words)
    return [
        "ssh", "-T",
        "-o", "BatchMode=yes",
        "-o", "ControlMaster=no",
        "-o", "ControlPath=none",
        "-o", "PermitLocalCommand=no",
        "-o", "IdentitiesOnly=yes",
        "-o", "LogLevel=ERROR",
        "-i", host.identity_file,
        "-p", str(host.port),
        "--", host.destination, remote,
    ]  # fmt: skip


def stdin_for(candidates: list[str], new: str) -> str:
    return "".join(f"{line}\n" for line in [str(len(candidates)), *candidates, new])


def run_ssh(argv: list[str], stdin: str) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(argv, input=stdin, capture_output=True, text=True, timeout=SSH_TIMEOUT)
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(argv, 124, "", f"no answer within {SSH_TIMEOUT}s")


def parse(process: subprocess.CompletedProcess) -> Result:
    lines = [line for line in process.stdout.splitlines() if line.startswith(MARK + " ")]
    if not lines:
        last = next((line for line in reversed(process.stderr.strip().splitlines()) if line.strip()), "")
        if process.returncode == 255:
            return Result("error", f"ssh failed: {last or 'could not connect'}")
        return Result("error", f"unexpected answer (exit {process.returncode}){': ' + last if last else ''}")
    words = lines[-1].split()[1:]
    if not words:
        return Result("error", "unexpected answer: empty result line")
    status, rest = words[0], words[1:]
    if status == "fail":
        return Result("fail", rest[0] if rest else "unknown", rest[1:])
    info = dict(word.split("=", 1) for word in rest if "=" in word)
    return Result(status, info=info)


def talk(run: Runner, host: Host, mode: str, user: str, max_failures: int, candidates: list[str], new: str) -> Result:
    return parse(run(ssh_command(host, mode, user, max_failures), stdin_for(candidates, new)))


# ── The command ──────────────────────────────────────────────────────────────


def status_text(host: Host, passwords: Passwords) -> str:
    if host.skip:
        return host.skip
    result = host.check
    assert result is not None
    if result.status != "ok":
        return "FAILED: " + result.message()
    if host.password is None:
        return "ready, sudo needs no password"
    return f"ready, current password #{passwords.known.index(host.password) + 1} works"


def print_table(hosts: list[Host], passwords: Passwords) -> None:
    rows = [("SERVER", "TARGET", "LOGIN", "ACCOUNT", "HOSTNAME", "STATUS")]
    for host in hosts:
        info = host.check.info if host.check else {}
        rows.append((host.name, host.server.target, info.get("login", "-"), info.get("user", "-"), info.get("host", "-"), status_text(host, passwords)))
    widths = [max(len(row[i]) for row in rows) for i in range(5)]
    for row in rows:
        print("  ".join(cell.ljust(width) for cell, width in zip(row[:5], widths)) + "  " + row[5])


def check_host(run: Runner, host: Host, user: str, max_failures: int, passwords: Passwords) -> None:
    """Find a current password that unlocks sudo on this host, asking for one only when none known works."""
    project = host.server.project.key if host.server.project else ""
    budget = max_failures
    tried: set[str] = set()
    while True:
        candidates = [password for password in passwords.order(project) if password not in tried]
        result = talk(run, host, "check", user, budget, candidates, "")
        host.check = result
        if result.status == "ok":
            auth = result.info.get("auth", "")
            host.password = None if auth == "nopasswd" else candidates[int(auth) - 1]
            if host.password is not None:
                passwords.worked(host.password, project)
            return
        if result.reason != "wrong-password":
            return
        wrong = int(result.args[0]) if result.args and result.args[0].isdigit() else len(candidates)
        tried.update(candidates[:wrong])
        if passwords.forget_unproven(candidates[:wrong]):
            print("  That password did not work here; it won't be tried on other servers.")
        budget -= wrong
        result.args = [str(max_failures - budget)]
        if budget <= 0:
            return
        if tried:
            prompt = f"  None of your {len(tried)} password(s) worked on {host.name} ({budget} attempt(s) left). Its current sudo password (Enter skips it): "
        else:
            prompt = f"  Current sudo password of {host.server.user} (asked once, reused on every server where it works): "
        if passwords.ask(prompt, tried) is None:
            host.check = Result("fail", "skipped-by-you")
            return


def preflight(run: Runner, hosts: list[Host], user: str, max_failures: int, passwords: Passwords, new: str) -> None:
    seen: dict[str, str] = {}
    for index, host in enumerate(hosts, 1):
        print(f"[{index}/{len(hosts)}] checking {host.name} ...", file=sys.stderr)
        check_host(run, host, user, max_failures, passwords)
        if not host.check or host.check.status != "ok":
            continue
        info = host.check.info
        # The boot id is unique per running machine; /etc/machine-id is not (VMs cloned from one
        # template share it). Two targets that reach the same VM report the same boot id.
        machine = info.get("boot", "") or "unknown"
        if machine != "unknown" and machine in seen:
            host.skip = f"skipped: same machine as {seen[machine]}"
            continue
        seen[machine] = host.name
        if new and info.get("user") == info.get("login") and host.password == new:
            host.skip = "already set: the new password is the current one"


def yellow(text: str) -> str:
    if sys.stdout.isatty() and "NO_COLOR" not in os.environ:
        return f"\033[1;33m{text}\033[0m"
    return text


def announce(hosts: list[Host], user: str, check: bool, max_failures: int, ask: Callable[[str], str], excluded: list[str] | None = None) -> bool:
    """Say plainly what is about to happen and ask, before any password prompt or server contact."""
    if check:
        action = f"CHECK (change nothing) sudo access for changing the password of user {user!r} on {len(hosts)} server(s):"
    else:
        action = f"SET THE PASSWORD of user {user!r} on {len(hosts)} server(s):"
    print(yellow(f"About to {action}"))
    for host in hosts:
        print(yellow(f"  {host.name}  ({host.server.target})"))
    if excluded:
        print(yellow(f"Left out by --except ({len(excluded)}): {', '.join(excluded)}"))
    print(yellow(f"Each wrong current password is a failed sudo attempt in the server's log; at most {max_failures} per server."))
    return ask("Go ahead? [y/N] ").strip().lower() in ("y", "yes")


def main(argv: list[str] | None = None, *, run: Runner = run_ssh, ask_secret: Callable[[str], str] | None = None, ask: Callable[[str], str] = input) -> int:
    parser = argparse.ArgumentParser(prog="warpgate-ssh passwd", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("servers", nargs="*", metavar="SERVER", help="alias or target name; globs like 'wg-cv-*' work")
    parser.add_argument("--user", "-u", required=True, help="the account whose password changes (yours or a teammate's); you always log in as yourself")
    parser.add_argument("--project", "-p", action="append", default=[], help="every server of this project key (repeatable)")
    parser.add_argument("--env", "-e", action="append", default=[], help="only servers of this env, e.g. prod (repeatable)")
    parser.add_argument("--all", action="store_true", help="every server in hosts.toml")
    parser.add_argument("--except", "-x", dest="excepts", action="append", default=[], metavar="PROJECT|SERVER",
                        help="leave out a project key or servers (names or globs) from the pick (repeatable)")
    parser.add_argument("--check", action="store_true", help="only check access and which current password works; change nothing")
    parser.add_argument("--max-failures", type=int, default=2, help="wrong current passwords allowed per server (1-5, default 2)")
    parser.add_argument("--keep-going", action="store_true", help="carry on with the other servers after a failed change")
    parser.add_argument("--config", type=Path, default=None, help="TOML to read (default: ~/.ssh/warpgate/hosts.toml)")
    args = parser.parse_args(argv)

    if not USER_PATTERN.match(args.user):
        raise ToolError(f"{args.user!r} is not a valid user name")
    if args.user == "root":
        raise ToolError("refusing to change root's password")
    if not 1 <= args.max_failures <= 5:
        raise ToolError("--max-failures must be between 1 and 5")
    if ask_secret is None:
        if not sys.stdin.isatty():
            raise ToolError("passwords are read from a terminal only; run this interactively")
        ask_secret = getpass.getpass

    config = load_config(expand(args.config) if args.config else default_config_path())
    servers = resolve(config)
    chosen = select(config, servers, args.servers, args.project, args.env, args.all)
    chosen, excluded = leave_out(config, servers, chosen, args.excepts)
    hosts = [host_for(config, server) for server in chosen]
    excluded_names = [full_alias(server.aliases[0], config) for server in excluded]

    if not announce(hosts, args.user, args.check, args.max_failures, ask, excluded_names):
        print("Nothing done.")
        return 1
    print()
    new = "" if args.check else ask_new_password(args.user, ask_secret)
    passwords = Passwords(ask_secret)

    preflight(run, hosts, args.user, args.max_failures, passwords, new)
    print()
    print_table(hosts, passwords)
    ready = [h for h in hosts if not h.skip and h.check and h.check.status == "ok"]
    problems = [h for h in hosts if h.check and h.check.status != "ok"]
    if args.check:
        return 1 if problems else 0
    if not ready:
        print("\nNothing to change.")
        return 1 if problems else 0

    print()
    print(yellow(f"Ready to set the password of {args.user!r} on {len(ready)} server(s)" + (f"; {len(problems)} failed the check and will be left alone." if problems else ".")))
    if ask(f"Type the user name ({args.user}) to change it: ").strip() != args.user:
        print("Nothing changed.")
        return 1

    failed: list[Host] = []
    changed: list[Host] = []
    for index, host in enumerate(ready, 1):
        current = [host.password] if host.password is not None else []
        result = talk(run, host, "change", args.user, 1, current, new)
        if result.status == "done":
            how = "checked with sudo" if result.info.get("verified") == "sudo" else "password entry updated"
            print(f"[{index}/{len(ready)}] {host.name}: changed ({how})")
            changed.append(host)
            continue
        print(f"[{index}/{len(ready)}] {host.name}: FAILED: {result.message()}")
        failed.append(host)
        if not args.keep_going and index < len(ready):
            print(f"Stopped; {len(ready) - index} server(s) not touched. Rerun with --keep-going to carry on past failures.")
            break

    print(f"\nChanged on {len(changed)} of {len(ready)} server(s).")
    return 1 if failed or problems else 0
