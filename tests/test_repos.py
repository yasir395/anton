import subprocess
from unittest import mock

import pytest

from src import repos


def git(cwd, *args):
    return subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True, check=True
    ).stdout


@pytest.fixture
def origin(tmp_path):
    path = tmp_path / "origin"
    path.mkdir()
    git(path, "init", "--initial-branch", "main")
    (path / "app.py").write_text("x = 1\n")
    git(path, "add", "--all")
    git(path, "commit", "--message", "init")
    return path


@pytest.fixture
def checkouts(tmp_path, origin):
    repo_map = {
        "services": {
            "orders": {"repo": str(origin), "responsibility": "x", "owns": []}
        }
    }
    return repos.Repos(tmp_path / "repos", repo_map)


def test_checkout_clones_and_creates_the_named_branch(checkouts):
    path = checkouts.checkout("orders", "yasir/pur-1-a")

    assert (path / "app.py").read_text() == "x = 1\n"
    assert git(path, "branch", "--show-current").strip() == "yasir/pur-1-a"


def failing_fetches(checkouts, times):
    """Patches git so the first `times` fetches fail; returns every fetch."""
    real = checkouts._git
    fetches = []

    def git_(cwd, *args, **kwargs):
        if args[0] == "fetch":
            fetches.append(args)
            if len(fetches) <= times:
                raise RuntimeError("Could not connect to server")
        return real(cwd, *args, **kwargs)

    return mock.patch.object(checkouts, "_git", git_), fetches


def test_a_failed_fetch_is_tried_once_more(checkouts):
    checkouts.checkout("orders", "yasir/pur-1-a")
    flaky, fetches = failing_fetches(checkouts, times=1)

    with flaky:
        checkouts.checkout("orders", "yasir/pur-1-a")

    assert len(fetches) == 2


def test_a_fetch_failing_twice_raises(checkouts):
    checkouts.checkout("orders", "yasir/pur-1-a")
    down, _ = failing_fetches(checkouts, times=2)

    with down, pytest.raises(RuntimeError, match="Could not connect"):
        checkouts.checkout("orders", "yasir/pur-1-a")


def test_checkout_again_reuses_the_clone_and_branch(checkouts):
    path = checkouts.checkout("orders", "yasir/pur-1-a")
    (path / "app.py").write_text("x = 2\n")
    checkouts.commit("orders", "change")

    checkouts.checkout("orders", "yasir/pur-1-a")

    assert (path / "app.py").read_text() == "x = 2\n"


def test_new_ticket_branches_from_the_latest_default_not_another_ticket(
    checkouts, origin
):
    path = checkouts.checkout("orders", "yasir/pur-1-a")
    (path / "app.py").write_text("x = 2\n")
    checkouts.commit("orders", "yasir/pur-1-a's unmerged change")
    (origin / "readme.md").write_text("merged since\n")
    git(origin, "add", "--all")
    git(origin, "commit", "--message", "merged since")

    checkouts.checkout("orders", "yasir/pur-2-b")

    assert (path / "app.py").read_text() == "x = 1\n"
    assert (path / "readme.md").read_text() == "merged since\n"


def test_a_tickets_uncommitted_edits_stay_on_its_branch(checkouts):
    path = checkouts.checkout("orders", "yasir/pur-1-a")
    (path / "test_new.py").write_text("half-written\n")

    checkouts.checkout("orders", "yasir/pur-2-b")

    assert not (path / "test_new.py").exists()
    assert git(path, "show", "yasir/pur-1-a:test_new.py") == "half-written\n"


def test_reset_drops_the_commits_after_it(checkouts):
    path = checkouts.checkout("orders", "yasir/pur-1-a")
    before = checkouts.head("orders")
    (path / "app.py").write_text("x = 2\n")
    checkouts.commit("orders", "cleanup")

    checkouts.reset("orders", before)

    assert checkouts.head("orders") == before
    assert (path / "app.py").read_text() == "x = 1\n"


def test_unknown_service_is_refused(checkouts):
    with pytest.raises(ValueError, match="billing is not in repo-map.yaml"):
        checkouts.checkout("billing", "yasir/pur-1-a")


def test_commit_returns_none_when_nothing_changed(checkouts):
    checkouts.checkout("orders", "yasir/pur-1-a")

    assert checkouts.commit("orders", "nothing") is None


def test_commit_and_diff_since_a_base(checkouts):
    path = checkouts.checkout("orders", "yasir/pur-1-a")
    base = checkouts.head("orders")
    (path / "app.py").write_text("x = 2\n")

    sha = checkouts.commit("orders", "Set x to 2")

    assert sha == checkouts.head("orders")
    assert "-x = 1\n+x = 2" in checkouts.diff("orders", base)


def test_git_that_hangs_raises_once_timed_out(checkouts, monkeypatch):
    monkeypatch.setattr(
        subprocess,
        "run",
        mock.Mock(side_effect=subprocess.TimeoutExpired("git", 600)),
    )

    with pytest.raises(RuntimeError, match="git clone .* timed out"):
        checkouts.checkout("orders", "yasir/pur-1-a")


def test_git_failure_raises_with_the_reason(checkouts, tmp_path):
    checkouts.services["broken"] = {"repo": str(tmp_path / "missing")}

    with pytest.raises(RuntimeError, match="git clone .* failed"):
        checkouts.checkout("broken", "yasir/pur-1-a")


def committed(checkouts, text):
    path = checkouts.checkout("orders", "yasir/pur-1-a")
    (path / "app.py").write_text(text)
    return checkouts.commit("orders", text)


def test_push_publishes_the_ticket_branch(checkouts, origin):
    head = committed(checkouts, "x = 2\n")

    checkouts.push("orders", "yasir/pur-1-a")

    assert git(origin, "rev-parse", "yasir/pur-1-a").strip() == head


def test_push_again_updates_the_remote_branch(checkouts, origin):
    committed(checkouts, "x = 2\n")
    checkouts.push("orders", "yasir/pur-1-a")
    head = committed(checkouts, "x = 3\n")

    checkouts.push("orders", "yasir/pur-1-a")

    assert git(origin, "rev-parse", "yasir/pur-1-a").strip() == head
    assert git(origin, "rev-parse", "main").strip() != head


def test_subjects_lists_each_commit_since_the_base(checkouts):
    checkouts.checkout("orders", "yasir/pur-1-a")
    base = checkouts.head("orders")
    committed(checkouts, "x = 2\n")
    committed(checkouts, "x = 3\n")

    assert checkouts.subjects("orders", base) == ["x = 3", "x = 2"]


@pytest.mark.parametrize("branch", ["main", "dev", "master", "develop"])
def test_push_refuses_protected_branches(checkouts, branch):
    committed(checkouts, "x = 2\n")

    with pytest.raises(ValueError, match="never pushes"):
        checkouts.push("orders", branch)


def test_push_refuses_the_default_branch(checkouts, origin):
    git(origin, "branch", "-m", "main", "trunk")
    committed(checkouts, "x = 2\n")

    with pytest.raises(ValueError, match="never pushes"):
        checkouts.push("orders", "trunk")


def test_base_branch_defaults_to_origins_head(checkouts):
    checkouts.checkout("orders", "yasir/pur-1-a")

    assert checkouts.base_branch("orders") == "main"


@pytest.fixture
def on_dev(tmp_path, origin):
    """Origin with a `dev` branch ahead of main, set as the base branch."""
    git(origin, "checkout", "-b", "dev")
    (origin / "CLAUDE.md").write_text("on dev\n")
    git(origin, "add", "--all")
    git(origin, "commit", "--message", "dev only")
    git(origin, "checkout", "main")
    repo_map = {
        "services": {
            "orders": {
                "repo": str(origin),
                "responsibility": "x",
                "owns": [],
                "base_branch": "dev",
            }
        }
    }
    return repos.Repos(tmp_path / "repos", repo_map)


def test_base_branch_comes_from_the_repo_map(on_dev):
    assert on_dev.base_branch("orders") == "dev"


def test_new_ticket_branches_from_the_base_branch(on_dev):
    path = on_dev.checkout("orders", "yasir/pur-1-a")

    assert (path / "CLAUDE.md").read_text() == "on dev\n"


def test_base_file_reads_the_base_branch(on_dev):
    assert on_dev.base_file("orders", "CLAUDE.md") == "on dev\n"


def test_push_refuses_the_base_branch(tmp_path, origin):
    git(origin, "branch", "release")
    repo_map = {
        "services": {
            "orders": {
                "repo": str(origin),
                "responsibility": "x",
                "owns": [],
                "base_branch": "release",
            }
        }
    }
    clones = repos.Repos(tmp_path / "repos", repo_map)
    clones.checkout("orders", "yasir/pur-1-a")

    with pytest.raises(ValueError, match="never pushes"):
        clones.push("orders", "release")


def messages_since(checkouts, base):
    log = git(checkouts.path("orders"), "log", "--format=%B%x00", f"{base}..")
    return [m.strip() for m in log.split("\x00") if m.strip()]


def test_squash_before_first_push_folds_every_commit(checkouts):
    path = checkouts.checkout("orders", "yasir/pur-1-a")
    base = checkouts.head("orders")
    for subject, text in [
        ("Reproduce: x", "x = 2\n"),
        ("Add y", "x = 3\n"),
        ("WIP: z", "x = 4\n"),
    ]:
        (path / "app.py").write_text(text)
        checkouts.commit("orders", subject)

    head = checkouts.squash("orders", "yasir/pur-1-a", base, "PUR-1: Fix")

    assert head == checkouts.head("orders")
    assert messages_since(checkouts, base) == [
        "PUR-1: Fix\n\n- Reproduce: x\n- Add y"
    ]
    assert (path / "app.py").read_text() == "x = 4\n"


def test_squash_after_a_push_keeps_the_pushed_commit(checkouts):
    path = checkouts.checkout("orders", "yasir/pur-1-a")
    base = checkouts.head("orders")
    committed(checkouts, "x = 2\n")
    checkouts.squash("orders", "yasir/pur-1-a", base, "PUR-1: Fix")
    checkouts.push("orders", "yasir/pur-1-a")
    pushed = checkouts.head("orders")
    committed(checkouts, "x = 3\n")
    committed(checkouts, "x = 4\n")

    checkouts.squash("orders", "yasir/pur-1-a", base, "PUR-1: Fix")

    messages = messages_since(checkouts, base)
    assert len(messages) == 2
    assert git(path, "rev-parse", "HEAD~1").strip() == pushed
    assert messages[0].endswith("- x = 3\n- x = 4")


def test_squash_with_nothing_unpushed_returns_none(checkouts):
    checkouts.checkout("orders", "yasir/pur-1-a")
    base = checkouts.head("orders")

    assert checkouts.squash("orders", "yasir/pur-1-a", base, "s") is None


def test_no_git_call_forces(checkouts, monkeypatch):
    calls = []
    real = checkouts._git

    def spy(cwd, *args, **kwargs):
        calls.append(args)
        return real(cwd, *args, **kwargs)

    monkeypatch.setattr(checkouts, "_git", spy)
    path = checkouts.checkout("orders", "yasir/pur-1-a")
    base = checkouts.head("orders")
    (path / "app.py").write_text("x = 2\n")
    checkouts.commit("orders", "change")
    checkouts.squash("orders", "yasir/pur-1-a", base, "s")
    checkouts.push("orders", "yasir/pur-1-a")

    forced = [a for a in calls if {"--force", "-f"} & set(a)]
    assert not forced
    assert not [a for a in calls if any(x.startswith("--force") for x in a)]


def reviewer_commits(tmp_path, origin, branch, text):
    """A reviewer's commit on `branch` on GitHub, e.g. a suggestion."""
    other = tmp_path / "reviewer"
    if not other.exists():
        git(tmp_path, "clone", str(origin), str(other))
    git(other, "fetch", "origin")
    git(other, "checkout", "-B", branch, f"origin/{branch}")
    (other / "app.py").write_text(text)
    git(other, "commit", "--all", "--message", "suggestion")
    git(other, "push", "origin", branch)


def test_checkout_brings_in_commits_pushed_to_the_branch(
    checkouts, origin, tmp_path
):
    path = checkouts.checkout("orders", "yasir/pur-1-a")
    (path / "notes.md").write_text("ours\n")
    checkouts.commit("orders", "ours")
    checkouts.push("orders", "yasir/pur-1-a")
    reviewer_commits(tmp_path, origin, "yasir/pur-1-a", "x = 9\n")

    checkouts.checkout("orders", "yasir/pur-1-a")

    assert (path / "app.py").read_text() == "x = 9\n"
    assert (path / "notes.md").read_text() == "ours\n"


def test_new_checkout_starts_from_a_branch_already_on_the_remote(
    checkouts, origin, tmp_path
):
    checkouts.checkout("orders", "main-clone")  # clones
    git(origin, "branch", "yasir/pur-1-a")
    reviewer_commits(tmp_path, origin, "yasir/pur-1-a", "x = 9\n")

    path = checkouts.checkout("orders", "yasir/pur-1-a")

    assert (path / "app.py").read_text() == "x = 9\n"


def test_squash_refuses_to_drop_commits_only_on_the_remote(
    checkouts, origin, tmp_path
):
    path = checkouts.checkout("orders", "yasir/pur-1-a")
    base = checkouts.head("orders")
    committed(checkouts, "x = 2\n")
    checkouts.push("orders", "yasir/pur-1-a")
    reviewer_commits(tmp_path, origin, "yasir/pur-1-a", "x = 9\n")
    git(path, "fetch", "origin")  # e.g. another ticket's checkout
    (path / "app.py").write_text("x = 3\n")
    checkouts.commit("orders", "x = 3")

    with pytest.raises(RuntimeError, match="lacks"):
        checkouts.squash("orders", "yasir/pur-1-a", base, "s")


def test_tree_is_the_same_before_and_after_committing(checkouts):
    path = checkouts.checkout("orders", "yasir/pur-1-a")
    clean = checkouts.tree("orders")
    (path / "new.py").write_text("y = 2\n")

    edited = checkouts.tree("orders")
    checkouts.commit("orders", "add y")

    assert edited != clean
    assert checkouts.tree("orders") == edited
    assert not git(path, "status", "--porcelain")
