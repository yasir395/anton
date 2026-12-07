"""Finds the code a ticket is about in a service's checkout, any language.

Every file git lists (tracked, or untracked and not ignored) is cut into
chunks: the definitions tree-sitter finds (functions, methods, classes,
types) where it has a grammar for the language, and windows of the lines
outside them.
Chunks are ranked by BM25 over their identifiers. Each service's index is a
JSON file, refreshed for files whose content changed.
"""

import dataclasses
import hashlib
import json
import logging
import pathlib
import re
import subprocess
import threading
import time

import rank_bm25
import tree_sitter_language_pack

from src import repos

logger = logging.getLogger(__name__)

MAX_FILE_BYTES = 500_000
WINDOW_LINES = 60
SNIPPET_LINES = 12
# Definition nodes across grammars, e.g. function_definition (Python),
# method_declaration (Go, Java), class_declaration and type_alias_declaration
# (TypeScript), type_spec (Go), struct_item (Rust); the name is in `name`.
_DEFINITION = re.compile(
    r"^(class|function|method|interface|struct|enum|trait|type|module|impl)"
    r"\w*_(definition|declaration|spec|item|specifier)$"
)
_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_WORD = re.compile(r"[A-Z]+(?=[A-Z][a-z])|[A-Z]?[a-z]+|[A-Z]+|\d+")
# Part of each file's stamp: change it when `chunks` changes, so every
# saved index re-chunks its files once.
_CHUNKING = b"2"
# Tickets running at once may refresh the same service's index file.
_REFRESH_LOCK = threading.Lock()


def tokens(text: str) -> list[str]:
    """Returns `text`'s identifiers, lowercased, plus their word parts.

    `getOrderTotal` gives getordertotal, get, order, total; `order_id` gives
    order_id, order, id.
    """
    found = []
    for identifier in _IDENTIFIER.findall(text):
        found.append(identifier.lower())
        parts = [
            word.lower()
            for piece in identifier.split("_")
            for word in _WORD.findall(piece)
        ]
        if len(parts) > 1:
            found.extend(parts)
    return found


@dataclasses.dataclass
class Chunk:
    """A searchable piece of a file: a definition or a window of lines."""

    path: str
    start: int  # first line, from 1
    end: int  # last line
    symbol: str  # the definition's name; empty for a window
    kind: str  # the tree-sitter node type, or "lines"


def chunks(path: str, source: bytes) -> list[Chunk]:
    """Returns the definitions in `source`, and windows of the other lines.

    Code outside a definition, e.g. a TSX `const Page = () => ...` or a
    module-level table, is still found through its window.
    """
    found = []
    language = tree_sitter_language_pack.detect_language_from_path(path)
    if language is not None:
        try:
            tree = tree_sitter_language_pack.get_parser(language).parse(source)
        except Exception:  # noqa: BLE001
            # No grammar for it, or the download or parse failed: the line
            # windows below still make the file searchable.
            tree = None
        stack = [tree.root_node] if tree is not None else []
        while stack:
            node = stack.pop()
            name = node.child_by_field_name("name")
            if name is not None and _DEFINITION.match(node.type):
                found.append(
                    Chunk(
                        path,
                        node.start_point[0] + 1,
                        node.end_point[0] + 1,
                        (name.text or b"").decode("utf-8", "replace"),
                        node.type,
                    )
                )
            stack.extend(node.children)
    lines = source.split(b"\n")
    covered = {n for chunk in found for n in range(chunk.start, chunk.end + 1)}
    run: list[int] = []
    for number in range(1, len(lines) + 1):
        if number not in covered:
            run.append(number)
        if run and (
            number in covered
            or number == len(lines)
            or len(run) == WINDOW_LINES
        ):
            if any(lines[n - 1].strip() for n in run):
                found.append(Chunk(path, run[0], run[-1], "", "lines"))
            run = []
    return sorted(found, key=lambda chunk: (chunk.start, chunk.end))


class Index:
    """One service checkout's chunks, kept in a JSON file between runs."""

    def __init__(self, root: pathlib.Path, path: pathlib.Path) -> None:
        self.root = root
        self.path = path
        self.files: dict[str, dict] = {}

    def refresh(self) -> None:
        """Re-chunks files whose content changed since the last refresh.

        Files are stamped by a hash of their content, not their modified
        time, so a fresh clone or worktree reuses every unchanged chunk.

        Raises:
            RuntimeError: git could not list the checkout's files.
        """
        with _REFRESH_LOCK:
            if self.path.exists():
                saved = json.loads(self.path.read_text(encoding="utf-8"))
                self.files = saved["files"]
            fresh: dict[str, dict] = {}
            for name in self._listed():
                file = self.root / name
                if not file.is_file() or file.stat().st_size > MAX_FILE_BYTES:
                    continue  # deleted from the working tree, or too big
                source = file.read_bytes()
                if b"\0" in source:
                    continue  # binary
                stamp = hashlib.sha1(_CHUNKING + source).hexdigest()
                old = self.files.get(name)
                if old is not None and old["stamp"] == stamp:
                    fresh[name] = old
                    continue
                lines = source.decode("utf-8", "replace").splitlines()
                entries = []
                for chunk in chunks(name, source):
                    text = "\n".join(lines[chunk.start - 1 : chunk.end])
                    entries.append(
                        {
                            **dataclasses.asdict(chunk),
                            "tokens": tokens(f"{name} {chunk.symbol} {text}"),
                        }
                    )
                fresh[name] = {"stamp": stamp, "chunks": entries}
            self.files = fresh
            self.path.parent.mkdir(parents=True, exist_ok=True)
            # Written whole, then moved into place: a reader never sees half.
            partial = self.path.with_suffix(".tmp")
            partial.write_text(json.dumps({"files": fresh}), encoding="utf-8")
            partial.replace(self.path)

    def search(self, query: str, top_k: int) -> list[dict]:
        """Returns the `top_k` chunks sharing a word with `query`, best first.

        The best are those BM25 ranks highest.
        """
        entries = [
            entry for file in self.files.values() for entry in file["chunks"]
        ]
        if not entries:
            return []
        # BM25+ keeps every word's idf positive: Okapi zeroes words in half the
        # chunks, which hides matches in small services.
        bm25 = rank_bm25.BM25Plus(
            [entry["tokens"] or ["_"] for entry in entries]
        )
        scores = bm25.get_scores(tokens(query))
        wanted = set(tokens(query))
        best = sorted(range(len(entries)), key=lambda i: -scores[i])
        return [entries[i] for i in best if wanted & set(entries[i]["tokens"])][
            :top_k
        ]

    def _listed(self) -> list[str]:
        completed = subprocess.run(
            [
                "git",
                "ls-files",
                "-z",
                "--cached",
                "--others",
                "--exclude-standard",
            ],
            cwd=self.root,
            capture_output=True,
            check=False,
            timeout=repos.GIT_TIMEOUT_SECONDS,
        )
        if completed.returncode != 0:
            error = completed.stderr.decode().strip()
            raise RuntimeError(f"git ls-files failed in {self.root}: {error}")
        return [
            name
            for name in completed.stdout.decode("utf-8").split("\0")
            if name
        ]


class Finder:
    """Searches the design's services and renders the best chunks."""

    def __init__(self, index_root: pathlib.Path, top_k: int) -> None:
        self.index_root = index_root
        self.top_k = top_k

    def find(self, clones: repos.Repos, services: list[str], query: str) -> str:
        """Returns Markdown of the `top_k` chunks best matching `query`.

        Scores from different services are not comparable, so the services'
        results are interleaved by rank.

        Raises:
            RuntimeError: git could not list a checkout's files.
        """
        started = time.monotonic()
        ranked = []
        for service in services:
            index = Index(
                clones.path(service), self.index_root / f"{service}.json"
            )
            index.refresh()
            ranked.append((service, index.search(query, self.top_k)))
        logger.info(
            "code_searched",
            extra={"duration_ms": int((time.monotonic() - started) * 1000)},
        )
        picked: list[tuple[str, dict]] = []
        for rank in range(self.top_k):
            for service, hits in ranked:
                if rank < len(hits):
                    picked.append((service, hits[rank]))
        picked = picked[: self.top_k]
        if not picked:
            return "(no matching code found)"
        return "\n\n".join(
            self._render(service, clones.path(service), [hit])
            for service, hit in picked
        )

    def _render(
        self, service: str, root: pathlib.Path, hits: list[dict]
    ) -> str:
        """Returns `hits` as Markdown: each chunk's place and first lines."""
        sections = []
        for hit in hits:
            file = root / hit["path"]
            if not file.is_file():
                continue
            lines = file.read_text(
                encoding="utf-8", errors="replace"
            ).splitlines()
            first = hit["start"] - 1
            snippet = "\n".join(
                lines[first : min(hit["end"], first + SNIPPET_LINES)]
            )
            label = (
                f"{hit['symbol']} ({hit['kind']})"
                if hit["symbol"]
                else f"lines {hit['start']}-{hit['end']}"
            )
            sections.append(
                f"### {service}/{hit['path']}:{hit['start']}-{hit['end']}"
                f" {label}\n"
                f"```\n{snippet}\n```"
            )
        return "\n\n".join(sections)
