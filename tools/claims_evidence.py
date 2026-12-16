"""Shared git access and evidence-record helpers for tools/reproduce_claims.py (issue #14).

Python standard library plus the git binary only (the Markdown parser lives in
tools/claims_markdown.py). Every git call is a fixed argv
list (no shell), runs with an isolated environment (no system or global git
configuration, no hooks, no fsmonitor, no prompts), and only READS git objects.
Nothing here writes to the repository, the working tree or the network.

Evidence record: `claim-check-evidence/v1`, schema
.agents/schemas/claim-check-evidence.v1.schema.json. A record is evidence of a
run only if the tool really ran; the record cannot prove that by itself, and the
`record_sha256` field is only a canonical-JSON digest of the record body.

Stable `missing_prerequisite` codes (exit status 2). Records never contain raw
git stderr, tracebacks or local filesystem paths:
  git_not_found, git_too_old, not_a_git_repository, shallow_clone,
  unresolved_revision, no_merge_base, git_command_failed, local_attributes_present,
  partial_clone, check_output_unparsed, markdown_parser_missing, internal_error.
`markdown_parser_missing` (md-links and md-tables only) means markdown-it-py is not
installed in the interpreter running the tool; diff-check does not need it.

Safety notes. git is resolved ONCE to an absolute path from absolute PATH entries
that are neither the current directory nor inside the repository (on Windows a bare
`git` would otherwise run a `git.exe` planted in the checkout). Replacement objects
are disabled, lazy fetching is disabled and every network protocol is disallowed;
partial (promisor) clones are refused because git would fetch lazily.
"""
from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import subprocess
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any

SCHEMA_VERSION = "claim-check-evidence/v1"
TOOL_VERSION = "2"
EXIT_OK, EXIT_DEFECTS, EXIT_PREREQUISITE, EXIT_EMPTY = 0, 1, 2, 3
# `git --attr-source` (attributes read from a tree, not the working tree) needs 2.40.
MIN_GIT_ATTR_SOURCE = (2, 40)
PINNED_WHITESPACE = "blank-at-eol,space-before-tab,blank-at-eof"
PREREQUISITE_CODES = (
    "git_not_found", "git_too_old", "not_a_git_repository", "shallow_clone",
    "unresolved_revision", "no_merge_base", "git_command_failed", "local_attributes_present",
    "partial_clone", "check_output_unparsed", "markdown_parser_missing", "internal_error",
)
SHA_RE = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")
REPOSITORY_LABEL_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*(?:/[A-Za-z0-9][A-Za-z0-9._-]*){0,3}")
# first label segments that look like a filesystem path rather than an owner/organisation
PATH_LIKE_SEGMENTS = frozenset({
    "users", "user", "home", "tmp", "temp", "var", "etc", "usr", "mnt", "opt", "private",
    "volumes", "windows", "root", "bin", "dev", "proc", "sys", "srv", "appdata",
})
GIT_TIMEOUT_SECONDS = 120
STREAM_CHUNK_BYTES = 65_536
SYMLINK_MODE, SUBMODULE_MODE = "120000", "160000"


class Prerequisite(Exception):
    """A missing tool, object or access. `code` is one of PREREQUISITE_CODES."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def valid_repository_label(label: str) -> bool:
    """A label such as `owner/name`. Never derived from, and never a, local path."""
    if not REPOSITORY_LABEL_RE.fullmatch(label):
        return False
    segments = label.split("/")
    return ".." not in segments and len(segments) <= 4 and (
        len(segments) == 1 or segments[0].casefold() not in PATH_LIKE_SEGMENTS)


def git_environment() -> dict[str, str]:
    """Process environment minus every GIT_* variable, plus configuration isolation."""
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
    env.update({
        "GIT_NO_REPLACE_OBJECTS": "1",
        "GIT_NO_LAZY_FETCH": "1",
        "GIT_ALLOW_PROTOCOL": "",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_ATTR_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_OPTIONAL_LOCKS": "0",
        "LC_ALL": "C",
    })
    return env


def _inside(path: str, parent: str) -> bool:
    return path == parent or path.startswith(parent.rstrip(os.sep) + os.sep)


def git_executable(repo_dir: str) -> str:
    """Absolute path of git, searched only in absolute PATH entries outside the repository.

    Never the current directory, never a relative or empty PATH entry, never anything
    inside the repository under test. shutil.which is not used: on Windows it (and
    CreateProcess for a bare name) consults the current directory first.
    """
    names = ("git.exe",) if os.name == "nt" else ("git",)
    repo_real = os.path.normcase(os.path.realpath(repo_dir))
    cwd_real = os.path.normcase(os.path.realpath(os.getcwd()))
    for entry in os.environ.get("PATH", "").split(os.pathsep):
        entry = entry.strip().strip('"')
        if not entry or not os.path.isabs(entry):
            continue
        if os.name == "nt" and not os.path.splitdrive(entry)[0]:
            continue
        real = os.path.normcase(os.path.realpath(entry))
        if real == cwd_real or _inside(real, repo_real):
            continue
        for name in names:
            candidate = os.path.join(entry, name)
            if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
                return candidate
    raise Prerequisite("git_not_found")


class Git:
    """Read-only git runner. Arguments are passed as a list; nothing is shell-expanded."""

    GLOBAL_ARGS = (
        "-c", "core.hooksPath=", "-c", "core.fsmonitor=false",
        "-c", "core.quotePath=false", "-c", f"core.attributesFile={os.devnull}",
    )

    def __init__(self, repo_dir: str, extra_global: tuple[str, ...] = ()):
        self.repo_dir = repo_dir
        self.extra_global = extra_global
        self.env = git_environment()

    def run(self, args: list[str], ok: tuple[int, ...] = (0,), input: bytes | None = None) -> subprocess.CompletedProcess:
        argv = [git_executable(self.repo_dir), "-C", self.repo_dir, *self.extra_global, *self.GLOBAL_ARGS, *args]
        try:
            proc = subprocess.run(  # noqa: S603 - fixed argv list, shell never used
                argv, capture_output=True, env=self.env, timeout=GIT_TIMEOUT_SECONDS, shell=False,
                input=input,
            )
        except FileNotFoundError as exc:
            raise Prerequisite("git_not_found") from exc
        except (subprocess.TimeoutExpired, OSError) as exc:
            raise Prerequisite("git_command_failed") from exc
        if proc.returncode not in ok:
            raise Prerequisite("git_command_failed")
        return proc


def git_version(repo_dir: str = ".") -> tuple[int, int, int]:
    try:
        proc = subprocess.run(  # noqa: S603
            [git_executable(repo_dir), "--version"], capture_output=True, env=git_environment(),
            timeout=GIT_TIMEOUT_SECONDS, shell=False,
        )
    except FileNotFoundError as exc:
        raise Prerequisite("git_not_found") from exc
    except (subprocess.TimeoutExpired, OSError) as exc:
        raise Prerequisite("git_command_failed") from exc
    match = re.search(r"(\d+)\.(\d+)(?:\.(\d+))?", proc.stdout.decode("ascii", "replace"))
    if proc.returncode != 0 or not match:
        raise Prerequisite("git_command_failed")
    return int(match.group(1)), int(match.group(2)), int(match.group(3) or 0)


@dataclass(frozen=True)
class TreeEntry:
    mode: str
    kind: str  # blob | commit (submodule)
    sha: str
    size: int = 0  # bytes, known before any content is read


@dataclass
class Tree:
    """All paths at one commit, read from git objects (never the working tree)."""

    entries: dict[str, TreeEntry] = field(default_factory=dict)
    dirs: set[str] = field(default_factory=set)

    def __post_init__(self) -> None:
        self._folded: dict[str, list[str]] | None = None

    @classmethod
    def from_entries(cls, entries: dict[str, TreeEntry]) -> "Tree":
        tree = cls(entries=entries)
        for path in entries:
            parts = path.split("/")
            for i in range(1, len(parts)):
                tree.dirs.add("/".join(parts[:i]))
        return tree

    def folded(self) -> dict[str, list[str]]:
        if self._folded is None:
            folded: dict[str, list[str]] = {}
            for path in [*self.entries, *self.dirs]:
                folded.setdefault(path.casefold(), []).append(path)
            self._folded = folded
        return self._folded


@dataclass
class Context:
    """Resolved, pinned inputs of one run. Fields stay None until resolved."""

    repo_dir: str
    repository: str
    base_arg: str
    head_arg: str
    base: str | None = None
    head: str | None = None
    merge_base: str | None = None
    versions: dict[str, str] = field(default_factory=dict)
    git: Git | None = None
    _tree: Tree | None = None

    def tree(self) -> Tree:
        if self._tree is None:
            assert self.git is not None and self.head is not None
            out = self.git.run(["ls-tree", "-r", "-l", "-z", "--full-tree", self.head]).stdout
            entries: dict[str, TreeEntry] = {}
            for raw in out.split(b"\0"):
                if not raw:
                    continue
                meta, _, path = raw.partition(b"\t")
                mode, kind, sha, size = meta.decode("ascii", "replace").split()
                entries[path.decode("utf-8", "replace")] = TreeEntry(mode, kind, sha, int(size) if size.isdigit() else 0)
            self._tree = Tree.from_entries(entries)
        return self._tree

    def read_blobs(self, shas: list[str]) -> dict[str, bytes]:
        """Blob contents by object id via one `git cat-file --batch` call.

        Everything asked for is held in memory: callers check `TreeEntry.size` first and
        ask in bounded batches, or use `stream_blob`.
        """
        assert self.git is not None
        unique = list(dict.fromkeys(shas))
        if not unique:
            return {}
        argv = [git_executable(self.repo_dir), "-C", self.repo_dir, *self.git.extra_global, *Git.GLOBAL_ARGS, "cat-file", "--batch"]
        try:
            proc = subprocess.run(  # noqa: S603
                argv, input=("\n".join(unique) + "\n").encode("ascii"), capture_output=True,
                env=self.git.env, timeout=GIT_TIMEOUT_SECONDS, shell=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise Prerequisite("git_command_failed") from exc
        if proc.returncode != 0:
            raise Prerequisite("git_command_failed")
        out, pos, blobs = proc.stdout, 0, {}
        for sha in unique:
            end = out.index(b"\n", pos)
            header = out[pos:end].split(b" ")
            if len(header) != 3 or header[1] != b"blob":
                raise Prerequisite("git_command_failed")
            size = int(header[2])
            blobs[sha] = out[end + 1:end + 1 + size]
            pos = end + 1 + size + 1
        return blobs

    def stream_blob(self, sha: str) -> Iterator[bytes]:
        """One blob in chunks, for content of any size. Stopping early ends the git process."""
        assert self.git is not None
        argv = [git_executable(self.repo_dir), "-C", self.repo_dir, *self.git.extra_global, *Git.GLOBAL_ARGS, "cat-file", "blob", sha]
        try:
            proc = subprocess.Popen(  # noqa: S603
                argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=self.git.env, shell=False,
            )
        except OSError as exc:
            raise Prerequisite("git_command_failed") from exc
        assert proc.stdout is not None
        try:
            while chunk := proc.stdout.read(STREAM_CHUNK_BYTES):
                yield chunk
            if proc.wait(timeout=GIT_TIMEOUT_SECONDS) != 0:
                raise Prerequisite("git_command_failed")
        except subprocess.TimeoutExpired as exc:
            raise Prerequisite("git_command_failed") from exc
        finally:
            proc.stdout.close()
            if proc.poll() is None:
                proc.kill()
                proc.wait()

    def changed_files(self) -> list[str]:
        """Added/copied/modified/renamed paths in base...head (renames detected, new name reported)."""
        assert self.git is not None
        out = self.git.run([
            "diff", "--name-only", "-z", "--diff-filter=ACMR", "-M", "--no-relative", "--no-ext-diff",
            f"{self.base}...{self.head}",
        ]).stdout
        return sorted(p.decode("utf-8", "replace") for p in out.split(b"\0") if p)


def is_partial_clone(git: Git) -> bool:
    """True for a partial (promisor) clone: git would fetch missing objects lazily."""
    out = git.run(
        ["config", "--local", "--get-regexp", r"^(extensions\.partialclone|remote\..*\.promisor)$"], ok=(0, 1),
    ).stdout.decode("utf-8", "replace")
    for line in out.splitlines():
        key, _, value = line.partition(" ")
        if key.lower() == "extensions.partialclone" or value.strip().lower() in ("true", "yes", "on", "1"):
            return True
    return False


def open_context(ctx: Context, need_attr_source: bool = False) -> Context:
    """Resolve and pin the revisions in `ctx`, filling it progressively.

    Raises Prerequisite with a stable code; what was resolved before the failure
    stays on `ctx` so the prerequisite record can still carry it.
    """
    repo_dir, base_arg, head_arg = ctx.repo_dir, ctx.base_arg, ctx.head_arg
    version = git_version(repo_dir)
    ctx.versions = {"git": ".".join(str(p) for p in version)}
    if need_attr_source and version < MIN_GIT_ATTR_SOURCE:
        raise Prerequisite("git_too_old")
    ctx.git = Git(repo_dir)
    try:
        ctx.git.run(["rev-parse", "--git-dir"])
    except Prerequisite as exc:
        if exc.code == "git_command_failed":
            raise Prerequisite("not_a_git_repository") from exc
        raise
    if is_partial_clone(ctx.git):
        raise Prerequisite("partial_clone")
    shallow = ctx.git.run(["rev-parse", "--is-shallow-repository"]).stdout.strip()
    if shallow == b"true":
        raise Prerequisite("shallow_clone")
    ctx.base = resolve_commit(ctx.git, base_arg)
    ctx.head = resolve_commit(ctx.git, head_arg)
    proc = ctx.git.run(["merge-base", ctx.base, ctx.head], ok=(0, 1))
    merge_base = proc.stdout.decode("ascii", "replace").strip()
    if proc.returncode != 0 or not SHA_RE.fullmatch(merge_base):
        raise Prerequisite("no_merge_base")
    ctx.merge_base = merge_base
    return ctx


def resolve_commit(git: Git, rev: str) -> str:
    if not rev or rev.startswith("-") or any(c in rev for c in "\0\r\n"):
        raise Prerequisite("unresolved_revision")
    proc = git.run(["rev-parse", "--verify", "--quiet", f"{rev}^{{commit}}"], ok=(0, 1, 128))
    sha = proc.stdout.decode("ascii", "replace").strip()
    if proc.returncode != 0 or not SHA_RE.fullmatch(sha):
        raise Prerequisite("unresolved_revision")
    return sha


def has_local_attributes(ctx: Context) -> bool:
    """True when the repository has a non-empty `info/attributes` file.

    `git --attr-source` moves `.gitattributes` to the head tree, but git still
    reads `$GIT_DIR/info/attributes` and gives it the highest precedence. It has no
    off switch and the tool must not write a scratch directory, so such a file is
    reported as a prerequisite problem instead of silently hiding whitespace errors.
    """
    assert ctx.git is not None
    rel = ctx.git.run(["rev-parse", "--git-path", "info/attributes"]).stdout.decode("utf-8", "replace").strip()
    path = os.path.join(ctx.repo_dir, rel)
    try:
        with open(path, "rb") as handle:
            data = handle.read()
    except OSError:
        return False
    return any(line.strip() and not line.strip().startswith(b"#") for line in data.splitlines())


def canonical_json(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def record_digest(record: dict[str, Any]) -> str:
    """SHA-256 over the canonical JSON of the record without its own `record_sha256`."""
    body = {k: v for k, v in record.items() if k != "record_sha256"}
    return hashlib.sha256(canonical_json(body)).hexdigest()


def new_record(check: str, ctx: Context) -> dict[str, Any]:
    versions = {"reproduce_claims": TOOL_VERSION, "python": platform.python_version(), **ctx.versions}
    return {
        "schema_version": SCHEMA_VERSION,
        "check": check,
        "tool": f"tools/reproduce_claims.py {check}",
        "tool_versions": versions,
        "ran_in": {
            "repository": ctx.repository,
            "base_revision": ctx.base,
            "head_revision": ctx.head,
            "merge_base": ctx.merge_base,
        },
        "check_config": {},
        "population": None,
        "changed_subset": None,
        "claimed_comparison": [],
        "findings": [],
        "unsupported": [],
        "defect_count": 0,
        "warning_count": 0,
        "unsupported_count": 0,
        "exit_status": EXIT_PREREQUISITE,
        "observed_result": "",
        "missing_prerequisite": None,
    }


def finalize(record: dict[str, Any], exit_status: int, observed: str, hidden_defects: int = 0) -> dict[str, Any]:
    record["exit_status"] = exit_status
    record["observed_result"] = observed
    # defects beyond a per-file listing cap are summarised by one warning finding but still counted
    record["defect_count"] = sum(1 for f in record["findings"] if f["severity"] == "defect") + hidden_defects
    record["warning_count"] = sum(1 for f in record["findings"] if f["severity"] == "warning")
    record["unsupported_count"] = len(record["unsupported"])
    record["record_sha256"] = record_digest(record)
    return record


def prerequisite_record(check: str, ctx: Context, code: str) -> dict[str, Any]:
    record = new_record(check, ctx)
    record["missing_prerequisite"] = code
    return finalize(record, EXIT_PREREQUISITE, f"not run: prerequisite {code}")


def compare_claims(claimed: list[tuple[str, int]], observed: dict[str, int]) -> list[dict[str, Any]]:
    return [
        {"category": cat, "claimed": n, "observed": observed.get(cat), "match": observed.get(cat) == n}
        for cat, n in claimed
    ]
