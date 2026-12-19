"""Ticket data shared across issue trackers."""

import dataclasses
import enum


class TicketStatus(enum.StrEnum):
    """Workflow statuses, valued by their Linear names."""

    TRIAGE = "Triage"
    BACKLOG = "Backlog"
    TODO = "Todo"
    IN_PROGRESS = "In Progress"
    IN_REVIEW = "In Review"
    IN_TESTING = "In Testing"
    DONE = "Done"
    CANCELLED = "Canceled"
    DUPLICATE = "Duplicate"


class Stage(enum.StrEnum):
    """Pipeline positions, valued by their Linear label names."""

    SPEC = "spec"
    DESIGN = "design"
    RCA = "rca"
    ORIENTATION = "orientation"
    CODE = "code"
    REVIEW = "review"
    KNOWLEDGE_UPDATE = "knowledge-update"
    INTEGRATION_TEST = "integration-test"
    PULL_REQUEST = "pull-request"
    MERGE = "merge"
    TEST = "test"


class TicketType(enum.StrEnum):
    """Kind of work a ticket asks for; decides which stages run."""

    BUG = "Bug"
    FEATURE = "Feature"
    IMPROVEMENT = "Improvement"


@dataclasses.dataclass
class Ticket:
    """A tracker issue as the pipeline sees it."""

    id: str
    title: str
    description: str | None
    state: TicketStatus
    type: TicketType | None = None
    stage: Stage | None = None
    awaiting_reply: bool = False
    identifier: str = ""  # e.g. PUR-7
    branch_name: str = ""  # the tracker's branch for the ticket


@dataclasses.dataclass
class Document:
    """A document published on a ticket, where people read a stage's work."""

    id: str
    url: str


@dataclasses.dataclass
class Background:
    """A text a ticket builds on: its parent ticket or a document."""

    title: str
    content: str


@dataclasses.dataclass
class Comment:
    """One comment on a ticket, oldest first in a thread."""

    body: str
    by_pipeline: bool
    id: str = ""
