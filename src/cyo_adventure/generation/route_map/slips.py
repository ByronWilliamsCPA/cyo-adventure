"""Slips: places where a page does not fit the route that led to it.

A slip is a claim by a model, so two things about it are checked here before
anyone acts on it: that the page exists, and that the route it names can be
walked. An editor that invents a route nobody can take has found nothing.
"""

from __future__ import annotations

import re
from itertools import pairwise
from typing import TYPE_CHECKING, Annotated, Literal, cast

from pydantic import BaseModel, ConfigDict, StringConstraints, ValidationError

from cyo_adventure.generation.route_map.plan import parse_json_object

if TYPE_CHECKING:
    from collections.abc import Collection

    from cyo_adventure.generation.route_map.mapping import RouteMap

__all__ = ["Slip", "parse_slips", "route_can_be_walked"]

_PAGE_ID_RE = re.compile(r"P\d+")
_Short = Annotated[str, StringConstraints(strip_whitespace=True, max_length=600)]


class Slip(BaseModel):
    """One place a page and a route disagree.

    Attributes:
        page (str): The page at fault.
        kind (str): What sort of slip it is.
        route (str): A route that breaks, as page ids.
        quote (str): The words at fault.
        why (str): What is wrong with them.
        fix (str): The smallest mend the editor could see.
        confuses_reader (bool): Whether a child would stop and wonder.
    """

    model_config = ConfigDict(extra="ignore", frozen=True)

    page: _Short
    kind: Literal[
        "unknown_fact", "contradiction", "choice_not_honored", "option_mismatch"
    ]
    route: _Short = ""
    quote: _Short = ""
    why: _Short
    fix: _Short = ""
    confuses_reader: bool = True

    def as_fault(self) -> str:
        """Phrase the slip for the writer who has to mend it.

        Returns:
            str: One line.
        """
        parts = [self.why]
        if self.quote:
            parts.append(f'The words: "{self.quote}".')
        if self.route:
            parts.append(f"A reader who came by {self.route} sees this.")
        if self.fix:
            parts.append(f"Suggested: {self.fix}")
        return " ".join(parts)


def route_can_be_walked(route_map: RouteMap, route: str, page: str) -> bool:
    """Decide whether a route an editor names exists on the map.

    Steps may be left out ("P01 > P09 > P30"), so each named page only has to be
    reachable from the one before it, and the faulty page from the last.

    Args:
        route_map: The map.
        route: The route as written.
        page: The page the slip is on.

    Returns:
        bool: True when the route can be walked, or names no page at all and so
        claims nothing that could be wrong.
    """
    steps = cast("list[str]", _PAGE_ID_RE.findall(route))
    if not steps:
        return True
    if steps[-1] != page:
        steps.append(page)
    known = set(route_map.page_ids)
    if any(step not in known for step in steps):
        return False
    return all(later in route_map.after(earlier) for earlier, later in pairwise(steps))


def parse_slips(
    raw: str, route_map: RouteMap, only: Collection[str] = ()
) -> list[Slip] | None:
    """Read a route check's answer.

    Args:
        raw: The completion text.
        route_map: The map.
        only: The pages that were asked about. Empty means all of them.

    Returns:
        list[Slip] | None: The believable slips, or None when the answer cannot
        be read. None is not "no slips": a book nobody could check must not be
        reported as clean.
    """
    decoded = parse_json_object(raw)
    entries = None if decoded is None else decoded.get("slips")
    if not isinstance(entries, list):
        return None
    slips: list[Slip] = []
    for entry in cast("list[object]", entries):
        try:
            slip = Slip.model_validate(entry)
        except ValidationError:
            continue
        in_scope = slip.page in only if only else slip.page in route_map.page_ids
        if in_scope and route_can_be_walked(route_map, slip.route, slip.page):
            slips.append(slip)
    return slips
