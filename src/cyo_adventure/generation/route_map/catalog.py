"""Which catalog layouts can carry a route-map book, and which to use next."""

from __future__ import annotations

from typing import TYPE_CHECKING

from cyo_adventure.core.exceptions import ValidationError
from cyo_adventure.generation.route_map.mapping import route_map_blocker
from cyo_adventure.generation.skeleton import load_skeleton
from cyo_adventure.generation.skeleton_match import (
    candidates_for_cell,
    resolve_skeleton_path,
)
from cyo_adventure.utils.logging import get_logger

if TYPE_CHECKING:
    import random
    from collections.abc import Mapping, Sequence

__all__ = ["layout_blocker", "least_used", "usable_layouts"]

_logger = get_logger(__name__)


def layout_blocker(band: str, slug: str, *, max_pages: int) -> str | None:
    """Say why one catalog skeleton cannot carry a route-map book.

    Args:
        band: The age band directory it lives in.
        slug: Its slug.
        max_pages: The most pages one job may write.

    Returns:
        str | None: The reason, in words that complete "it cannot be used
        because", or None when it can.
    """
    # #EDGE: external-resources: a file can be edited or removed between the scan
    # that found it and this read. One bad file must not empty its cell.
    # #VERIFY: tests/unit/test_route_map_job.py::
    # test_usable_layouts_one_unreadable_file_does_not_empty_the_cell.
    try:
        skeleton = load_skeleton(resolve_skeleton_path(band, slug))
    except (OSError, ValidationError):
        _logger.warning("route_map.layout_unreadable", slug=slug, band=band)
        return "its file cannot be read"
    return route_map_blocker(skeleton, max_pages=max_pages)


def usable_layouts(band: str, length: str, style: str, *, max_pages: int) -> list[str]:
    """List the catalog layouts of one cell that can carry a route-map book.

    Reads every candidate from disk, so call it off the event loop.

    Args:
        band: The age band.
        length: The story length.
        style: The narrative style.
        max_pages: The most pages one job may write.

    Returns:
        list[str]: Skeleton slugs, sorted.
    """
    return [
        slug
        for slug in candidates_for_cell(band, length, style)
        if layout_blocker(band, slug, max_pages=max_pages) is None
    ]


def least_used(
    slugs: Sequence[str], used: Mapping[str, int], rng: random.Random
) -> str:
    """Pick a layout, going round all of them before using one again.

    Two books on one layout tell different stories, but their branches still fall
    in the same places, so repeats are spread as far apart as the cell allows.

    Args:
        slugs: The layouts to pick from; must not be empty.
        used: How often each was used lately.
        rng: The source of chance.

    Returns:
        str: The slug.
    """
    fewest = min(used.get(slug, 0) for slug in slugs)
    return rng.choice([slug for slug in slugs if used.get(slug, 0) == fewest])
