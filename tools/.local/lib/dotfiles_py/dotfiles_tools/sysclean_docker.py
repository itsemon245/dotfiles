"""Docker rules for sysclean. Removal is by exact ID or name, and never forced."""

from __future__ import annotations

import fnmatch
import json
import re
import subprocess
from dataclasses import dataclass
from datetime import datetime

from . import process
from .cli import ToolError

_SIZE_UNITS = {"B": 1, "KB": 1000, "MB": 1000**2, "GB": 1000**3, "TB": 1000**4}

PROBE_IMAGE = "alpine:latest"
# Reads a marker per volume. Mounted read-only, with no network and no pull.
PROBE_SCRIPT = (
    'for d in /v/*; do n=$(basename "$d"); k=other; '
    '[ -z "$(ls -A "$d")" ] && k=empty; '
    '[ -e "$d/PG_VERSION" ] || [ -e "$d/data/PG_VERSION" ] || [ -e "$d/18/docker/PG_VERSION" ] && k=postgres; '
    '[ -d "$d/mysql" ] && k=mysql; '
    '[ -e "$d/dump.rdb" ] && k=redis; '
    'echo "$n $k"; done'
)


@dataclass(frozen=True)
class Image:
    id: str
    tags: tuple[str, ...]
    size: int
    created: datetime | None

    @property
    def label(self) -> str:
        return ", ".join(self.tags) or self.id.removeprefix("sha256:")[:12]


@dataclass(frozen=True)
class Container:
    id: str
    name: str
    image_id: str
    image_ref: str
    project: str
    finished: datetime | None


@dataclass(frozen=True)
class Volume:
    name: str
    size: str
    project: str
    kind: str


def _docker(*args: str, timeout: int = 120) -> subprocess.CompletedProcess:
    return subprocess.run(["docker", *args], capture_output=True, text=True, timeout=timeout)


def available() -> bool:
    if not process.command_exists("docker"):
        return False
    try:
        return _docker("info", "--format", "{{.ID}}", timeout=15).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def _output(*args: str) -> str:
    result = _docker(*args)
    if result.returncode != 0:
        raise ToolError(f"docker {args[0]} failed: {result.stderr.strip()[:160]}")
    return result.stdout


def images() -> list[Image]:
    # Docker 29 leaves untagged images out of the plain listing, so ask for them separately.
    tagged = _output("images", "--no-trunc", "-q").split()
    dangling = _output("images", "--no-trunc", "-q", "--filter", "dangling=true").split()
    ids = sorted(set(tagged + dangling))
    if not ids:
        return []
    found = []
    for item in json.loads(_output("image", "inspect", *ids)):
        try:
            created = datetime.fromisoformat(item["Created"])
        except (KeyError, TypeError, ValueError):
            created = None
        found.append(Image(item["Id"], tuple(item.get("RepoTags") or ()), int(item.get("Size") or 0), created))
    return found


def used_image_ids() -> set[str]:
    """Images used by any container, including stopped ones."""
    containers = _output("ps", "-aq", "--no-trunc").split()
    if not containers:
        return set()
    return set(_output("inspect", "--format", "{{.Image}}", *containers).split())


def _parse_time(value: str | None) -> datetime | None:
    if not value or value.startswith("0001-01-01"):
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def stopped_containers() -> list[Container]:
    """Containers that are exited, created, or dead (never running or paused)."""
    ids = _output(
        "ps",
        "-aq",
        "--no-trunc",
        "--filter",
        "status=exited",
        "--filter",
        "status=created",
        "--filter",
        "status=dead",
    ).split()
    if not ids:
        return []
    found = []
    for item in json.loads(_output("inspect", *ids)):
        config = item.get("Config") or {}
        labels = config.get("Labels") or {}
        state = item.get("State") or {}
        finished = _parse_time(state.get("FinishedAt")) or _parse_time(item.get("Created"))
        found.append(
            Container(
                id=item["Id"],
                name=str(item.get("Name") or "").lstrip("/") or item["Id"][:12],
                image_id=str(item.get("Image") or ""),
                image_ref=str(config.get("Image") or ""),
                project=str(labels.get("com.docker.compose.project") or ""),
                finished=finished,
            )
        )
    return found


def remove_container(container: Container) -> str | None:
    """Remove a stopped container by exact ID. Never forces."""
    result = _docker("rm", container.id)
    if result.returncode != 0:
        return result.stderr.strip()[:160]
    return None


def is_protected(image: Image, patterns: tuple[str, ...]) -> bool:
    return any(fnmatch.fnmatchcase(tag, pattern) for tag in image.tags for pattern in patterns)


def image_repo(tag: str) -> str:
    """Repository portion of an image tag, normalizing localhost ports."""
    base = tag.split("@", 1)[0]
    last_slash = base.rfind("/")
    last_colon = base.rfind(":")
    repo = base[:last_colon] if last_colon > last_slash else base
    return re.sub(r"^(127\.0\.0\.1|localhost):\d+/", r"\1:*/", repo)


def image_group_key(image: Image) -> str:
    return image_repo(image.tags[0]) if image.tags else image.label


_LOCAL_BUILD_RE = re.compile(r"(^|[-_:])(test|check|try|debug|local|proto|fresh|review\d*)($|[-_:])", re.IGNORECASE)


def is_obvious_image(image: Image, now: datetime, stale_days: int = 14) -> bool:
    """Heuristic for pre-selecting clearly stale/throwaway unused images in Level 3."""
    if image.created is None:
        return False
    age_days = (now - image.created).days
    if age_days >= stale_days:
        return True
    if age_days >= 7 and image.tags:
        tag = image.tags[0]
        repo = image_repo(tag)
        if "/" not in repo and _LOCAL_BUILD_RE.search(tag):
            return True
    return False


def candidates(
    all_images: list[Image],
    used: set[str],
    protected: tuple[str, ...],
    *,
    tagged: bool,
    now: datetime,
    min_age_days: int,
) -> list[Image]:
    """Dangling images old enough to remove, or unused tagged ones when asked."""
    chosen = []
    for image in all_images:
        if image.id in used or is_protected(image, protected) or bool(image.tags) != tagged:
            continue
        if image.created is None or (now - image.created).days < min_age_days:
            continue
        chosen.append(image)
    return sorted(chosen, key=lambda image: -image.size)


def remove_image(image: Image) -> str | None:
    """Return an error, or None. Tags are removed one by one, by exact name."""
    for reference in image.tags or (image.id,):
        result = _docker("rmi", reference)
        if result.returncode != 0:
            return result.stderr.strip()[:160]
    return None


def parse_size(text: str) -> int:
    """Parse Docker's human-readable size strings like '7.247GB (99%)'."""
    match = re.match(r"\s*([0-9]+(?:\.[0-9]+)?)\s*([KMGT]?B)\b", text, flags=re.IGNORECASE)
    if not match:
        return 0
    return int(float(match.group(1)) * _SIZE_UNITS[match.group(2).upper()])


def build_cache_reclaimable() -> int:
    """Bytes of Docker build cache currently reclaimable."""
    for line in _output("system", "df", "--format", "{{json .}}").splitlines():
        row = json.loads(line)
        if row.get("Type") == "Build Cache":
            return parse_size(str(row.get("Reclaimable", "")))
    return 0


def prune_build_cache() -> str | None:
    """Prune unused Docker build cache only. Never touches images, containers, or volumes."""
    result = _docker("builder", "prune", "--force")
    if result.returncode != 0:
        return result.stderr.strip()[:160]
    return None


def unattached_volumes() -> list[Volume]:
    names = sorted(_output("volume", "ls", "-q", "--filter", "dangling=true").split())
    if not names:
        return []
    sizes: dict[str, str] = {}
    for line in _output("system", "df", "-v", "--format", "{{json .}}").splitlines():
        for volume in json.loads(line).get("Volumes") or []:
            sizes[volume.get("Name", "")] = volume.get("Size", "?")
    kinds = _probe(names)
    found = []
    for item in json.loads(_output("volume", "inspect", *names)):
        labels = item.get("Labels") or {}
        name = item["Name"]
        found.append(Volume(name, sizes.get(name, "?"), labels.get("com.docker.compose.project", "-"), kinds.get(name, "unknown")))
    return found


def _probe(names: list[str]) -> dict[str, str]:
    """Identify volume contents. Skipped when the small probe image is not local."""
    if _docker("image", "inspect", PROBE_IMAGE).returncode != 0:
        return {}
    mounts = [argument for name in names for argument in ("-v", f"{name}:/v/{name}:ro")]
    result = _docker("run", "--rm", "--pull", "never", "--network", "none", *mounts, PROBE_IMAGE, "sh", "-c", PROBE_SCRIPT)
    if result.returncode != 0:
        return {}
    return dict(line.split(None, 1) for line in result.stdout.splitlines() if " " in line)
