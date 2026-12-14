"""Discover and read eligible files without importing repository code."""

import os
import re
import shutil
import sqlite3
import stat
import subprocess
from collections.abc import Callable, Iterator
from contextlib import closing
from dataclasses import dataclass
from fnmatch import fnmatchcase
from pathlib import Path
from tempfile import TemporaryDirectory, TemporaryFile
from typing import BinaryIO

GENERATED = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        "__pycache__",
        ".cache",
        ".gradle",
        ".mypy_cache",
        ".next",
        ".nox",
        ".nuxt",
        ".pytest_cache",
        ".ruff_cache",
        ".tox",
        ".turbo",
        ".venv",
        "build",
        "dist",
        "htmlcov",
        "node_modules",
        "target",
        "vendor",
        "venv",
    }
)
SENSITIVE = frozenset(
    {
        ".env",
        ".envrc",
        ".git-credentials",
        ".netrc",
        "_netrc",
        ".npmrc",
        ".pypirc",
        "credentials",
        "credentials.ini",
        "credentials.json",
        "credentials.yml",
        "credentials.yaml",
        "id_dsa",
        "id_ecdsa",
        "id_ed25519",
        "id_rsa",
        "secrets.json",
        "secrets.toml",
        "secrets.yml",
        "secrets.yaml",
        "service-account.json",
        "service_account.json",
    }
)
KEY_SUFFIXES = (".key", ".p12", ".pem", ".pfx", ".ppk")
TEMP_PREFIX = ".contextpack-"
BINARY_CONTROLS = re.compile(rb"[\x00-\x08\x0e-\x1f\x7f]")
NOT_REPOSITORY = re.compile(
    rb"fatal: not a git repository (?:\(or any of the parent directories\): \.git|"
    rb"\(or any parent up to mount point [^\r\n]+\)\r?\n"
    rb"Stopping at filesystem boundary \(GIT_DISCOVERY_ACROSS_FILESYSTEM not set\)\.)"
)


class ScanError(Exception):
    """An operational error that prevents a trustworthy scan."""


@dataclass(frozen=True)
class Candidate:
    path: str
    content: str = ""
    reason: str = ""


def is_link(info: os.stat_result) -> bool:
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def checked_root(path: Path) -> Path:
    root = Path(os.path.abspath(path))
    for part in (*reversed(root.parents), root):
        info = part.lstat()
        if is_link(info) or not stat.S_ISDIR(info.st_mode):
            raise ScanError(f"root must be a directory reached without filesystem links: {root}")
    if any(part.casefold() == ".git" for part in root.parts):
        raise ScanError(f"root is inside Git metadata: {root}")
    return root.resolve(strict=True)


def matches(path: str, patterns: list[str]) -> bool:
    name = path.rsplit("/", 1)[-1]
    return any(fnmatchcase(path if "/" in pattern else name, pattern) for pattern in patterns)


@dataclass(frozen=True)
class ScanOptions:
    root: Path
    output: Path | None
    includes: list[str]
    excludes: list[str]
    max_file_bytes: int

    def is_output(self, path: str) -> bool:
        return self.output is not None and (self.root / path) == self.output

    def blocked(self, name: str, path: str) -> str:
        folded = name.casefold()
        if folded in GENERATED or folded.endswith(".egg-info"):
            return "generated_or_metadata"
        if folded in SENSITIVE or folded.startswith(".env.") or folded.endswith(KEY_SUFFIXES):
            return "sensitive_name"
        if matches(path, self.excludes):
            return "explicit_exclude"
        return ""


def filesystem_paths(
    options: ScanOptions, scratch: Path, opaque: Callable[[Path, bytes], bool] | None = None
) -> Iterator[tuple[bytes, str]]:
    root = options.root
    stack = [(root, os.scandir(root))]
    try:
        while stack:
            directory, entries = stack[-1]
            try:
                entry = next(entries, None)
            except OSError:
                if directory == root:
                    raise
                yield os.fsencode(directory.relative_to(root).as_posix()), "inaccessible"
                entry = None
            if entry is None:
                entries.close()
                stack.pop()
                continue

            path = Path(entry.path)
            relative = path.relative_to(root).as_posix()
            if (
                path == scratch
                or entry.name.casefold().startswith(TEMP_PREFIX)
                or options.is_output(relative)
                or (opaque is not None and relative.casefold() == ".git")
            ):
                continue
            encoded = os.fsencode(relative)
            reason = options.blocked(entry.name, relative)
            if not reason:
                try:
                    info = path.lstat()
                    if is_link(info):
                        reason = "filesystem_link"
                    elif stat.S_ISDIR(info.st_mode):
                        if opaque is not None and opaque(path, encoded):
                            reason = "not_regular"
                        else:
                            stack.append((path, os.scandir(path)))
                            continue
                except OSError:
                    reason = "inaccessible"
            yield encoded, reason
    finally:
        for _, entries in stack:
            entries.close()


def git_command(root: Path) -> tuple[list[str], dict[str, str]] | None:
    executable = None
    name = "git.exe" if os.name == "nt" else "git"
    for directory in map(Path, os.get_exec_path()):
        candidate = directory / name
        if not directory.is_absolute() or candidate.is_relative_to(root):
            continue
        found = shutil.which(os.fspath(candidate))
        if found and not Path(found).resolve(strict=True).is_relative_to(root):
            executable = found
            break
    if executable is None:
        return None

    marker = False
    device = root.stat().st_dev
    for directory in (root, *root.parents):
        if directory.stat().st_dev != device:
            break
        try:
            info = (directory / ".git").lstat()
        except FileNotFoundError:
            continue
        if is_link(info):
            raise ScanError(f"Git discovery failed: linked metadata at {directory / '.git'}")
        marker = True
        break

    env = os.environ.copy()
    for key in (
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_COMMON_DIR",
        "GIT_INDEX_FILE",
        "GIT_PREFIX",
        "GIT_CEILING_DIRECTORIES",
        "GIT_DISCOVERY_ACROSS_FILESYSTEM",
        "GIT_LITERAL_PATHSPECS",
        "GIT_GLOB_PATHSPECS",
        "GIT_NOGLOB_PATHSPECS",
        "GIT_ICASE_PATHSPECS",
    ):
        env.pop(key, None)
    env.update(LC_ALL="C", GIT_OPTIONAL_LOCKS="0", GIT_NO_LAZY_FETCH="1", GIT_ALLOW_PROTOCOL="")
    command = [executable, "-c", "core.fsmonitor=false", "-c", "core.untrackedCache=false"]
    discovery = subprocess.run(
        [*command, "rev-parse", "--is-inside-work-tree", "--is-inside-git-dir"],
        cwd=root,
        env=env,
        capture_output=True,
        check=False,
    )
    if discovery.returncode == 128 and NOT_REPOSITORY.fullmatch(discovery.stderr.strip()):
        # Broken metadata can otherwise look like an ordinary non-Git directory.
        if marker:
            raise git_error("discovery", discovery.stderr)
        return None
    if discovery.returncode == 0 and not discovery.stderr.strip():
        work_tree = discovery.stdout.split()
        if work_tree == [b"true", b"false"]:
            return command, env
        if work_tree == [b"false", b"true"]:
            raise ScanError(f"root is inside Git metadata: {root}")
        if work_tree == [b"false", b"false"]:
            return None
    raise git_error("discovery", discovery.stderr)


def git_error(stage: str, diagnostic: bytes) -> ScanError:
    detail = diagnostic[:2048].decode("utf-8", errors="replace").strip()
    return ScanError(f"Git {stage} failed: {detail or 'no diagnostic from Git'}")


def git_records(
    root: Path,
    command: list[str],
    env: dict[str, str],
    *,
    stdin: BinaryIO | None = None,
) -> Iterator[tuple[bytes]]:
    args = ["ls-files", "--cached", "-z", "--", "."]
    stage = "file listing"
    allowed = (0,)
    if stdin is not None:
        args = ["check-ignore", "--no-index", "-z", "--stdin"]
        stage = "ignore check"
        allowed = (0, 1)
    # File-backed streams avoid keeping the entire listing or stderr in memory.
    with TemporaryFile() as stdout, TemporaryFile() as stderr:
        result = subprocess.run(
            [*command, *args],
            cwd=root,
            env=env,
            stdin=stdin,
            stdout=stdout,
            stderr=stderr,
            check=False,
        )
        stderr.seek(0)
        diagnostic = stderr.read(2048)
        if result.returncode not in allowed or diagnostic.strip():
            # Git may only warn when it cannot read an ignore file.
            raise git_error(stage, diagnostic)
        stdout.seek(0)
        pending = b""
        for chunk in iter(lambda: stdout.read(65536), b""):
            *paths, pending = (pending + chunk).split(b"\0")
            for path in paths:
                if stdin is not None:
                    path = path.removeprefix(b"./")
                parts = path.split(b"/")
                if any(part in (b"", b".", b"..") for part in parts) or (
                    os.name == "nt" and (b"\\" in path or b":" in path)
                ):
                    raise ScanError("Git returned an invalid relative path")
                yield (path,)
        if pending:
            raise ScanError("Git returned an unterminated path")


def read_content(path: Path, relative: str, info: os.stat_result, limit: int) -> Candidate:
    if info.st_nlink > 1:
        return Candidate(relative, reason="filesystem_link")
    if info.st_size > limit:
        return Candidate(relative, reason="oversized")
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    flags |= getattr(os, "O_NONBLOCK", 0)
    with os.fdopen(os.open(path, flags), "rb") as stream:
        opened = os.fstat(stream.fileno())
        if not stat.S_ISREG(opened.st_mode) or (opened.st_dev, opened.st_ino) != (
            info.st_dev,
            info.st_ino,
        ):
            return Candidate(relative, reason="inaccessible")
        if opened.st_nlink > 1:
            return Candidate(relative, reason="filesystem_link")
        if opened.st_size > limit:
            return Candidate(relative, reason="oversized")
        data = bytearray()
        while len(data) <= limit:
            chunk = stream.read(min(65536, limit + 1 - len(data)))
            if not chunk:
                break
            data.extend(chunk)
    if len(data) > limit:
        return Candidate(relative, reason="oversized")
    if BINARY_CONTROLS.search(data):
        return Candidate(relative, reason="binary")
    try:
        return Candidate(relative, content=data.decode("utf-8-sig"))
    except UnicodeDecodeError:
        return Candidate(relative, reason="invalid_utf8")


def inspect(options: ScanOptions, relative: str) -> Candidate:
    parts = relative.split("/")
    path = options.root
    try:
        for index, name in enumerate(parts, start=1):
            reason = options.blocked(name, "/".join(parts[:index]))
            if reason:
                return Candidate(relative, reason=reason)
            path /= name
            info = path.lstat()
            if is_link(info):
                return Candidate(relative, reason="filesystem_link")
            if index < len(parts) and not stat.S_ISDIR(info.st_mode):
                return Candidate(relative, reason="not_regular")
        if not stat.S_ISREG(info.st_mode):
            return Candidate(relative, reason="not_regular")
        if options.includes and not matches(relative, options.includes):
            return Candidate(relative, reason="not_included")
        return read_content(path, relative, info, options.max_file_bytes)
    except OSError:
        return Candidate(relative, reason="inaccessible")


def tracked_name(index: sqlite3.Connection, options: ScanOptions, raw: bytes) -> bytes:
    """Correct casing component by component before applying file and directory filters."""
    parts = raw.split(b"/")
    parent = options.root
    for offset, part in enumerate(parts):
        name = os.fsdecode(part)
        try:
            info = (parent / name).lstat()
            key = b"/".join(parts[:offset])
            entry = index.execute(
                "SELECT 1 FROM spellings WHERE parent = ? AND name = ?", (key, part)
            ).fetchone()
            if entry is None:
                loaded = index.execute(
                    "SELECT 1 FROM spellings WHERE parent = ? AND name = X''", (key,)
                ).fetchone()
                if loaded is None:
                    with os.scandir(parent) as siblings:
                        index.executemany(
                            "INSERT INTO spellings VALUES (?, ?)",
                            ((key, os.fsencode(sibling.name)) for sibling in siblings),
                        )
                    index.execute("INSERT INTO spellings VALUES (?, X'')", (key,))
                for (spelling,) in index.execute(
                    "SELECT name FROM spellings WHERE parent = ? AND name <> X''", (key,)
                ):
                    actual = os.fsdecode(spelling)
                    if spelling == part or (
                        actual.casefold() == name.casefold()
                        and info.st_ino
                        and os.path.samestat(info, (parent / actual).lstat())
                    ):
                        name = actual
                        parts[offset] = spelling
                        break
        except OSError:
            break
        if (
            name.casefold().startswith(TEMP_PREFIX)
            or options.blocked(name, os.fsdecode(b"/".join(parts[: offset + 1])))
            or is_link(info)
            or not stat.S_ISDIR(info.st_mode)
        ):
            break
        parent /= name
    return b"/".join(parts)


def index_git_paths(
    index: sqlite3.Connection,
    options: ScanOptions,
    scratch: Path,
    command: list[str],
    env: dict[str, str],
) -> None:
    index.execute(
        "CREATE TABLE spellings (parent BLOB, name BLOB, PRIMARY KEY (parent, name)) WITHOUT ROWID"
    )
    with closing(git_records(options.root, command, env)) as tracked:
        index.executemany(
            "INSERT OR IGNORE INTO paths VALUES (?, '', 1)",
            ((tracked_name(index, options, name),) for (name,) in tracked),
        )

    def opaque(path: Path, name: bytes) -> bool:
        tracked = index.execute("SELECT tracked FROM paths WHERE name = ?", (name,)).fetchone()
        if tracked and tracked[0]:
            return True  # A gitlink can have a directory without a local .git marker.
        try:
            (path / ".git").lstat()
        except FileNotFoundError:
            return False
        return True

    # Git for Windows can descend into directory junctions when finding untracked
    # files. Walk the tree ourselves and let Git apply its ignore rules to safe paths.
    with closing(filesystem_paths(options, scratch, opaque)) as paths:
        index.executemany("INSERT OR IGNORE INTO paths VALUES (?, ?, 0)", paths)
    with TemporaryFile() as inputs:
        for (name,) in index.execute("SELECT name FROM paths WHERE tracked = 0"):
            inputs.write(b"./" + name + b"\0")  # Even a leading colon is a literal filename.
        if inputs.tell():
            inputs.seek(0)
            with closing(git_records(options.root, command, env, stdin=inputs)) as ignored:
                index.executemany("DELETE FROM paths WHERE name = ? AND tracked = 0", ignored)


def scan(options: ScanOptions, *, no_git: bool) -> Iterator[Candidate]:
    git = None if no_git else git_command(options.root)
    # A temporary B-tree sorts and deduplicates without an in-memory list of all paths.
    with (
        TemporaryDirectory(prefix=TEMP_PREFIX) as directory,
        closing(sqlite3.connect(Path(directory) / "index.sqlite3")) as index,
    ):
        scratch = Path(directory).resolve(strict=True)
        index.execute(
            "CREATE TABLE paths (name BLOB PRIMARY KEY, reason TEXT, tracked INTEGER) "
            "WITHOUT ROWID"
        )
        if git:
            index_git_paths(index, options, scratch, *git)
        else:
            with closing(filesystem_paths(options, scratch)) as paths:
                index.executemany("INSERT OR IGNORE INTO paths VALUES (?, ?, 0)", paths)
        for name, reason in index.execute("SELECT name, reason FROM paths ORDER BY name"):
            path = os.fsdecode(name)
            if options.is_output(path) or any(
                part.casefold().startswith(TEMP_PREFIX) for part in path.split("/")
            ):
                continue
            yield Candidate(path, reason=reason) if reason else inspect(options, path)
