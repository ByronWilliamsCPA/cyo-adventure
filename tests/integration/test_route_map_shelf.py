"""The shelf query against a real database: who may be shown which book."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import pytest

from cyo_adventure.db.models import Family, Storybook, StorybookVersion, User
from cyo_adventure.generation.route_map.library import load_shelf

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

pytestmark = pytest.mark.asyncio

_START = datetime(2026, 1, 1, tzinfo=UTC)


async def _family(session: AsyncSession, name: str) -> tuple[uuid.UUID, uuid.UUID]:
    """Create a family with one guardian and return both ids."""
    family = Family(id=uuid.uuid4(), name=name)
    session.add(family)
    await session.flush()
    guardian = User(
        id=uuid.uuid4(),
        family_id=family.id,
        role="guardian",
        authn_subject=f"sub-{name}",
        email=f"{name}@example.com",
    )
    session.add(guardian)
    await session.flush()
    return family.id, guardian.id


async def _book(
    session: AsyncSession,
    title: str,
    owner: tuple[uuid.UUID, uuid.UUID],
    day: int,
    **changes: Any,
) -> None:
    """Create a book with one version; published and approved unless told not to."""
    family_id, guardian_id = owner
    published = changes.get("status", "published") == "published"
    session.add(
        Storybook(
            id=f"s_{title}",
            family_id=family_id,
            status=changes.get("status", "published"),
            visibility=changes.get("visibility", "family"),
            current_published_version=1 if published else None,
        )
    )
    await session.flush()
    session.add(
        StorybookVersion(
            storybook_id=f"s_{title}",
            version=1,
            blob={"title": title, "metadata": {"themes": ["friendship"]}},
            validation_report=changes.get("report"),
            approved_by=changes.get("approved_by", guardian_id),
            created_at=_START + timedelta(days=day),
        )
    )
    await session.flush()


def _report(layout: str, spark: str) -> dict[str, object]:
    return {
        "ok": True,
        "route_map": {"map": layout, "card": {"premise": "p", "sparks": [spark]}},
    }


async def test_load_shelf_shows_only_books_the_family_can_open(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    async with sessions() as session:
        ours, theirs = await _family(session, "ours"), await _family(session, "theirs")
        await _book(session, "ours-old", ours, 1)
        await _book(session, "ours-new", ours, 5, report=_report("m1", "k1"))
        await _book(session, "ours-draft", ours, 6, status="draft")
        await _book(session, "ours-unapproved", ours, 7, approved_by=None)
        await _book(session, "theirs-private", theirs, 8)
        await _book(session, "shared", theirs, 3, visibility="catalog")

        shelf = await load_shelf(session, ours[0])
        shared_only = await load_shelf(session, None)

    assert [card.title for card in shelf.cards] == ["ours-new", "shared", "ours-old"]
    assert shelf.cards[0].premise == "p"
    assert shelf.cards[2].themes == ("friendship",)
    assert [card.title for card in shared_only.cards] == ["shared"]


async def test_load_shelf_counts_layouts_and_sparks_of_drafts_too(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    async with sessions() as session:
        ours, theirs = await _family(session, "ours"), await _family(session, "theirs")
        await _book(
            session, "draft", ours, 2, status="in_review", report=_report("m1", "k1")
        )
        await _book(session, "done", ours, 1, report=_report("m1", "k2"))
        await _book(session, "filled", ours, 4, report={"ok": True})
        await _book(session, "private", theirs, 3, report=_report("m2", "k3"))

        shelf = await load_shelf(session, ours[0])

    assert shelf.layouts == {"m1": 2}
    assert shelf.recent_sparks == ("k1", "k2")
    assert "draft" not in [card.title for card in shelf.cards]
