"""The part of a book's stored report that belongs to its route map.

It holds the layout the book was made on, its story card, and what the route
check concluded. Later books read the card and reviewers read the slips, so it
has to outlive the validator result it is stored beside, which is replaced every
time a page is edited or the book is screened again.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final, cast

if TYPE_CHECKING:
    from collections.abc import Mapping

__all__ = [
    "PAGE_NOTE_RULE",
    "ROUTE_MAP_REPORT_KEY",
    "after_rewrite",
    "carry_over",
    "no_longer_confirmed",
    "route_map_block",
]

ROUTE_MAP_REPORT_KEY: Final = "route_map"
# The rule id of a note about a page the writer could not put right.
PAGE_NOTE_RULE: Final = "RM-2"


def route_map_block(report: Mapping[str, object] | None) -> dict[str, object]:
    """Return a stored report's route-map block.

    Args:
        report: The stored report, or None.

    Returns:
        dict[str, object]: The block, empty for a book made any other way.
    """
    block = None if report is None else report.get(ROUTE_MAP_REPORT_KEY)
    return cast("dict[str, object]", block) if isinstance(block, dict) else {}


def no_longer_confirmed(block: Mapping[str, object]) -> dict[str, object]:
    """Say of a route-map block that its book has changed since it was checked.

    Args:
        block: The block.

    Returns:
        dict[str, object]: The block, no longer claiming that nothing is wrong.
        A list of slips still says that much is wrong, and a check that never ran
        has nothing to take back.
    """
    settled = block.get("check") in ("clean", "mended") or (
        block.get("check") == "slips_left" and not block.get("slips_left")
    )
    return {**block, "check": "not_confirmed"} if settled else dict(block)


def after_rewrite(report: Mapping[str, object] | None) -> dict[str, object] | None:
    """Correct a stored report when the book beside it has been rewritten.

    Args:
        report: The stored report, or None.

    Returns:
        dict[str, object] | None: The report to store in its place. One without a
        route-map block comes back as it was.
    """
    block = route_map_block(report)
    if report is None or not block:
        return None if report is None else dict(report)
    return {**report, ROUTE_MAP_REPORT_KEY: no_longer_confirmed(block)}


def _findings(report: Mapping[str, object] | None) -> list[object]:
    """Return a stored report's findings.

    Args:
        report: The stored report, or None.

    Returns:
        list[object]: The findings, empty when there is no list of them.
    """
    found = None if report is None else report.get("findings")
    return cast("list[object]", found) if isinstance(found, list) else []


def _page_notes(
    report: Mapping[str, object] | None, rewritten: str | None
) -> list[object]:
    """Return the page notes of a stored report that are still about its book.

    Args:
        report: The stored report, or None.
        rewritten: A page a person has just rewritten, or None.

    Returns:
        list[object]: The notes, without those on that page.
    """
    notes: list[object] = []
    for finding in _findings(report):
        if not isinstance(finding, dict):
            continue
        fields = cast("dict[str, object]", finding)
        if fields.get("rule_id") == PAGE_NOTE_RULE and (
            rewritten is None or fields.get("node_id") != rewritten
        ):
            notes.append(fields)
    return notes


def _names_page(slip: object, page_id: str) -> bool:
    """Say whether a stored slip is about a page.

    Args:
        slip: The stored slip, of any shape.
        page_id: The page.

    Returns:
        bool: True when it is the page at fault or the one to put right.
    """
    if not isinstance(slip, dict):
        return False
    fields = cast("dict[str, object]", slip)
    return page_id in (fields.get("page"), fields.get("mend_page"))


def carry_over(
    previous: Mapping[str, object] | None,
    fresh: Mapping[str, object],
    *,
    rewritten: str | None = None,
) -> dict[str, object]:
    """Keep what belongs to the route map when a report is replaced.

    Args:
        previous: The report being replaced.
        fresh: The new validator result, which knows nothing of the notes on
            single pages that were written when the book was made.
        rewritten: A page a person has just rewritten. Slips it was at fault for,
            or was to be changed for, described words that are gone. So may the
            story card, which was written from the plan.

    Returns:
        dict[str, object]: The report to store.
    """
    block = dict(route_map_block(previous))
    if not block:
        return dict(fresh)
    if rewritten is not None:
        left = block.get("slips_left")
        if isinstance(left, list):
            block["slips_left"] = [
                slip
                for slip in cast("list[object]", left)
                if not _names_page(slip, rewritten)
            ]
        # #CRITICAL: security: the card goes into the prompts of this family's
        # later books. When a person has taken something out of the book, what is
        # said about the book must not go on saying it. The spark keys are a
        # closed vocabulary and stay.
        # #VERIFY: tests/unit/test_route_map_job.py::
        # test_carry_over_forgets_the_card_of_a_book_a_person_has_edited.
        card = block.get("card")
        if isinstance(card, dict):
            sparks = cast("dict[str, object]", card).get("sparks")
            block["card"] = {} if sparks is None else {"sparks": sparks}
        block = no_longer_confirmed(block)
    report = {**fresh, ROUTE_MAP_REPORT_KEY: block}
    # #CRITICAL: data integrity: only the pipeline that made the book can say that a
    # page is a stub or shows a page number, and a new validator run replaces the
    # list those notes are in. A reviewer who corrects one page must not lose what
    # is known of the others.
    # #VERIFY: tests/unit/test_route_map_job.py::
    # test_carry_over_keeps_the_notes_on_pages_nobody_has_touched.
    notes = _page_notes(previous, rewritten)
    if notes:
        report["findings"] = [*notes, *_findings(fresh)]
    return report
