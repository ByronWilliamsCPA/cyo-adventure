"""Integration tests for the family reading summary (real database)."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from cyo_adventure.db.models import Completion, ReadingState
from tests.integration.conftest import Seed, Stranger, auth

if TYPE_CHECKING:
    from httpx import AsyncClient
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

_SUMMARY = "/api/v1/families/me/reading-summary"


async def test_reading_summary_never_includes_another_familys_child(
    client: AsyncClient,
    sessions: async_sessionmaker[AsyncSession],
    seed: Seed,
    stranger: Stranger,
) -> None:
    """Each guardian sees their own children and their own children's counts."""
    async with sessions() as session:
        session.add(
            ReadingState(
                child_profile_id=seed.child_profile_id,
                storybook_id=seed.storybook_id,
                version=seed.version,
                current_node="n_start",
            )
        )
        session.add(
            Completion(
                child_profile_id=seed.child_profile_id,
                storybook_id=seed.storybook_id,
                version=seed.version,
                ending_id="e_treasure_found",
            )
        )
        await session.commit()

    for token, own_child in (
        (seed.other_guardian_token, seed.other_child_profile_id),
        (stranger.guardian_token, stranger.child_profile_id),
    ):
        resp = await client.get(_SUMMARY, headers=auth(token))
        assert resp.status_code == 200, resp.text
        children = resp.json()["children"]
        assert [c["profile_id"] for c in children] == [str(own_child)]
        assert children[0]["books_started"] == 0
        assert children[0]["total_endings_found"] == 0

    own = await client.get(_SUMMARY, headers=auth(seed.guardian_token))
    assert own.status_code == 200, own.text
    assert [c["profile_id"] for c in own.json()["children"]] == [
        str(seed.child_profile_id)
    ]
    assert own.json()["children"][0]["total_endings_found"] == 1
