import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

from contextpack.cli import main
from contextpack.scanner import ScanError, ScanOptions, git_command, scan


def put(root: Path, path: str, content: str | bytes = "example\n") -> Path:
    file = root / path
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_bytes(content.encode("utf-8") if isinstance(content, str) else content)
    return file


def run(root: Path, *args: str) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        [sys.executable, "-m", "contextpack", *args],
        cwd=root,
        capture_output=True,
        check=False,
    )


def success(root: Path, *args: str) -> str:
    result = run(root, *args)
    assert result.returncode == 0, result.stderr.decode(errors="replace")
    assert result.stderr == b""
    return result.stdout.decode("utf-8")


def paths(report: dict) -> list[str]:
    return [file["path"] for file in report["files"]]


@pytest.fixture
def git(monkeypatch: pytest.MonkeyPatch):
    executable = shutil.which("git")
    if executable is None:
        pytest.skip("Git is unavailable")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)

    def invoke(root: Path, *args: str) -> None:
        subprocess.run([executable, *args], cwd=root, check=True, capture_output=True)

    return invoke


@pytest.mark.parametrize("format", ["markdown", "json"])
def test_deterministic_and_sorted(tmp_path: Path, format: str) -> None:
    put(tmp_path, "z.txt", "last")
    put(tmp_path, "a/a.txt", "nested")
    put(tmp_path, "a.txt", "first")
    put(tmp_path, "a/b.txt", "second nested")
    args = ("--no-git", "--format", format)
    report = success(tmp_path, *args)
    assert report == success(tmp_path, *args)
    assert str(tmp_path) not in report
    expected = ["a.txt", "a/a.txt", "a/b.txt", "z.txt"]
    if format == "json":
        obj = json.loads(report)
        assert obj["schema_version"] == 1
        assert obj["repository"] == tmp_path.name
        assert paths(obj) == expected
        assert obj["summary"] == {
            "candidates": 4,
            "included": 4,
            "excluded": 0,
            "content_chars": 28,
        }
        assert obj["approximate_tokens"] == (len(report) + 3) // 4
    else:
        assert [
            line.split('"')[1] for line in report.splitlines() if line.startswith("### ")
        ] == expected
        assert '- "a"/\n  - "a.txt"\n  - "b.txt"\n' in report
        assert f"Approximate tokens: {(len(report) + 3) // 4}" in report


def test_patterns_and_precedence(tmp_path: Path) -> None:
    for file in (
        "a.txt",
        "src/a.py",
        "src/api/b.py",
        "src/private/c.py",
        "src/other.PY",
        "x/a.txt",
    ):
        put(tmp_path, file)
    report = json.loads(
        success(
            tmp_path,
            "--no-git",
            "--format",
            "json",
            "--include",
            "src/*.py",
            "--include",
            "?.txt",
            "--exclude",
            "src/private",
            "--exclude",
            "x/*.txt",
        )
    )
    assert paths(report) == ["a.txt", "src/a.py", "src/api/b.py"]
    assert report["exclusions"] == {"explicit_exclude": 2, "not_included": 1}


def test_builtin_rules_override_includes(tmp_path: Path) -> None:
    for file in (
        ".ENV",
        "app/.env.local",
        "keys/private.PEM",
        "keys/id_ed25519",
        "credentials.json",
    ):
        put(tmp_path, file, "do not include this value")
    for file in (
        ".git/config",
        ".venv/site/hidden.py",
        "node_modules/thing/index.js",
        "build/out.txt",
    ):
        put(tmp_path, file)
    put(tmp_path, "safe.txt")
    report = success(tmp_path, "--no-git", "--format", "json", "--include", "*")
    assert "do not include this value" not in report
    obj = json.loads(report)
    assert paths(obj) == ["safe.txt"]
    assert obj["exclusions"] == {"generated_or_metadata": 4, "sensitive_name": 5}


def test_git_ignores_tracked_files_and_nested_root(tmp_path: Path, git) -> None:
    git(tmp_path, "init", "-q")
    put(tmp_path, ".gitignore", "*.ignored\n")
    put(tmp_path, ".git/info/exclude", "local-only.txt\n")
    put(tmp_path, "outside.txt")
    put(tmp_path, "nested/ignored.ignored")
    put(tmp_path, "nested/local-only.txt")
    put(tmp_path, "nested/force.ignored", "staged content")
    put(tmp_path, "nested/deleted.txt")
    put(tmp_path, "nested/.env", "private")
    git(tmp_path, "add", "-f", "nested/force.ignored", "nested/deleted.txt", "nested/.env")
    (tmp_path / "nested/deleted.txt").unlink()
    put(tmp_path, "nested/force.ignored", "working tree content")
    put(tmp_path, "nested/untracked.txt")
    report = json.loads(success(tmp_path, "nested", "--format", "json"))
    assert paths(report) == ["force.ignored", "untracked.txt"]
    assert report["files"][0]["content"] == "working tree content"
    assert report["exclusions"] == {"inaccessible": 1, "sensitive_name": 1}
    fallback = json.loads(success(tmp_path, "nested", "--format", "json", "--no-git"))
    assert paths(fallback) == [
        "force.ignored",
        "ignored.ignored",
        "local-only.txt",
        "untracked.txt",
    ]


def test_git_fallback_outside_git(tmp_path: Path) -> None:
    put(tmp_path, ".gitignore", "*.ignored\n")
    put(tmp_path, "test.ignored")
    assert success(tmp_path) == success(tmp_path, "--no-git")
    assert "test.ignored" in success(tmp_path)


def test_git_fallback_without_git(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    put(tmp_path, ".git/HEAD", "metadata")
    put(tmp_path, "file.txt")
    monkeypatch.setenv("PATH", str(tmp_path))
    assert success(tmp_path) == success(tmp_path, "--no-git")


def test_git_executable_in_selected_root_is_ignored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    name = "git.exe" if os.name == "nt" else "git"
    executable = put(tmp_path, name, "#!/bin/sh\nexit 99\n")
    executable.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path))
    assert success(tmp_path) == success(tmp_path, "--no-git")


def test_git_failure_does_not_fall_back(tmp_path: Path, git) -> None:
    git(tmp_path, "init", "-q")
    put(tmp_path, ".git/index", "broken index")
    put(tmp_path, "file.txt")
    result = run(tmp_path)
    assert result.returncode == 2
    assert result.stdout == b""
    assert b"Git file listing failed" in result.stderr


def test_git_bare_repository_metadata_is_protected(tmp_path: Path, git) -> None:
    git(tmp_path, "init", "--bare", "-q")
    result = run(tmp_path)
    assert result.returncode == 2
    assert b"inside Git metadata" in result.stderr


def test_git_embedded_repository_is_opaque(tmp_path: Path, git) -> None:
    git(tmp_path, "init", "-q")
    put(tmp_path, "visible.txt")
    private = put(tmp_path, "embedded/private.txt")
    git(private.parent, "init", "-q")
    result = json.loads(success(tmp_path, "--format", "json"))
    assert paths(result) == ["visible.txt"]
    assert result["exclusions"] == {"not_regular": 1}


def test_text_validation_and_file_size(tmp_path: Path) -> None:
    put(tmp_path, "bom.txt", b"\xef\xbb\xbfhi\r\n")
    put(tmp_path, "binary.bin", b"hello\0there")
    put(tmp_path, "control.bin", b"hello\x1b")
    put(tmp_path, "invalid.txt", b"\xffhello")
    put(tmp_path, "large.txt", b"x" * 17)
    put(tmp_path, "exact.txt", b"x" * 16)
    obj = json.loads(success(tmp_path, "--no-git", "--format", "json", "--max-file-bytes", "16"))
    assert paths(obj) == ["bom.txt", "exact.txt"]
    assert obj["files"][0]["content"] == "hi\r\n"
    assert obj["exclusions"] == {"binary": 2, "invalid_utf8": 1, "oversized": 1}


@pytest.mark.parametrize("format", ["markdown", "json"])
def test_exact_serialized_budget(tmp_path: Path, format: str) -> None:
    put(tmp_path, "a.txt", "café\n" * 400)
    put(tmp_path, "b.txt", "small\n")
    put(tmp_path, ".env", "example secret")
    args = ("--no-git", "--format", format)
    full = success(tmp_path, *args)
    assert full == success(tmp_path, *args, "--max-chars", str(len(full)))
    smaller = success(tmp_path, *args, "--max-chars", "600")
    assert len(smaller) <= 600
    assert "a.txt" in smaller and "budget" in smaller
    assert "small\n" in smaller or r"small\n" in smaller
    assert "café" not in smaller and r"caf\u00e9" not in smaller


@pytest.mark.parametrize("format", ["markdown", "json"])
def test_very_small_budget_preserves_destination(tmp_path: Path, format: str) -> None:
    args = ("--no-git", "--format", format)
    empty = success(tmp_path, *args)
    assert success(tmp_path, *args, "--max-chars", str(len(empty))) == empty
    failure = run(tmp_path, *args, "--max-chars", str(len(empty) - 1))
    assert failure.returncode == 2 and failure.stdout == b""
    assert b"minimal report" in failure.stderr
    destination = put(tmp_path, "out.txt", "existing content")
    failure = run(tmp_path, *args, "--max-chars", "1", "--output", destination.name)
    assert failure.returncode == 2
    assert destination.read_bytes() == b"existing content"
    assert sorted(path.name for path in tmp_path.iterdir()) == [destination.name]


@pytest.mark.parametrize("mode", ["filesystem", "git"])
def test_existing_output_excluded(
    tmp_path: Path, mode: str, request: pytest.FixtureRequest
) -> None:
    args = ("--no-git",) if mode == "filesystem" else ()
    source = put(tmp_path, "file.txt", "working content")
    destination = put(tmp_path, "sub/pack.json", "previous report")
    if mode == "git":
        git = request.getfixturevalue("git")
        git(tmp_path, "init", "-q")
        git(tmp_path, "add", destination.relative_to(tmp_path).as_posix())
    output = ("--format", "json", "--output", str(destination))
    assert success(tmp_path, *args, *output) == ""
    report = destination.read_bytes()
    parsed = json.loads(report)
    assert paths(parsed) == [source.name]
    assert parsed["exclusions"] == {}
    assert success(tmp_path, *args, *output) == ""
    assert destination.read_bytes() == report and source.read_bytes() == b"working content"


def test_creating_the_destination_does_not_change_the_report(tmp_path: Path) -> None:
    put(tmp_path, "source.txt")
    args = ("--no-git", "--output", "context.md")
    success(tmp_path, *args)
    destination = tmp_path / "context.md"
    first = destination.read_bytes()
    success(tmp_path, *args)
    assert destination.read_bytes() == first


def test_markdown_fences_and_unusual_filename(tmp_path: Path) -> None:
    name = "[file] ``` & café.txt"
    content = "```\n```````\n~~~\n~~~~~~\n# injected heading"
    put(tmp_path, name, content)
    report = success(tmp_path, "--no-git")
    assert f"\n~~~~~~~\n{content}\n~~~~~~~\n" in report
    assert r"caf\u00e9.txt" in report
    assert json.loads(success(tmp_path, "--no-git", "--format", "json"))["files"] == [
        {"path": name, "content": content}
    ]


@pytest.mark.skipif(os.name != "posix", reason="Windows filenames forbid newline and tab")
def test_git_nul_delimited_unusual_paths(tmp_path: Path, git) -> None:
    git(tmp_path, "init", "-q")
    name = "one\ntwo\tthree\\four.txt"
    put(tmp_path, name)
    git(tmp_path, "add", "--", name)
    untracked = ":one\ntwo\tthree.txt"
    put(tmp_path, untracked)
    put(tmp_path, ".gitignore", "*.ignored\n")
    put(tmp_path, ":one\ntwo.ignored")
    assert paths(json.loads(success(tmp_path, "--format", "json"))) == [
        ".gitignore",
        untracked,
        name,
    ]
    assert name not in success(tmp_path)


def test_symlinks(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    target = put(tmp_path, "outside/source.txt", "outside content")
    put(root, "inside/real.txt")
    try:
        (root / "outside-link").symlink_to(target.parent, target_is_directory=True)
        (root / "inside-link").symlink_to(root / "inside", target_is_directory=True)
        (root / "file-link").symlink_to(target)
    except NotImplementedError:
        pytest.skip("filesystem does not support creating symlinks")
    except OSError as exc:
        if os.name == "nt" and exc.winerror in (1, 50, 1314):
            pytest.skip("Windows symlink creation is unavailable or needs extra privileges")
        raise
    obj = json.loads(success(root, "--no-git", "--format", "json"))
    assert paths(obj) == ["inside/real.txt"]
    assert obj["exclusions"] == {"filesystem_link": 3}
    assert run(root, "outside-link", "--no-git").returncode == 2


def test_hardlinks(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    target = put(tmp_path, "outside/source.txt", "outside content")
    put(root, "safe.txt")
    try:
        os.link(target, root / "hard-link")
    except OSError as exc:
        if os.name == "nt" and exc.winerror in (1, 5, 50, 1314):
            pytest.skip("Windows hard link creation is unavailable or denied")
        raise
    obj = json.loads(success(root, "--no-git", "--format", "json"))
    assert paths(obj) == ["safe.txt"]
    assert obj["exclusions"] == {"filesystem_link": 1}


@pytest.mark.skipif(os.name != "nt", reason="Windows directory junctions use NTFS reparse points")
def test_windows_junction(tmp_path: Path, git) -> None:
    from _winapi import CreateJunction

    root = tmp_path / "repo"
    target = put(tmp_path, "outside/source.txt", "outside content")
    put(tmp_path, "outside/another.txt", "also outside")
    put(root, "safe.txt")
    junction = root / "junction"
    try:
        CreateJunction(str(target.parent), str(junction))
    except OSError as exc:
        if exc.winerror in (1, 5, 50, 1314):
            pytest.skip("Windows junction creation is unavailable or denied")
        raise
    try:
        obj = json.loads(success(root, "--no-git", "--format", "json"))
        assert paths(obj) == ["safe.txt"]
        assert obj["exclusions"] == {"filesystem_link": 1}
        git(root, "init", "-q")
        assert json.loads(success(root, "--format", "json")) == obj
        put(root, ".gitignore", "junction/\n")
        ignored = success(root, "--format", "json")
        assert paths(json.loads(ignored)) == [".gitignore", "safe.txt"]
        assert json.loads(ignored)["excluded_examples"] == []
        assert json.loads(ignored)["exclusions"] == {}
        assert run(root, "junction", "--no-git").returncode == 2
    finally:
        junction.rmdir()


@pytest.mark.parametrize(
    "args",
    [
        ("missing-root",),
        ("--format", "html"),
        ("--unknown",),
        ("--max-chars", "0"),
        ("--max-file-bytes", "-5"),
        ("--max-file-bytes", "no"),
        ("--output", "missing/out.md"),
    ],
)
def test_invalid_arguments_and_output_errors(tmp_path: Path, args: tuple[str, ...]) -> None:
    result = run(tmp_path, *args)
    assert result.returncode == 2 and result.stdout == b""
    assert b"contextpack:" in result.stderr


def test_replace_failure_cleans_temporary_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    destination = put(tmp_path, "out.txt", "old bytes")

    def deny_replace(*args) -> None:
        raise PermissionError("replace denied")

    monkeypatch.setattr(Path, "replace", deny_replace)
    assert main([str(tmp_path), "--no-git", "--output", str(destination)]) == 2
    assert destination.read_bytes() == b"old bytes"
    assert list(tmp_path.iterdir()) == [destination]


@pytest.mark.parametrize("arg", ["--no-git", "--help", "--version"])
def test_broken_stdout_pipe(tmp_path: Path, arg: str) -> None:
    put(tmp_path, "file.txt", "a" * 60000)
    read_end, write_end = os.pipe()
    os.close(read_end)
    try:
        result = subprocess.run(
            [sys.executable, "-m", "contextpack", arg],
            cwd=tmp_path,
            stdout=write_end,
            stderr=subprocess.PIPE,
            check=False,
        )
    finally:
        os.close(write_end)
    assert result.returncode == 2
    assert b"pipe closed" in result.stderr


def test_version(tmp_path: Path) -> None:
    assert success(tmp_path, "--version") == "contextpack 0.1.0\n".replace("\n", os.linesep)


@pytest.mark.parametrize("before,after", [("Private.txt", "private.txt"), ("Folder", "folder")])
def test_case_only_rename(tmp_path: Path, git, before: str, after: str) -> None:
    git(tmp_path, "init", "-q")
    suffix = "/one.txt" if before == "Folder" else ""
    put(tmp_path, before + suffix)
    put(tmp_path, ".gitignore", "*.txt\n")
    git(tmp_path, "add", "-f", before)
    intermediate = tmp_path / "intermediate"
    (tmp_path / before).rename(intermediate)
    intermediate.rename(tmp_path / after)
    if not (tmp_path / before).exists():
        pytest.skip("case-only aliases require a case-insensitive directory")
    args = ("--format", "json", "--include", "*.txt")
    assert paths(json.loads(success(tmp_path, *args))) == [after + suffix]
    excluded = json.loads(success(tmp_path, *args, "--exclude", after))
    assert paths(excluded) == []
    examples = {sample["path"] for sample in excluded["excluded_examples"]}
    assert after + suffix in examples
    assert all(path.split("/", 1)[0] != before for path in examples)


def test_distinct_case_sensitive_names(tmp_path: Path, git) -> None:
    git(tmp_path, "init", "-q")
    put(tmp_path, "Private.txt", "tracked")
    if (tmp_path / "private.txt").exists():
        pytest.skip("case-distinct files require a case-sensitive directory")
    git(tmp_path, "add", "Private.txt")
    put(tmp_path, "private.txt", "untracked")
    report = json.loads(success(tmp_path, "--format", "json"))
    assert paths(report) == ["Private.txt", "private.txt"]
    report = json.loads(success(tmp_path, "--format", "json", "--exclude", "private.txt"))
    assert paths(report) == ["Private.txt"]


def test_case_renamed_gitlink_remains_opaque(tmp_path: Path, git) -> None:
    git(tmp_path, "init", "-q")
    put(tmp_path, "Module/private.txt", "submodule content")
    git(tmp_path, "update-index", "--add", "--cacheinfo", f"160000,{'1' * 40},Module")
    intermediate = tmp_path / "intermediate"
    (tmp_path / "Module").rename(intermediate)
    intermediate.rename(tmp_path / "module")
    if not (tmp_path / "Module").exists():
        pytest.skip("case-only aliases require a case-insensitive directory")
    report = success(tmp_path, "--format", "json")
    obj = json.loads(report)
    assert paths(obj) == []
    assert obj["excluded_examples"] == [{"path": "module", "reason": "not_regular"}]
    assert "private.txt" not in report


@pytest.mark.parametrize(
    "diagnostic",
    [
        b"fatal: not a git repository (or any of the parent directories): .git\n",
        b"fatal: not a git repository (or any parent up to mount point /mnt)\n"
        b"Stopping at filesystem boundary (GIT_DISCOVERY_ACROSS_FILESYSTEM not set).\n",
    ],
)
@pytest.mark.parametrize("marker", [False, True])
def test_git_discovery_diagnostics(tmp_path: Path, git, monkeypatch, diagnostic, marker) -> None:
    if marker:
        put(tmp_path, ".git", "invalid marker")

    def discovery(*args, **kwargs):
        return subprocess.CompletedProcess([], 128, stdout=b"", stderr=diagnostic)

    monkeypatch.setattr(subprocess, "run", discovery)
    if marker:
        with pytest.raises(ScanError, match="Git discovery failed"):
            git_command(tmp_path)
    else:
        assert git_command(tmp_path) is None


@pytest.mark.skipif(sys.platform != "linux", reason="real Linux mount-point discovery")
def test_real_git_mount_boundary(git) -> None:
    mount = Path("/dev/shm")
    if not mount.is_mount() or not os.access(mount, os.W_OK):
        pytest.skip("a writable /dev/shm mount is unavailable")
    with tempfile.TemporaryDirectory(dir=mount) as directory:
        root = Path(directory)
        put(root, "ordinary.txt")
        result = subprocess.run(
            ["git", "rev-parse", "--is-inside-work-tree"],
            cwd=root,
            capture_output=True,
            check=False,
            env={**os.environ, "LC_ALL": "C", "GIT_DISCOVERY_ACROSS_FILESYSTEM": "0"},
        )
        assert result.returncode == 128 and b"Stopping at filesystem boundary" in result.stderr
        assert "ordinary.txt" in success(root)


def test_ignored_nested_repository_is_absent(tmp_path: Path, git) -> None:
    git(tmp_path, "init", "-q")
    put(tmp_path, ".gitignore", "ignored-*/\n")
    for name in ("ignored-nested", "visible-nested"):
        private = put(tmp_path, f"{name}/private.txt", "nested content")
        git(private.parent, "init", "-q")
    report = success(tmp_path, "--format", "json")
    assert "ignored-nested" not in report
    assert "nested content" not in report
    assert json.loads(report)["excluded_examples"] == [
        {"path": "visible-nested", "reason": "not_regular"}
    ]


def test_ignores_stale_temporary_output(tmp_path: Path, git) -> None:
    git(tmp_path, "init", "-q")
    stale = put(tmp_path, ".contextpack-stale", "private old report")
    git(tmp_path, "add", "--", stale.name)
    put(tmp_path, "ordinary.txt")
    for args in ((), ("--no-git",)):
        report = success(tmp_path, "--format", "json", *args)
        assert paths(json.loads(report)) == ["ordinary.txt"]
        assert stale.name not in report and "private old report" not in report


def test_index_temp_inside_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    put(tmp_path, "ordinary.txt")
    options = ScanOptions(tmp_path, None, [], [], 65536)
    candidates = scan(options, no_git=True)
    try:
        assert next(candidates).path == "ordinary.txt"
        assert len(list(tmp_path.glob(".contextpack-*/index.sqlite3"))) == 1
        assert list(candidates) == []
    finally:
        candidates.close()
    assert [path.name for path in tmp_path.iterdir()] == ["ordinary.txt"]


@pytest.mark.skipif(os.name != "posix", reason="POSIX permission bits")
@pytest.mark.parametrize("existing", [False, True])
def test_atomic_output_permissions(tmp_path: Path, existing: bool) -> None:
    put(tmp_path, "ordinary.txt")
    destination = tmp_path / "report.json"
    expected = 0o640 if existing else 0o600
    if existing:
        put(tmp_path, destination.name, "prior report")
        destination.chmod(expected)
    assert success(tmp_path, "--no-git", "--format", "json", "--output", destination.name) == ""
    assert paths(json.loads(destination.read_bytes())) == ["ordinary.txt"]
    assert stat.S_IMODE(destination.stat().st_mode) == expected
