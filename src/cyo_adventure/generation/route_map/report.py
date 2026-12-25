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

__all__ = ["ROUTE_MAP_REPORT_KEY", "carry_over", "route_map_block"]

ROUTE_MAP_REPORT_KEY: Final = "route_map"


def route_map_block(report: Mapping[str, object] | None) -> dict[str, object]:
    """Return a stored report's route-map block.

    Args:
        report: The stored report, or None.

    Returns:
        dict[str, object]: The block, empty for a book made any other way.
    """
    block = None if report is None else report.get(ROUTE_MAP_REPORT_KEY)
    return cast("dict[str, object]", block) if isinstance(block, dict) else {}


def carry_over(
    previous: Mapping[str, object] | None,
    fresh: Mapping[str, object],
    *,
    rewritten: str | None = None,
) -> dict[str, object]:
    """Keep the route-map block when a report is replaced.

    Args:
        previous: The report being replaced.
        fresh: The new validator result.
        rewritten: A page a person has just rewritten. The slips recorded
            against it described words that are gone, so they are dropped.

    Returns:
        dict[str, object]: The report to store.
    """
    block = route_map_block(previous)
    if not block:
        return dict(fresh)
    left = block.get("slips_left")
    if rewritten is not None and isinstance(left, list):
        block = {
            **block,
            "slips_left": [
                slip
                for slip in cast("list[object]", left)
                if not (
                    isinstance(slip, dict)
                    and cast("dict[str, object]", slip).get("page") == rewritten
                )
            ],
        }
    return {**fresh, ROUTE_MAP_REPORT_KEY: block}
