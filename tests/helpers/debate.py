"""Independent debate output contracts shared by both test tiers."""

import json

HEADINGS = {
    "propose": ["## Proposal", "## Why this works", "## Risks and unknowns"],
    "critique": ["## Critique", "## Revised position"],
    "judge": ["## Answer", "## Why this over the alternatives", "## Dissent", "## Critique effect"],
}


def headings(phase: str, role: str) -> list[str]:
    """Return the mandatory headings from the design, independently of production constants."""
    result = HEADINGS[phase].copy()
    if role == "researcher" and phase in ("propose", "judge"):
        result.append("## Sources")
    if role == "architect" and phase == "judge":
        result.append("## Claims to verify against the code")
    return result


def answer(phase: str, role: str = "architect", labels: str = "ABCD") -> str:
    """Return a complete Unicode answer covering the supplied critic target labels."""
    return (
        "\n\n".join(
            heading
            + "\n"
            + (
                "\n".join(f"### Seat {label}\nEvidence café" for label in labels)
                if heading == "## Critique"
                else "Evidence café"
            )
            for heading in headings(phase, role)
        )
        + "\n"
    )


def agy_events(text: str, *, denied: bool = False, result: bool = True) -> str:
    """Build a transcript with interim chatter, final chunks and another conversation."""
    events: list[dict[str, object]] = [
        {"event": "init", "init": {"model": "gemini-4-neon-high"}}
    ]
    for conversation, index, delta in (
        ("main", 0, "Interim chatter"),
        ("main", 2, text[:5]),
        ("other", 99, "Unrelated response"),
        ("main", 2, text[5:]),
    ):
        events.append(
            {
                "event": "step_update",
                "step_update": {
                    "conversation_id": conversation,
                    "step_index": index,
                    "step_type": "agent_response",
                    "text_delta": delta,
                },
            }
        )
    if result:
        events.append(
            {
                "event": "result",
                "result": {
                    "conversation_id": "main",
                    "status": "SUCCESS",
                    "denied_actions": ["write_file"] if denied else [],
                    "response": "Interim chatter plus final text must not be used",
                },
            }
        )
    return "stderr chatter\n" + "\n".join(json.dumps(event) for event in events) + "\n"
