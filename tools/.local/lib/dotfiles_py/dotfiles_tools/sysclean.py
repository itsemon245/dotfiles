"""Report, clean, and watch disk usage. Previews unless --apply is given."""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
import tomllib
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from . import notify, process, sysclean_docker as docker, sysclean_guard as guard, sysclean_worktrees as worktrees
from .cli import ToolError
from .paths import xdg_config_home, xdg_state_home

GIB = 1024**3
SERVICE = "sysclean"
BUILDERS = ("yay", "paru", "pacman", "makepkg")
PROTECTED_IMAGES = ("my/php:*", "php:*-cli")
EPHEMERAL_IMAGES = ("127.0.0.1:*/*", "localhost:*/*", "*:tilt-*")
DEFAULT_ROOTS = ("Work", "Projects", ".codex/worktrees", "Documents")
INFO_PATHS = (
    ("Steam library", ".local/share/Steam/steamapps"),
    ("LM Studio", ".lmstudio"),
    ("Heroic tools", ".config/heroic/tools"),
)
PACMAN_CONFIG = Path("/etc/conf.d/pacman-contrib")
COREDUMP_CONFIG = Path("/etc/systemd/coredump.conf.d")
DOCKER_CONFIG = Path("/etc/docker/daemon.json")
SYSTEM_INSTALLER = "sudo ~/dotfiles/system/install-system-config --apply"
COREDUMPS = Path("/var/lib/systemd/coredump")
PACMAN_CACHE = Path("/var/cache/pacman/pkg")

LEVELS_HELP = """\
levels (each level includes the ones below it):
  1  safe     Regenerable leftovers nobody needs: AUR build folders (yay,
              paru), old built AUR packages (keeping latest 1), Trash items,
              and dangling Docker images, aged 30+ days where applicable.
              Safe to run unattended.
  2  caches   Download and build caches: uv, npm, pnpm, Gradle, Go (build and
              module), pip, Cargo, pub-cache, Composer, Intelephense, browser
              and Electron app caches, Docker build cache, throwaway dev
              Docker images (localhost/Tilt, 7+ days), plus "pnpm store
              prune". Costs a re-download later. Skipped while the owning app
              is running.
  3  review   Stopped Docker containers, Docker images no container uses, and
              leftovers you list in local.toml. Uses a multi-select checklist
              (gum) or grouped prompts; without a terminal removes nothing.
  4  report   Worktrees, Docker volumes, orphaned packages, games and models.
              Never removed by this tool; see "sysclean report".

Extra rules and protected images: ~/.config/sysclean/local.toml"""

EXAMPLES_HELP = """\
examples:
  sysclean report                    what each level would free, read-only
  sysclean clean --level 2           preview levels 1 and 2
  sysclean clean --level 2 --apply   clean levels 1 and 2
  sysclean worktrees                 which worktrees are safe to remove"""


@dataclass(frozen=True)
class Rule:
    name: str
    path: str
    level: int
    whole: bool = False  # remove the directory itself, not only its contents
    min_age_days: int = 0
    blocked_by: tuple[str, ...] = ()
    mode: str = "dir"  # "dir", "aur_packages", or "trash"


@dataclass
class Config:
    warn_gb: float = 30
    critical_gb: float = 10
    age_days: int = 30
    ephemeral_days: int = 7
    stale_days: int = 14
    worktree_warn: int = 15
    rules: list[Rule] = field(default_factory=list)
    protected_images: tuple[str, ...] = PROTECTED_IMAGES
    ephemeral_images: tuple[str, ...] = EPHEMERAL_IMAGES
    roots: tuple[str, ...] = DEFAULT_ROOTS
    repos: dict[str, str] = field(default_factory=dict)


@dataclass
class RulePlan:
    rule: Rule
    items: list[tuple[Path, int]] = field(default_factory=list)
    kept: int = 0
    kept_size: int = 0
    skipped: str | None = None
    noun: str = "folders"

    @property
    def size(self) -> int:
        return sum(size for _, size in self.items)


def default_rules(age_days: int) -> list[Rule]:
    return [
        Rule("AUR build cache (yay)", ".cache/yay", 1, min_age_days=age_days, blocked_by=BUILDERS),
        Rule("Old AUR packages (yay)", ".cache/yay", 1, min_age_days=age_days, blocked_by=BUILDERS, mode="aur_packages"),
        Rule("AUR build cache (paru)", ".cache/paru", 1, min_age_days=age_days, blocked_by=BUILDERS),
        Rule("Old AUR packages (paru)", ".cache/paru/clone", 1, min_age_days=age_days, blocked_by=BUILDERS, mode="aur_packages"),
        Rule("Trash", ".local/share/Trash/files", 1, min_age_days=age_days, mode="trash"),
        Rule("uv cache", ".cache/uv", 2),
        Rule("npm cache", ".npm/_cacache", 2),
        Rule("pnpm metadata cache", ".cache/pnpm", 2),
        Rule("Gradle cache", ".gradle/caches", 2, blocked_by=("GradleDaemon",)),
        Rule("Go build cache", ".cache/go-build", 2, blocked_by=("go",)),
        Rule("Go module cache", "go/pkg/mod", 2, blocked_by=("go",)),
        Rule("pip cache", ".cache/pip", 2),
        Rule("Cargo registry cache", ".cargo/registry/cache", 2, blocked_by=("cargo", "rustc")),
        Rule("Cargo registry sources", ".cargo/registry/src", 2, blocked_by=("cargo", "rustc")),
        Rule("Dart/Flutter pub cache", ".pub-cache", 2, blocked_by=("dart", "flutter")),
        Rule("Composer cache", ".cache/composer", 2),
        Rule("Intelephense index", ".config/intelephense/workspace", 2),
        Rule("Chrome cache", ".cache/google-chrome", 2, blocked_by=("chrome",)),
        Rule("Chromium cache", ".cache/chromium", 2, blocked_by=("chromium",)),
        Rule("Firefox cache", ".cache/mozilla", 2, blocked_by=("firefox", "firefox-bin")),
        Rule("Slack cache", ".config/Slack/Cache", 2, blocked_by=("slack",)),
        Rule("Slack code cache", ".config/Slack/Code Cache", 2, blocked_by=("slack",)),
        Rule("Claude cache", ".config/Claude/Cache", 2, blocked_by=("claude-desktop",)),
        Rule("Claude code cache", ".config/Claude/Code Cache", 2, blocked_by=("claude-desktop",)),
        Rule("Discord cache", ".config/discord/Cache", 2, blocked_by=("Discord", "discord")),
        Rule("Thumbnail cache", ".cache/thumbnails", 2),
        Rule("TypeScript cache", ".cache/typescript", 2),
        Rule("NVIDIA shader cache", ".cache/nvidia", 2),
    ]


def load_config(path: Path | None = None) -> Config:
    """Machine-specific settings live outside this public repo."""
    path = path or xdg_config_home() / "sysclean" / "local.toml"
    data: dict[str, Any] = {}
    if path.exists():
        try:
            data = tomllib.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as error:
            raise ToolError(f"could not read {path}: {error}") from error
    config = Config()
    watch = data.get("watch", {})
    config.warn_gb = float(watch.get("warn_gb", config.warn_gb))
    config.critical_gb = float(watch.get("critical_gb", config.critical_gb))
    config.age_days = int(data.get("age_days", config.age_days))
    docker_cfg = data.get("docker", {})
    config.protected_images = PROTECTED_IMAGES + tuple(docker_cfg.get("protected", ()))
    config.ephemeral_images = EPHEMERAL_IMAGES + tuple(docker_cfg.get("ephemeral", ()))
    config.ephemeral_days = int(docker_cfg.get("ephemeral_days", config.ephemeral_days))
    config.stale_days = int(docker_cfg.get("stale_days", config.stale_days))
    trees = data.get("worktrees", {})
    config.roots = tuple(trees.get("roots", DEFAULT_ROOTS))
    config.repos = dict(trees.get("repos", {}))
    config.worktree_warn = int(trees.get("warn_count", config.worktree_warn))
    config.rules = default_rules(config.age_days)
    for item in data.get("rules", []):
        try:
            level = int(item["level"])
            if level not in (1, 2, 3):
                raise ValueError(level)
            config.rules.append(Rule(str(item.get("name", item["path"])), str(item["path"]), level, bool(item.get("whole", False))))
        except (KeyError, TypeError, ValueError) as error:
            raise ToolError(f"invalid rule in {path}: {item}") from error
    return config


def human(size: float) -> str:
    return f"{size / GIB:.2f}G" if size >= GIB / 10 else f"{size / 1024**2:.0f}M"


def _trash_deleted_at(info_file: Path, fallback: float) -> float:
    """Deletion timestamp from FreeDesktop .trashinfo, falling back to mtime."""
    if info_file.is_file() and not info_file.is_symlink():
        try:
            text = info_file.read_text(encoding="utf-8", errors="replace")
            match = re.search(r"^DeletionDate=(\S+)", text, flags=re.MULTILINE)
            if match:
                return datetime.fromisoformat(match.group(1)).timestamp()
        except (OSError, ValueError):
            pass
        try:
            return os.lstat(info_file).st_mtime
        except OSError:
            pass
    return fallback


def _plan_aur_packages(plan: RulePlan, root: Path, cutoff: float) -> None:
    """Keep only the newest built .pkg.tar.* archive inside recent AUR folders."""
    plan.noun = "packages"
    for entry in sorted(root.iterdir()):
        if entry.is_symlink() or not entry.is_dir():
            continue
        usage = guard.measure(entry)
        if plan.rule.min_age_days and usage.newest <= cutoff:
            continue  # whole folder is already covered by the AUR build cache rule
        archives = [
            child
            for child in entry.iterdir()
            if not child.is_symlink()
            and child.is_file()
            and ".pkg.tar." in child.name
            and not child.name.endswith(".sig")
        ]
        if len(archives) <= 1:
            continue
        archives.sort(key=lambda item: os.lstat(item).st_mtime, reverse=True)
        for old in archives[1:]:
            plan.items.append((old, guard.measure(old).size))
            sig = old.with_name(old.name + ".sig")
            if sig.is_file() and not sig.is_symlink():
                plan.items.append((sig, guard.measure(sig).size))


def _plan_trash(plan: RulePlan, root: Path, cutoff: float) -> None:
    """Remove Trash items deleted more than min_age_days ago, plus their .trashinfo."""
    plan.noun = "items"
    info_dir = root.parent / "info"
    for entry in sorted(root.iterdir()):
        usage = guard.measure(entry)
        info_file = info_dir / f"{entry.name}.trashinfo"
        deleted_at = _trash_deleted_at(info_file, usage.newest)
        if plan.rule.min_age_days and deleted_at > cutoff:
            plan.kept += 1
            plan.kept_size += usage.size
        else:
            plan.items.append((entry, usage.size))
            if info_file.is_file() and not info_file.is_symlink():
                plan.items.append((info_file, guard.measure(info_file).size))


def plan_rule(rule: Rule, base: Path, now: float, running: set[str], busy: dict[Path, set[str]]) -> RulePlan:
    plan = RulePlan(rule)
    root, reason = guard.check_target(base, rule.path)
    if root is None:
        plan.skipped = reason
        return plan
    if root in busy:
        plan.skipped = "in use by " + ", ".join(sorted(busy[root])[:3])
        return plan
    blockers = sorted(running.intersection(rule.blocked_by))
    if blockers:
        plan.skipped = "running: " + ", ".join(blockers)
        return plan
    cutoff = now - rule.min_age_days * 86400
    try:
        if rule.mode == "aur_packages":
            _plan_aur_packages(plan, root, cutoff)
        elif rule.mode == "trash":
            _plan_trash(plan, root, cutoff)
        else:
            entries = [root] if rule.whole else sorted(root.iterdir())
            for entry in entries:
                usage = guard.measure(entry)
                if rule.min_age_days and usage.newest > cutoff:
                    plan.kept += 1
                    plan.kept_size += usage.size
                else:
                    plan.items.append((entry, usage.size))
    except (ToolError, OSError) as error:
        plan.items.clear()
        plan.skipped = str(error)
    return plan


def plan_rules(rules: list[Rule], base: Path) -> list[RulePlan]:
    roots = [path for path in (guard.check_target(base, rule.path)[0] for rule in rules) if path]
    busy = guard.users_of(roots)
    running = guard.running_commands()
    return [plan_rule(rule, base, time.time(), running, busy) for rule in rules]


def confirm(question: str) -> bool:
    """Level 3 is per-item. Without a terminal the answer is always no."""
    if not sys.stdin.isatty():
        return False
    return input(f"{question} [y/N] ").strip().lower() == "y"


@dataclass
class DockerPlan:
    dangling: list[docker.Image] = field(default_factory=list)  # old enough to remove, level 1
    recent: list[docker.Image] = field(default_factory=list)  # dangling, but kept for now
    ephemeral: list[docker.Image] = field(default_factory=list)  # throwaway dev builds, level 2
    tagged: list[docker.Image] = field(default_factory=list)  # unused tagged images, level 3
    stopped: list[docker.Container] = field(default_factory=list)  # exited/created/dead containers, level 3
    all_images: list[docker.Image] = field(default_factory=list)
    build_cache: int = 0  # reclaimable build cache bytes, level 2
    skipped: str | None = None


@dataclass(frozen=True)
class ReviewGroup:
    key: str
    label: str
    items: tuple[Any, ...]
    size: int
    preselected: bool


def _age_label(moment: datetime | None, now: datetime) -> str:
    if moment is None:
        return "age unknown"
    days = max(0, (now - moment).days)
    if days == 0:
        return "today"
    if days < 30:
        return f"{days}d ago"
    return f"{days // 30}mo ago"


def group_stopped_containers(
    containers: list[docker.Container],
    images_by_id: dict[str, docker.Image],
    now: datetime,
    stale_days: int = 14,
) -> list[ReviewGroup]:
    buckets: dict[str, list[docker.Container]] = {}
    for container in containers:
        key = f"project:{container.project}" if container.project else f"container:{container.name}"
        buckets.setdefault(key, []).append(container)
    groups: list[ReviewGroup] = []
    for key, members in buckets.items():
        project = members[0].project
        times = [c.finished for c in members if c.finished is not None]
        newest = max(times) if times else None
        age_text = _age_label(newest, now)
        preselected = bool(times) and all(c.finished is not None and (now - c.finished).days >= stale_days for c in members)
        pinned_ids = {c.image_id for c in members if c.image_id in images_by_id}
        unlockable = sum(images_by_id[img_id].size for img_id in pinned_ids)
        if project:
            label = f"{project} ({len(members)} stopped · {age_text} · ~{human(unlockable)} images)"
        else:
            c = members[0]
            ref = (c.image_ref or "container").replace(",", " /")
            label = f"{c.name} ({ref} · {age_text})"
        groups.append(ReviewGroup(key, label, tuple(members), unlockable, preselected))
    return sorted(groups, key=lambda g: (-g.size, g.key))


def group_unused_images(
    images: list[docker.Image],
    now: datetime,
    stale_days: int = 14,
) -> list[ReviewGroup]:
    buckets: dict[str, list[docker.Image]] = {}
    for image in images:
        buckets.setdefault(docker.image_group_key(image), []).append(image)
    groups: list[ReviewGroup] = []
    for repo, members in buckets.items():
        total = sum(img.size for img in members)
        times = [img.created for img in members if img.created is not None]
        newest = max(times) if times else None
        age_text = _age_label(newest, now)
        preselected = all(docker.is_obvious_image(img, now, stale_days) for img in members)
        if len(members) == 1:
            clean_name = members[0].label.replace(",", " /")
            label = f"{human(total):>6}  {clean_name} ({age_text})"
        else:
            label = f"{human(total):>6}  {repo} ({len(members)} images · {age_text})"
        groups.append(ReviewGroup(repo, label, tuple(members), total, preselected))
    return sorted(groups, key=lambda g: (-g.size, g.key))


def _choose_with_gum(header: str, groups: list[ReviewGroup], noun: str) -> list[Any]:
    cmd = ["gum", "choose", "--no-limit", "--height", "20", "--header", header]
    preselected = [g.label for g in groups if g.preselected]
    if preselected:
        cmd.extend(["--selected", ",".join(preselected)])
    result = subprocess.run(cmd, input="\n".join(g.label for g in groups) + "\n", stdout=subprocess.PIPE, text=True)
    if result.returncode == 130:
        raise KeyboardInterrupt
    if result.returncode != 0:
        return []
    picked_labels = {line for line in result.stdout.splitlines() if line}
    selected = [item for group in groups if group.label in picked_labels for item in group.items]
    if not selected:
        return []
    if not confirm(f"Remove {len(selected)} selected {noun}?"):
        return []
    return selected


def choose_groups(header: str, groups: list[ReviewGroup], noun: str, *, use_gum: bool | None = None) -> list[Any]:
    """Let the user pick Level 3 Docker groups via gum multi-select or grouped prompts."""
    if not groups or not sys.stdin.isatty():
        return []
    if use_gum is None:
        use_gum = process.command_exists("gum")
    if use_gum:
        return _choose_with_gum(header, groups, noun)
    selected: list[Any] = []
    for group in groups:
        hint = " [suggested]" if group.preselected else ""
        if len(group.items) == 1:
            answer = input(f"Remove {group.label}{hint}? [y/N/q] ").strip().lower()
            if answer == "q":
                break
            if answer == "y":
                selected.extend(group.items)
        else:
            answer = input(f"Remove {group.label}{hint}? [y/N/i/q] ").strip().lower()
            if answer == "q":
                break
            if answer == "y":
                selected.extend(group.items)
            elif answer == "i":
                for item in group.items:
                    item_name = getattr(item, "label", getattr(item, "name", str(item)))
                    if confirm(f"  Remove {item_name}?"):
                        selected.append(item)
    return selected


def docker_images(level: int, config: Config) -> DockerPlan:
    """Dangling, ephemeral dev, and unused tagged images, plus stopped containers and build cache."""
    if not docker.available():
        return DockerPlan(skipped="Docker is not available")
    try:
        images = docker.images()
        used = docker.used_image_ids()
        build_cache = docker.build_cache_reclaimable() if level >= 2 else 0
        stopped = docker.stopped_containers() if level >= 3 else []
    except (ToolError, OSError, ValueError) as error:
        return DockerPlan(skipped=str(error))
    now = datetime.now().astimezone()
    unused = docker.candidates(images, used, config.protected_images, tagged=False, now=now, min_age_days=0)
    dangling = docker.candidates(images, used, config.protected_images, tagged=False, now=now, min_age_days=config.age_days)
    all_tagged = docker.candidates(images, used, config.protected_images, tagged=True, now=now, min_age_days=0) if level >= 2 else []
    ephemeral = [
        img
        for img in all_tagged
        if docker.is_protected(img, config.ephemeral_images)
        and img.created is not None
        and (now - img.created).days >= config.ephemeral_days
    ]
    ephemeral_ids = {img.id for img in ephemeral}
    tagged = [img for img in all_tagged if img.id not in ephemeral_ids] if level >= 3 else []
    return DockerPlan(dangling, [image for image in unused if image not in dangling], ephemeral, tagged, stopped, images, build_cache)


def kept_note(count: int, size: int, age_days: int, noun: str) -> str:
    return f"{count} {noun} newer than {age_days} days kept ({human(size)})"


def clean(level: int, apply: bool, config: Config, base: Path) -> dict[str, Any]:
    base = guard.check_base(base)
    summary: dict[str, Any] = {"planned": 0, "kept": 0, "removed": 0, "skipped": [], "failed": []}
    start = shutil.disk_usage(base).free

    def remove_paths(plan: RulePlan) -> None:
        for path, _ in plan.items:
            try:
                guard.remove(path)
                summary["removed"] += 1
            except OSError as error:
                summary["failed"].append(f"{path}: {error}")

    for plan in plan_rules([rule for rule in config.rules if rule.level <= level], base):
        if plan.skipped:
            if plan.skipped != "missing":
                summary["skipped"].append(f"{plan.rule.name}: {plan.skipped}")
                print(f"SKIP    {plan.rule.name}: {plan.skipped}")
            continue
        if plan.kept:
            summary["kept"] += plan.kept_size
            print(f"KEEP    {human(plan.kept_size):>8}  {plan.rule.name}: {kept_note(plan.kept, plan.kept_size, plan.rule.min_age_days, plan.noun)}")
        if not plan.items:
            continue
        kept = f" ({plan.kept} recent kept)" if plan.kept else ""
        summary["planned"] += plan.size
        verb = "REMOVE " if apply else "PREVIEW"
        print(f"{verb} {human(plan.size):>8}  {plan.rule.name}{kept}")
        if not apply:
            continue
        if plan.rule.level == 3 and not confirm(f"Remove {plan.rule.name} ({human(plan.size)})?"):
            summary["skipped"].append(f"{plan.rule.name}: not confirmed")
            continue
        remove_paths(plan)

    images = docker_images(level, config)
    now = datetime.now().astimezone()
    if images.skipped:
        summary["skipped"].append(f"Docker: {images.skipped}")
        print(f"SKIP    Docker: {images.skipped}")
    if images.recent:
        size = sum(image.size for image in images.recent)
        summary["kept"] += size
        print(f"KEEP    {human(size):>8}  Dangling Docker images: {kept_note(len(images.recent), size, config.age_days, 'images')}")

    # Level 1 (dangling) and Level 2 (ephemeral dev builds) — no prompt needed.
    for image in images.dangling + images.ephemeral:
        summary["planned"] += image.size
        print(f"{'REMOVE ' if apply else 'PREVIEW'} {human(image.size):>8}  Docker image {image.label}")
        if not apply:
            continue
        error = docker.remove_image(image)
        if error:
            summary["failed"].append(f"{image.label}: {error}")
        else:
            summary["removed"] += 1

    if level >= 2 and images.build_cache:
        summary["planned"] += images.build_cache
        print(f"{'REMOVE ' if apply else 'PREVIEW'} {human(images.build_cache):>8}  Docker build cache")
        if apply:
            error = docker.prune_build_cache()
            if error:
                summary["failed"].append(f"Docker build cache: {error}")
            else:
                summary["removed"] += 1

    # Level 3: stopped containers first (so removing a stack unlocks its images).
    removed_containers = 0
    if level >= 3 and images.stopped:
        images_by_id = {img.id: img for img in images.all_images}
        container_groups = group_stopped_containers(images.stopped, images_by_id, now, config.stale_days)
        for group in container_groups:
            marker = " [suggested]" if group.preselected else ""
            print(f"{'REVIEW ' if apply else 'PREVIEW'} {'':>8}  Stopped containers: {group.label}{marker}")
        if apply:
            chosen_containers = choose_groups(
                "Stopped Docker containers (Space to toggle, Enter to confirm)",
                container_groups,
                "containers",
            )
            if not chosen_containers:
                summary["skipped"].append(f"Stopped containers ({len(images.stopped)}): not confirmed")
            for container in chosen_containers:
                error = docker.remove_container(container)
                if error:
                    summary["failed"].append(f"container {container.name}: {error}")
                else:
                    summary["removed"] += 1
                    removed_containers += 1

    # Re-evaluate unused tagged images if stopped containers were removed.
    tagged_candidates = images.tagged
    if apply and removed_containers:
        try:
            refreshed_used = docker.used_image_ids()
            all_tagged = docker.candidates(images.all_images, refreshed_used, config.protected_images, tagged=True, now=now, min_age_days=0)
            already_removed = {img.id for img in images.ephemeral}
            tagged_candidates = [img for img in all_tagged if img.id not in already_removed]
        except (ToolError, OSError, ValueError):
            pass

    if level >= 3 and tagged_candidates:
        image_groups = group_unused_images(tagged_candidates, now, config.stale_days)
        for group in image_groups:
            summary["planned"] += group.size
            marker = " [suggested]" if group.preselected else ""
            print(f"{'REVIEW ' if apply else 'PREVIEW'} {human(group.size):>8}  Docker images: {group.label}{marker}")
        if apply:
            chosen_images = choose_groups(
                "Unused Docker images (Space to toggle, Enter to confirm)",
                image_groups,
                "images",
            )
            if not chosen_images:
                summary["skipped"].append(f"Unused Docker images ({len(tagged_candidates)}): not confirmed")
            for image in chosen_images:
                error = docker.remove_image(image)
                if error:
                    summary["failed"].append(f"{image.label}: {error}")
                else:
                    summary["removed"] += 1

    if level >= 2 and process.command_exists("pnpm"):
        print(f"{'RUN    ' if apply else 'PREVIEW'} {'':>8}  pnpm store prune")
        if apply and process.run(["pnpm", "store", "prune"], quiet=True).returncode != 0:
            summary["failed"].append("pnpm store prune")

    summary["freed"] = max(0, shutil.disk_usage(base).free - start)
    if apply:
        print(f"Freed {human(summary['freed'])}.")
    elif summary["planned"]:
        print(f"Would free up to {human(summary['planned'])}. Nothing changed; use --apply to clean.")
    else:
        why = f" {human(summary['kept'])} is newer than {config.age_days} days and kept." if summary["kept"] else ""
        higher = f" Try --level {level + 1} for more." if level < 3 else ""
        print(f"Nothing to clean at level {level}.{why}{higher}")
    for failure in summary["failed"]:
        print(f"FAILED  {failure}", file=sys.stderr)
    return summary


def post_summary(summary: dict[str, Any], level: int, apply: bool) -> None:
    if not summary["planned"] and not summary["failed"]:
        return  # a weekly "nothing to do" is only noise
    details = []
    if summary["skipped"]:
        details.append(f"{len(summary['skipped'])} skipped")
    if summary["failed"]:
        details.append(f"{len(summary['failed'])} failed")
    suffix = f" ({', '.join(details)})" if details else ""
    if apply:
        title = "🧹 Cleanup finished"
        body = f"Level {level} freed {human(summary['freed'])}{suffix}."
    else:
        title = "🧹 Cleanup preview"
        body = f"Level {level} could free {human(summary['planned'])}{suffix}. Nothing was removed."
    notify.post(
        SERVICE,
        title,
        body,
        icon="user-trash",
        urgency="critical" if summary["failed"] else "normal",
        key="sysclean-clean",
        ttl=7 * 86400,
    )


def watch_state_file() -> Path:
    return xdg_state_home() / SERVICE / "watch.json"


def disk_level(free: float, config: Config) -> str:
    gib = free / GIB
    if gib < config.critical_gb:
        return "critical"
    return "warning" if gib < config.warn_gb else "ok"


def watch(config: Config, path: Path = Path("/")) -> int:
    """Notify once per crossing into a worse level or above worktree cap. Never removes anything."""
    free = shutil.disk_usage(path).free
    level = disk_level(free, config)
    state_file = watch_state_file()
    try:
        saved = json.loads(state_file.read_text(encoding="utf-8"))
        if not isinstance(saved, dict):
            saved = {}
    except (OSError, ValueError):
        saved = {}
    previous = saved.get("level", "ok")
    order = ("ok", "warning", "critical")
    if order.index(level) > order.index(previous if previous in order else "ok"):
        try:
            plans = plan_rules([rule for rule in config.rules if rule.level <= 2], guard.check_base(guard.real_home()))
            hint = f" About {human(sum(plan.size for plan in plans))} can be cleaned with sysclean clean --level 2."
        except (ToolError, OSError):
            hint = " Run sysclean report."
        notify.post(
            SERVICE,
            "💾 Disk space critical" if level == "critical" else "💾 Disk space low",
            f"{human(free)} free on {path}.{hint}",
            icon="drive-harddisk",
            urgency="critical" if level == "critical" else "normal",
            key="sysclean-low-disk",
        )

    worktrees_over = False
    if config.worktree_warn > 0:
        try:
            home = guard.check_base(guard.real_home())
            roots = [home / root for root in config.roots if (home / root).is_dir()]
            count = len(worktrees.discover(roots))
            worktrees_over = count > config.worktree_warn
            if worktrees_over and not saved.get("worktrees_warned"):
                notify.post(
                    SERVICE,
                    f"🌿 {count} git worktrees",
                    "Run 'wt clean' to remove merged or stale worktrees.",
                    icon="folder",
                    urgency="normal",
                    key="sysclean-worktrees",
                    ttl=7 * 86400,
                )
        except (ToolError, OSError):
            pass

    try:
        state_file.parent.mkdir(parents=True, exist_ok=True)
        state_file.write_text(json.dumps({"level": level, "worktrees_warned": worktrees_over}), encoding="utf-8")
    except OSError as error:
        print(f"sysclean: could not save watch state: {error}", file=sys.stderr)
    print(f"{human(free)} free on {path}: {level}")
    return 0


def _directory_size(path: Path) -> int | None:
    try:
        return sum(entry.stat(follow_symlinks=False).st_blocks * 512 for entry in os.scandir(path))
    except OSError:
        return None


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except OSError:
        return ""


def pacman_configured(text: str) -> bool:
    """PACCACHE_ARGS keeps at most two versions (paccache.timer then trims weekly)."""
    match = re.search(r"^PACCACHE_ARGS=['\"]?([^'\"\n]*)", text, flags=re.MULTILINE)
    return bool(match and re.search(r"(^|\s)(-k\s*|--keep[= ])[0-2]\b", match.group(1)))


def coredump_configured(directory: Path) -> bool:
    files = sorted(directory.glob("*.conf")) if directory.is_dir() else []
    return any(re.search(r"^MaxUse=\S+", _read(path), flags=re.MULTILINE) for path in files)


def docker_configured(text: str) -> bool:
    try:
        data = json.loads(text) if text.strip() else {}
    except ValueError:
        return False
    gc = data.get("builder", {}).get("gc", {}) if isinstance(data, dict) else {}
    return bool(gc.get("enabled") and gc.get("defaultKeepStorage")) and "max-size" in data.get("log-opts", {})


def root_owned_status() -> list[dict[str, str]]:
    """Items only root can clean, and whether the setting that keeps each one in check is in place."""
    def row(name: str, size: int | None, ok: bool) -> dict[str, str]:
        return {"name": name, "size": human(size) if size is not None else "unknown", "advice": "ok, trimmed automatically" if ok else f"run {SYSTEM_INSTALLER}"}

    return [
        row("Pacman cache", _directory_size(PACMAN_CACHE), pacman_configured(_read(PACMAN_CONFIG))),
        row("Coredumps", _directory_size(COREDUMPS), coredump_configured(COREDUMP_CONFIG)),
        row("Docker build cache and logs", None, docker_configured(_read(DOCKER_CONFIG))),
    ]


def orphaned_packages() -> list[str] | None:
    if not process.command_exists("pacman"):
        return None
    return process.command_lines(["pacman", "-Qdtq"])


def report_data(config: Config, base: Path) -> dict[str, Any]:
    base = guard.check_base(base)
    usage = shutil.disk_usage(base)
    plans = plan_rules([rule for rule in config.rules if rule.level <= 3], base)
    images = docker_images(3, config)
    docker_reason = images.skipped
    volumes: list[docker.Volume] | None = None
    if docker_reason is None:
        try:
            volumes = docker.unattached_volumes()
        except (ToolError, OSError, ValueError) as error:
            docker_reason = str(error)
    info = []
    for name, relative in INFO_PATHS:
        path = base / relative
        if path.is_dir():
            try:
                info.append({"name": name, "size": human(guard.measure(path).size)})
            except (ToolError, OSError):
                pass
    roots = [base / root for root in config.roots if (base / root).is_dir()]
    orphans = orphaned_packages()
    return {
        "free": human(usage.free),
        "total": human(usage.total),
        "levels": {
            str(level): [
                {
                    "name": plan.rule.name,
                    "size": human(plan.size),
                    "bytes": plan.size,
                    "kept": plan.kept,
                    "kept_size": human(plan.kept_size),
                    "kept_noun": plan.noun,
                    "min_age_days": plan.rule.min_age_days,
                    "skipped": plan.skipped,
                }
                for plan in plans
                if plan.rule.level == level and plan.skipped != "missing" and (plan.items or plan.skipped or plan.kept)
            ]
            for level in (1, 2, 3)
        },
        "docker": {
            "unavailable": docker_reason,
            "build_cache": human(images.build_cache) if images.build_cache else None,
            "dangling": [{"image": image.label, "size": human(image.size)} for image in images.dangling],
            "dangling_recent": [{"image": image.label, "size": human(image.size)} for image in images.recent],
            "ephemeral": [{"image": image.label, "size": human(image.size)} for image in images.ephemeral],
            "stopped_containers": [
                {"label": group.label, "count": len(group.items), "preselected": group.preselected}
                for group in group_stopped_containers(
                    images.stopped, {img.id: img for img in images.all_images}, datetime.now().astimezone(), config.stale_days
                )
            ],
            "unused_tagged": [{"image": image.label, "size": human(image.size)} for image in images.tagged],
            "unattached_volumes": None if volumes is None else [asdict(volume) for volume in volumes],
        },
        "root_owned": root_owned_status(),
        "orphaned_packages": orphans,
        "worktrees": len(worktrees.discover(roots)),
        "large": info,
        "age_days": config.age_days,
    }


def print_report(data: dict[str, Any]) -> None:
    print(f"Free: {data['free']} of {data['total']}\n")
    titles = {"1": "Level 1: safe", "2": "Level 2: caches", "3": "Level 3: review"}
    for level, title in titles.items():
        print(title)
        rows = data["levels"][level]
        for row in rows:
            state = f"skipped: {row['skipped']}" if row["skipped"] else ""
            if row["kept"]:
                noun = row.get("kept_noun", "folders")
                state = f"{state}  + {row['kept_size']} kept, {row['kept']} {noun} newer than {row['min_age_days']} days".strip()
            print(f"  {row['size']:>8}  {row['name']}  {state}".rstrip())
        if level == "1":
            for image in data["docker"]["dangling"]:
                print(f"  {image['size']:>8}  Docker image {image['image']}")
            recent = data["docker"].get("dangling_recent") or []
            if recent:
                print(f"  {'':>8}  + {len(recent)} dangling Docker images kept until they are {data['age_days']} days old")
        if level == "2":
            if data["docker"].get("build_cache"):
                print(f"  {data['docker']['build_cache']:>8}  Docker build cache")
            for image in data["docker"].get("ephemeral") or []:
                print(f"  {image['size']:>8}  Docker dev image {image['image']}")
        if level == "3":
            for group in data["docker"].get("stopped_containers") or []:
                print(f"  {'':>8}  Stopped containers: {group['label']}")
            for image in data["docker"]["unused_tagged"]:
                print(f"  {image['size']:>8}  Docker image {image['image']}")
        if (
            not rows
            and not (level == "1" and (data["docker"]["dangling"] or data["docker"].get("dangling_recent")))
            and not (level == "2" and (data["docker"].get("build_cache") or data["docker"].get("ephemeral")))
            and not (level == "3" and (data["docker"]["unused_tagged"] or data["docker"].get("stopped_containers")))
        ):
            print("  nothing to clean")
        print()
    print("Level 4: report only")
    if data["docker"]["unavailable"]:
        print(f"  Docker unavailable: {data['docker']['unavailable']}")
    elif data["docker"]["unattached_volumes"] is not None:
        print(f"  Unattached Docker volumes: {len(data['docker']['unattached_volumes'])} (sysclean volumes)")
    print(f"  Worktrees: {data['worktrees']} (sysclean worktrees)")
    orphans = data["orphaned_packages"]
    print("  Orphaned packages: " + ("unavailable" if orphans is None else f"{len(orphans)}" + (f" ({', '.join(orphans[:6])})" if orphans else "")))
    for item in data["large"]:
        print(f"  {item['size']:>8}  {item['name']}")
    print("\nRoot-owned (not cleaned by this tool)")
    for row in data["root_owned"]:
        print(f"  {row['size']:>8}  {row['name']}: {row['advice']}")


def print_worktrees(trees: list[worktrees.Worktree], home: Path) -> None:
    groups: dict[str, list[worktrees.Worktree]] = {}
    for tree in trees:
        groups.setdefault(tree.status, []).append(tree)
    for status, members in groups.items():
        size = worktrees.reclaimable([tree.path for tree in members])
        print(f"{status}: {len(members)}, about {human(size)} if all removed")
        for tree in members:
            label = str(tree.path).replace(str(home), "~", 1)
            extra = []
            if tree.pr not in ("none", "unknown"):
                extra.append(f"PR {tree.pr}")
            if tree.unpushed:
                extra.append(f"{tree.unpushed} unpushed")
            if tree.uncommitted:
                extra.append(f"{len(tree.uncommitted)} changed")
            if tree.env_differs:
                extra.append("env differs: " + ", ".join(tree.env_differs))
            if tree.failed:
                extra.append("failed: " + ", ".join(tree.failed))
            if tree.pr == "unknown":
                extra.append("PR unknown")
            if tree.session_days is not None:
                extra.append(f"session {tree.session_days}d ago")
            print(f"  {label} [{tree.branch or 'detached'}] {tree.last_commit}  {'; '.join(extra)}".rstrip())
        print()


def tree_json(tree: worktrees.Worktree) -> dict[str, Any]:
    return {**asdict(tree), "path": str(tree.path)}


def main(argv: list[str] | None = None) -> int:
    raw = argparse.RawDescriptionHelpFormatter
    parser = argparse.ArgumentParser(
        prog="sysclean", description=__doc__, epilog=f"{LEVELS_HELP}\n\n{EXAMPLES_HELP}", formatter_class=raw
    )
    commands = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")

    report = commands.add_parser(
        "report",
        help="read-only report of what each level would free",
        description="Show what each level would free, what it keeps and why, and items only you can remove. Changes nothing.",
        epilog=LEVELS_HELP,
        formatter_class=raw,
    )
    report.add_argument("--json", action="store_true", help="print machine-readable JSON")

    cleaner = commands.add_parser(
        "clean",
        help="preview a cleanup, or apply it with --apply",
        description="Preview what a level would remove. Nothing changes without --apply.",
        epilog=f"{LEVELS_HELP}\n\n{EXAMPLES_HELP}",
        formatter_class=raw,
    )
    cleaner.add_argument(
        "--level", type=int, choices=(1, 2, 3), default=1, metavar="N", help="1 safe, 2 caches, 3 review (default: 1)"
    )
    cleaner.add_argument("--apply", action="store_true", help="actually remove things (default: preview only)")
    cleaner.add_argument("--notify", action="store_true", help="post the result as a desktop notification")
    cleaner.add_argument("--notify-start", action="store_true", help="also post a notice before starting")

    trees = commands.add_parser(
        "worktrees",
        help="read-only status of every git worktree",
        description=(
            "List git worktrees under ~/Work, ~/Projects, ~/Documents and ~/.codex/worktrees with a status: "
            "safe, unpushed, uncommitted, open-pr, recent-session, env-differs, in-use, unmerged or unknown. "
            "Removes nothing. Takes a minute or two."
        ),
    )
    trees.add_argument("--json", action="store_true", help="print machine-readable JSON")

    commands.add_parser(
        "volumes",
        help="read-only summary of unattached Docker volumes",
        description="List Docker volumes no container uses. This tool never removes volumes.",
    )
    commands.add_parser(
        "watch",
        help="check free space and notify when low",
        description="Notify once when free space drops below 30G, and again below 10G. Never removes anything.",
    )

    args = parser.parse_args(argv)
    config = load_config()
    home = guard.real_home()

    if args.command == "report":
        data = report_data(config, home)
        print(json.dumps(data, indent=1)) if args.json else print_report(data)
        return 0
    if args.command == "clean":
        if args.notify_start:
            notify.post(SERVICE, "🧹 Cleanup starting", f"Level {args.level}.", icon="user-trash", key="sysclean-clean", ttl=3600)
        summary = clean(args.level, args.apply, config, home)
        if args.notify:
            post_summary(summary, args.level, args.apply)
        return 1 if summary["failed"] else 0
    if args.command == "worktrees":
        process.require("git")
        found = worktrees.run_audit([home / root for root in config.roots if (home / root).is_dir()], config.repos)
        print(json.dumps([tree_json(tree) for tree in found], indent=1, default=str)) if args.json else print_worktrees(found, home)
        return 0
    if args.command == "volumes":
        process.require("docker")
        if not docker.available():
            raise ToolError("Docker is not running")
        volumes = docker.unattached_volumes()
        for volume in volumes:
            print(f"{volume.size:>9}  {volume.kind:<9} {volume.project:<14} {volume.name[:32]}")
        print(f"{len(volumes)} unattached. This tool never removes volumes.")
        return 0
    return watch(config)
