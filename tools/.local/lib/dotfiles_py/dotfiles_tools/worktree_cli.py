"""Manage git worktrees consistently across Claude, Antigravity, and manual sessions."""

from __future__ import annotations

import argparse
import fnmatch
import json
import os
import re
import shutil
import subprocess
import sys
from datetime import date
from pathlib import Path

from . import process, sysclean, sysclean_guard as guard, sysclean_worktrees as worktrees
from .cli import ToolError

DISPOSABLE_NOISE = (
    "plans/review-*.md",
    "*-junit.xml",
    "*.junit.xml",
    "storage/framework/cache",
    "storage/framework/cache/*",
    ".agents/launch.json",
    "resources/js/ziggy.js",
)
SKIP_ENV_NAMES = {".env.example", ".env.production", ".env.staging"}


def wt_root() -> Path:
    override = os.environ.get("WT_ROOT")
    if override:
        return Path(override).expanduser()
    return guard.real_home() / "Work" / ".worktrees"


def sanitize_slug(name: str) -> str:
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", name.strip()).strip("-.")
    if not slug:
        raise ToolError(f"invalid worktree name: {name!r}")
    return slug


def _git(path: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(path), *args], capture_output=True, text=True)


def find_main_repo(cwd: Path | None = None) -> Path | None:
    start = cwd or Path.cwd()
    result = _git(start, "rev-parse", "--path-format=absolute", "--git-common-dir")
    if result.returncode != 0:
        return None
    common = Path(result.stdout.strip())
    return common.parent if common.name == ".git" else None


def find_worktree_top(cwd: Path | None = None) -> Path | None:
    start = cwd or Path.cwd()
    result = _git(start, "rev-parse", "--show-toplevel")
    return Path(result.stdout.strip()) if result.returncode == 0 else None


def _is_tracked(repo: Path, name: str) -> bool:
    return _git(repo, "ls-files", "--error-unmatch", "--", name).returncode == 0


def link_env_files(main_repo: Path, target: Path, *, copy: bool = False) -> list[str]:
    """Symlink (or copy) untracked local .env* files from main_repo into target."""
    linked: list[str] = []
    for src in sorted(main_repo.glob(".env*")):
        if not src.is_file() or src.name in SKIP_ENV_NAMES or _is_tracked(main_repo, src.name):
            continue
        dst = target / src.name
        if os.path.lexists(dst):
            continue
        if copy:
            shutil.copy2(src, dst)
        else:
            dst.symlink_to(src)
        linked.append(src.name)
    return linked


def env_mode(tree: Path) -> str:
    env = tree / ".env"
    if env.is_symlink():
        return "symlink"
    if env.is_file():
        return "isolated"
    return "none"


def is_disposable_file(relpath: str) -> bool:
    return any(fnmatch.fnmatchcase(relpath, pattern) for pattern in DISPOSABLE_NOISE)


def is_suggested_clean(tree: worktrees.Worktree) -> bool:
    if tree.in_use:
        return False
    if tree.status == "safe":
        return True
    if tree.pr in ("MERGED", "CLOSED") and tree.unpushed == 0:
        return all(is_disposable_file(name) for name in tree.uncommitted)
    return False


def cmd_new(args: argparse.Namespace) -> int:
    process.require("git")
    main_repo = find_main_repo()
    if main_repo is None:
        raise ToolError("not inside a git repository")
    slug = sanitize_slug(args.name)
    branch = args.branch or args.name
    target = wt_root() / main_repo.name / slug
    if os.path.lexists(target):
        raise ToolError(f"worktree path already exists: {target}")
    target.parent.mkdir(parents=True, exist_ok=True)

    has_local = _git(main_repo, "show-ref", "--verify", "--quiet", f"refs/heads/{branch}").returncode == 0
    has_remote = _git(main_repo, "show-ref", "--verify", "--quiet", f"refs/remotes/origin/{branch}").returncode == 0
    if has_local:
        git_args = ["worktree", "add", str(target), branch]
    elif has_remote and not args.base:
        git_args = ["worktree", "add", "-b", branch, str(target), f"origin/{branch}"]
    else:
        base = args.base or "HEAD"
        git_args = ["worktree", "add", "-b", branch, str(target), base]

    result = _git(main_repo, *git_args)
    if result.returncode != 0:
        raise ToolError(result.stderr.strip() or f"git worktree add failed for {target}")

    linked = link_env_files(main_repo, target, copy=args.copy_env)
    mode = "copied" if args.copy_env else "symlinked"
    if linked:
        print(f"env ({mode}): {', '.join(linked)}", file=sys.stderr)
    print(target)
    return 0


def cmd_isolate_env(args: argparse.Namespace) -> int:
    process.require("git")
    top = find_worktree_top()
    main_repo = find_main_repo()
    if top is None or main_repo is None:
        raise ToolError("not inside a git repository")
    if top.resolve() == main_repo.resolve():
        raise ToolError("already in the main repository, not a linked worktree")

    names = args.files or [".env"]
    isolated: list[str] = []
    for name in names:
        dst = top / name
        if not dst.is_symlink():
            if dst.is_file():
                print(f"{name}: already an isolated copy")
                continue
            raise ToolError(f"{name}: not found in {top}")
        source = dst.resolve()
        if not source.is_file():
            raise ToolError(f"{name}: symlink target missing ({source})")
        dst.unlink()
        shutil.copy2(source, dst)
        isolated.append(name)
    if isolated:
        print(f"Isolated: {', '.join(isolated)}")
    return 0


def _repo_worktrees(main_repo: Path) -> list[Path]:
    result = _git(main_repo, "worktree", "list", "--porcelain")
    if result.returncode != 0:
        return []
    found: list[Path] = []
    main_resolved = main_repo.resolve()
    for line in result.stdout.splitlines():
        if line.startswith("worktree "):
            path = Path(line.removeprefix("worktree ").strip())
            if path.exists() and path.resolve() != main_resolved:
                found.append(path)
    return sorted(found)


def _age_days_int(commit_date: str) -> int:
    try:
        return max(0, (date.today() - date.fromisoformat(commit_date)).days)
    except ValueError:
        return 9999


def _age_days(commit_date: str) -> str:
    days = _age_days_int(commit_date)
    return f"{days}d" if days < 9999 else "?"


def _color(text: str, code: str, enabled: bool) -> str:
    return f"\033[{code}m{text}\033[0m" if enabled else text


def _short_path(path: Path, home: Path, root: Path) -> str:
    try:
        return str(path.relative_to(root))
    except ValueError:
        return str(path).replace(str(home), "~", 1)


def _truncate(text: str, width: int) -> str:
    if width <= 0:
        return ""
    return text if len(text) <= width else text[: max(1, width - 1)] + "…"


def _format_path(short: str, max_w: int, use_color: bool, *, leaf_only: bool = False) -> str:
    if leaf_only and "/" in short:
        short = short.rsplit("/", 1)[1]
    if len(short) > max_w:
        if "/" in short:
            leaf = short.rsplit("/", 1)[1]
            short = _truncate("…/" + leaf, max_w) if len(leaf) + 2 <= max_w else _truncate(leaf, max_w)
        else:
            short = _truncate(short, max_w)
    if "/" in short:
        prefix, leaf = short.rsplit("/", 1)
        return _color(prefix + "/", "2", use_color) + leaf
    return short


def render_list(
    by_repo: dict[str, list[dict]],
    *,
    width: int,
    use_color: bool,
    main_repo: Path | None,
) -> list[str]:
    all_rows = [row for rows in by_repo.values() for row in rows]
    dirty_total = sum(1 for r in all_rows if r["dirty"])
    unpushed_total = sum(1 for r in all_rows if r["unpushed"])
    narrow = width < 80
    medium = 80 <= width < 115
    lines: list[str] = []

    if narrow:
        lines.append(_color(f"  WORKTREES (width {width})", "2", use_color))
        lines.append(_color("  " + "─" * max(20, width - 4), "2", use_color))
        for idx, repo_name in enumerate(sorted(by_repo)):
            rows = sorted(by_repo[repo_name], key=lambda r: (r["age_int"], r["branch"]))
            if idx:
                lines.append("")
            lines.append("  " + _color(repo_name, "1;36", use_color) + _color(f" ({len(rows)})", "2", use_color))
            for pos, r in enumerate(rows):
                last_item = pos == len(rows) - 1
                conn = _color("└─" if last_item else "├─", "2", use_color)
                cont = _color("  " if last_item else "│ ", "2", use_color)
                raw_br = "(detached)" if r["branch"] == "detached" else r["branch"]
                br_w = max(12, width - 26)
                br_col = _color(_truncate(raw_br, br_w), "2" if r["branch"] == "detached" else "0", use_color)
                state_raw = f"● {r['dirty']}d" if r["dirty"] else "● ok"
                state_col = _color(state_raw, "33" if r["dirty"] else "32", use_color)
                sync_col = (" " + _color(f"↑{r['unpushed']}", "1;35", use_color)) if r["unpushed"] else ""
                age_code = "33" if r["age_int"] >= 30 else ("0" if r["age_int"] >= 14 else "2")
                age_col = _color(r["age"], age_code, use_color)
                lines.append(f"  {conn} {br_col}  {state_col}{sync_col}  {age_col}")
                env_label = {"symlink": "env:link", "isolated": "env:copy", "none": "env:—"}[r["env"]]
                env_code = {"symlink": "32", "isolated": "33", "none": "2"}[r["env"]]
                leaf = r["short"].rsplit("/", 1)[-1]
                lines.append(f"  {cont}  {_color(env_label, env_code, use_color)}  {_color(_truncate(leaf, max(12, width - 18)), '2', use_color)}")
    else:
        fixed = 2 + 3 + 2 + 11 + 2 + 4 + 2 + 6 + 2 + 4 + 2  # gutters + STATUS/SYNC/ENV/AGE
        max_branch = max(12, min(26 if medium else 34, max(len(r["branch"]) for r in all_rows)))
        path_w = max(16, width - fixed - max_branch)
        if path_w < 20:
            max_branch = max(12, max_branch - (20 - path_w))
            path_w = max(12, width - fixed - max_branch)
        header_line = f"  {'BRANCH':<{max_branch + 3}}  {'STATUS':<11}  {'SYNC':<4}  {'ENV':<6}  {'AGE':>4}  PATH"
        rule_w = min(width - 4, fixed + max_branch + min(path_w, 36))
        lines.append(_color(header_line, "2", use_color))
        lines.append(_color("  " + "─" * max(20, rule_w), "2", use_color))
        for idx, repo_name in enumerate(sorted(by_repo)):
            rows = sorted(by_repo[repo_name], key=lambda r: (r["age_int"], r["branch"]))
            if idx:
                lines.append("")
            lines.append("  " + _color(repo_name, "1;36", use_color) + _color(f" ({len(rows)})", "2", use_color))
            for pos, r in enumerate(rows):
                conn_col = _color("└─" if pos == len(rows) - 1 else "├─", "2", use_color)
                raw_br = "(detached)" if r["branch"] == "detached" else r["branch"]
                br_col = _color(f"{_truncate(raw_br, max_branch):<{max_branch}}", "2" if r["branch"] == "detached" else "0", use_color)
                state_raw = f"● {r['dirty']} dirty" if r["dirty"] else "● clean"
                state_col = _color(f"{state_raw:<11}", "33" if r["dirty"] else "32", use_color)
                sync_raw = f"↑{r['unpushed']}" if r["unpushed"] else "—"
                sync_col = _color(f"{sync_raw:<4}", "1;35" if r["unpushed"] else "2", use_color)
                env_label = {"symlink": "link", "isolated": "copy", "none": "—"}[r["env"]]
                env_code = {"symlink": "32", "isolated": "33", "none": "2"}[r["env"]]
                env_col = _color(f"{env_label:<6}", env_code, use_color)
                age_code = "33" if r["age_int"] >= 30 else ("0" if r["age_int"] >= 14 else "2")
                age_col = _color(f"{r['age']:>4}", age_code, use_color)
                path_col = _format_path(r["short"], path_w, use_color, leaf_only=medium)
                lines.append(f"  {conn_col} {br_col}  {state_col}  {sync_col}  {env_col}  {age_col}  {path_col}")

    parts = [f"{len(all_rows)} worktrees", f"{len(by_repo)} repos"]
    if dirty_total:
        parts.append(f"{dirty_total} dirty")
    if unpushed_total:
        parts.append(f"{unpushed_total} unpushed")
    scope = f"({main_repo.name} only · --all for all)" if main_repo is not None else "(wt clean | wt new <name>)"
    footer = " · ".join(parts) if narrow else " · ".join(parts) + f"    {scope}"
    lines.append("")
    lines.append("  " + _color(footer, "2", use_color))
    return lines


def cmd_list(args: argparse.Namespace) -> int:
    process.require("git")
    home = guard.real_home()
    root = wt_root()
    main_repo = None if args.all else find_main_repo()
    if main_repo is not None:
        paths = _repo_worktrees(main_repo)
    else:
        config = sysclean.load_config()
        roots = [home / r for r in config.roots if (home / r).is_dir()]
        paths = worktrees.discover(roots)

    if not paths:
        print("[]" if args.json else "No linked worktrees found.")
        return 0

    by_repo: dict[str, list[dict]] = {}
    json_rows: list[dict] = []
    for path in paths:
        repo = find_main_repo(path)
        repo_name = repo.name if repo else "other"
        branch = _git(path, "symbolic-ref", "--short", "-q", "HEAD").stdout.strip() or "detached"
        last = _git(path, "log", "-1", "--format=%cs").stdout.strip()
        dirty = len([line for line in _git(path, "status", "--porcelain").stdout.splitlines() if line])
        unpushed_raw = _git(path, "rev-list", "--count", "HEAD", "--not", "--remotes").stdout.strip()
        unpushed = int(unpushed_raw) if unpushed_raw.isdigit() else 0
        row = {
            "repo": repo_name,
            "path": str(path),
            "short": _short_path(path, home, root),
            "branch": branch,
            "last_commit": last,
            "age_int": _age_days_int(last),
            "age": _age_days(last),
            "dirty": dirty,
            "unpushed": unpushed,
            "env": env_mode(path),
        }
        by_repo.setdefault(repo_name, []).append(row)
        json_rows.append(
            {
                "repo": repo_name,
                "path": str(path),
                "branch": "" if branch == "detached" else branch,
                "last_commit": last,
                "age_days": row["age_int"] if row["age_int"] < 9999 else None,
                "dirty": dirty,
                "unpushed": unpushed,
                "env_mode": row["env"],
            }
        )

    if args.json:
        print(json.dumps(json_rows, indent=2))
        return 0

    use_color = sys.stdout.isatty() and not os.environ.get("NO_COLOR")
    width = shutil.get_terminal_size((100, 24)).columns
    for line in render_list(by_repo, width=width, use_color=use_color, main_repo=main_repo):
        print(line)
    return 0


def _worktree_groups(trees: list[worktrees.Worktree], home: Path) -> list[sysclean.ReviewGroup]:
    groups: list[sysclean.ReviewGroup] = []
    for tree in trees:
        if tree.in_use:
            continue
        suggested = is_suggested_clean(tree)
        short = str(tree.path).replace(str(home), "~", 1)
        branch = (tree.branch or "detached").replace(",", " /")
        tag = f"PR {tree.pr}" if tree.pr not in ("none", "unknown") else tree.status
        extra = []
        if tree.unpushed:
            extra.append(f"{tree.unpushed} unpushed")
        if tree.uncommitted:
            extra.append(f"{len(tree.uncommitted)} dirty")
        if tree.env_differs:
            extra.append("env differs")
        detail = f" · {' · '.join(extra)}" if extra else ""
        label = f"{_age_days(tree.last_commit):>4}  [{tag:<9}]  {short} ({branch}{detail})"
        groups.append(sysclean.ReviewGroup(str(tree.path), label, (tree,), 0, suggested))
    return sorted(groups, key=lambda g: (not g.preselected, g.key))


def cmd_clean(args: argparse.Namespace) -> int:
    process.require("git")
    home = guard.real_home()
    config = sysclean.load_config()
    main_repo = None if args.all else find_main_repo()
    if main_repo is not None:
        roots = [wt_root() / main_repo.name, main_repo]
        roots = [root for root in roots if root.is_dir()]
        audited = [tree for tree in worktrees.run_audit(roots, config.repos) if find_main_repo(tree.path) == main_repo]
    else:
        roots = [home / root for root in config.roots if (home / root).is_dir()]
        audited = worktrees.run_audit(roots, config.repos)

    groups = _worktree_groups(audited, home)
    if not groups:
        print("No removable worktrees found.")
        return 0

    for group in groups:
        marker = " [suggested]" if group.preselected else ""
        print(f"{'DRYRUN' if args.dry_run else 'REVIEW'}  {group.label}{marker}")
    if args.dry_run:
        print(f"\n{len(groups)} worktrees listed ({sum(g.preselected for g in groups)} suggested). Nothing changed.")
        return 0

    chosen: list[worktrees.Worktree] = sysclean.choose_groups(
        "Git worktrees to remove (Space to toggle, Enter to confirm)",
        groups,
        "worktrees",
    )
    if not chosen:
        print("Nothing removed.")
        return 0

    repos_to_prune: set[Path] = set()
    removed = 0
    for tree in chosen:
        repo = find_main_repo(tree.path)
        if repo:
            repos_to_prune.add(repo)
        guard.remove(tree.path)
        removed += 1
    for repo in sorted(repos_to_prune):
        _git(repo, "worktree", "prune")
    if process.command_exists("pnpm"):
        process.run(["pnpm", "store", "prune"], quiet=True)
    print(f"Removed {removed} worktrees and pruned {len(repos_to_prune)} repos.")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="wt",
        description="Manage git worktrees consistently across agents and manual sessions.",
    )
    sub = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")

    new_p = sub.add_parser("new", help="create a worktree under ~/Work/.worktrees/<repo>/<name> with symlinked .env")
    new_p.add_argument("name", help="worktree folder slug (also default branch name)")
    new_p.add_argument("base", nargs="?", help="base ref/branch when creating a new branch (default: HEAD)")
    new_p.add_argument("--branch", "-b", help="explicit branch name if different from name")
    new_p.add_argument("--copy-env", action="store_true", help="copy .env files instead of symlinking")

    iso_p = sub.add_parser("isolate-env", help="turn symlinked .env file(s) in current worktree into local copies")
    iso_p.add_argument("files", nargs="*", help="env filenames to isolate (default: .env)")

    list_p = sub.add_parser("list", help="list linked worktrees (current repo, or all with --all)")
    list_p.add_argument("--all", "-a", action="store_true", help="list worktrees across all configured roots")
    list_p.add_argument("--json", action="store_true", help="print machine-readable JSON for scripts and agents")

    clean_p = sub.add_parser("clean", help="interactively remove merged/stale worktrees via gum")
    clean_p.add_argument("--all", "-a", action="store_true", help="audit worktrees across all configured roots")
    clean_p.add_argument("--dry-run", action="store_true", help="preview candidates without removing anything")

    args = parser.parse_args(argv)
    if args.command == "new":
        return cmd_new(args)
    if args.command == "isolate-env":
        return cmd_isolate_env(args)
    if args.command == "list":
        return cmd_list(args)
    return cmd_clean(args)
