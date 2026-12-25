"""Assemble the route-map prompts.

Every value that goes into a template passes through one function,
:func:`_render`, which defangs the prompt delimiters in all of them. There is no
second way in, so a payload that forgets to be neutralized cannot be written.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from importlib.resources import files
from typing import TYPE_CHECKING, Final

from cyo_adventure.core.exceptions import BusinessLogicError
from cyo_adventure.generation.prompts import StagePrompt, neutralize_prompt_payload

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping, Sequence

    from cyo_adventure.generation.concept import ConceptBrief
    from cyo_adventure.generation.route_map.checks import PageProblem, WrittenPage
    from cyo_adventure.generation.route_map.facts import PageKnowledge
    from cyo_adventure.generation.route_map.mapping import RouteMap, RoutePage
    from cyo_adventure.generation.route_map.plan import StoryPlan
    from cyo_adventure.generation.route_map.sparks import Spark
    from cyo_adventure.generation.route_map.spec import BookSpec

__all__ = [
    "BookDraft",
    "PlanRequest",
    "build_check_prompt",
    "build_mend_prompt",
    "build_plan_prompt",
    "build_plan_repair_prompt",
    "build_write_prompt",
    "reading_copy",
]

_TEMPLATES = files("cyo_adventure.generation.templates")
_USER_MARKER: Final = "<!-- @user -->"
_TOKEN_RE = re.compile(r"\{([a-z_]+)\}")
_TAIL_WORDS: Final = 70
_HEAD_WORDS: Final = 45

# What a band is like to write for, in the terms a writer uses. The numbers are
# not here: they come from the validator's own tables through BookSpec.
_BAND_NOTES: Final[Mapping[str, str]] = {
    "3-5": (
        "An adult reads this aloud to a small child. Very short sentences with a "
        "beat to them, sounds to say out loud, a line that comes back changed. "
        "Trouble is small and close to home: lost, stuck, too loud, not fair. "
        "Nothing frightening lasts past the next page. Something silly happens on "
        "most pages."
    ),
    "5-8": (
        "A new reader, or an adult reading with one. Short plain sentences, one "
        "idea each. Jokes a child can retell. Trouble is real to the child and "
        "never truly dangerous. People say what they feel."
    ),
    "8-11": (
        "A confident reader on their own. Plain words, but never babyish. Quick "
        "scenes, dry jokes, people with reasons. The reader should be able to work "
        "things out a step before the story says them."
    ),
    "10-13": (
        "A reader who likes being trusted. Moderate sentences, some words learned "
        "from context. Friendships that cost something, adults who are partly "
        "wrong, plans that half work."
    ),
    "13-16": (
        "A teenager. Longer sentences are fine. Irony, divided loyalties, and "
        "choices with no clean answer. Never lecture."
    ),
    "16+": (
        "A nearly adult reader. Full sentence variety, moral ambiguity, and "
        "consequences that stay."
    ),
}


@dataclass(frozen=True, slots=True)
class PlanRequest:
    """What the planner is given besides the map.

    Attributes:
        brief (ConceptBrief): The screened request.
        shelf (str): The rendered shelf of books to stay away from.
        sparks (Mapping[str, Spark]): The drawn sparks.
        theme_tags (tuple[str, ...]): The theme vocabulary.
        retry_note (str): Why an earlier answer was discarded, if one was.
    """

    brief: ConceptBrief
    shelf: str
    sparks: Mapping[str, Spark]
    theme_tags: tuple[str, ...]
    retry_note: str = ""


@dataclass(frozen=True, slots=True)
class BookDraft:
    """A plan and everything computed from it, as the later prompts need it.

    Attributes:
        route_map (RouteMap): The map.
        spec (BookSpec): The band's limits.
        plan (StoryPlan): The settled plan.
        knowledge (Mapping[str, PageKnowledge]): What readers bring to each page.
        voice_note (str): One craft direction for the narrator.
    """

    route_map: RouteMap
    spec: BookSpec
    plan: StoryPlan
    knowledge: Mapping[str, PageKnowledge]
    voice_note: str


def _render(template: str, values: Mapping[str, str]) -> StagePrompt:
    """Fill a template and split it into its system and user blocks.

    Args:
        template: The template's file name.
        values: Token name to value.

    Returns:
        StagePrompt: The assembled prompt.

    Raises:
        BusinessLogicError: If the template lacks its marker or a value: a
            template-authoring mistake, not a runtime condition.
    """
    text = _TEMPLATES.joinpath(template).read_text(encoding="utf-8")
    system, marker, user = text.partition(_USER_MARKER)
    if not marker or _USER_MARKER in user:
        msg = f"template {template} must contain exactly one user marker"
        raise BusinessLogicError(msg, rule="stage_prompt_marker")

    # #CRITICAL: security: one pass over the TEMPLATE, never over a substituted
    # value. Chained .replace() calls would let a child's request that contains
    # the text "{route_map}" pull another block into the middle of itself.
    # #VERIFY: tests/unit/test_route_map_prompts.py::
    # test_a_payload_naming_another_token_is_not_expanded and
    # test_every_payload_has_its_delimiters_defanged.
    def fill(match: re.Match[str]) -> str:
        name = match.group(1)
        if name not in values:
            msg = f"template {template} names an unknown value: {name}"
            raise BusinessLogicError(msg, rule="stage_prompt_token")
        return neutralize_prompt_payload(values[name])

    return StagePrompt(system=system.strip(), user=_TOKEN_RE.sub(fill, user).strip())


def _dump(value: object) -> str:
    """Render data for a prompt: compact, and readable in any script.

    Args:
        value: JSON-ready data.

    Returns:
        str: The JSON text.
    """
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _dump_rows(rows: Mapping[str, object]) -> str:
    """Render one entry per line, so a model can find a page by scanning.

    Args:
        rows: Id to JSON-ready data.

    Returns:
        str: The JSON text.
    """
    inner = ",\n".join(f"{json.dumps(key)}:{_dump(row)}" for key, row in rows.items())
    return f"{{{inner}}}"


def _band_block(spec: BookSpec) -> str:
    """Describe the band: who reads it, how hard, and what is allowed.

    Args:
        spec: The band's limits.

    Returns:
        str: The block.
    """
    limits = "; ".join(
        f"{name}: {'none' if level == 'none' else f'at most {level}'}"
        for name, level in spec.ceiling.items()
    )
    lines = [
        f"Ages {spec.age_band}. {_BAND_NOTES.get(spec.age_band, '')}".strip(),
        f"Reading grade: about {spec.reading_grade:g} (Flesch-Kincaid).",
        f"Content limits. {limits}.",
    ]
    if not spec.deaths_allowed:
        lines.append("Nobody dies, and nobody is captured for good.")
    if spec.gamebook:
        lines.append(
            "This is a gamebook: pages are short and terse, and danger is frequent."
        )
    return "\n".join(lines)


def _request_payload(brief: ConceptBrief) -> dict[str, object]:
    """Pick the parts of a brief a story can be built from.

    The sizes and structure fields are left out because the map decides them, and
    the protagonist's name because the book speaks to the reader as "you".

    Args:
        brief: The screened brief.

    Returns:
        dict[str, object]: The request.
    """
    fields = brief.model_dump(
        mode="json",
        include={
            "title",
            "premise",
            "tone",
            "themes_allowed",
            "content_nogo",
            "special_constraints",
            "anchor_context",
        },
        exclude_none=True,
    )
    fields["reader_plays"] = brief.protagonist.role
    return {key: value for key, value in fields.items() if value}


def build_plan_prompt(
    route_map: RouteMap, spec: BookSpec, request: PlanRequest
) -> StagePrompt:
    """Build the planning prompt.

    Args:
        route_map: The map to plan against.
        spec: The band's limits.
        request: The child's request and what to stay away from.

    Returns:
        StagePrompt: The prompt.
    """
    return _render(
        "route_map_plan.md",
        {
            "band_block": _band_block(spec),
            "theme_tags": ", ".join(request.theme_tags),
            "sparks": "\n".join(
                f"- {axis}: {spark.text}" for axis, spark in request.sparks.items()
            ),
            "theme_brief": _dump(_request_payload(request.brief)),
            "shelf": request.shelf,
            "route_map": _rows(route_map),
            "retry_note": request.retry_note,
        },
    )


def _rows(route_map: RouteMap) -> str:
    """Render the map one page per line.

    Args:
        route_map: The map.

    Returns:
        str: The map as a JSON array.
    """
    inner = ",\n".join(_dump(page) for page in route_map.to_payload())
    return f"[{inner}]"


def build_plan_repair_prompt(
    route_map: RouteMap, plan: StoryPlan, problems: Sequence[PageProblem]
) -> StagePrompt:
    """Build the prompt that asks for a plan's faults to be put right.

    Args:
        route_map: The map.
        plan: The faulty plan.
        problems: What is wrong with it.

    Returns:
        StagePrompt: The prompt.
    """
    return _render(
        "route_map_plan_repair.md",
        {
            "problems": "\n".join(
                f"- {problem.page or 'The plan'} {problem.message}"
                for problem in problems
            ),
            "plan": plan.model_dump_json(exclude_none=True),
            "route_map": _rows(route_map),
        },
    )


def _story_payload(draft: BookDraft) -> dict[str, object]:
    """Render the parts of the plan every page shares.

    Args:
        draft: The book so far.

    Returns:
        dict[str, object]: The shared story.
    """
    plan = draft.plan
    return {
        "title": plan.title,
        "premise": plan.premise,
        "voice": plan.voice,
        "setting": plan.setting,
        "reader": plan.hero.model_dump(),
        "people": [person.model_dump() for person in plan.cast.values()],
        "what_options_cost": plan.pressure,
        "shape": plan.shape,
        "facts": {fact_id: fact.text for fact_id, fact in plan.facts.items()},
    }


def _names(draft: BookDraft, people: Iterable[str]) -> list[str]:
    """Turn cast ids into names, in cast order.

    Args:
        draft: The book so far.
        people: Cast ids.

    Returns:
        list[str]: The names.
    """
    wanted = frozenset(people)
    return [p.name for cast_id, p in draft.plan.cast.items() if cast_id in wanted]


def _knowledge_payload(draft: BookDraft, page: RoutePage) -> dict[str, object]:
    """Say what a page's readers are sure of, and what only some of them are.

    Args:
        draft: The book so far.
        page: The page.

    Returns:
        dict[str, object]: The page's knowledge, with fact ids left as ids: the
        table they point into is given once, not once per page.
    """
    known = draft.knowledge[page.page_id]
    planned = draft.plan.pages[page.page_id]
    return {
        "already_met": _names(draft, known.people),
        "introduce": _names(draft, set(planned.people) - known.people),
        "already_knows": sorted(known.facts),
        "leans_on": list(planned.needs),
        "show_now": list(planned.shows),
        "not_every_reader_knows": sorted(known.maybe_facts - set(planned.shows)),
    }


def _arrivals(page: RoutePage) -> list[tuple[str, int]]:
    """List the options that lead to a page.

    Args:
        page: The page.

    Returns:
        list[tuple[str, int]]: ``(page id, option position from 0)`` pairs.
    """
    out: list[tuple[str, int]] = []
    for arrival in page.arrive_from:
        source, _, position = arrival.partition(".")
        out.append((source, int(position) - 1))
    return out


def build_write_prompt(draft: BookDraft, page_ids: Sequence[str]) -> StagePrompt:
    """Build the prompt that asks for a set of finished pages.

    Args:
        draft: The book so far.
        page_ids: The pages to write.

    Returns:
        StagePrompt: The prompt.
    """
    wanted = frozenset(page_ids)
    pages = draft.plan.pages
    rows: dict[str, object] = {}
    for page_id in page_ids:
        page = draft.route_map.page(page_id)
        planned = pages[page_id]
        arrives: list[dict[str, str]] = []
        for source, position in _arrivals(page):
            arrival = {"page": source, "option": pages[source].options[position]}
            # A page written in another batch cannot be read here, so say what
            # happens on it. One written in this batch is already on the table.
            if source not in wanted:
                arrival["what_happened_there"] = pages[source].purpose
            arrives.append(arrival)
        row: dict[str, object] = {
            "words": page.words,
            "purpose": planned.purpose,
            "arrives_from": arrives,
            **_knowledge_payload(draft, page),
        }
        if page.revisitable:
            row["reader_can_return"] = True
        if page.ending is None:
            row["options"] = list(planned.options)
        else:
            row["ending"] = {
                "title": planned.ending_title,
                "kind": page.ending.kind,
                "valence": page.ending.valence,
            }
        rows[page_id] = row
    return _render(
        "route_map_write.md",
        {
            "band_block": _band_block(draft.spec),
            "voice_note": draft.voice_note,
            "story": _dump(_story_payload(draft)),
            "pages": _dump_rows(rows),
        },
    )


def reading_copy(draft: BookDraft, book: Mapping[str, WrittenPage]) -> str:
    """Lay the book out the way a continuity editor reads it.

    Args:
        draft: The book so far.
        book: Page id to finished text.

    Returns:
        str: Every page with the ways into it, and a note of the people and
        facts only some of its readers have come across.
    """
    out: list[str] = []
    for page in draft.route_map.pages:
        text = book[page.page_id]
        known = draft.knowledge[page.page_id]
        lines = [f"=== {page.page_id} ==="]
        arrivals = [
            f'{source} by choosing "{book[source].options[position]}"'
            for source, position in _arrivals(page)
        ]
        lines.append(f"Reached from: {'; '.join(arrivals) or 'the start of the book'}")
        if known.maybe_people:
            names = ", ".join(_names(draft, known.maybe_people))
            lines.append(f"Only some readers have met: {names}")
        if known.maybe_facts:
            facts = " / ".join(
                draft.plan.facts[f].text for f in sorted(known.maybe_facts)
            )
            lines.append(f"Only some readers know: {facts}")
        lines += ["", text.body, ""]
        if page.ending is None:
            lines += [
                f'- "{label}" leads to {option.to}'
                for label, option in zip(text.options, page.options, strict=True)
            ]
        else:
            title = draft.plan.pages[page.page_id].ending_title
            lines.append(f"[THE END: {title}]")
        out.append("\n".join(lines))
    return "\n\n".join(out)


def build_check_prompt(
    draft: BookDraft, book: Mapping[str, WrittenPage], only: Sequence[str] = ()
) -> StagePrompt:
    """Build the prompt that has the finished book read along its routes.

    Args:
        draft: The book so far.
        book: Page id to finished text.
        only: Pages to report on. Empty means the whole book.

    Returns:
        StagePrompt: The prompt.
    """
    scope = "Check every page of this book."
    if only:
        scope = (
            "This book has been checked and mended. Read all of it for context, and "
            f"report only on these pages: {', '.join(only)}. A fault on one of them "
            "can still need its mend on any page."
        )
    return _render(
        "route_map_check.md",
        {"scope_note": scope, "reading_copy": reading_copy(draft, book)},
    )


def _tail(text: str) -> str:
    """Return the last words of a page, which are what a reader has just read.

    Args:
        text: The page's text.

    Returns:
        str: The end of it.
    """
    return " ".join(text.split()[-_TAIL_WORDS:])


def build_mend_prompt(
    draft: BookDraft,
    book: Mapping[str, WrittenPage],
    faults: Mapping[str, Sequence[str]],
) -> StagePrompt:
    """Build the prompt that has single pages put right.

    Args:
        draft: The book so far.
        book: Page id to finished text.
        faults: Page id to what is wrong with it.

    Returns:
        StagePrompt: The prompt.
    """
    rows: dict[str, object] = {}
    for page_id, notes in faults.items():
        page = draft.route_map.page(page_id)
        text = book[page_id]
        known = draft.knowledge[page_id]
        rows[page_id] = {
            "words": page.words,
            "faults": list(notes),
            "body": text.body,
            "options": [
                {
                    "label": label,
                    "next_page_begins": " ".join(
                        book[option.to].body.split()[:_HEAD_WORDS]
                    ),
                }
                for label, option in zip(text.options, page.options, strict=False)
            ],
            "arrives_from": [
                {
                    "page_ends": _tail(book[source].body),
                    "option": book[source].options[position],
                }
                for source, position in _arrivals(page)
            ],
            **_knowledge_payload(draft, page),
            "not_everybody_met": _names(draft, known.maybe_people),
        }
    return _render(
        "route_map_repair.md",
        {
            "band_block": _band_block(draft.spec),
            "story": _dump(_story_payload(draft)),
            "pages": _dump_rows(rows),
        },
    )
