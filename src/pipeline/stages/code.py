"""Code stage: the Developer writes the tests, then the code."""

from concurrent import futures
import contextvars
import dataclasses
import functools
import json
import logging
import pathlib

from src import logs
from src import repos
from src import retrieval
from src.agents import base_runner
from src.pipeline import base_stage
from src.pipeline.stages import checkouts
from src.pipeline.stages import drafting
from src.pipeline.stages import rca
from src.ticket_tracking import schema
from validation import contract

logger = logging.getLogger(__name__)

CONTRACT = contract.Contract("code-result-schema.json")

_INSTRUCTIONS = """\
You are the Developer. Implement the change plan below, tests first. Each
service is checked out here in its own folder, on the ticket's branch.

- Work test-first, always. First write acceptance tests: for each
  acceptance criterion in the spec, at least one automated test that fails
  if the criterion is not met, in the service that implements it,
  following its test layout. Then, for every other behaviour you add or
  change, write a failing test before the code. Run the tests and see them
  fail, write the least code that makes them pass, then refactor with
  them green. Tests from an earlier run may exist: update them rather
  than duplicate them.
- Cover what you add: every new branch and error path has a test. Never
  lower the service's test coverage.
- Change only what the plan and the spec's in-scope items need. Never touch
  anything the spec lists as out of scope. Any file outside the plan is
  flagged for the Reviewer, who must accept it.
- Follow each service's docs below and its existing patterns. Read code
  before changing it.
- Write the least code that fully meets the spec: no features, options,
  abstractions, configuration or error handling for cases nobody asked
  for. Would a senior engineer call it overcomplicated? Then simplify.
- Reuse what the service already has (helpers, components, patterns)
  before writing new code, and never duplicate logic.
- Keep the change surgical: every changed line traces to the plan. Do not
  reformat, rename or "improve" code, comments or docs next to your
  change; name unrelated problems in your summary instead. Remove only
  what your own change left unused.
- Match the surrounding code's naming and idioms. Names carry the meaning;
  comment only a why the code cannot show, in one short line.
- Follow the service's style guide and formatter (its docs and config).
  Before finishing, run its formatter, linter and tests (its
  lint_command and test_command) and fix everything they report.
- Run the service's commands with the run tool, as "Commands you may
  run" below says; they run from the service's folder.
- Document what you add the way the service does: doc comments on new
  public functions and types, and its API docs, README or generated
  specs (e.g. swagger) when a contract changes.
- Keep functions small and shallow: split one that grows hard to follow
  rather than nesting deeper.
- Write performant code: no queries or remote calls inside loops, bounded
  reads (limits or pagination), no repeated work on a request path, and
  memory that does not grow with the input.
- Never weaken or delete tests to make them pass, including acceptance
  tests from an earlier run and a bug's reproduction test (rca.md): the
  fix must make it pass.
- The baseline shows suites that failed before any change; do not chase
  those unless the plan says to fix them.
- Do not commit; the pipeline commits your changes and runs every suite.
- "Pipeline notes", after the comments, list review findings, gate notes
  and test failures from earlier runs, and GitHub review comments on the
  pull request; fix every one. Comments not marked [pipeline] are from
  people, such as a tester's bug report after the work was done: first
  add a test that reproduces what they report, then fix it.
- When the notes hold GitHub review comments, write the summary as one
  line per review comment saying what you changed, and answer any
  question asked there.
- If the plan cannot be implemented as written, ask: one clear question
  per problem in "questions", and leave out "result".
- When done, reply with "questions": [] and "result": {"summary": "..."}:
  what you changed, and each acceptance criterion with its tests.
"""


# The cleanup agent's instructions; slop.md is the one copy of the slop
# rules, which this repo's CLAUDE.md imports too (Step 14).
_SIMPLIFY = """\
You are the Developer, removing what a careful person would not have
written in the diff below. Change only lines the diff added, only in files
the plan names. Never change behaviour; never edit or delete a test's
assertions.

- Also remove dead code and unused imports and parameters the diff added;
  use an existing helper instead of a new one that duplicates it; inline
  an abstraction used once; prefer the codebase's existing pattern.
- If nothing needs changing, change nothing.

""" + pathlib.Path(__file__).with_name("slop.md").read_text(encoding="utf-8")

LOW_MAX_FILES = 3
# The services whose Developer finished, with its commit and summary.
DEVELOPED = "developed.json"

_YOUR_SERVICE = """\
## Your service
You change only {service}. Never edit another service's folder.
"""
_OTHERS = """\
{others} are changed at the same time by other Developers from the same \
plan: code against its contracts exactly, as they will.
"""


@dataclasses.dataclass(frozen=True)
class _Round:
    """What every Developer of one Code run shares."""

    ctx: base_stage.TicketContext
    runner: base_runner.AgentRunner
    prompt: str
    planned: list[str]
    baseline: dict[str, dict]
    bases: dict[str, str]

    def label(self, service: str, text: str) -> str:
        """Returns `text` naming `service` when several are planned."""
        return f"{service}: {text}" if len(self.planned) > 1 else text


class CodeStage(checkouts.CheckoutStage):
    """Runs a Developer per planned service at once; commits each service."""

    name = schema.Stage.CODE
    outputs = ("code.json", "code.md")
    progress = (DEVELOPED,)

    def __init__(
        self,
        runner: base_runner.AgentRunner,
        clones: repos.Repos,
        tiers: dict[str, base_runner.AgentRunner] | None = None,
        finder: retrieval.Finder | None = None,
        simplifier: base_runner.AgentRunner | None = None,
    ) -> None:
        super().__init__(runner, clones)
        self.tiers = tiers or {}
        self.finder = finder
        # Removes the diff's slop once the checks pass (Step 14).
        self.simplifier = simplifier

    def _runner(
        self, ctx: base_stage.TicketContext, retry: bool
    ) -> base_runner.AgentRunner:
        plan_path = ctx.scratch_dir / "change-plan.json"
        plan = json.loads(plan_path.read_text(encoding="utf-8"))
        level = self.complexity(plan)
        # A rerun means review or tests rejected the last attempt, so the
        # cheaper model gets no second try.
        tiered = level in self.tiers and not retry
        logger.info(
            "model_tier_selected",
            extra={
                "ticket_id": ctx.ticket.id,
                "stage": self.name,
                "rated": plan["complexity"],
                "complexity": level,
                "retry": retry,
                "tiered": tiered,
            },
        )
        return self.tiers[level] if tiered else self.runner

    def _unplanned(
        self, ctx: base_stage.TicketContext, bases: dict[str, str]
    ) -> str:
        plan_path = ctx.scratch_dir / "change-plan.json"
        plan = json.loads(plan_path.read_text(encoding="utf-8"))
        planned = {
            (change["service"], change["path"]) for change in plan["changes"]
        }
        unplanned = [
            f"- {service}/{path}"
            for service, base in bases.items()
            for path in self.clones.changed_files(service, base)
            if (service, path) not in planned
        ]
        return "\n".join(unplanned) or "None"

    def run(self, ctx: base_stage.TicketContext) -> base_stage.StageResult:
        """Runs the Developer; see `BaseStage.run`."""
        markdown_path = ctx.scratch_dir / "code.md"
        if markdown_path.exists():
            return base_stage.StageResult(
                success=True, artifacts=[markdown_path]
            )
        documents = self._documents(
            ctx, "spec.md", "design.md", "rca.md", "change-plan.md"
        )
        try:
            bases = self.prepare(ctx)
            services = list(bases)
            baseline = self.baseline(ctx, services)
            found = (
                self.finder.find(self.clones, services, documents)
                if self.finder
                else None
            )
        except (ValueError, RuntimeError) as error:
            return self._failed(error)
        thread = drafting.thread(ctx) or "(none)"
        prompt = (
            f"{_INSTRUCTIONS}\n{documents}\n"
            f"{self._service_docs(ctx, services)}\n\n"
            f"## Baseline tests\n{checkouts.report(baseline)}\n"
            f"{self._commands(services)}\n"
            + (
                f"## Code that may be relevant (found by search; confirm by"
                f" reading the files)\n{found}\n\n"
                if found is not None
                else ""
            )
            + f"## Comments, oldest first\n{thread}\n"
        )
        # Commits since the base are an earlier attempt's, sent back here;
        # RCA's reproduction test is not one.
        retry = any(
            not subject.startswith(rca.COMMIT_PREFIX)
            for service, base in bases.items()
            for subject in self.clones.subjects(service, base)
        )
        plan_path = ctx.scratch_dir / "change-plan.json"
        plan = json.loads(plan_path.read_text(encoding="utf-8"))
        round_ = _Round(
            ctx,
            self._runner(ctx, retry),
            prompt,
            list(dict.fromkeys(c["service"] for c in plan["changes"])),
            baseline,
            bases,
        )
        result = self._develop_all(round_)
        if result.error is not None or result.questions:
            return result
        runs = self._run_suites(services)
        result.error = self._cannot_run(round_, runs)
        if result.error is not None:
            result.fatal = True
            return result
        result.error = self._checks_fail(
            ctx, round_.runner, runs, baseline, reproduce=True
        )
        if result.error is not None:
            self._undo_failing(round_, runs)
            return result
        cleanup, runs = self._simplify(round_, result, runs)
        self._write_outputs(round_, runs, cleanup)
        result.success = True
        result.artifacts = [markdown_path]
        return result

    def _develop_all(self, round_: _Round) -> base_stage.StageResult:
        """Runs a Developer for each planned service not developed yet.

        Returns:
            The usage of every run, with their questions, or their errors
            joined; each service that finished is committed and recorded.
        """
        done = self._developed(round_.ctx)
        todo = [service for service in round_.planned if service not in done]
        with futures.ThreadPoolExecutor() as pool:
            jobs = {
                # Each run keeps the ticket's log fields (logs.bind).
                service: pool.submit(
                    contextvars.copy_context().run,
                    self._develop,
                    round_,
                    service,
                    service == todo[0],
                )
                for service in todo
            }
            outcomes = {service: job.result() for service, job in jobs.items()}
        result = base_stage.StageResult(success=False)
        errors = []
        for service, (each, answer) in sorted(outcomes.items()):
            self._add_usage(result, each)
            result.questions += [
                f"[{service}] {q}" if len(round_.planned) > 1 else q
                for q in each.questions
            ]
            result.reply = result.reply or each.reply
            error = each.error or self._settle(round_, service, answer)
            if error is not None:
                errors.append(round_.label(service, error))
        result.error = "; ".join(errors) or None
        return result

    def _develop(
        self, round_: _Round, service: str, answers: bool
    ) -> tuple[base_stage.StageResult, dict | None]:
        """Runs the Developer of `service`, which may edit only it.

        Only a Developer that `answers` replies to people's comments.
        """
        logs.bind(service=service)
        others = [s for s in round_.planned if s != service]
        prompt = round_.prompt + _YOUR_SERVICE.format(service=service)
        if others:
            prompt += _OTHERS.format(others=", ".join(others))
        edits = self._edits(
            [service], functools.partial(self._answer_check, round_, [service])
        )
        return drafting.Drafter(
            round_.runner,
            round_.ctx,
            self.clones.root,
            edit=edits,
            session_key=f"result:{service}",
            answers=answers,
        ).draft(prompt, "result", CONTRACT.validate, CONTRACT.schema)

    def _settle(
        self, round_: _Round, service: str, answer: dict | None
    ) -> str | None:
        """Commits a finished Developer's service; returns why not, if not."""
        if answer is None:
            return None
        sha = self.clones.commit(
            service, checkouts.commit_message(answer["summary"])
        )
        # A retry's earlier commits may already be the fix, e.g. after a
        # crash or a flaky test; the suites still check them.
        if sha is None and not self._retried(round_, service):
            return "the Code agent changed nothing"
        done = self._developed(round_.ctx)
        done[service] = {"commit": sha, "summary": answer["summary"]}
        self._save_developed(round_.ctx, done)
        return None

    def _retried(self, round_: _Round, service: str) -> bool:
        # RCA's reproduction test is not an earlier attempt.
        return any(
            not subject.startswith(rca.COMMIT_PREFIX)
            for subject in self.clones.subjects(service, round_.bases[service])
        )

    def _add_usage(
        self, total: base_stage.StageResult, each: base_stage.StageResult
    ) -> None:
        total.tokens_in += each.tokens_in
        total.tokens_out += each.tokens_out
        total.cost_usd += each.cost_usd
        total.agent_duration_ms += each.agent_duration_ms

    def _developed(self, ctx: base_stage.TicketContext) -> dict[str, dict]:
        path = ctx.scratch_dir / DEVELOPED
        return (
            json.loads(path.read_text(encoding="utf-8"))
            if path.exists()
            else {}
        )

    def _save_developed(
        self, ctx: base_stage.TicketContext, done: dict[str, dict]
    ) -> None:
        (ctx.scratch_dir / DEVELOPED).write_text(
            json.dumps(done, indent=2), encoding="utf-8"
        )

    def _undo_failing(self, round_: _Round, runs: dict[str, dict]) -> None:
        """Drops the services whose checks fail, so only they rerun.

        A failure no planned service's checks name (the bug's reproduction)
        reruns them all.
        """
        broken = checkouts.regressions(runs, round_.baseline)
        failing = [
            service
            for service in round_.planned
            if service in broken or f"{service} lint" in broken
        ]
        done = self._developed(round_.ctx)
        for service in failing or round_.planned:
            done.pop(service, None)
        self._save_developed(round_.ctx, done)

    def _simplify(
        self,
        round_: _Round,
        result: base_stage.StageResult,
        runs: dict[str, dict],
    ) -> tuple[str | None, dict[str, dict]]:
        """Has a fresh agent remove the slop the ticket's diff added.

        A cleanup never fails Code: one that breaks a check is reset.

        Returns:
            Its line for code.md (None without a simplifier), and the
            checks' runs after it.
        """
        if self.simplifier is None:
            return None, runs
        changed = [
            service
            for service, base in round_.bases.items()
            if self.clones.subjects(service, base)
        ]
        heads = {service: self.clones.head(service) for service in changed}
        answer = self.simplifier.run(
            self._cleanup_prompt(round_, changed),
            self.clones.root,
            CONTRACT.schema,
            edit=self._edits(changed),
        )
        result.tokens_in += answer.tokens_in
        result.tokens_out += answer.tokens_out
        result.cost_usd += answer.cost_usd
        result.agent_duration_ms += answer.duration_ms
        error = answer.error or "; ".join(
            CONTRACT.validate(answer.output)
            if isinstance(answer.output, dict)
            else ["no answer"]
        )
        if error:
            logger.warning("simplify_failed", extra={"error": error})
            return f"skipped: {error}", runs
        message = checkouts.commit_message(
            "Simplify: " + answer.output["summary"]
        )
        committed = [s for s in changed if self.clones.commit(s, message)]
        if not committed:
            return "nothing to remove", runs
        after = self._run_suites(list(round_.bases))
        broken = self._checks_fail(
            round_.ctx, round_.runner, after, round_.baseline, reproduce=True
        )
        if broken is None:
            return answer.output["summary"], after
        for service in committed:
            self.clones.reset(service, heads[service])
        logger.warning("simplify_reverted", extra={"error": broken})
        return f"reverted: {broken.splitlines()[0]}", runs

    def _cleanup_prompt(self, round_: _Round, changed: list[str]) -> str:
        diffs = "\n".join(
            f"### {service}\n```diff\n"
            f"{self.clones.diff(service, round_.bases[service])}```\n"
            for service in changed
        )
        return (
            f"{_SIMPLIFY}\n"
            f"{self._documents(round_.ctx, 'change-plan.md')}\n"
            f"## Diff\n{diffs}\n"
            f"{self._commands(changed)}"
        )

    def _write_outputs(
        self, round_: _Round, runs: dict[str, dict], cleanup: str | None
    ) -> None:
        done = self._developed(round_.ctx)
        commits = {
            service: done.get(service, {}).get("commit")
            for service in round_.bases
        }
        (round_.ctx.scratch_dir / "code.json").write_text(
            json.dumps(commits, indent=2), encoding="utf-8"
        )
        summary = (
            done[round_.planned[0]]["summary"]
            if len(round_.planned) == 1
            else "\n\n".join(
                f"### {service}\n{done[service]['summary']}"
                for service in round_.planned
            )
        )
        changed = "\n".join(
            f"- {service}: {sha or 'unchanged'}"
            for service, sha in commits.items()
        )
        (round_.ctx.scratch_dir / "code.md").write_text(
            f"## Summary\n{summary}\n\n## Commits\n{changed}\n\n"
            "## Files outside the plan\n"
            f"{self._unplanned(round_.ctx, round_.bases)}\n\n"
            + (f"## Cleanup\n{cleanup}\n\n" if cleanup is not None else "")
            + f"## Test suites\n{checkouts.report(runs)}",
            encoding="utf-8",
        )

    def complexity(self, plan: dict) -> str:
        """Returns the plan's complexity rating, raised if it is too low.

        A low rating on a change too broad for the cheapest model (more than
        `LOW_MAX_FILES` files, or more than one service) becomes medium.
        """
        rating = plan["complexity"]
        services = {change["service"] for change in plan["changes"]}
        if rating == "low" and (
            len(plan["changes"]) > LOW_MAX_FILES or len(services) > 1
        ):
            return "medium"
        return rating

    def _answer_check(
        self, round_: _Round, services: list[str], answer: dict
    ) -> str | None:
        """Returns why the Developer's uncommitted work fails, or None.

        The agent's answer is sent back with this before it is accepted;
        an answer asking questions has no work to check. Only its own
        services' suites run: the others may still be in progress, so the
        bug's reproduction counts only when one service is planned.
        """
        if answer.get("questions"):
            return None
        runs = self._run_suites(services)
        return self._checks_fail(
            round_.ctx,
            round_.runner,
            runs,
            round_.baseline,
            reproduce=len(round_.planned) == 1,
        )

    def _cannot_run(self, round_: _Round, runs: dict[str, dict]) -> str | None:
        """Returns why checks failing naming no failure cannot run, if so.

        Such a check is the change's fault unless it also fails on the
        ticket's base commit, e.g. because Docker stopped since the baseline.
        """
        unnamed = [
            name
            for name, run in checkouts.regressions(
                runs, round_.baseline
            ).items()
            if not run["failures"]
        ]
        services = list(
            dict.fromkeys(name.removesuffix(" lint") for name in unnamed)
        )
        if not services:
            return None
        for service in services:
            self.clones.switch(service, round_.bases[service])
        try:
            before = self._run_suites(services)
        finally:
            for service in services:
                self.clones.switch(service, round_.ctx.ticket.branch_name)
        down = {
            name: runs[name] for name in unnamed if not before[name]["passed"]
        }
        if not down:
            return None
        return (
            "checks fail naming no failure on the ticket's base commit too, so"
            " they cannot run here (e.g. Docker stopped). Fix that, then take"
            f" the ticket off hold:\n\n{checkouts.report(down)}"
        )

    def _checks_fail(
        self,
        ctx: base_stage.TicketContext,
        runner: base_runner.AgentRunner,
        runs: dict[str, dict],
        baseline: dict[str, dict],
        reproduce: bool,
    ) -> str | None:
        """Returns why the change fails its checks, or None."""
        # Failures already there before the change are not the change's.
        broken = checkouts.regressions(runs, baseline)
        if broken:
            return f"test suites failed:\n\n{checkouts.report(broken)}"
        if not reproduce:
            return None
        still = self._reproduction_fails(ctx, runner)
        if still is not None:
            return f"the bug's reproduction still fails:\n\n{still}"
        return None

    def _reproduction_fails(
        self, ctx: base_stage.TicketContext, runner: base_runner.AgentRunner
    ) -> str | None:
        """Returns the bug's reproduction output if it still fails, else None.

        RCA's reproduction may be outside the suites (e.g. an integration
        test), so passing them does not prove the bug is fixed.
        """
        path = ctx.scratch_dir / "rca.json"
        if not path.exists():
            return None
        found = json.loads(path.read_text(encoding="utf-8"))
        if not found["reproduced"]:
            return None
        output = rca.reproduce(runner, self.clones, found)
        return None if output.startswith("exit 0") else output[-4000:]
