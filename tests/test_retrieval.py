import subprocess

import pytest

from src import repos
from src import retrieval


def test_tokens_split_identifiers_into_words():
    assert retrieval.tokens("getOrderTotal order_id") == [
        "getordertotal",
        "get",
        "order",
        "total",
        "order_id",
        "order",
        "id",
    ]


@pytest.mark.parametrize(
    ("path", "source", "expected"),
    [
        (
            "a.py",
            b"class A:\n    def run(self):\n        return 1\n\n"
            b"def helper():\n    pass\n",
            ["A", "run", "helper"],
        ),
        (
            "b.go",
            b"package x\n\ntype Svc struct{}\n\n"
            b"func (s *Svc) Run() int { return 1 }\n\nfunc Helper() {}\n",
            ["Svc", "Run", "Helper"],
        ),
        (
            "c.ts",
            b"export class A { run() { return 1 } }\n"
            b"export function helper() {}\ninterface I { x: number }\n",
            ["A", "run", "helper", "I"],
        ),
    ],
)
def test_chunks_find_definitions_in_python_go_and_typescript(
    path, source, expected
):
    found = retrieval.chunks(path, source)

    assert [c.symbol for c in found if c.kind != "lines"] == expected


def test_code_outside_definitions_is_kept_in_line_windows():
    source = (
        b"interface Props { id: string }\n\n"
        b"export const OrdersPage = (p: Props) => <div>{p.id}</div>;\n"
    )

    found = retrieval.chunks("a.tsx", source)

    assert [(c.start, c.end, c.kind) for c in found] == [
        (1, 1, "interface_declaration"),
        (2, 4, "lines"),
    ]


def test_unknown_language_falls_back_to_line_windows():
    source = b"".join(b"line %d\n" % i for i in range(130))

    found = retrieval.chunks("notes.unknownext", source)

    assert [(c.start, c.end, c.kind) for c in found] == [
        (1, 60, "lines"),
        (61, 120, "lines"),
        (121, 131, "lines"),
    ]


def run_git(cwd, *args):
    subprocess.run(["git", *args], cwd=cwd, capture_output=True, check=True)


@pytest.fixture
def repo(tmp_path):
    folder = tmp_path / "svc"
    folder.mkdir()
    run_git(folder, "init")
    (folder / "orders.py").write_text(
        'def export_orders_csv(orders):\n    return ",".join(orders)\n'
    )
    (folder / "alarms.go").write_text(
        "package alarms\n\nfunc EscalateAlarm() {}\n"
    )
    run_git(folder, "add", "--all")
    run_git(
        folder,
        *("-c", "user.name=t", "-c", "user.email=t@t"),
        *("commit", "-m", "init"),
    )
    return folder


def test_search_finds_the_chunk_matching_the_query(repo, tmp_path):
    index = retrieval.Index(repo, tmp_path / "idx.json")
    index.refresh()

    top = index.search("export orders to csv", 3)[0]

    assert top["symbol"] == "export_orders_csv"


def test_a_word_in_half_the_chunks_still_matches(repo, tmp_path):
    index = retrieval.Index(repo, tmp_path / "i.json")
    index.refresh()

    hits = index.search("escalate alarm", 2)

    assert [h["symbol"] for h in hits] == ["EscalateAlarm"]


def test_refresh_rechunks_only_changed_files(repo, tmp_path, monkeypatch):
    chunked = []
    original = retrieval.chunks

    def counting(path, source):
        chunked.append(path)
        return original(path, source)

    monkeypatch.setattr(retrieval, "chunks", counting)
    path = tmp_path / "idx.json"

    retrieval.Index(repo, path).refresh()
    assert sorted(chunked) == ["alarms.go", "orders.py"]

    chunked.clear()
    retrieval.Index(repo, path).refresh()
    assert chunked == []

    (repo / "orders.py").write_text(
        "def export_orders_csv(orders, sep):\n    pass\n"
    )
    retrieval.Index(repo, path).refresh()
    assert chunked == ["orders.py"]


def test_untracked_files_are_searched_and_deleted_files_dropped(repo, tmp_path):
    (repo / "billing.py").write_text("def charge_invoice(): pass\n")
    (repo / "alarms.go").unlink()
    index = retrieval.Index(repo, tmp_path / "idx.json")

    index.refresh()

    assert index.search("charge invoice", 1)[0]["symbol"] == "charge_invoice"
    assert index.search("escalate alarm", 5) == []


def _clones(repo):
    service = {"repo": "x", "responsibility": "x", "owns": ["x"]}
    return repos.Repos(repo.parent, {"services": {"svc": service}})


def test_finder_renders_place_and_snippet(repo, tmp_path):
    found = retrieval.Finder(tmp_path / "index", 2).find(
        _clones(repo), ["svc"], "export orders csv"
    )

    assert found.startswith(
        "### svc/orders.py:1-2 export_orders_csv (function_definition)"
    )
    assert "def export_orders_csv(orders):" in found


def test_finder_says_when_nothing_matches(repo, tmp_path):
    found = retrieval.Finder(tmp_path / "index", 2).find(
        _clones(repo), ["svc"], "zzzz qqqq"
    )

    assert found == "(no matching code found)"


def test_a_fresh_clone_reuses_the_index(repo, tmp_path, monkeypatch):
    path = tmp_path / "idx.json"
    retrieval.Index(repo, path).refresh()
    clone = tmp_path / "clone"
    subprocess.run(["git", "clone", "-q", str(repo), str(clone)], check=True)
    chunked = []
    original = retrieval.chunks

    def counting(name, source):
        chunked.append(name)
        return original(name, source)

    monkeypatch.setattr(retrieval, "chunks", counting)

    retrieval.Index(clone, path).refresh()

    assert chunked == []


def test_refresh_leaves_no_partial_index_file(repo, tmp_path):
    path = tmp_path / "index" / "idx.json"

    retrieval.Index(repo, path).refresh()

    assert [p.name for p in path.parent.iterdir()] == ["idx.json"]
