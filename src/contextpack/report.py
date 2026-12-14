"""Render complete files and metadata within a serialized character budget."""

import json
import re
from bisect import insort
from collections import Counter
from dataclasses import dataclass
from typing import Literal

from .scanner import Candidate

Format = Literal["markdown", "json"]
SAMPLES_PER_REASON = 3
FENCE_RUNS = re.compile(r"`+|~+")


class BudgetError(Exception):
    """The report cannot fit even with no included files."""


def quoted(value: str) -> str:
    return json.dumps(value, ensure_ascii=True)


def code_span(value: str) -> str:
    name = quoted(value)
    longest = max((len(run) for run in re.findall(r"`+", name)), default=0)
    fence = "`" * (longest + 1)
    return f"{fence} {name} {fence}"


def fenced(content: str) -> str:
    longest = {"`": 2, "~": 2}
    for run in FENCE_RUNS.finditer(content):
        symbol = run[0][0]
        longest[symbol] = max(longest[symbol], run.end() - run.start())
    symbol = min(longest, key=longest.__getitem__)
    fence = symbol * (longest[symbol] + 1)
    newline = "" if not content or content.endswith("\n") else "\n"
    return f"{fence}\n{content}{newline}{fence}\n"


@dataclass(frozen=True)
class Entry:
    path: str
    parents: tuple[str, ...]
    tree: str
    body: str
    content_chars: int

    @property
    def size(self) -> int:
        return len(self.tree) + len(self.body)


def markdown_entry(file: Candidate, previous: tuple[str, ...]) -> Entry:
    *dirs, name = file.path.split("/")
    parents = tuple(dirs)
    common = 0
    for left, right in zip(previous, parents, strict=False):
        if left != right:
            break
        common += 1
    tree = "".join(
        f"{'  ' * depth}- {quoted(directory)}/\n"
        for depth, directory in enumerate(dirs[common:], start=common)
    )
    tree += f"{'  ' * len(dirs)}- {quoted(name)}\n"
    body = f"\n### {code_span(file.path)}\n\n{fenced(file.content)}"
    return Entry(file.path, parents, tree, body, len(file.content))


def json_entry(file: Candidate, *, first: bool) -> Entry:
    prefix = "\n" if first else ",\n"
    body = prefix + "    " + json.dumps({"path": file.path, "content": file.content})
    return Entry(file.path, (), "", body, len(file.content))


class Report:
    def __init__(self, repository: str, format: Format, limit: int) -> None:
        self.repository = repository
        self.format = format
        self.limit = limit
        self.entries: list[Entry] = []
        self.reasons: Counter[str] = Counter()
        self.examples: dict[str, list[str]] = {}
        self.content_chars = 0
        self.entry_size = 0

    def exclude(self, path: str, reason: str) -> None:
        self.reasons[reason] += 1
        paths = self.examples.setdefault(reason, [])
        insort(paths, path)
        del paths[SAMPLES_PER_REASON:]

    def add(self, file: Candidate) -> None:
        if file.reason:
            self.exclude(file.path, file.reason)
            return
        if len(file.content) > self.limit:
            self.exclude(file.path, "budget")
            return
        if self.format == "markdown":
            previous = self.entries[-1].parents if self.entries else ()
            entry = markdown_entry(file, previous)
        else:
            entry = json_entry(file, first=not self.entries)
        self.entries.append(entry)
        self.content_chars += entry.content_chars
        self.entry_size += entry.size
        if not self.fits([]):
            self.omit_last()

    def omit_last(self) -> None:
        entry = self.entries.pop()
        self.content_chars -= entry.content_chars
        self.entry_size -= entry.size
        self.exclude(entry.path, "budget")

    def sections(self, samples: list[dict[str, str]], tokens: int) -> tuple[str, str, str]:
        included = len(self.entries)
        excluded = self.reasons.total()
        reasons = dict(sorted(self.reasons.items()))
        if self.format == "json":
            summary = {
                "candidates": included + excluded,
                "included": included,
                "excluded": excluded,
                "content_chars": self.content_chars,
            }
            header = (
                '{\n  "schema_version": 1,\n'
                f'  "repository": {quoted(self.repository)},\n'
                f'  "summary": {json.dumps(summary)},\n'
                '  "files": ['
            )
            newline = "\n  " if included else ""
            tail = (
                f'{newline}],\n  "exclusions": {json.dumps(reasons)},\n'
                f'  "excluded_examples": {json.dumps(samples)},\n'
                f'  "approximate_tokens": {tokens}\n}}\n'
            )
            return header, "", tail

        header = (
            f"# ContextPack for {code_span(self.repository)}\n\n"
            f"- Candidates: {included + excluded}\n"
            f"- Included files: {included}\n"
            f"- Excluded entries: {excluded}\n"
            f"- Included content characters: {self.content_chars}\n"
            f"- Approximate tokens: {tokens}\n\n"
            "## Directory tree\n\n```text\n"
        )
        tree_end = "```\n\n## File contents\n" if included else "(empty)\n```\n"
        counts = "".join(f"- {reason}: {count}\n" for reason, count in reasons.items())
        details = "".join(
            f"- {code_span(sample['path'])} ({sample['reason']})\n" for sample in samples
        )
        tail = f"\n## Exclusions\n\n{counts or 'No exclusions.\n'}"
        if details:
            tail += f"\nExamples of excluded entries\n\n{details}"
        return header, tree_end, tail

    def measured(self, samples: list[dict[str, str]]) -> tuple[int, tuple[str, str, str]]:
        sections = self.sections(samples, 0)
        without_token_digits = self.entry_size + sum(map(len, sections)) - 1
        tokens = 0
        while True:
            size = without_token_digits + len(str(tokens))
            estimate = (size + 3) // 4
            if estimate == tokens:
                return size, self.sections(samples, tokens)
            tokens = estimate

    def fits(self, samples: list[dict[str, str]]) -> bool:
        size, _ = self.measured(samples)
        return size <= self.limit

    def render(self) -> str:
        # Final counts can grow after a file was accepted. Reclaim space from the end.
        while not self.fits([]):
            if not self.entries:
                raise BudgetError(f"--max-chars {self.limit} cannot fit the minimal report")
            self.omit_last()
        samples: list[dict[str, str]] = []
        for reason in sorted(self.examples):
            for path in self.examples[reason]:
                sample = {"path": path, "reason": reason}
                if self.fits([*samples, sample]):
                    samples.append(sample)
        _, (header, tree_end, tail) = self.measured(samples)
        return "".join(
            [
                header,
                *(entry.tree for entry in self.entries),
                tree_end,
                *(entry.body for entry in self.entries),
                tail,
            ]
        )
