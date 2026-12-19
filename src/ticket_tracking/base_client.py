"""Interface every issue tracker client implements."""

from src.ticket_tracking import schema


class IssueTrackerClient:
    """Reads and writes tickets in an issue tracker."""

    def get_assigned_tickets(self) -> list[schema.Ticket]:
        """Returns the user's Todo and in-flight tickets not on hold."""
        raise NotImplementedError

    def get_ticket_by_id(self, issue_id: str) -> schema.Ticket | None:
        """Returns the ticket, or None if it does not exist."""
        raise NotImplementedError

    def update_ticket_status(
        self,
        issue_id: str,
        status: schema.TicketStatus | str,
    ) -> schema.Ticket:
        """Moves the ticket to `status` and returns it."""
        raise NotImplementedError

    def comment_on_ticket(self, issue_id: str, body: str) -> dict:
        """Posts a comment on the ticket and returns it."""
        raise NotImplementedError

    def create_issue(
        self,
        title: str,
        description: str,
        team_id: str | None = None,
        state_id: str | None = None,
    ) -> schema.Ticket:
        """Creates a ticket and returns it."""
        raise NotImplementedError

    def attach_document(
        self,
        issue_id: str,
        title: str,
        url: str,
    ) -> dict:
        """Attaches a link to the ticket and returns the attachment."""
        raise NotImplementedError

    def publish_document(
        self,
        issue_id: str,
        title: str,
        content: str,
        document_id: str | None = None,
    ) -> schema.Document:
        """Creates a Markdown document on the ticket, or updates one in place.

        Args:
            issue_id: The ticket the document belongs to.
            title: The document's title.
            content: Its body, as Markdown.
            document_id: The document to update; None creates a new one.
        """
        raise NotImplementedError

    def set_stage(self, issue_id: str, stage: schema.Stage) -> None:
        """Sets the ticket's pipeline stage, replacing any previous one."""
        raise NotImplementedError

    def put_on_hold(self, issue_id: str) -> None:
        """Hides the ticket from the poller until a human releases it."""
        raise NotImplementedError

    def get_comments(self, issue_id: str) -> list[schema.Comment]:
        """Returns the ticket's comments, oldest first."""
        raise NotImplementedError

    def get_background(self, issue_id: str) -> list[schema.Background]:
        """Returns the ticket's parent, its documents and its project's."""
        raise NotImplementedError

    def ask(self, issue_id: str, body: str) -> None:
        """Posts questions on the ticket and marks it as awaiting a reply."""
        raise NotImplementedError

    def clear_awaiting_reply(self, issue_id: str) -> None:
        """Marks the ticket as no longer awaiting a reply."""
        raise NotImplementedError
