from unittest import mock

import pytest

from src.ticket_tracking import linear
from src.ticket_tracking import schema


def make_client(*responses):
    client = object.__new__(linear.LinearAPIClient)
    client.team_id = "team-1"
    client.user_id = "user-1"
    execute = mock.Mock(side_effect=responses)
    client.client = mock.Mock(execute=execute)
    return client, execute


def test_update_ticket_status_resolves_state_name_to_id():
    client, execute = make_client(
        {
            "team": {
                "states": {"nodes": [{"id": "state-1", "name": "In Progress"}]}
            }
        },
        {
            "issueUpdate": {
                "success": True,
                "issue": {
                    "id": "issue-1",
                    "title": "Title",
                    "description": "Description",
                    "state": {"id": "state-1", "name": "In Progress"},
                    "labels": {"nodes": []},
                    "identifier": "PUR-7",
                    "branchName": "yasir/pur-7-title",
                },
            }
        },
    )

    ticket = client.update_ticket_status(
        "issue-1", schema.TicketStatus.IN_PROGRESS
    )

    assert ticket.id == "issue-1"
    assert ticket.state == schema.TicketStatus.IN_PROGRESS
    assert execute.call_args.kwargs["variable_values"]["input"] == {
        "stateId": "state-1"
    }


def test_update_ticket_status_rejects_unknown_state():
    client, execute = make_client({"team": {"states": {"nodes": []}}})

    with pytest.raises(ValueError, match="Unknown Linear workflow state"):
        client.update_ticket_status("issue-1", "Unknown")

    assert execute.call_count == 1


def test_create_issue_uses_configured_team_and_returns_ticket():
    client, execute = make_client(
        {
            "issueCreate": {
                "success": True,
                "issue": {
                    "id": "issue-1",
                    "title": "Title",
                    "description": "Description",
                    "state": {"id": "state-1", "name": "Todo"},
                    "labels": {"nodes": []},
                    "identifier": "PUR-7",
                    "branchName": "yasir/pur-7-title",
                },
            }
        }
    )

    ticket = client.create_issue("Title", "Description")

    assert ticket.id == "issue-1"
    assert execute.call_args.kwargs["variable_values"]["input"] == {
        "title": "Title",
        "description": "Description",
        "teamId": "team-1",
    }


def test_comment_and_document_attachment_return_created_resources():
    client, execute = make_client(
        {
            "commentCreate": {
                "success": True,
                "comment": {"id": "comment-1", "body": "Hi"},
            }
        },
        {
            "attachmentCreate": {
                "success": True,
                "attachment": {"id": "attachment-1"},
            }
        },
    )

    comment = client.comment_on_ticket("issue-1", "Hi")
    attachment = client.attach_document(
        "issue-1", "Design", "https://example.com/design"
    )

    assert comment["id"] == "comment-1"
    assert attachment["id"] == "attachment-1"


DOCUMENT = {"success": True, "document": {"id": "doc-1", "url": "https://d"}}


def test_publish_document_creates_one_on_the_issue():
    client, execute = make_client({"documentCreate": DOCUMENT})

    document = client.publish_document("issue-1", "Design", "# Spec")

    assert document == schema.Document("doc-1", "https://d")
    assert execute.call_args.kwargs["variable_values"] == {
        "input": {"issueId": "issue-1", "title": "Design", "content": "# Spec"}
    }


def test_publish_document_with_an_id_updates_it():
    client, execute = make_client({"documentUpdate": DOCUMENT})

    client.publish_document("issue-1", "Design", "# Spec v2", "doc-1")

    assert execute.call_args.kwargs["variable_values"] == {
        "id": "doc-1",
        "input": {"title": "Design", "content": "# Spec v2"},
    }


def test_failed_publish_raises():
    client, _ = make_client({"documentCreate": {"success": False}})

    with pytest.raises(RuntimeError, match="documentCreate failed"):
        client.publish_document("issue-1", "Design", "# Spec")


ISSUE = {
    "id": "issue-1",
    "title": "Title",
    "description": None,
    "state": {"id": "state-1", "name": "Todo"},
    "labels": {"nodes": []},
    "identifier": "PUR-7",
    "branchName": "yasir/pur-7-title",
}


def test_get_assigned_tickets_filters_by_assignee_and_parses_status():
    client, execute = make_client({"issues": {"nodes": [ISSUE]}})

    tickets = client.get_assigned_tickets()

    assert tickets == [
        schema.Ticket(
            "issue-1",
            "Title",
            None,
            schema.TicketStatus.TODO,
            identifier="PUR-7",
            branch_name="yasir/pur-7-title",
        )
    ]
    assert execute.call_args.kwargs["variable_values"] == {
        "assigneeId": "user-1"
    }


def test_get_assigned_tickets_takes_only_ai_dev_tickets():
    client, execute = make_client({"issues": {"nodes": []}})

    client.get_assigned_tickets()

    query = execute.call_args.args[0].payload["query"]
    assert 'some: {name: {eq: "Anton"}}' in query


def test_request_failure_raises_instead_of_returning_empty():
    client, execute = make_client(Exception("boom"))

    with pytest.raises(RuntimeError, match="Linear API request failed: boom"):
        client.get_assigned_tickets()


def test_get_ticket_by_id_returns_none_when_missing():
    client, execute = make_client({"issue": None})

    assert client.get_ticket_by_id("issue-1") is None


def test_unknown_linear_status_is_rejected():
    client, execute = make_client(
        {"issue": {**ISSUE, "state": {"id": "s", "name": "Blocked"}}}
    )

    with pytest.raises(ValueError):
        client.get_ticket_by_id("issue-1")


def labels(*names_and_groups):
    return {
        "issue": {
            "labels": {
                "nodes": [
                    {
                        "id": f"{name}-id",
                        "name": name,
                        "parent": group and {"name": group},
                    }
                    for name, group in names_and_groups
                ]
            }
        }
    }


def test_set_stage_replaces_the_previous_stage_label():
    client, execute = make_client(
        {"issueLabels": {"nodes": [{"id": "review-id"}]}},
        labels(("backend", "Domain"), ("code", "Stage")),
        {"issueUpdate": {"success": True, "issue": {"id": "issue-1"}}},
    )

    client.set_stage("issue-1", schema.Stage.REVIEW)

    assert execute.call_args.kwargs["variable_values"] == {
        "issueId": "issue-1",
        "input": {
            "addedLabelIds": ["review-id"],
            "removedLabelIds": ["code-id"],
        },
    }


def test_set_stage_rejects_a_missing_label():
    client, execute = make_client({"issueLabels": {"nodes": []}})

    with pytest.raises(ValueError, match="no Stage label: review"):
        client.set_stage("issue-1", schema.Stage.REVIEW)

    assert execute.call_count == 1


def test_set_stage_to_the_current_stage_removes_nothing():
    client, execute = make_client(
        {"issueLabels": {"nodes": [{"id": "code-id"}]}},
        labels(("code", "Stage")),
        {"issueUpdate": {"success": True, "issue": {"id": "issue-1"}}},
    )

    client.set_stage("issue-1", schema.Stage.CODE)

    assert execute.call_args.kwargs["variable_values"]["input"] == {
        "addedLabelIds": ["code-id"],
        "removedLabelIds": [],
    }


def stage_issue(*names_and_groups):
    return {**ISSUE, "labels": labels(*names_and_groups)["issue"]["labels"]}


def test_tickets_carry_their_stage_label():
    client, _ = make_client(
        {
            "issues": {
                "nodes": [stage_issue(("backend", "Domain"), ("code", "Stage"))]
            }
        }
    )

    (ticket,) = client.get_assigned_tickets()

    assert ticket.stage == schema.Stage.CODE


def test_ticket_without_a_stage_label_has_no_stage():
    client, _ = make_client({"issue": ISSUE})

    ticket = client.get_ticket_by_id("issue-1")

    assert ticket is not None
    assert ticket.stage is None


def test_unknown_stage_label_is_ignored():
    client, _ = make_client(
        {"issue": stage_issue(("Design", "Stage"), ("code", "Stage"))}
    )

    ticket = client.get_ticket_by_id("issue-1")

    assert ticket is not None
    assert ticket.stage == schema.Stage.CODE


def label(name, group=None):
    return {
        "id": f"{name}-id",
        "name": name,
        "parent": group and {"name": group},
    }


def test_ticket_type_comes_from_its_type_label():
    issue = {**ISSUE, "labels": {"nodes": [label("Backend"), label("Bug")]}}
    client, _ = make_client({"issue": issue})

    ticket = client.get_ticket_by_id("issue-1")

    assert ticket is not None
    assert ticket.type == schema.TicketType.BUG


def test_ticket_without_a_type_label_has_no_type():
    client, _ = make_client({"issue": ISSUE})

    ticket = client.get_ticket_by_id("issue-1")

    assert ticket is not None
    assert ticket.type is None


def test_ticket_with_two_type_labels_has_no_type():
    issue = {**ISSUE, "labels": {"nodes": [label("Bug"), label("Feature")]}}
    client, _ = make_client({"issue": issue})

    ticket = client.get_ticket_by_id("issue-1")

    assert ticket is not None
    assert ticket.type is None


UPDATED = {"issueUpdate": {"success": True, "issue": {"id": "issue-1"}}}


def test_put_on_hold_adds_the_on_hold_label():
    client, execute = make_client(
        {"issueLabels": {"nodes": [{"id": "on-hold-id"}]}}, UPDATED
    )

    client.put_on_hold("issue-1")

    assert execute.call_args.kwargs["variable_values"] == {
        "issueId": "issue-1",
        "input": {"addedLabelIds": ["on-hold-id"]},
    }


def test_put_on_hold_rejects_a_missing_label():
    client, execute = make_client({"issueLabels": {"nodes": []}})

    with pytest.raises(ValueError, match="no on-hold label"):
        client.put_on_hold("issue-1")

    assert execute.call_count == 1


def comment(body, created_at, comment_id=""):
    return {"id": comment_id, "body": body, "createdAt": created_at}


def test_ticket_has_identifier_and_branch_name():
    client, _ = make_client({"issue": ISSUE})

    ticket = client.get_ticket_by_id("issue-1")

    assert ticket is not None
    assert ticket.identifier == "PUR-7"
    assert ticket.branch_name == "yasir/pur-7-title"


def test_comments_carry_their_ids():
    client, _ = make_client(
        {
            "issue": {
                "comments": {
                    "nodes": [
                        comment("Anton: hi", "2026-11-20T10:00:00Z", "c1"),
                        comment("ok", "2026-11-20T10:05:00Z", "c2"),
                    ]
                }
            }
        }
    )

    comments = client.get_comments("issue-1")

    assert [c.id for c in comments] == ["c1", "c2"]
    assert [c.by_pipeline for c in comments] == [True, False]


def test_get_comments_are_oldest_first_and_known_by_the_prefix():
    # Same account for both: only the prefix marks the pipeline's comment.
    client, _ = make_client(
        {
            "issue": {
                "comments": {
                    "nodes": [
                        comment("answer", "2026-11-20T10:05:00Z"),
                        comment("Anton: question", "2026-11-20T10:00:00Z"),
                    ]
                }
            }
        }
    )

    comments = client.get_comments("issue-1")

    assert comments == [
        schema.Comment("question", by_pipeline=True),
        schema.Comment("answer", by_pipeline=False),
    ]


def test_comments_with_the_old_footer_are_still_the_pipelines():
    client, _ = make_client(
        {
            "issue": {
                "comments": {
                    "nodes": [comment("question\n\n- Jarvis", "2026-11-20")]
                }
            }
        }
    )

    assert client.get_comments("issue-1") == [
        schema.Comment("question", by_pipeline=True)
    ]


def test_comments_with_the_old_prefix_are_still_the_pipelines():
    client, _ = make_client(
        {
            "issue": {
                "comments": {
                    "nodes": [comment("ai-bot: question", "2026-11-20")]
                }
            }
        }
    )

    assert client.get_comments("issue-1") == [
        schema.Comment("question", by_pipeline=True)
    ]


def test_comments_start_with_the_prefix():
    client, execute = make_client(
        {"commentCreate": {"success": True, "comment": {"id": "c-1"}}}
    )

    client.comment_on_ticket("issue-1", "Hi")

    body = execute.call_args.kwargs["variable_values"]["input"]["body"]
    assert body == "Anton: Hi"


def test_ask_posts_the_comment_then_adds_awaiting_reply():
    client, execute = make_client(
        {"issueLabels": {"nodes": [{"id": "awaiting-id"}]}},
        {"commentCreate": {"success": True, "comment": {"id": "c-1"}}},
        UPDATED,
    )

    client.ask("issue-1", "1. Which endpoint?")

    calls = [call.kwargs["variable_values"] for call in execute.call_args_list]
    assert calls[1]["input"] == {
        "issueId": "issue-1",
        "body": "Anton: 1. Which endpoint?",
    }
    assert calls[2]["input"] == {"addedLabelIds": ["awaiting-id"]}


def test_ask_without_the_label_posts_nothing():
    client, execute = make_client({"issueLabels": {"nodes": []}})

    with pytest.raises(ValueError, match="no awaiting-reply label"):
        client.ask("issue-1", "1. Which endpoint?")

    assert execute.call_count == 1


def test_clear_awaiting_reply_removes_the_label():
    client, execute = make_client(
        {"issueLabels": {"nodes": [{"id": "awaiting-id"}]}}, UPDATED
    )

    client.clear_awaiting_reply("issue-1")

    assert execute.call_args.kwargs["variable_values"] == {
        "issueId": "issue-1",
        "input": {"removedLabelIds": ["awaiting-id"]},
    }


def test_tickets_carry_their_awaiting_reply_label():
    issue = {**ISSUE, "labels": {"nodes": [label("awaiting-reply")]}}
    client, _ = make_client({"issue": issue}, {"issue": ISSUE})

    assert client.get_ticket_by_id("issue-1").awaiting_reply is True
    assert client.get_ticket_by_id("issue-1").awaiting_reply is False


def test_background_is_the_parent_then_the_issue_and_project_documents():
    client, execute = make_client(
        {
            "issue": {
                "parent": {
                    "identifier": "PUR-1008",
                    "title": "Silver adapters",
                    "description": "Keys only through the helper.",
                },
                "documents": {"nodes": [{"title": "Spec", "content": "S"}]},
                "project": {
                    "documents": {
                        "nodes": [{"title": "Design 3", "content": None}]
                    }
                },
            }
        }
    )

    background = client.get_background("PUR-1013")

    assert background == [
        schema.Background(
            "Parent PUR-1008: Silver adapters", "Keys only through the helper."
        ),
        schema.Background("Spec", "S"),
        schema.Background("Design 3", ""),
    ]
    assert execute.call_args.kwargs["variable_values"] == {
        "issueId": "PUR-1013"
    }


def test_issue_without_parent_or_project_has_only_its_documents():
    client, _ = make_client(
        {
            "issue": {
                "parent": None,
                "documents": {"nodes": []},
                "project": None,
            }
        }
    )

    assert client.get_background("PUR-1") == []


def test_a_comment_already_marked_as_the_pipelines_is_marked_once():
    client, execute = make_client(
        {"commentCreate": {"success": True, "comment": {"id": "c1"}}}
    )

    client.comment_on_ticket("issue-1", "Anton: Thanks, approval noted.")

    body = execute.call_args.kwargs["variable_values"]["input"]["body"]
    assert body == "Anton: Thanks, approval noted."
