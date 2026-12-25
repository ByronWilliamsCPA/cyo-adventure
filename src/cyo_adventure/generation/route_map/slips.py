"""Slips: places where a page does not fit the route that led to it.

A slip is a claim by a model, so two things about it are checked here before
anyone acts on it: that the page exists, and that the route it names can be
walked. An editor that invents a route nobody can take has found nothing.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from itertools import pairwise
from typing import TYPE_CHECKING, Annotated, Final, Literal, cast

from pydantic import BaseModel, BeforeValidator, ConfigDict, ValidationError

from cyo_adventure.generation.route_map.plan import clean_text, parse_json_object

if TYPE_CHECKING:
    from collections.abc import Collection

    from cyo_adventure.generation.route_map.mapping import RouteMap

__all__ = ["Slip", "SlipReading", "parse_slips", "route_can_be_walked"]

# "P04", "p4", "Page 4": an editor's page reference, down to its number.
_PAGE_REF_RE = re.compile(r"(?<![a-z])p(?:age)?\.?\s*#?(\d{1,4})", re.IGNORECASE)
_MAX_CHARS: Final = 600
_KINDS: Final = (
    "unknown_fact",
    "contradiction",
    "choice_not_honored",
    "option_mismatch",
)


def _words(value: object) -> object:
    """Read a line of an editor's prose, whatever its length.

    Args:
        value: The raw field. A route may come as a list of its pages.

    Returns:
        object: The cleaned line, cut to a length that can be sent back into a
        prompt, and empty for null. Anything else is returned for the field's own
        type check to refuse.
    """
    if value is None:
        return ""
    if isinstance(value, list):
        value = " > ".join(str(step) for step in cast("list[object]", value))
    cleaned = clean_text(value)
    return cleaned[:_MAX_CHARS] if isinstance(cleaned, str) else cleaned


def _page_id(value: object) -> object:
    """Read a page id out of a field that may say more ("P04, the dock").

    Args:
        value: The raw field. It may also be a bare number.

    Returns:
        object: The first page named in it, as ``P`` and its number, or an empty
        string. The number may still lack the map's leading zeros.
    """
    text = str(value).strip() if isinstance(value, (str, int)) else ""
    if text.isdecimal():
        return f"P{text}"
    found = _PAGE_REF_RE.search(text)
    return f"P{found.group(1)}" if found else ""


def _on_the_map(route_map: RouteMap, page_id: str) -> str:
    """Write a page id the way the map writes it.

    Args:
        route_map: The map.
        page_id: ``P`` and a number, or an empty string.

    Returns:
        str: The map's own id for that number, or the id as it was when the map
        has no such page.
    """
    number = page_id[1:]
    if not number.isdecimal():
        return page_id
    by_number = {int(known[1:]): known for known in route_map.page_ids}
    return by_number.get(int(number), page_id)


def _kind(value: object) -> object:
    """Read a slip's kind, however it was spelled.

    Args:
        value: The raw field.

    Returns:
        object: One of the known kinds. The kind only sorts the report, so a slip
        of a kind nobody has heard of is kept as the broadest one.
    """
    spelled = re.sub(r"[^a-z]+", "_", str(value).lower()).strip("_")
    return spelled if spelled in _KINDS else "contradiction"


def _matters(value: object) -> object:
    """Read whether a slip would stop a child, taking silence for yes.

    Args:
        value: The raw field.

    Returns:
        object: False only when the editor clearly said so.
    """
    return str(value).strip().lower() not in {"false", "no", "0"}


_Words = Annotated[str, BeforeValidator(_words)]
_PageId = Annotated[str, BeforeValidator(_page_id)]


class Slip(BaseModel):
    """One place a page and a route disagree.

    Attributes:
        page (str): The page at fault.
        kind (str): What sort of slip it is.
        route (str): A route that breaks, as page ids.
        quote (str): The words at fault.
        why (str): What is wrong with them.
        fix (str): The smallest mend the editor could see.
        mend_page (str): The page that mend changes. Often not the page at
            fault: an option that promises too much is put right where it is
            offered, and the trouble only shows on the page after it.
        confuses_reader (bool): Whether a child would stop and wonder.
    """

    model_config = ConfigDict(extra="ignore", frozen=True)

    page: _PageId
    kind: Annotated[
        Literal[
            "unknown_fact", "contradiction", "choice_not_honored", "option_mismatch"
        ],
        BeforeValidator(_kind),
    ] = "contradiction"
    route: _Words = ""
    quote: _Words = ""
    why: _Words = ""
    fix: _Words = ""
    mend_page: _PageId = ""
    confuses_reader: Annotated[bool, BeforeValidator(_matters)] = True

    def as_fault(self) -> str:
        """Phrase the slip for the writer who has to mend it.

        Returns:
            str: One line.
        """
        if self.mend_page in ("", self.page):
            parts, words = [self.why], "The words"
        else:
            parts = [f"The trouble shows on {self.page}. {self.why}".strip()]
            words = f"The words on {self.page}"
        if self.quote:
            parts.append(f'{words}: "{self.quote}".')
        if self.route:
            parts.append(f"A reader who came by {self.route} sees this.")
        if self.fix:
            parts.append(f"Suggested: {self.fix}")
        return " ".join(part for part in parts if part)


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
    numbers = cast("list[str]", _PAGE_REF_RE.findall(route))
    steps = [_on_the_map(route_map, f"P{number}") for number in numbers]
    if not steps:
        return True
    # An option that promises the wrong thing is noticed where it leads, so an
    # editor may write the route on past the page at fault.
    if page not in steps:
        steps.append(page)
    known = set(route_map.page_ids)
    if any(step not in known for step in steps):
        return False
    return all(later in route_map.after(earlier) for earlier, later in pairwise(steps))


@dataclass(frozen=True, slots=True)
class SlipReading:
    """What one route check reported.

    Attributes:
        slips (tuple[Slip, ...]): The believable slips.
        unread (int): How many entries could not be read. Each is a fault the
            editor saw and nobody can act on.
    """

    slips: tuple[Slip, ...] = ()
    unread: int = 0


def parse_slips(
    raw: str, route_map: RouteMap, only: Collection[str] = ()
) -> SlipReading | None:
    """Read a route check's answer.

    Args:
        raw: The completion text.
        route_map: The map.
        only: The pages that were asked about. Empty means all of them.

    Returns:
        SlipReading | None: What was reported, or None when the answer, or every
        slip in it, cannot be read. None is not "no slips": a book nobody could
        check must not be reported as clean.
    """
    decoded = parse_json_object(raw)
    entries = None if decoded is None else decoded.get("slips")
    if not isinstance(entries, list):
        return None
    slips: list[Slip] = []
    unread = 0
    for entry in cast("list[object]", entries):
        try:
            slip = Slip.model_validate(entry)
        except ValidationError:
            slip = None
        if slip is None or not (slip.page and slip.why + slip.quote + slip.fix):
            unread += 1
            continue
        slip = _with_ids_of(route_map, slip)
        in_scope = slip.page in only if only else slip.page in route_map.page_ids
        if in_scope and route_can_be_walked(route_map, slip.route, slip.page):
            slips.append(_with_a_page_to_mend(route_map, slip))
    # #CRITICAL: data integrity: an editor who reported faults nobody can read has
    # not said the book is clean, and one readable fault beside them does not
    # change that.
    # #VERIFY: tests/unit/test_route_map_parts.py::
    # test_parse_slips_an_answer_of_nothing_readable_is_not_a_clean_book and
    # ::test_parse_slips_counts_the_faults_it_cannot_read.
    if unread and not slips:
        return None
    return SlipReading(slips=tuple(slips), unread=unread)


def _with_ids_of(route_map: RouteMap, slip: Slip) -> Slip:
    """Write a slip's page ids the way the map writes them.

    Args:
        route_map: The map.
        slip: The slip as the editor reported it.

    Returns:
        Slip: The slip, with "P4" as "P04" where the map has it so.
    """
    return slip.model_copy(
        update={
            "page": _on_the_map(route_map, slip.page),
            "mend_page": _on_the_map(route_map, slip.mend_page),
        }
    )


def _with_a_page_to_mend(route_map: RouteMap, slip: Slip) -> Slip:
    """Settle which page a slip sends to be mended.

    Args:
        route_map: The map.
        slip: The slip as the editor reported it.

    Returns:
        Slip: The slip, naming either an earlier page that leads to the one at
        fault or, for anything else the editor wrote, the page at fault itself.
    """
    leads_there = slip.mend_page in route_map.page_ids and (
        slip.page in route_map.after(slip.mend_page)
    )
    mend_page = slip.mend_page if leads_there else slip.page
    return slip.model_copy(update={"mend_page": mend_page})
