"""What a family's shelf already holds, read for the next book's planner."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Final, cast

from sqlalchemy import and_, or_, select

from cyo_adventure.db.models import Storybook, StorybookVersion
from cyo_adventure.generation.route_map.report import (
    ROUTE_MAP_REPORT_KEY,
    route_map_block,
)
from cyo_adventure.generation.route_map.shelf import StoryCard, read_card
from cyo_adventure.publishing.state_machine import Status, Visibility

if TYPE_CHECKING:
    import uuid

    from sqlalchemy.ext.asyncio import AsyncSession

__all__ = ["Shelf", "load_shelf"]

# Cards the planner is shown. Each costs about a hundred tokens.
_MAX_CARDS: Final = 40
# Books whose sparks and layouts count as recent.
_RECENT_BOOKS: Final = 12


@dataclass(frozen=True, slots=True)
class Shelf:
    """What the next book has to stay away from.

    Attributes:
        cards (tuple[StoryCard, ...]): Books the family can read, newest first.
        recent_sparks (tuple[str, ...]): Spark keys of the latest books made,
            published or not.
        layouts (dict[str, int]): How many of the latest books used each layout.
    """

    cards: tuple[StoryCard, ...] = ()
    recent_sparks: tuple[str, ...] = ()
    layouts: dict[str, int] = field(default_factory=dict)


async def load_shelf(session: AsyncSession, family_id: uuid.UUID | None) -> Shelf:
    """Read the shelf of one family.

    Args:
        session: The open session.
        family_id: The family, or None for a book made for no family in
            particular, which is compared with the shared catalog alone.

    Returns:
        Shelf: The family's own books and the shared catalog's.
    """
    shared = Storybook.visibility == Visibility.CATALOG.value
    visible = (
        shared if family_id is None else or_(Storybook.family_id == family_id, shared)
    )
    # #CRITICAL: security: only books this family can already open are described
    # to its planner. An unpublished draft may still echo what a brother or sister
    # asked for in their own words, and another family's private book is none of
    # this family's business.
    # #VERIFY: tests/integration/test_route_map_shelf.py::
    # test_load_shelf_shows_only_books_the_family_can_open.
    readable = await session.execute(
        select(
            StorybookVersion.blob["title"],
            StorybookVersion.blob["metadata"]["themes"],
            StorybookVersion.validation_report,
        )
        .join(
            Storybook,
            and_(
                Storybook.id == StorybookVersion.storybook_id,
                Storybook.current_published_version == StorybookVersion.version,
            ),
        )
        .where(
            visible,
            Storybook.status == Status.PUBLISHED.value,
            StorybookVersion.approved_by.is_not(None),
        )
        .order_by(StorybookVersion.created_at.desc(), StorybookVersion.storybook_id)
        .limit(_MAX_CARDS)
    )
    # The titles of drafts stay out, but the closed-vocabulary keys behind them do
    # not: without them, three requests approved in one evening would all start
    # from the same place.
    latest = await session.execute(
        select(StorybookVersion.storybook_id, StorybookVersion.validation_report)
        .join(Storybook, Storybook.id == StorybookVersion.storybook_id)
        .where(
            visible, StorybookVersion.validation_report.has_key(ROUTE_MAP_REPORT_KEY)
        )
        .order_by(StorybookVersion.created_at.desc(), StorybookVersion.storybook_id)
        .limit(_RECENT_BOOKS)
    )
    # #ASSUME: data-integrity: the title and themes come out of a JSON document
    # and the report is a free-form column, so nothing here trusts their shape.
    # #VERIFY: tests/unit/test_route_map_job.py::
    # test_load_shelf_tolerates_rows_of_any_shape.
    cards = tuple(
        read_card(
            route_map_block(report).get("card"),
            title=title,
            themes=cast("list[str]", themes) if isinstance(themes, list) else (),
        )
        for title, themes, report in readable.all()
        if isinstance(title, str) and title
    )
    sparks: list[str] = []
    layouts: dict[str, int] = {}
    seen: set[str] = set()
    for storybook_id, report in latest.all():
        if storybook_id in seen:
            continue
        seen.add(storybook_id)
        block = route_map_block(report)
        sparks.extend(read_card(block.get("card"), title="", themes=()).sparks)
        layout = block.get("map")
        if isinstance(layout, str):
            layouts[layout] = layouts.get(layout, 0) + 1
    return Shelf(cards=cards, recent_sparks=tuple(sparks), layouts=layouts)
