"""Local checkouts of the services in the repo map, and git on them."""

import logging
import os
import pathlib
import subprocess
import tempfile

logger = logging.getLogger(__name__)

# Shared branches the pipeline never pushes; a service's default and base
# branches are refused too, whatever their names.
PROTECTED_BRANCHES = frozenset({"main", "master", "dev", "develop"})
# Long enough for a large clone; a stalled network call must not hang the
# poller.
GIT_TIMEOUT_SECONDS = 600


class Repos:
    """Clones services under `root`, one folder each, named as in the map."""

    def __init__(self, root: pathlib.Path, repo_map: dict) -> None:
        self.root = root
        self.services = repo_map["services"]

    def path(self, service: str) -> pathlib.Path:
        """Returns where `service` is checked out."""
        return self.root / service

    def _clone(self, service: str) -> pathlib.Path:
        if service not in self.services:
            raise ValueError(f"{service} is not in repo-map.yaml")
        path = self.path(service)
        if not (path / ".git").exists():
            self.root.mkdir(parents=True, exist_ok=True)
            self._git(
                self.root, "clone", self.services[service]["repo"], service
            )
        return path

    def base_file(self, service: str, path: str) -> str | None:
        """Returns `path` on `service`'s base branch, or None if absent.

        Reads the branch a ticket starts from, whatever is checked out.

        Raises:
            ValueError: The service is not in the repo map.
            RuntimeError: A git command failed.
        """
        clone = self._clone(service)
        base = f"origin/{self.base_branch(service)}"
        if not self._git(clone, "ls-tree", "--name-only", base, "--", path):
            return None
        return self._git(clone, "show", f"{base}:{path}")

    def feature_titles(self, service: str) -> list[str]:
        """Returns each docs/features/ document's ticket ID and title line.

        Reads `service`'s base branch.

        Raises:
            ValueError: The service is not in the repo map.
            RuntimeError: A git command failed.
        """
        found = self._git(
            self._clone(service),
            "grep",
            "--no-color",
            "-h",
            "-e",
            "^Pipeline ticket ",
            f"origin/{self.base_branch(service)}",
            "--",
            "docs/features/",
            allowed=(0, 1),  # 1: no matches
        )
        return found.splitlines()

    def base_branch(self, service: str) -> str:
        """Returns the branch `service`'s tickets start from and merge into.

        It is the repo map's `base_branch`, else the origin's default branch.

        Raises:
            ValueError: The service is not in the repo map.
            RuntimeError: A git command failed.
        """
        clone = self._clone(service)
        configured = self.services[service].get("base_branch")
        return configured or self._default_branch(clone)

    def _default_branch(self, clone: pathlib.Path) -> str:
        ref = self._git(
            clone, "symbolic-ref", "--short", "refs/remotes/origin/HEAD"
        )
        return ref.strip().removeprefix("origin/")

    def _shared(self, service: str) -> set[str]:
        """Returns `service`'s base and default branches."""
        return {
            self.base_branch(service),
            self._default_branch(self._clone(service)),
        }

    def checkout(self, service: str, branch: str) -> pathlib.Path:
        """Puts `service` on a ticket's `branch`, cloning and branching first.

        Raises:
            ValueError: The service is not in the repo map.
            RuntimeError: A git command failed.
        """
        path = self._clone(service)
        current = self._git(path, "branch", "--show-current").strip()
        if current != branch and current not in self._shared(service):
            # A stage that stopped before committing, e.g. to ask, left its
            # edits here; git would carry them onto the next ticket's branch.
            self.commit(service, "WIP: uncommitted pipeline agent edits")
        self._fetch(path)
        remote = self._remote(path, branch)
        if self._git(path, "branch", "--list", branch).strip():
            self._git(path, "checkout", branch)
            if remote and not self._has(path, remote):
                self._take(path, remote)
        else:
            # From the branch on GitHub if it is there, else the latest
            # base branch; never the commit checked out, which is another
            # ticket's unmerged branch.
            self._git(
                path,
                "checkout",
                "-b",
                branch,
                remote or f"origin/{self.base_branch(service)}",
            )
        return path

    def _remote(self, path: pathlib.Path, branch: str) -> str:
        """Returns the commit `branch` was at on origin when last fetched."""
        return self._git(
            path,
            "rev-parse",
            "--verify",
            "--quiet",
            f"refs/remotes/origin/{branch}",
            allowed=(0, 1),
        ).strip()

    def _has(self, path: pathlib.Path, commit: str) -> bool:
        """Returns whether the checked-out branch already holds `commit`."""
        base = self._git(path, "merge-base", commit, "HEAD", allowed=(0, 1))
        return base.strip() == commit

    def _take(self, path: pathlib.Path, commit: str) -> None:
        """Merges commits people pushed to the branch, e.g. on GitHub.

        Raises:
            RuntimeError: They conflict with the pipeline's commits.
        """
        try:
            self._git(path, "merge", "--no-edit", commit)
        except RuntimeError:
            self._git(path, "merge", "--abort", allowed=(0, 128))
            raise

    def head(self, service: str) -> str:
        """Returns the commit `service`'s checkout is at."""
        return self._git(self.path(service), "rev-parse", "HEAD").strip()

    def tree(self, service: str) -> str:
        """Returns the git tree of `service`'s files as they are now.

        The same before and after they are committed, so it tells whether
        anything changed since a check ran.
        """
        path = self.path(service)
        with tempfile.TemporaryDirectory() as scratch:
            # A scratch index: the checkout's own staging area is untouched.
            env = os.environ | {
                "GIT_INDEX_FILE": str(pathlib.Path(scratch) / "index")
            }
            self._git(path, "add", "--all", env=env)
            return self._git(path, "write-tree", env=env).strip()

    def switch(self, service: str, ref: str) -> None:
        """Checks out `ref`, a branch or a commit, in `service`'s checkout."""
        self._git(self.path(service), "checkout", "--quiet", ref)

    def commit(self, service: str, message: str) -> str | None:
        """Commits every change in `service`'s checkout.

        Returns:
            The new commit, or None when nothing changed.
        """
        path = self.path(service)
        self._git(path, "add", "--all")
        if not self._git(path, "status", "--porcelain").strip():
            return None
        self._git(path, "commit", "--message", message)
        return self.head(service)

    def reset(self, service: str, commit: str) -> None:
        """Moves `service`'s branch back to `commit`, dropping later commits.

        Only for the pipeline's own unpushed commits, e.g. a cleanup that
        broke a check: nothing pushed is rewritten.
        """
        self._git(self.path(service), "reset", "--hard", commit)

    def push(self, service: str, branch: str) -> None:
        """Pushes a ticket's `branch` of `service` to its origin.

        The refspec names the branch on both sides, so no other ref is ever
        pushed, and nothing is forced: a rejected push fails.

        Raises:
            ValueError: `branch` is shared, e.g. the base branch.
            RuntimeError: git failed, e.g. no permission to push.
        """
        if branch in PROTECTED_BRANCHES | self._shared(service):
            raise ValueError(f"the pipeline never pushes {branch}")
        self._git(
            self.path(service),
            "push",
            "--set-upstream",
            "origin",
            f"{branch}:refs/heads/{branch}",
        )

    def squash(
        self, service: str, branch: str, base: str, subject: str
    ) -> str | None:
        """Squashes `branch`'s unpushed commits into one, titled `subject`.

        Unpushed means since the branch's last push, or since `base` when it
        was never pushed, so a pushed commit is never rewritten. The body
        lists each squashed commit's subject, oldest first, but WIP ones.

        Returns:
            The new commit, or None when nothing is unpushed.

        Raises:
            RuntimeError: The branch on origin has commits the local one
                lacks; squashing onto them would undo them.
        """
        path = self.path(service)
        pushed = self._remote(path, branch)
        if pushed and not self._has(path, pushed):
            raise RuntimeError(
                f"{service}: {branch} on origin has commits the local branch"
                " lacks; the next stage brings them in"
            )
        since = pushed or base
        subjects = self._git(
            path, "log", "--reverse", "--format=%s", f"{since}..HEAD"
        ).splitlines()
        if not subjects:
            return None
        listed = "\n".join(
            f"- {line}" for line in subjects if not line.startswith("WIP:")
        )
        self._git(path, "reset", "--soft", since)
        return self.commit(service, f"{subject}\n\n{listed}")

    def diff(self, service: str, base: str, *paths: str) -> str:
        """Returns `service`'s changes since commit `base`, under `paths`."""
        return self._git(
            self.path(service), "diff", f"{base}..HEAD", "--", *paths
        )

    def fetch_pull(self, service: str, number: int) -> None:
        """Fetches pull request `number`'s head, even after its branch is gone.

        Raises:
            RuntimeError: git failed.
        """
        self._fetch(self.path(service), f"pull/{number}/head")

    def contains(self, service: str, commit: str, of: str) -> bool:
        """Returns whether `commit` is in the history of `of`, or is `of`."""
        base = self._git(
            self.path(service), "merge-base", commit, of, allowed=(0, 1)
        )
        return base.strip() == commit

    def subjects(self, service: str, base: str) -> list[str]:
        """Returns the subject of each of `service`'s commits since `base`."""
        return self._git(
            self.path(service), "log", "--format=%s", f"{base}..HEAD"
        ).splitlines()

    def changed_files(self, service: str, base: str) -> list[str]:
        """Returns the paths `service`'s commits changed since `base`."""
        return self._git(
            self.path(service), "diff", "--name-only", f"{base}..HEAD"
        ).splitlines()

    def _fetch(self, path: pathlib.Path, *refs: str) -> None:
        # The network and gh's credential helper fail now and then.
        try:
            self._git(path, "fetch", "origin", *refs)
        except RuntimeError as error:
            logger.warning("git_fetch_retried", extra={"error": str(error)})
            self._git(path, "fetch", "origin", *refs)

    def _git(
        self,
        cwd: pathlib.Path,
        *args: str,
        allowed: tuple[int, ...] = (0,),
        env: dict[str, str] | None = None,
    ) -> str:
        try:
            completed = subprocess.run(
                ["git", *args],
                cwd=cwd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
                timeout=GIT_TIMEOUT_SECONDS,
                env=env,
            )
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError(
                f"git {' '.join(args)} timed out after {GIT_TIMEOUT_SECONDS}s"
            ) from exc
        if completed.returncode not in allowed:
            raise RuntimeError(
                f"git {' '.join(args)} failed in {cwd}:"
                f" {completed.stderr.strip()}"
            )
        return completed.stdout
