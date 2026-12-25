"""Deterministic checks on a story plan and on written pages.

Everything here is decidable without a model, so it costs nothing and never
varies. What needs judgement (does this page follow from that option?) is the
route check's job, in :mod:`~cyo_adventure.generation.route_map.pipeline`.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final, cast

from cyo_adventure.generation.route_map.facts import reader_knowledge
from cyo_adventure.generation.route_map.plan import clean_text, parse_json_object
from cyo_adventure.storybook.models import level_rank

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

    from cyo_adventure.generation.route_map.mapping import RouteMap, RoutePage
    from cyo_adventure.generation.route_map.plan import PlannedPage, StoryPlan
    from cyo_adventure.storybook.models import ContentFlagLevel

__all__ = [
    "PageProblem",
    "WrittenPage",
    "clamp_plan",
    "has_placeholder",
    "page_problems",
    "plan_problems",
    "read_pages",
]

# Below this share of its commissioned length a page is a summary, not a scene;
# above the ceiling it has usually swallowed the next page's events.
SHORTEST_SHARE: Final = 0.6
LONGEST_SHARE: Final = 1.6
_MAX_BODY_CHARS: Final = 12_000
_MAX_LABEL_CHARS: Final = 160

_PAGE_ID_RE = re.compile(r"\bP\d{2,3}\b")
_PLACEHOLDER_RE = re.compile(r"<<|>>|\{~|~\}")


@dataclass(frozen=True, slots=True)
class PageProblem:
    """One thing wrong with one page.

    Attributes:
        page (str): The page id, or an empty string when the fault is with the
            whole plan.
        message (str): What is wrong, phrased as something to act on.
        fatal (bool): Whether no book can be made until it is fixed. The rest
            are worth one request to put right and can be settled without a
            model if that fails.
        kind (str): What sort of fault a written page has: ``too_short``,
            ``too_long``, ``labels`` or ``page_id``. Empty for a plan's faults.
    """

    page: str
    message: str
    fatal: bool = True
    kind: str = ""


@dataclass(frozen=True, slots=True)
class WrittenPage:
    """The finished text of one page.

    Attributes:
        body (str): The prose.
        options (tuple[str, ...]): Option labels in map order. Empty on an
            ending.
    """

    body: str
    options: tuple[str, ...]


def _label_problems(options: tuple[str, ...], expected: int) -> list[str]:
    """Check a page's option labels against the map.

    Args:
        options: The labels.
        expected: How many options the map gives the page.

    Returns:
        list[str]: What is wrong with them.
    """
    if len(options) != expected:
        return [f"needs exactly {expected} option label(s) and has {len(options)}"]
    if len({label.casefold() for label in options}) != len(options):
        return ["has two options with the same label"]
    return []


def _planned_page_problems(
    page: RoutePage, planned: PlannedPage, plan: StoryPlan
) -> list[PageProblem]:
    """Check one planned page against its map position and the plan's own lists.

    Args:
        page: The map position.
        planned: What the plan says about it.
        plan: The whole plan.

    Returns:
        list[PageProblem]: What is wrong with it.
    """
    where = page.page_id
    out: list[PageProblem] = []
    if page.ending is None:
        out += [
            PageProblem(where, message)
            for message in _label_problems(planned.options, len(page.options))
        ]
    elif not planned.ending_title:
        out.append(PageProblem(where, "is an ending and needs an ending_title"))
    if any(person not in plan.cast for person in planned.people):
        out.append(PageProblem(where, "lists people who are not in cast", fatal=False))
    if any(fact not in plan.facts for fact in (*planned.shows, *planned.needs)):
        out.append(
            PageProblem(where, "uses a fact id that is not in facts", fatal=False)
        )
    return out


def plan_problems(route_map: RouteMap, plan: StoryPlan) -> list[PageProblem]:
    """Find everything in a plan that a writer could not work from.

    Args:
        route_map: The map the plan must fit.
        plan: The parsed plan.

    Returns:
        list[PageProblem]: Every problem, in reading order.
    """
    problems: list[PageProblem] = []
    known = set(route_map.page_ids)
    if any(page_id not in known for page_id in plan.pages):
        problems.append(
            PageProblem("", "pages holds ids that are not on the map", fatal=False)
        )
    titles: dict[str, str] = {}
    complete = True
    for page in route_map.pages:
        planned = plan.pages.get(page.page_id)
        if planned is None:
            problems.append(PageProblem(page.page_id, "is missing"))
            complete = False
            continue
        problems += _planned_page_problems(page, planned, plan)
        if page.ending is not None and planned.ending_title:
            twin = titles.setdefault(planned.ending_title.casefold(), page.page_id)
            if twin != page.page_id:
                problems.append(
                    PageProblem(
                        page.page_id,
                        f"has the same ending_title as {twin}",
                        fatal=False,
                    )
                )
    if not complete:
        # Knowledge cannot be computed across a hole in the graph.
        return problems
    knowledge = reader_knowledge(route_map, plan)
    for page in route_map.pages:
        planned = plan.pages[page.page_id]
        for need in planned.needs:
            fact = plan.facts.get(need)
            if (
                fact is not None
                and fact.kind == "happened"
                and need not in planned.shows
                and need not in knowledge[page.page_id].facts
            ):
                problems.append(
                    PageProblem(
                        page.page_id,
                        f"needs {need}, which not every route into it has shown",
                        fatal=False,
                    )
                )
    return problems


def clamp_plan(
    plan: StoryPlan,
    *,
    allowed_themes: Iterable[str],
    ceiling: Mapping[str, ContentFlagLevel],
) -> StoryPlan:
    """Bring a plan's labels inside what the catalog and the age band allow.

    Args:
        plan: The plan.
        allowed_themes: The theme vocabulary.
        ceiling: The band's strongest permitted level per content flag.

    Returns:
        StoryPlan: The plan with unknown themes dropped and content flags held to
        the ceiling. The flags describe what the reviewer should expect, so a
        plan that claims more than the band allows is caught by the moderation
        stage reading the prose, not by believing the plan.
    """
    vocabulary = frozenset(allowed_themes)
    flags = plan.content_flags
    declared = {
        "violence": flags.violence,
        "scariness": flags.scariness,
        "peril": flags.peril,
    }
    held = {
        name: limit
        for name, limit in ceiling.items()
        if name in declared and level_rank(declared[name]) > level_rank(limit)
    }
    return plan.model_copy(
        update={
            "themes": tuple(t for t in dict.fromkeys(plan.themes) if t in vocabulary),
            "content_flags": flags.model_copy(update=held),
        }
    )


def read_pages(raw: str, wanted: Iterable[str]) -> dict[str, WrittenPage]:
    """Read a writer's answer, keeping every page that is usable at all.

    Args:
        raw: The completion text, expected to hold ``{"P01": {"body", "options"}}``,
            optionally wrapped in a ``pages`` key.
        wanted: The page ids that were asked for.

    Returns:
        dict[str, WrittenPage]: The readable pages. A page that is missing or
        malformed is simply absent, so one bad page costs one page.
    """
    decoded = parse_json_object(raw)
    if decoded is None:
        return {}
    inner = decoded.get("pages")
    pages = cast("dict[str, object]", inner) if isinstance(inner, dict) else decoded
    found = {page_id: _read_page(pages.get(page_id)) for page_id in wanted}
    return {page_id: page for page_id, page in found.items() if page is not None}


def _read_page(entry: object) -> WrittenPage | None:
    """Read one page of a writer's answer.

    Args:
        entry: The decoded value under the page's id.

    Returns:
        WrittenPage | None: The page, or None when it cannot be used.
    """
    if not isinstance(entry, dict):
        return None
    fields = cast("dict[str, object]", entry)
    body = clean_text(fields.get("body"))
    raw_labels: object = fields.get("options") or []
    if not isinstance(body, str) or not isinstance(raw_labels, list):
        return None
    if not body or len(body) > _MAX_BODY_CHARS:
        return None
    labels: list[str] = []
    for raw_label in cast("list[object]", raw_labels):
        label = clean_text(raw_label)
        if not isinstance(label, str) or not 0 < len(label) <= _MAX_LABEL_CHARS:
            return None
        labels.append(label)
    return WrittenPage(body=body, options=tuple(labels))


def has_placeholder(text: str) -> bool:
    """Say whether text carries template or personalization marks.

    Args:
        text: Model-written text.

    Returns:
        bool: True for a fill directive or a name-substitution token. A
        route-map book uses neither, so either would reach a child as it stands.
    """
    return _PLACEHOLDER_RE.search(text) is not None


def page_problems(
    page: RoutePage, written: WrittenPage, *, longest: int | None
) -> list[PageProblem]:
    """Check one written page against its map position.

    Args:
        page: The map position.
        written: The page's text.
        longest: The band's absolute word limit for one page, if it has one.

    Returns:
        list[PageProblem]: What is wrong with it.
    """
    out: list[tuple[str, str]] = []
    count = len(written.body.split())
    ceiling = round(page.words * LONGEST_SHARE)
    if longest is not None:
        ceiling = min(ceiling, longest) if ceiling else longest
    if page.words and count < page.words * SHORTEST_SHARE:
        out.append(("too_short", f"runs {count} words and should be {page.words}"))
    elif ceiling and count > ceiling:
        out.append(("too_long", f"runs {count} words and must stay under {ceiling}"))
    if page.ending is None:
        found = _label_problems(written.options, len(page.options))
        out += [("labels", message) for message in found]
    if _PAGE_ID_RE.search(written.body) or any(
        _PAGE_ID_RE.search(label) for label in written.options
    ):
        out.append(("page_id", "mentions a page id, which the reader must never see"))
    return [PageProblem(page.page_id, message, kind=kind) for kind, message in out]
