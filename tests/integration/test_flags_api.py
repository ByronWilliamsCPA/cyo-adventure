"""Integration tests for the kid flag API (K15) against a real Postgres."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from sqlalchemy import select

from cyo_adventure.db.models import KidFlag
from tests.integration._event_assertions import fetch_events
from tests.integration.conftest import Seed, Stranger, auth

if TYPE_CHECKING:
    from httpx import AsyncClient
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


@pytest.mark.parametrize("caller", ["guardian-b", "child-b", "guardian-c"])
async def test_create_flag_on_another_familys_book_is_403(
    client: AsyncClient,
    sessions: async_sessionmaker[AsyncSession],
    seed: Seed,
    stranger: Stranger,
    caller: str,
) -> None:
    """An own profile cannot raise a flag against another family's book."""
    profile_id, token = {
        "guardian-b": (seed.other_child_profile_id, seed.other_guardian_token),
        "child-b": (seed.other_child_profile_id, seed.other_child_token),
        "guardian-c": (stranger.child_profile_id, stranger.guardian_token),
    }[caller]
    body = {
        "profile_id": str(profile_id),
        "storybook_id": seed.storybook_id,
        "version": seed.version,
        "reason": "scared_me",
    }

    resp = await client.post("/api/v1/flags", json=body, headers=auth(token))

    assert resp.status_code == 403, resp.text
    async with sessions() as session:
        assert (await session.scalars(select(KidFlag))).all() == []
    assert await fetch_events(sessions, "kid_flagged") == []

    # Control: the owning family's child may flag the same book.
    own = await client.post(
        "/api/v1/flags",
        json={**body, "profile_id": str(seed.child_profile_id)},
        headers=auth(seed.child_token),
    )
    assert own.status_code == 201, own.text
