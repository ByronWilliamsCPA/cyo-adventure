"""A scripted author for route-map tests: no network, no real story.

It reads the real rendered prompts and answers each stage the way a model would,
so the tests exercise the prompts, the parsing and the pipeline together. A test
overrides one stage to make it misbehave.
"""

from __future__ import annotations

import json
import re
from typing import TYPE_CHECKING, Any

from cyo_adventure.generation.concept import ConceptBrief, Protagonist, StructurePattern
from cyo_adventure.generation.usage import Completion, TokenUsage
from cyo_adventure.storybook.models import AgeBand

if TYPE_CHECKING:
    from collections.abc import Callable

_SENTENCES = (
    "You pull the rope and the cart rolls on.",
    '"Wait," says Otis, and you wait.',
    "The mud is cold and it grips your boot.",
    "You count the ducks and one is gone.",
    "A door bangs shut behind you.",
    "Rain taps on the tin roof all day.",
)

STAGES = ("plan", "plan_repair", "write", "check", "mend", "reading_level")


def skeleton_node(
    node_id: str, targets: list[str], *, words: int = 40, valence: str = ""
) -> dict[str, Any]:
    """Build one catalog-style node: a fill directive and no finished text."""
    node: dict[str, Any] = {
        "id": node_id,
        "body": f"<<FILL role=beat words={words} beats='the old story at {node_id}'>>",
        "is_ending": bool(valence),
        "choices": [
            {"id": f"c_{node_id}_{n}", "label": f"old label {n}", "target": target}
            for n, target in enumerate(targets)
        ],
    }
    if valence:
        kind = {"positive": "success", "negative": "setback"}.get(valence, "discovery")
        node["ending"] = {
            "id": f"e_{node_id}",
            "valence": valence,
            "kind": kind,
            "title": f"The old ending {node_id}",
        }
    return node


def small_skeleton(nodes: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """Build a small prototyping-tier skeleton.

    The default shape is a diamond with a side branch::

        a -> b, c;  b -> d;  c -> d, e(-);  d -> f(+), g(0)
    """
    graph = nodes or [
        skeleton_node("n_cave_mouth", ["n_river", "n_ladder"]),
        skeleton_node("n_river", ["n_hall"]),
        skeleton_node("n_ladder", ["n_hall", "n_fall"]),
        skeleton_node("n_hall", ["n_win", "n_shrug"]),
        skeleton_node("n_fall", [], valence="negative"),
        skeleton_node("n_win", [], valence="positive"),
        skeleton_node("n_shrug", [], valence="neutral"),
    ]
    return {
        "schema_version": "2.0",
        "id": "s_old",
        "version": 1,
        "title": "The Old Cave",
        "metadata": {
            "age_band": "8-11",
            "reading_level": {"target": 4.5},
            "tier": 1,
            "themes": ["mystery"],
            "estimated_minutes": 5,
            "ending_count": sum(1 for node in graph if node["is_ending"]),
            "content_flags": {"violence": "none", "scariness": "mild", "peril": "none"},
            "topology": "branch_and_bottleneck",
            "narrative_person": "third",
        },
        "variables": [],
        "start_node": graph[0]["id"],
        "nodes": graph,
    }


def prose(words: int, salt: int = 0) -> str:
    """Return about this many words of plain second-person text."""
    out: list[str] = []
    step = salt
    while len(" ".join(out).split()) < words:
        out.append(_SENTENCES[step % len(_SENTENCES)])
        step += 1
    return " ".join(out)


def request_brief(**overrides: Any) -> ConceptBrief:
    """Build a valid screened request."""
    fields: dict[str, Any] = {
        "title": "A goat on a boat",
        "premise": "A goat who runs a ferry",
        "protagonist": Protagonist(name="Zephyrine", age=9, role="deckhand"),
        "age_band": AgeBand.BAND_8_11,
        "reading_level_target": 4.5,
        "tier": 1,
        "tone": "funny",
        "themes_allowed": ["friendship"],
        "content_nogo": ["spiders"],
        "target_node_count": 20,
        "ending_count": 3,
        "structure_pattern": StructurePattern.BRANCH_AND_BOTTLENECK,
    }
    return ConceptBrief(**{**fields, **overrides})


def story_plan(rows: list[dict[str, Any]], **overrides: Any) -> dict[str, Any]:
    """Build a complete, consistent plan for a rendered map."""
    pages: dict[str, Any] = {}
    for n, row in enumerate(rows):
        page: dict[str, Any] = {
            "purpose": f"Purpose number {n} happens.",
            "people": ["C1"],
            "shows": ["F1"] if n == 0 else [],
            "needs": [] if n == 0 else ["F1"],
        }
        if row["type"] == "ending":
            page["ending_title"] = f"Finish no{n}"
        else:
            page["options"] = [
                f"Take way{n} no{m}" for m, _ in enumerate(row["options"], start=1)
            ]
        pages[row["id"]] = page
    return {
        "title": "The Goat Ferry",
        "premise": "A goat runs a ferry and loses a duck.",
        "voice": "Dry and quick.",
        "setting": "A muddy river crossing.",
        "hero": {"who": "a deckhand", "wants": "the duck back", "habit": "boasting"},
        "cast": {"C1": {"name": "Otis", "who": "a gruff goat", "wants": "quiet"}},
        "pressure": "Each trip costs a favor.",
        "shape": "A rescue that keeps going sideways.",
        "facts": {"F1": {"text": "The ferry carries ducks.", "kind": "always"}},
        "themes": ["friendship"],
        "content_flags": {"violence": "none", "scariness": "none", "peril": "mild"},
        "pages": pages,
        **overrides,
    }


def _block(prompt: str, heading: str) -> str:
    """Return one fenced block of a prompt."""
    after = prompt.split(f"## {heading}\n", 1)[1]
    return after.split("<<<UNTRUSTED_USER_INPUT\n", 1)[1].split(
        "\n>>>END_UNTRUSTED_USER_INPUT", 1
    )[0]


def map_rows(prompt: str) -> list[dict[str, Any]]:
    """Read the route map out of a planning prompt."""
    text = prompt.split("## Route map\n", 1)[1].strip()
    rows, _ = json.JSONDecoder().raw_decode(text)
    return rows


class ScriptedAuthor:
    """A provider that answers every route-map stage from the prompt itself.

    Attributes:
        calls: ``(stage, prompt)`` for every call, in order.
        systems: The system block of every call, in order.
    """

    name = "scripted"
    model = "scripted-1"

    def __init__(self, **stages: Callable[[str, int], str]) -> None:
        self.calls: list[tuple[str, str]] = []
        self.systems: list[str] = []
        self._stages = stages

    def count(self, stage: str) -> int:
        """Return how many calls a stage has made."""
        return sum(1 for made, _ in self.calls if made == stage)

    async def complete(
        self, *, system: str, prompt: str, max_tokens: int
    ) -> Completion:
        """Answer one stage."""
        assert max_tokens > 0
        stage = _stage_of(system)
        nth = self.count(stage)
        self.calls.append((stage, prompt))
        self.systems.append(system)
        answer = self._stages.get(stage) or getattr(self, f"_{stage}")
        return Completion(
            text=answer(prompt, nth),
            usage=TokenUsage(
                provider=self.name,
                model=self.model,
                input_tokens=10,
                output_tokens=5,
                duration_ms=1,
            ),
        )

    @staticmethod
    def _plan(prompt: str, _nth: int) -> str:
        return json.dumps(story_plan(map_rows(prompt)))

    @staticmethod
    def _plan_repair(_prompt: str, _nth: int) -> str:
        return "{}"

    @staticmethod
    def _write(prompt: str, _nth: int) -> str:
        return write_pages(prompt)

    @staticmethod
    def _check(_prompt: str, _nth: int) -> str:
        return '{"slips": []}'

    @staticmethod
    def _mend(prompt: str, _nth: int) -> str:
        return mend_pages(prompt)

    @staticmethod
    def _reading_level(_prompt: str, _nth: int) -> str:
        return "{}"


def write_pages(prompt: str) -> str:
    """Write every page a writing prompt asks for."""
    pages = json.loads(_block(prompt, "Pages to write"))
    return json.dumps(
        {
            page_id: {
                "body": prose(page["words"], n),
                **({"options": page["options"]} if "options" in page else {}),
            }
            for n, (page_id, page) in enumerate(pages.items())
        }
    )


def write_hard_pages(prompt: str, _nth: int = 0) -> str:
    """Write the pages asked for in sentences far too long for the reader."""
    pages = json.loads(write_pages(prompt))
    for page in pages.values():
        body = re.sub(r'["]', "", page["body"])
        page["body"] = re.sub(r"[.?!] (?=\w)", " and ", body)
    return json.dumps(pages)


def pages_to_mend(prompt: str) -> dict[str, Any]:
    """Read the pages out of a mending prompt."""
    return json.loads(_block(prompt, "Pages to mend"))


def mend_pages(prompt: str) -> str:
    """Return every page of a mending prompt, changed and the right length."""
    return json.dumps(
        {
            page_id: {
                "body": "You nod. " + prose(page["words"] - 2, 3),
                "options": [option["label"] for option in page["options"]],
            }
            for page_id, page in pages_to_mend(prompt).items()
        }
    )


def slip(page: str, **overrides: Any) -> dict[str, Any]:
    """Build one entry of a route check's answer."""
    return {
        "page": page,
        "kind": "unknown_fact",
        "route": "",
        "quote": "says Otis",
        "why": "This reader never met Otis.",
        "fix": "Say who Otis is.",
        "confuses_reader": True,
        **overrides,
    }


def _stage_of(system: str) -> str:
    """Name the stage a system block belongs to."""
    for stage, opening in (
        ("plan", r"You are the story designer .* You design"),
        ("plan_repair", r"You are the story designer .* has faults"),
        ("write", r"You write the pages"),
        ("check", r"You are a continuity editor"),
        ("mend", r"You mend single pages"),
        ("reading_level", r"You are simplifying the prose"),
    ):
        if re.match(opening, system, re.DOTALL):
            return stage
    msg = f"no stage begins like this: {system[:80]!r}"
    raise AssertionError(msg)
