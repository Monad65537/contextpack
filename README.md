# ContextPack

ContextPack turns a local repository into a bounded Markdown or JSON document you can give to a language model. It has no runtime dependencies beyond Python 3.12 or later. Git is optional.

**Inspect every report before sharing it with an external AI service.** Filename rules catch common secret files, and sensitive material can still appear in ordinary source files, filenames, excluded-entry examples, and documentation. ContextPack reads locally and sends nothing over the network.

## Install and run

From a local checkout, create and activate a virtual environment, then install the package.

```sh
python -m venv .venv
```

Use `source .venv/bin/activate` on Linux or `.venv\Scripts\Activate.ps1` in Windows PowerShell.

```sh
python -m pip install .
contextpack --version
contextpack
contextpack ./project --output context.md --max-chars 50000
contextpack ./project --format json --include '*.py' --include 'docs/*' --exclude 'docs/drafts'
contextpack ./project --no-git --max-file-bytes 8192
```

| Argument | Behavior |
| --- | --- |
| `ROOT` | Directory to scan. Defaults to the current directory. |
| `--output PATH` | Write UTF-8 to a file using atomic replacement. Defaults to stdout. The parent directory must exist. An existing destination is excluded from the scan. |
| `--format {markdown,json}` | Markdown by default. JSON includes `schema_version` (currently `1`). |
| `--include PATTERN` | Repeatable. A file must match at least one include when any are supplied. |
| `--exclude PATTERN` | Repeatable. Matching files and directory subtrees are excluded, even when an include matches. |
| `--max-file-bytes N` | Maximum input bytes per file, including any BOM. Defaults to 65,536. |
| `--max-chars N` | Maximum Unicode characters in the entire serialized report, including formatting and the final newline. Defaults to 100,000. |
| `--no-git` | Force filesystem traversal. |
| `--version` | Print the installed version and exit. |

Exit status is `0` for a successful report and `2` for invalid input, interruption, or an operational failure. An output budget below the size of the minimal report produces an error. File output replaces the destination only after the complete report is ready.

On POSIX, replacing an existing regular output file preserves its permission bits. New reports use owner-only permissions. ContextPack reserves `.contextpack-*` names for its temporary output files and scan directories and omits these names and their contents from reports.

## File selection

Quote patterns in your shell so ContextPack receives them literally. Matching is case-sensitive on every OS. Patterns without `/` match the basename at any depth. Patterns with `/` match the entire slash-separated path relative to `ROOT`. `*` matches zero or more characters, `?` matches one, `[abc]` matches a character in the set, `[a-z]` matches a character in the range, and `[!abc]` matches a character outside the set. For full-path patterns, wildcards can match `/`, and `**` has the same behavior as `*`. Dots and backslashes are literal. Put a wildcard in brackets to match it literally, as in `[*]`. Paths have no leading `./` or trailing `/`. Includes match files, and excludes also match ancestor directories. For example, `--include 'src/*.py'` includes `src/api/routes.py`, and `--exclude 'src/api'` excludes that subtree.

In a Git working tree, ContextPack uses Git's tracked paths and nonignored untracked paths beneath `ROOT`. It reads current working-tree content, including unstaged changes, and applies Git's repository, local, and global ignore rules to untracked files. Unexpected Git failures stop the scan. Roots inside `.git` metadata are rejected, as are bare repositories detected by Git. Filesystem fallback applies when Git is missing, `ROOT` is outside a working tree, or `--no-git` is set. **Filesystem fallback does not apply `.gitignore` or other Git ignore rules.**

Built-in exclusions apply in both modes and take precedence over include patterns. They cover Git metadata, common caches and generated directories such as `node_modules`, `.venv`, and `build`, and sensitive names such as `.env`, `.env.*`, `.netrc`, `credentials.json`, SSH private key filenames, and extensions such as `.pem` and `.key`. The built-in rules match case-insensitively. The scanner skips filesystem links (including Windows junctions and regular files with multiple hard links), nonregular files, unreadable files, invalid UTF-8, and files with binary control bytes. UTF-8 BOMs are stripped and original line endings are preserved in file content.

## Output and limits

- Files are considered in bytewise normalized relative path order (UTF-8 on Windows and the filesystem encoding on Linux). A complete file that fits can be included after one that exceeds the remaining budget. If final counters need more space, files are removed from the end.
- The report counts exclusions by reason and includes up to three example paths per reason when space permits. A pruned directory counts as one excluded entry. Git-ignored untracked paths, including ignored nested repositories and junctions, are omitted from the report. Tracked paths can still be counted under a pruned directory. Totals can differ between scan modes.
- The approximate token count is the serialized character count divided by four, rounded up. Actual counts vary by tokenizer and content. The limit controls characters, and UTF-8 output can use more bytes than characters.
- Binary detection is heuristic. A valid UTF-8 file with no disallowed control bytes is treated as text. Reports are point-in-time reads of the working tree. Avoid changing the tree during a scan, especially replacing directories or files with links.

See the [synthetic repository](examples/repository) and its [generated Markdown report](examples/report.md).

```sh
contextpack examples/repository --no-git --output examples/report.md
```

## Development

`scanner.py` discovers and validates paths. A temporary SQLite index sorts and deduplicates candidates without retaining the entire listing in Python memory. `report.py` accounts for serialized files, tree, summaries, and markup before rendering. `cli.py` handles CLI parsing, diagnostics, and output. Both `contextpack` and `python -m contextpack` use the same entry point.

With the virtual environment active, run the checks below. GitHub Actions runs them on Ubuntu and Windows with Python 3.12 and 3.13.

```sh
python -m pip install -e '.[dev]'
python -m pytest
ruff check .
ruff format --check .
python -m pip check
python -m build
```
