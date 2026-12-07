"""Stage order, gates and failure loop-backs."""

from src.ticket_tracking import schema

# The stages in the pipeline, in order, and the agent role that runs each:
# the Architect specs, designs and plans, and finally updates the knowledge
# base; the Developer writes the tests and the code; the Reviewer reviews.
# Then the pipeline opens pull requests and waits for a person to merge
# them. The first stage is the one to run on a new ticket.
PIPELINE: list[schema.Stage] = [
    schema.Stage.DESIGN,  # Architect: spec + design
    schema.Stage.RCA,  # Architect: a bug's proven root cause (bugs only)
    schema.Stage.ORIENTATION,  # Architect: change plan
    schema.Stage.CODE,  # Developer: acceptance tests, then code
    schema.Stage.REVIEW,  # Reviewer
    schema.Stage.KNOWLEDGE_UPDATE,  # Architect
    schema.Stage.INTEGRATION_TEST,  # pipeline: the long tests, once
    schema.Stage.PULL_REQUEST,  # pipeline: push, one pull request a service
    schema.Stage.MERGE,  # a person reviews and merges them
]

# Stages only some ticket types run; every other stage runs for all.
ONLY_FOR: dict[schema.Stage, set[schema.TicketType]] = {
    schema.Stage.RCA: {schema.TicketType.BUG},
}

# How many loop-backs one run may take before it halts for a human.
MAX_LOOP_BACKS = 3

# If a stage fails, which stage to run next. Code fails when its tests do,
# and runs again with the failures.
ON_FAILURE: dict[schema.Stage, schema.Stage] = {
    schema.Stage.CODE: schema.Stage.CODE,
    schema.Stage.REVIEW: schema.Stage.CODE,
    schema.Stage.INTEGRATION_TEST: schema.Stage.CODE,
    # RCA fails without halting only when the cause lies in a service the
    # design does not name: Design reruns to add it.
    schema.Stage.RCA: schema.Stage.DESIGN,
    # GitHub reviews asking for changes while the pull requests are open.
    schema.Stage.MERGE: schema.Stage.CODE,
}

# Where a ticket restarts when a person moves it back to In Progress from
# In Review or In Testing, e.g. a pull request reviewer or a tester asking
# for changes: Code fixes it from their comments.
REWORK = schema.Stage.CODE

# Which gates review each stage's artifacts before the next stage runs;
# a disabled gate auto-passes.
GATED: dict[schema.Stage, set[str]] = {
    schema.Stage.DESIGN: {"senior_agent", "human"},
    # A wrong cause sends every later stage after the wrong fix.
    schema.Stage.RCA: {"senior_agent", "human"},
    # The change plan is where a reviewer catches "wrong module" cheaply.
    schema.Stage.ORIENTATION: {"senior_agent", "human"},
    schema.Stage.KNOWLEDGE_UPDATE: {"senior_agent", "human"},
}

# Gated stages a ticket type skips the human gate on, unless the stage
# needs a human anyway (e.g. a new service).
NO_HUMAN: dict[schema.TicketType, set[schema.Stage]] = {
    schema.TicketType.BUG: {schema.Stage.DESIGN},
}

# The Architect's stages, whose work is published as a document on the
# ticket under this title, and updated in place when the stage reruns.
PUBLISHED: dict[schema.Stage, str] = {
    schema.Stage.DESIGN: "Design",
    schema.Stage.RCA: "Root cause",
    schema.Stage.ORIENTATION: "Change plan",
    schema.Stage.KNOWLEDGE_UPDATE: "Knowledge update",
}

# Stages a human must approve even when the human gate is disabled.
# Knowledge Update is a hard gate (design rule 5): no In Testing without it.
ALWAYS_HUMAN: set[schema.Stage] = {schema.Stage.KNOWLEDGE_UPDATE}

# The ticket status each stage runs under, set before the stage starts. In
# Review means the pull requests exist and await a person's review.
STAGE_STATUS: dict[schema.Stage, schema.TicketStatus] = {
    schema.Stage.DESIGN: schema.TicketStatus.IN_PROGRESS,
    schema.Stage.RCA: schema.TicketStatus.IN_PROGRESS,
    schema.Stage.ORIENTATION: schema.TicketStatus.IN_PROGRESS,
    schema.Stage.CODE: schema.TicketStatus.IN_PROGRESS,
    schema.Stage.REVIEW: schema.TicketStatus.IN_PROGRESS,
    schema.Stage.KNOWLEDGE_UPDATE: schema.TicketStatus.IN_PROGRESS,
    schema.Stage.INTEGRATION_TEST: schema.TicketStatus.IN_PROGRESS,
    schema.Stage.PULL_REQUEST: schema.TicketStatus.IN_PROGRESS,
    schema.Stage.MERGE: schema.TicketStatus.IN_REVIEW,
}

# Other statuses a stage runs under without moving the ticket. Linear's
# GitHub automation moves it forward (pull request opened: In Review,
# merged: In Testing), and a rework from GitHub reviews keeps it there;
# Design, RCA and Orientation always move it back to In Progress.
_AFTER_PULL_REQUEST = {
    schema.TicketStatus.IN_REVIEW,
    schema.TicketStatus.IN_TESTING,
}
ALSO_RUNS_IN: dict[schema.Stage, set[schema.TicketStatus]] = {
    schema.Stage.CODE: _AFTER_PULL_REQUEST,
    schema.Stage.REVIEW: _AFTER_PULL_REQUEST,
    schema.Stage.KNOWLEDGE_UPDATE: _AFTER_PULL_REQUEST,
    schema.Stage.INTEGRATION_TEST: _AFTER_PULL_REQUEST,
    schema.Stage.PULL_REQUEST: _AFTER_PULL_REQUEST,
    schema.Stage.MERGE: {schema.TicketStatus.IN_TESTING},
}

# Where the pipeline leaves a finished ticket, once a person merged every
# pull request: a person tests it by hand and moves it to Done.
FINAL_STATUS = schema.TicketStatus.IN_TESTING


def next_stage(
    current: schema.Stage | None,
    ticket_type: schema.TicketType | None = None,
) -> schema.Stage | None:
    """Returns the stage to run after `current` succeeds.

    Args:
        current: The stage that just succeeded, or None to start.
        ticket_type: The ticket's type; stages in `ONLY_FOR` run only for
            the types listed there.

    Returns:
        The next stage, or None when the pipeline is done.
    """
    start = 0 if current is None else PIPELINE.index(current) + 1
    return next(
        (
            stage
            for stage in PIPELINE[start:]
            if stage not in ONLY_FOR or ticket_type in ONLY_FOR[stage]
        ),
        None,
    )
