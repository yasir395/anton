"""Linear implementation of the issue tracker client."""

import gql
from gql.transport import requests

from src.ticket_tracking import base_client
from src.ticket_tracking import schema

_STAGE_GROUP = "Stage"
_ON_HOLD = "on-hold"
_AWAITING_REPLY = "awaiting-reply"
# shortcut: the pipeline shares a Linear account with its maintainer, so its
# comments are recognised by this prefix, not their author; match on the
# author's user ID once the pipeline has its own account.
PIPELINE_PREFIX = "Anton: "
# shortcut: comments from before the prefix end in this footer; drop it once
# no ticket in flight has one.
_OLD_FOOTER = "\n\n- Jarvis"
# shortcut: the prefix before the rename; drop it with the footer.
_OLD_PREFIX = "ai-bot: "

_TICKET_FIELDS = """
    fragment TicketFields on Issue {
        id
        identifier
        branchName
        title
        description
        state {
            id
            name
        }
        labels {
            nodes {
                id
                name
                parent {
                    name
                }
            }
        }
    }
"""


class LinearAPIClient(base_client.IssueTrackerClient):
    """Talks to Linear's GraphQL API."""

    def __init__(self, config: dict[str, str]) -> None:
        self.base_url = config.get("LINEAR_BASE_URL", "")
        self.api_key = config.get("LINEAR_API_KEY", "")
        self.user_id = config.get("LINEAR_USER_ID", "")
        self.team_id = config.get("LINEAR_TEAM_ID", "")
        self.client = self.get_client()

    def get_client(self) -> gql.Client:
        """Returns a gql client for the Linear API."""
        return gql.Client(
            transport=self.initialize_transport_layer(),
            fetch_schema_from_transport=True,
        )

    def initialize_transport_layer(self) -> requests.RequestsHTTPTransport:
        """Returns the authenticated HTTP transport."""
        return requests.RequestsHTTPTransport(
            url=self.base_url,
            headers={
                "Content-Type": "application/json",
                "Authorization": self.api_key,
            },
            use_json=True,
        )

    def _execute(self, query: str, variables: dict | None = None) -> dict:
        try:
            data = self.client.execute(
                gql.gql(query), variable_values=variables
            )
        except Exception as exc:
            raise RuntimeError(f"Linear API request failed: {exc}") from exc
        if not isinstance(data, dict):
            raise RuntimeError("Linear API returned an invalid response")
        return data

    def _mutation_payload(
        self, data: dict, mutation: str, payload: str
    ) -> dict:
        result = data.get(mutation)
        if not isinstance(result, dict) or not result.get("success"):
            raise RuntimeError(f"Linear mutation {mutation} failed: {result}")
        entity = result.get(payload)
        if not isinstance(entity, dict):
            raise RuntimeError(
                f"Linear mutation {mutation} returned no {payload}"
            )
        return entity

    def get_assigned_tickets(
        self, user_id: str | None = None
    ) -> list[schema.Ticket]:
        """Returns unblocked Todo and in-flight tickets, top priority first.

        Only tickets labelled Anton are the pipeline's: the account is
        shared with a person, whose other tickets it must leave alone.
        """
        query = (
            """
            query AssignedIssues($assigneeId: ID!) {
                issues(
                    filter: {
                        assignee: { id: { eq: $assigneeId } },
                        state: {
                            name: {
                                in: [
                                    "Todo",
                                    "In Progress",
                                    "In Review",
                                    "In Testing"
                                ]
                            }
                        },
                        hasBlockedByRelations: { eq: false },
                        labels: {
                            some: { name: { eq: "Anton" } },
                            every: { name: { neq: "on-hold" } }
                        }
                    },
                    sort: [{ priority: { order: Descending } }]
                ) {
                    nodes {
                        ...TicketFields
                    }
                }
            }
        """
            + _TICKET_FIELDS
        )
        data = self._execute(query, {"assigneeId": user_id or self.user_id})
        return [self._to_ticket(issue) for issue in data["issues"]["nodes"]]

    def get_ticket_by_id(self, issue_id: str) -> schema.Ticket | None:
        """Returns the ticket, or None if it does not exist."""
        query = (
            """
            query Issue($issueId: String!) {
                issue(id: $issueId) {
                    ...TicketFields
                }
            }
        """
            + _TICKET_FIELDS
        )
        issue = self._execute(query, {"issueId": issue_id}).get("issue")
        return self._to_ticket(issue) if issue is not None else None

    def get_ticket_states(self, team_id: str | None = None) -> list[dict]:
        """Returns the team's workflow states (id, name, type)."""
        team_id = team_id or self.team_id
        if not team_id:
            raise ValueError(
                "A Linear team ID is required to fetch ticket states"
            )
        query = """
            query TeamWorkflowStates($teamId: String!) {
                team(id: $teamId) {
                    states {
                        nodes {
                            id
                            name
                            type
                        }
                    }
                }
            }
        """
        team = self._execute(query, {"teamId": team_id}).get("team")
        if team is None:
            raise RuntimeError(f"Linear team not found: {team_id}")
        states = team.get("states")
        if not isinstance(states, dict) or not isinstance(
            states.get("nodes"), list
        ):
            raise RuntimeError(
                f"Linear team returned invalid workflow states: {team_id}"
            )
        return states["nodes"]

    def update_ticket_status(
        self,
        issue_id: str,
        status: schema.TicketStatus | str,
    ) -> schema.Ticket:
        """Moves the ticket to `status` (a state name or ID) and returns it."""
        status_name = (
            status.value if isinstance(status, schema.TicketStatus) else status
        )
        state = next(
            (
                state
                for state in self.get_ticket_states()
                if state.get("id") == status_name
                or state.get("name") == status_name
            ),
            None,
        )
        if state is None:
            raise ValueError(f"Unknown Linear workflow state: {status_name}")
        query = (
            """
            mutation UpdateIssueStatus(
                $issueId: String!, $input: IssueUpdateInput!
            ) {
                issueUpdate(id: $issueId, input: $input) {
                    success
                    issue {
                        ...TicketFields
                    }
                }
            }
        """
            + _TICKET_FIELDS
        )
        data = self._execute(
            query,
            {
                "issueId": issue_id,
                "input": {"stateId": state["id"]},
            },
        )
        issue = self._mutation_payload(data, "issueUpdate", "issue")
        return self._to_ticket(issue)

    def comment_on_ticket(self, issue_id: str, body: str) -> dict:
        """Posts a comment, marked as the pipeline's, and returns it."""
        query = """
            mutation CreateComment($input: CommentCreateInput!) {
                commentCreate(input: $input) {
                    success
                    comment {
                        id
                        body
                    }
                }
            }
        """
        data = self._execute(
            query,
            {
                "input": {
                    "issueId": issue_id,
                    # An agent's text may already open with the prefix.
                    "body": PIPELINE_PREFIX
                    + body.removeprefix(PIPELINE_PREFIX),
                }
            },
        )
        return self._mutation_payload(data, "commentCreate", "comment")

    def create_issue(
        self,
        title: str,
        description: str,
        team_id: str | None = None,
        state_id: str | None = None,
    ) -> schema.Ticket:
        """Creates a ticket in `team_id` (default: configured team)."""
        team_id = team_id or self.team_id
        if not team_id:
            raise ValueError("A Linear team ID is required to create an issue")
        issue_input = {
            "title": title,
            "description": description,
            "teamId": team_id,
        }
        if state_id is not None:
            issue_input["stateId"] = state_id
        query = (
            """
            mutation CreateIssue($input: IssueCreateInput!) {
                issueCreate(input: $input) {
                    success
                    issue {
                        ...TicketFields
                    }
                }
            }
        """
            + _TICKET_FIELDS
        )
        data = self._execute(query, {"input": issue_input})
        issue = self._mutation_payload(data, "issueCreate", "issue")
        return self._to_ticket(issue)

    def attach_document(
        self,
        issue_id: str,
        title: str,
        url: str,
    ) -> dict:
        """Attaches a link to the ticket and returns the attachment."""
        query = """
            mutation CreateIssueAttachment($input: AttachmentCreateInput!) {
                attachmentCreate(input: $input) {
                    success
                    attachment {
                        id
                        title
                        url
                    }
                }
            }
        """
        data = self._execute(
            query,
            {"input": {"issueId": issue_id, "title": title, "url": url}},
        )
        return self._mutation_payload(data, "attachmentCreate", "attachment")

    def publish_document(
        self,
        issue_id: str,
        title: str,
        content: str,
        document_id: str | None = None,
    ) -> schema.Document:
        """Creates a Linear Document on the ticket, or updates it in place."""
        if document_id is None:
            query = """
                mutation CreateDocument($input: DocumentCreateInput!) {
                    documentCreate(input: $input) {
                        success
                        document {
                            id
                            url
                        }
                    }
                }
            """
            variables = {
                "input": {
                    "issueId": issue_id,
                    "title": title,
                    "content": content,
                }
            }
            mutation = "documentCreate"
        else:
            query = """
                mutation UpdateDocument(
                    $id: String!, $input: DocumentUpdateInput!
                ) {
                    documentUpdate(id: $id, input: $input) {
                        success
                        document {
                            id
                            url
                        }
                    }
                }
            """
            variables = {
                "id": document_id,
                "input": {"title": title, "content": content},
            }
            mutation = "documentUpdate"
        document = self._mutation_payload(
            self._execute(query, variables), mutation, "document"
        )
        return schema.Document(id=document["id"], url=document["url"])

    def _issue_stage_labels(self, issue_id: str) -> list[dict]:
        query = """
            query IssueLabels($issueId: String!) {
                issue(id: $issueId) {
                    labels {
                        nodes {
                            id
                            name
                            parent {
                                name
                            }
                        }
                    }
                }
            }
        """
        return self._stage_labels(
            self._execute(query, {"issueId": issue_id})["issue"]
        )

    def set_stage(self, issue_id: str, stage: schema.Stage) -> None:
        """Sets the ticket's pipeline stage, replacing any previous one.

        Raises:
            ValueError: The team has no `stage` label in the Stage group.
        """
        label_query = """
            query StageLabel($teamId: ID!, $name: String!) {
                issueLabels(
                    filter: {
                        team: { id: { eq: $teamId } },
                        parent: { name: { eq: "Stage" } },
                        name: { eq: $name }
                    }
                ) {
                    nodes {
                        id
                    }
                }
            }
        """
        labels = self._execute(
            label_query, {"teamId": self.team_id, "name": stage}
        )["issueLabels"]["nodes"]
        if not labels:
            raise ValueError(f"Linear has no {_STAGE_GROUP} label: {stage}")
        query = """
            mutation SetIssueStage(
                $issueId: String!, $input: IssueUpdateInput!
            ) {
                issueUpdate(id: $issueId, input: $input) {
                    success
                    issue {
                        id
                    }
                }
            }
        """
        data = self._execute(
            query,
            {
                "issueId": issue_id,
                "input": {
                    "addedLabelIds": [labels[0]["id"]],
                    "removedLabelIds": [
                        label["id"]
                        for label in self._issue_stage_labels(issue_id)
                        if label["id"] != labels[0]["id"]
                    ],
                },
            },
        )
        self._mutation_payload(data, "issueUpdate", "issue")

    def put_on_hold(self, issue_id: str) -> None:
        """Adds the on-hold label, which the poller's query excludes.

        Raises:
            ValueError: The team has no on-hold label.
        """
        self._update_labels(
            issue_id, {"addedLabelIds": [self._label_id(_ON_HOLD)]}
        )

    def get_comments(self, issue_id: str) -> list[schema.Comment]:
        """Returns the ticket's comments, oldest first."""
        query = """
            query IssueComments($issueId: String!) {
                issue(id: $issueId) {
                    comments(first: 250) {
                        nodes {
                            id
                            body
                            createdAt
                        }
                    }
                }
            }
        """
        nodes = self._execute(query, {"issueId": issue_id})["issue"][
            "comments"
        ]["nodes"]
        return [
            self._to_comment(node)
            for node in sorted(nodes, key=lambda node: node["createdAt"])
        ]

    def get_background(self, issue_id: str) -> list[schema.Background]:
        """Returns the parent issue, the issue's documents and its project's."""
        query = """
            query IssueBackground($issueId: String!) {
                issue(id: $issueId) {
                    parent {
                        identifier
                        title
                        description
                    }
                    documents {
                        nodes {
                            title
                            content
                        }
                    }
                    project {
                        documents {
                            nodes {
                                title
                                content
                            }
                        }
                    }
                }
            }
        """
        issue = self._execute(query, {"issueId": issue_id})["issue"]
        parent = issue["parent"]
        found = (
            [
                schema.Background(
                    f"Parent {parent['identifier']}: {parent['title']}",
                    parent["description"] or "",
                )
            ]
            if parent
            else []
        )
        documents = issue["documents"]["nodes"]
        if issue["project"]:
            documents += issue["project"]["documents"]["nodes"]
        return found + [
            schema.Background(document["title"], document["content"] or "")
            for document in documents
        ]

    def ask(self, issue_id: str, body: str) -> None:
        """Posts `body` and adds the awaiting-reply label.

        Raises:
            ValueError: The team has no awaiting-reply label.
        """
        label_id = self._label_id(_AWAITING_REPLY)
        self.comment_on_ticket(issue_id, body)
        self._update_labels(issue_id, {"addedLabelIds": [label_id]})

    def clear_awaiting_reply(self, issue_id: str) -> None:
        """Removes the awaiting-reply label.

        Raises:
            ValueError: The team has no awaiting-reply label.
        """
        self._update_labels(
            issue_id, {"removedLabelIds": [self._label_id(_AWAITING_REPLY)]}
        )

    def _label_id(self, name: str) -> str:
        label_query = """
            query TeamLabel($teamId: ID!, $name: String!) {
                issueLabels(
                    filter: {
                        team: { id: { eq: $teamId } },
                        name: { eq: $name }
                    }
                ) {
                    nodes {
                        id
                    }
                }
            }
        """
        labels = self._execute(
            label_query, {"teamId": self.team_id, "name": name}
        )["issueLabels"]["nodes"]
        if not labels:
            raise ValueError(f"Linear has no {name} label")
        return labels[0]["id"]

    def _update_labels(self, issue_id: str, labels: dict) -> None:
        query = """
            mutation UpdateIssueLabels(
                $issueId: String!, $input: IssueUpdateInput!
            ) {
                issueUpdate(id: $issueId, input: $input) {
                    success
                    issue {
                        id
                    }
                }
            }
        """
        data = self._execute(query, {"issueId": issue_id, "input": labels})
        self._mutation_payload(data, "issueUpdate", "issue")

    def _stage_labels(self, issue: dict) -> list[dict]:
        return [
            label
            for label in issue["labels"]["nodes"]
            if label["parent"] and label["parent"]["name"] == _STAGE_GROUP
        ]

    def _ticket_type(self, issue: dict) -> schema.TicketType | None:
        # Humans set these labels; for a missing or ambiguous type the Spec
        # stage asks instead of the poll crashing.
        types = [
            label["name"]
            for label in issue["labels"]["nodes"]
            if label["name"] in schema.TicketType
        ]
        return schema.TicketType(types[0]) if len(types) == 1 else None

    def _to_comment(self, node: dict) -> schema.Comment:
        body, comment_id = node["body"], node["id"]
        if body.startswith(PIPELINE_PREFIX):
            return schema.Comment(
                body.removeprefix(PIPELINE_PREFIX), True, comment_id
            )
        if body.startswith(_OLD_PREFIX):
            return schema.Comment(
                body.removeprefix(_OLD_PREFIX), True, comment_id
            )
        if body.endswith(_OLD_FOOTER):
            return schema.Comment(
                body.removesuffix(_OLD_FOOTER), True, comment_id
            )
        return schema.Comment(body, False, comment_id)

    def _to_ticket(self, issue: dict) -> schema.Ticket:
        # A human-made label in the group, e.g. "Design", must not fail the
        # poll.
        stage_labels = [
            label
            for label in self._stage_labels(issue)
            if label["name"] in schema.Stage
        ]
        return schema.Ticket(
            id=issue["id"],
            title=issue["title"],
            description=issue["description"],
            state=schema.TicketStatus(issue["state"]["name"]),
            type=self._ticket_type(issue),
            stage=schema.Stage(stage_labels[0]["name"])
            if stage_labels
            else None,
            awaiting_reply=any(
                label["name"] == _AWAITING_REPLY
                for label in issue["labels"]["nodes"]
            ),
            identifier=issue["identifier"],
            branch_name=issue["branchName"],
        )
