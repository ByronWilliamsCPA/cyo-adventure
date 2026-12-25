"""Integration tests for is_enabled_allowlist_pair (needs a real session)."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from cyo_adventure.db.models import ProviderModelAllowlist
from cyo_adventure.generation import allowlist as allowlist_module
from cyo_adventure.generation.allowlist import is_enabled_allowlist_pair

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


async def test_enabled_pair_is_enabled(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    """An enabled row for the exact pair returns True.

    The default lane is the restrictive ``"family"`` one, so a positive case has
    to name a provider that lane permits. The direct-anthropic case is below.
    """
    async with sessions() as session:
        session.add(
            ProviderModelAllowlist(
                provider="openrouter",
                model_id="deepseek/deepseek-v4-pro",
                enabled=True,
            )
        )
        await session.commit()
        assert await is_enabled_allowlist_pair(
            session, "openrouter", "deepseek/deepseek-v4-pro"
        )


async def test_disabled_pair_is_not_enabled(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    """A disabled row for the exact pair returns False, not a stale True."""
    async with sessions() as session:
        session.add(
            ProviderModelAllowlist(
                provider="anthropic", model_id="claude-sonnet-4-6", enabled=False
            )
        )
        await session.commit()
        assert not await is_enabled_allowlist_pair(
            session, "anthropic", "claude-sonnet-4-6"
        )


async def test_unknown_pair_is_not_enabled(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    """A pair with no row at all returns False (never raises)."""
    async with sessions() as session:
        assert not await is_enabled_allowlist_pair(
            session, "anthropic", "not-a-real-model"
        )


async def test_mock_is_never_a_row_and_therefore_never_enabled(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    """mock has no allowlist row (the CHECK forbids inserting one)."""
    async with sessions() as session:
        assert not await is_enabled_allowlist_pair(session, "mock", "mock")


# ---------------------------------------------------------------------------
# The D1 family-lane rule on the READ path (`UW-C350` part (a))
# ---------------------------------------------------------------------------
#
# Every provider this table may hold has been on the family list since D1 was
# amended on 2026-12-25, so the rule has nothing to refuse unless the list is
# narrowed. These tests narrow it, which stands in for the case the check is
# kept for: a provider added to the table that nobody has ruled on.
#
# "anthropic" is written out as a literal rather than derived from
# `FAMILY_LANE_PROVIDERS` (`AL-591`): a test whose expectation is computed from
# the same constant the production code reads moves whenever that constant moves
# and can never fail.


@pytest.fixture
def anthropic_unlisted(monkeypatch: pytest.MonkeyPatch) -> None:
    """Take the direct Anthropic provider off the family list for one test."""
    monkeypatch.setattr(
        allowlist_module, "FAMILY_LANE_PROVIDERS", frozenset({"openrouter", "modal"})
    )


async def _seed_direct_anthropic(session: AsyncSession, *, enabled: bool) -> None:
    """Insert a direct-anthropic allowlist row at the given enabled state.

    FLUSHED, never committed: the row is visible to `is_enabled_allowlist_pair`,
    which reads through this same session, and gone when the session closes.
    """
    session.add(
        ProviderModelAllowlist(
            provider="anthropic", model_id="claude-sonnet-4-6", enabled=enabled
        )
    )
    await session.flush()


async def test_a_direct_anthropic_pair_is_selectable_for_families(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    """The amended ruling, on the read path the authoring-plan endpoint trusts."""
    async with sessions() as session:
        await _seed_direct_anthropic(session, enabled=True)
        assert await is_enabled_allowlist_pair(
            session, "anthropic", "claude-sonnet-4-6"
        )


@pytest.mark.usefixtures("anthropic_unlisted")
async def test_family_lane_refuses_an_enabled_row_it_forbids(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    """An enabled row for a forbidden provider is still False on the family lane.

    The row says enabled, and the answer is still no, because a kid- or
    guardian-triggered job may not reach a provider the lane rule does not name,
    whatever the table says.
    """
    async with sessions() as session:
        await _seed_direct_anthropic(session, enabled=True)
        assert not await is_enabled_allowlist_pair(
            session, "anthropic", "claude-sonnet-4-6", lane="family"
        )


@pytest.mark.usefixtures("anthropic_unlisted")
async def test_the_default_lane_is_the_restrictive_one(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    """A caller that names no lane gets the family answer, not an exemption.

    Mirrors `build_provider`'s default so a call site added later is restricted
    by omission rather than exempt by omission.
    """
    async with sessions() as session:
        await _seed_direct_anthropic(session, enabled=True)
        assert not await is_enabled_allowlist_pair(
            session, "anthropic", "claude-sonnet-4-6"
        )


@pytest.mark.usefixtures("anthropic_unlisted")
async def test_admin_lane_accepts_an_enabled_row_the_family_lane_forbids(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    """Out-of-band admin generation may use a leg families may not.

    The rule is about family-triggered work only, so the lane has to be a
    parameter: hardcoding the family rule inside the helper would make this
    legitimate answer unreachable.
    """
    async with sessions() as session:
        await _seed_direct_anthropic(session, enabled=True)
        assert await is_enabled_allowlist_pair(
            session, "anthropic", "claude-sonnet-4-6", lane="admin"
        )


@pytest.mark.usefixtures("anthropic_unlisted")
async def test_admin_lane_still_requires_the_row_to_be_enabled(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    """The admin lane relaxes the lane rule, never the enabled check.

    Without this, ``lane="admin"`` would read as a general bypass of the
    allowlist rather than as an exemption from one specific rule.
    """
    async with sessions() as session:
        await _seed_direct_anthropic(session, enabled=False)
        assert not await is_enabled_allowlist_pair(
            session, "anthropic", "claude-sonnet-4-6", lane="admin"
        )
