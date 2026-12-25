"""Work out what every reader of a page is certain to know when they reach it.

Most of the slips in a branching book are of one kind: a page written as though
the reader had been somewhere they had not. "Otis grins at you" when half the
routes never met Otis. The graph and the plan together decide this exactly, so it
is computed here instead of being asked of a model.

Two sets per page, both over the routes that lead to it:

* **certain**: shown on EVERY route. The page may lean on it.
* **possible**: shown on at least one route. The page must not lean on what is
  possible but not certain, which is precisely the set a writer who has just read
  the whole plan is tempted to.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Mapping

    from cyo_adventure.generation.route_map.mapping import RouteMap
    from cyo_adventure.generation.route_map.plan import StoryPlan

__all__ = ["PageKnowledge", "known_on_arrival", "reader_knowledge", "settle_plan"]


@dataclass(frozen=True, slots=True)
class PageKnowledge:
    """What a reader brings to one page.

    Attributes:
        facts (frozenset[str]): Fact ids every arriving reader has been shown.
        maybe_facts (frozenset[str]): Fact ids only some arriving readers have.
        people (frozenset[str]): Cast ids every arriving reader has met.
        maybe_people (frozenset[str]): Cast ids only some have.
    """

    facts: frozenset[str]
    maybe_facts: frozenset[str]
    people: frozenset[str]
    maybe_people: frozenset[str]


def known_on_arrival(
    route_map: RouteMap, shown: Mapping[str, frozenset[str]]
) -> dict[str, tuple[frozenset[str], frozenset[str]]]:
    """Compute what is certain and what is possible on arriving at each page.

    Args:
        route_map: The map.
        shown: Page id to the ids that page puts in front of the reader.

    Returns:
        dict[str, tuple[frozenset[str], frozenset[str]]]: Page id to
        ``(certain, possible)``.
    """
    order = route_map.page_ids
    start = order[0]
    empty: frozenset[str] = frozenset()
    everything = empty.union(*shown.values()) if shown else empty
    # Loops are why this iterates. "Certain" is the greatest solution, so it
    # starts from everything and shrinks; "possible" is the least, so it starts
    # from nothing and grows. Seeding "certain" with nothing instead would settle
    # on a wrong answer that is merely consistent: a loop would vouch for its own
    # ignorance.
    certain = dict.fromkeys(order, everything)
    possible = dict.fromkeys(order, empty)
    # The start page is always reached first with nothing read.
    certain[start] = empty
    changed = True
    while changed:
        changed = False
        for page_id in order:
            before = route_map.predecessors[page_id]
            if not before:
                continue
            reached = empty.union(
                *(possible[p] | shown.get(p, empty) for p in sorted(before))
            )
            assured = (
                empty
                if page_id == start
                else everything.intersection(
                    *(certain[p] | shown.get(p, empty) for p in sorted(before))
                )
            )
            if reached != possible[page_id] or assured != certain[page_id]:
                possible[page_id], certain[page_id] = reached, assured
                changed = True
    return {page_id: (certain[page_id], possible[page_id]) for page_id in order}


def reader_knowledge(route_map: RouteMap, plan: StoryPlan) -> dict[str, PageKnowledge]:
    """Work out what readers know and whom they have met, page by page.

    Args:
        route_map: The map.
        plan: The story plan.

    Returns:
        dict[str, PageKnowledge]: Page id to what a reader brings to it.
    """
    facts = known_on_arrival(
        route_map, {pid: frozenset(page.shows) for pid, page in plan.pages.items()}
    )
    people = known_on_arrival(
        route_map, {pid: frozenset(page.people) for pid, page in plan.pages.items()}
    )
    return {
        page_id: PageKnowledge(
            facts=facts[page_id][0],
            maybe_facts=facts[page_id][1] - facts[page_id][0],
            people=people[page_id][0],
            maybe_people=people[page_id][1] - people[page_id][0],
        )
        for page_id in route_map.page_ids
    }


def settle_plan(route_map: RouteMap, plan: StoryPlan) -> StoryPlan:
    """Make a plan ask each reader only for things that reader has been shown.

    A page that leans on something not every reader knows is settled in the only
    two ways that need no new invention. A fact that is true on every route is
    told again on the page itself. A fact that happened only to some readers is
    dropped from what the page leans on, and the writer is told not every reader
    was there. Ids the plan never defined are dropped first, since nothing can be
    told or known about them, and so are pages the map does not have.

    Args:
        route_map: The map.
        plan: The plan to settle. It must cover every page of the map.

    Returns:
        StoryPlan: An equivalent plan whose every need is met. Telling a fact on
        one more page can only make it certain in more places, so one pass is
        enough.
    """
    pages = {
        page_id: plan.pages[page_id].model_copy(
            update={
                "people": tuple(
                    p for p in plan.pages[page_id].people if p in plan.cast
                ),
                "shows": tuple(f for f in plan.pages[page_id].shows if f in plan.facts),
                "needs": tuple(f for f in plan.pages[page_id].needs if f in plan.facts),
            }
        )
        for page_id in route_map.page_ids
    }
    defined = plan.model_copy(update={"pages": pages})
    knowledge = reader_knowledge(route_map, defined)
    for page_id, page in defined.pages.items():
        unmet = {
            need
            for need in page.needs
            if need not in knowledge[page_id].facts and need not in page.shows
        }
        retold = tuple(
            need
            for need in dict.fromkeys(page.needs)
            if need in unmet and plan.facts[need].kind == "always"
        )
        pages[page_id] = page.model_copy(
            update={
                "shows": (*page.shows, *retold),
                "needs": tuple(n for n in page.needs if n not in unmet),
            }
        )
    return defined.model_copy(update={"pages": dict(pages)})
