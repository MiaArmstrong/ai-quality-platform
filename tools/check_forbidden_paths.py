#!/usr/bin/env python3
"""Fail if git tracks paths that must never be committed to this public repo.

Reads `git ls-files` (tracked paths, including force-added ones that .gitignore
cannot stop). Offline: no network, no secrets.

Rules (single source of truth: FORBIDDEN_DIRS / ENV_TEMPLATES below):
- Any path component equal to a forbidden directory name, at any depth
  (so `.portfolio-review/x` and `docs/.portfolio-review/x` both fail).
- `.env` and `.env.*` files at any depth, except documented templates
  (`.env.example`, `.env.template`), mirroring the .gitignore negations.

Exit codes: 0 = clean, 1 = forbidden paths found, 2 = could not list files.
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parents[1]

# Directories holding private review material; forbidden at any depth.
FORBIDDEN_DIRS = frozenset({".portfolio-review"})
# Env-style files are forbidden unless explicitly a template.
ENV_TEMPLATES = frozenset({".env.example", ".env.template"})


def _reason(path: str) -> str | None:
    # Case-insensitive: Windows/macOS checkouts are case-insensitive, and a
    # case variant must not slip past a case-sensitive Linux runner.
    parts = tuple(p.casefold() for p in PurePosixPath(path.replace("\\", "/")).parts)
    for part in parts[:-1]:
        if part in FORBIDDEN_DIRS:
            return f"inside forbidden directory '{part}/'"
    if parts and parts[-1] in FORBIDDEN_DIRS:
        return f"forbidden name '{parts[-1]}'"
    name = parts[-1] if parts else ""
    if (name == ".env" or name.startswith(".env.")) and name not in ENV_TEMPLATES:
        return "env-style file (only .env.example / .env.template allowed)"
    return None


def find_forbidden(paths) -> list[tuple[str, str]]:
    """Return (path, reason) for each forbidden path; empty list when clean."""
    return [(p, r) for p in paths if p and (r := _reason(p))]


def tracked_files(root: Path = ROOT) -> list[str]:
    out = subprocess.run(
        ["git", "-C", str(root), "ls-files", "-z"], check=True, capture_output=True,
    ).stdout
    # surrogateescape: an undecodable tracked name must not crash the guard.
    text = out.decode("utf-8", errors="surrogateescape")
    return [p for p in text.split("\0") if p]


def main(lister=tracked_files) -> int:
    """`lister` is injectable for tests; it returns the tracked paths."""
    try:
        paths = lister()
    except (OSError, subprocess.CalledProcessError) as exc:
        print(f"ERROR: cannot list tracked files: {exc}", file=sys.stderr)
        return 2
    if not paths:
        print("ERROR: git ls-files returned nothing; refusing a vacuous pass", file=sys.stderr)
        return 2
    bad = find_forbidden(paths)
    for path, reason in bad:
        print(f"FORBIDDEN: {ascii(path)}: {reason}")
    if bad:
        print(f"FAILED: {len(bad)} forbidden tracked path(s)")
        return 1
    print(f"OK: {len(paths)} tracked paths checked, none forbidden")
    return 0


if __name__ == "__main__":
    sys.exit(main())
