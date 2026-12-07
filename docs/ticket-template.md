# Ticket template

Write the Linear ticket description in these sections. The title is the Linear
title, and the type is one label: `Bug`, `Feature` or `Improvement`. The Spec
stage turns the description into `spec.json` (`validation/ticket-schema.json`)
and renders it as `spec.md` in these sections for review;
when something is missing or unclear, it asks in a comment and waits. Reply
in a comment; the pipeline picks the reply up on its next poll.

```markdown
## Summary
One or two sentences: what should change and why.

## Acceptance criteria
- Observable, testable outcome
- Another outcome

## In scope
- What this ticket changes (feature, endpoint, screen, module)

## Out of scope
- What it must not touch (optional; leave the heading with "None")

## Technical notes
Constraints, pointers to code or APIs, links (optional).

## Reproduction
Bugs only.
1. Step
2. Step

Expected: what should happen
Actual: what happens instead
```
