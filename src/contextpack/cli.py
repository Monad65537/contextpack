"""Command-line entry point and output handling."""

import argparse
import errno
import os
import sqlite3
import stat
import sys
from collections.abc import Sequence
from contextlib import closing
from pathlib import Path
from tempfile import NamedTemporaryFile

from . import __version__
from .report import BudgetError, Report
from .scanner import TEMP_PREFIX, ScanError, ScanOptions, checked_root, is_link, scan


def positive(value: str) -> int:
    try:
        limit = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("expected a positive integer") from exc
    if limit <= 0:
        raise argparse.ArgumentTypeError("expected a positive integer")
    return limit


def parser() -> argparse.ArgumentParser:
    cli = argparse.ArgumentParser(
        prog="contextpack",
        description="Turn a local repository into bounded Markdown or JSON.",
        allow_abbrev=False,
    )
    cli.add_argument("root", nargs="?", type=Path, default=Path("."), help="directory to scan")
    cli.add_argument("--output", type=Path, metavar="PATH", help="output file (default: stdout)")
    cli.add_argument("--format", choices=("markdown", "json"), default="markdown")
    cli.add_argument("--include", action="append", default=[], metavar="PATTERN")
    cli.add_argument("--exclude", action="append", default=[], metavar="PATTERN")
    cli.add_argument("--max-file-bytes", type=positive, default=65536, metavar="N")
    cli.add_argument("--max-chars", type=positive, default=100000, metavar="N")
    cli.add_argument("--no-git", action="store_true", help="use filesystem traversal")
    cli.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    return cli


def output_path(path: Path) -> Path:
    if path.name in {"", ".", ".."}:
        raise OSError(f"output must be a file: {path}")
    destination = path.parent.resolve(strict=True) / path.name
    try:
        info = destination.lstat()
    except FileNotFoundError:
        return destination
    if is_link(info) or not stat.S_ISREG(info.st_mode):
        raise OSError(f"output must be a regular file: {destination}")
    return destination.resolve(strict=True)


def write_atomic(destination: Path, data: bytes) -> None:
    temporary: Path | None = None
    mode = None
    if os.name == "posix":
        try:
            info = destination.lstat()
        except FileNotFoundError:
            pass
        else:
            if is_link(info) or not stat.S_ISREG(info.st_mode):
                raise OSError(f"output must be a regular file: {destination}")
            mode = stat.S_IMODE(info.st_mode)
    try:
        with NamedTemporaryFile(dir=destination.parent, prefix=TEMP_PREFIX, delete=False) as f:
            temporary = Path(f.name)
            f.write(data)
            if mode is not None:
                f.flush()
                os.fchmod(f.fileno(), mode)
        temporary.replace(destination)
        temporary = None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def write_stdout(data: bytes) -> None:
    try:
        sys.stdout.buffer.write(data)
        sys.stdout.flush()
    except OSError as exc:
        # The Windows CRT can report a closed anonymous pipe as EINVAL.
        if (
            os.name == "nt"
            and exc.errno == errno.EINVAL
            and stat.S_ISFIFO(os.fstat(sys.stdout.fileno()).st_mode)
        ):
            raise BrokenPipeError from exc
        raise


def silence_broken_stdout() -> None:
    # Prevent Python's shutdown flush from retrying the broken pipe and changing the exit code.
    try:
        with open(os.devnull, "wb") as sink:
            os.dup2(sink.fileno(), sys.stdout.fileno())
    except OSError:
        pass


def main(argv: Sequence[str] | None = None) -> int:
    try:
        try:
            args = parser().parse_args(argv)
        except SystemExit as exc:
            if exc.code == 0:
                write_stdout(b"")
            raise
        root = checked_root(args.root)
        destination = output_path(args.output) if args.output is not None else None
        options = ScanOptions(root, destination, args.include, args.exclude, args.max_file_bytes)
        report = Report(root.name or "root", args.format, args.max_chars)
        with closing(scan(options, no_git=args.no_git)) as candidates:
            for candidate in candidates:
                report.add(candidate)
        data = report.render().encode("utf-8")
        if destination is None:
            write_stdout(data)
        else:
            write_atomic(destination, data)
    except BrokenPipeError:
        silence_broken_stdout()
        print("contextpack: output pipe closed", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("contextpack: interrupted", file=sys.stderr)
        return 2
    except (BudgetError, ScanError, OSError, sqlite3.Error) as exc:
        print(f"contextpack: {exc}", file=sys.stderr)
        return 2
    return 0
