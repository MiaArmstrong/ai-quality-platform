"""Synthetic git repositories for the claim-reproduction tool tests (issue #14).

Every repository is built in a temporary directory with fixed synthetic authors
and dates and with all user, system and global git configuration isolated, so no
real names, paths or ambient settings can reach a fixture.
"""
from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator, FormatChecker

from tools import claims_evidence as ce
from tools import reproduce_claims as rc

ROOT = Path(__file__).resolve().parents[1]
SCHEMA_PATH = ROOT / ".agents/schemas/claim-check-evidence.v1.schema.json"
LABEL = "example-org/example-docs"
_SCHEMA = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
_VALIDATOR = Draft202012Validator(_SCHEMA, format_checker=FormatChecker())


class SyntheticRepo:
    """A throwaway git repository. Use as a context manager."""

    def __init__(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="claims-test-")
        self.path = Path(self._tmp.name) / "work"
        self.path.mkdir()
        self.home = Path(self._tmp.name) / "home"
        self.home.mkdir()
        self._tick = 0
        self.env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
        self.env.update({
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_TERMINAL_PROMPT": "0",
            "HOME": str(self.home),
            "USERPROFILE": str(self.home),
            "XDG_CONFIG_HOME": str(self.home),
            "GIT_AUTHOR_NAME": "Synthetic Author",
            "GIT_AUTHOR_EMAIL": "author@example.invalid",
            "GIT_COMMITTER_NAME": "Synthetic Committer",
            "GIT_COMMITTER_EMAIL": "committer@example.invalid",
            "LC_ALL": "C",
        })
        self.git("init", "-q", "-b", "main")
        for key, value in (("commit.gpgsign", "false"), ("core.autocrlf", "false"), ("core.safecrlf", "false")):
            self.git("config", key, value)

    def __enter__(self) -> "SyntheticRepo":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def close(self) -> None:
        self._tmp.cleanup()

    def git(self, *args: str, input: bytes | None = None, check: bool = True, cwd: Path | None = None) -> str:
        proc = subprocess.run(
            ["git", *args], cwd=cwd or self.path, env=self.env, input=input,
            capture_output=True, shell=False,
        )
        if check and proc.returncode != 0:
            raise AssertionError(f"git {' '.join(args)} failed: {proc.stderr.decode('utf-8', 'replace')}")
        return proc.stdout.decode("utf-8", "replace").strip()

    def write(self, files: dict[str, str | bytes | None]) -> None:
        for name, content in files.items():
            target = self.path / name
            if content is None:
                target.unlink()
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            data = content if isinstance(content, bytes) else content.encode("utf-8")
            target.write_bytes(data)  # bytes verbatim: no newline translation

    def commit(self, files: dict[str, str | bytes | None], message: str = "synthetic change") -> str:
        self.write(files)
        self.git("add", "-A")
        self._tick += 1
        stamp = f"2020-01-01T00:00:{self._tick:02d}+0000"
        self.env["GIT_AUTHOR_DATE"] = self.env["GIT_COMMITTER_DATE"] = stamp
        self.git("commit", "-q", "--allow-empty", "-m", message)
        return self.git("rev-parse", "HEAD")

    def add_special_entry(self, path: str, mode: str, content: bytes = b"target.md") -> None:
        """Stage a symlink (120000) or submodule (160000) entry without touching the file system."""
        if mode == "160000":
            sha = "1" * 40
        else:
            sha = self.git("hash-object", "-w", "--stdin", input=content)
        self.git("update-index", "--add", "--cacheinfo", f"{mode},{sha},{path}")

    def commit_staged(self, message: str = "synthetic staged change") -> str:
        self._tick += 1
        stamp = f"2020-01-01T00:00:{self._tick:02d}+0000"
        self.env["GIT_AUTHOR_DATE"] = self.env["GIT_COMMITTER_DATE"] = stamp
        self.git("commit", "-q", "-m", message)
        return self.git("rev-parse", "HEAD")

    def snapshot(self) -> list[tuple[str, int, int]]:
        """Every file under the repository directory (including .git) with size and mtime."""
        out = []
        for p in sorted(self.path.rglob("*")):
            if p.is_file():
                st = p.stat()
                out.append((p.relative_to(self.path).as_posix(), st.st_size, st.st_mtime_ns))
        return out


def run_tool(args: list[str]) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = rc.main(args)
    return code, out.getvalue(), err.getvalue()


def run_check(repo: SyntheticRepo, command: str, base: str, head: str, *extra: str) -> tuple[int, dict[str, Any]]:
    """Run a subcommand in-process with --json; returns (exit code, validated record)."""
    code, out, err = run_tool([
        command, "--repository", LABEL, "--base", base, "--head", head,
        "--repo", str(repo.path), "--json", *extra,
    ])
    record = json.loads(out)
    errors = [e.message for e in _VALIDATOR.iter_errors(record)]
    assert not errors, f"record violates schema: {errors}"
    assert record["exit_status"] == code, "process exit code must equal record.exit_status"
    assert record["record_sha256"] == independent_digest(record), "record_sha256 mismatch"
    return code, record


def independent_digest(record: dict[str, Any]) -> str:
    body = {k: v for k, v in record.items() if k != "record_sha256"}
    payload = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def pr_repo(base_files: dict[str, str | bytes | None], pr_files: dict[str, str | bytes | None]) -> tuple[SyntheticRepo, str, str]:
    """A repository with a base commit and a PR commit on top; returns (repo, base, head)."""
    repo = SyntheticRepo()
    base = repo.commit(base_files, "base")
    head = repo.commit(pr_files, "pull request change")
    return repo, base, head


def have_git() -> bool:
    return shutil.which("git") is not None and bool(ce.git_version())
