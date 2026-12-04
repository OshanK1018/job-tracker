"""Scan tracked files for secret markers. Reports path and line only."""

import subprocess
from pathlib import Path

DEFAULT_MARKERS = (
    "sk-ant" + "-",
    "BEGIN PRIVATE " + "KEY",
    "xoxb" + "-",
    "ya29" + ".",
)


def scan_secrets(root: Path, markers: tuple[str, ...] = DEFAULT_MARKERS) -> list[str]:
    hits: list[str] = []
    for path in iter_scanned_files(root):
        hits.extend(_matching_lines(path, root, markers))
    return hits


def iter_scanned_files(root: Path):
    listed = subprocess.run(
        ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
        cwd=root,
        check=True,
        capture_output=True,
    )
    for raw in listed.stdout.split(b"\0"):
        if not raw:
            continue
        rel = raw.decode()
        ignored = subprocess.run(
            ["git", "check-ignore", "-q", "--", rel],
            cwd=root,
            capture_output=True,
        )
        if ignored.returncode == 0:
            continue
        path = root / rel
        if path.is_file() and path.suffix not in {".png", ".pyc"}:
            yield path


def _matching_lines(path: Path, root: Path, markers: tuple[str, ...]) -> list[str]:
    try:
        text = path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return []
    rel = path.relative_to(root).as_posix()
    hits: list[str] = []
    for number, line in enumerate(text.splitlines(), start=1):
        if any(marker in line for marker in markers):
            hits.append(f"{rel}:{number}")
    return hits
