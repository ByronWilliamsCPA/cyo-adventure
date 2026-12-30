"""Integration tests for the guardian notification feed and stream."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from cyo_adventure.core.config import settings
from tests.integration.conftest import Seed, Stranger, auth

if TYPE_CHECKING:
    from httpx import AsyncClient

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

_FEED = "/api/v1/notifications"
_STREAM = "/api/v1/notifications/stream"


async def _raise_a_notification_for_family_a(client: AsyncClient, seed: Seed) -> None:
    """Family A's child asks for a story, which notifies family A's guardians."""
    resp = await client.post(
        "/api/v1/story-requests",
        json={
            "profile_id": str(seed.child_profile_id),
            "request_text": "a curious cat",
        },
        headers=auth(seed.child_token),
    )
    assert resp.status_code == 201, resp.text


async def test_feed_never_includes_another_familys_events(
    client: AsyncClient, seed: Seed, stranger: Stranger
) -> None:
    await _raise_a_notification_for_family_a(client, seed)

    for token in (seed.other_guardian_token, stranger.guardian_token):
        resp = await client.get(_FEED, headers=auth(token))
        assert resp.status_code == 200, resp.text
        assert resp.json()["notifications"] == []

    own = await client.get(_FEED, headers=auth(seed.guardian_token))
    assert own.status_code == 200, own.text
    assert len(own.json()["notifications"]) == 1


async def test_stream_never_includes_another_familys_events(
    client: AsyncClient,
    seed: Seed,
    stranger: Stranger,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The stream self-closes after max_seconds, so a short bound lets the
    # whole body be read.
    monkeypatch.setattr(settings, "notification_stream_poll_seconds", 0.5)
    monkeypatch.setattr(settings, "notification_stream_max_seconds", 1.0)
    await _raise_a_notification_for_family_a(client, seed)

    for token in (seed.other_guardian_token, stranger.guardian_token):
        resp = await client.get(_STREAM, headers=auth(token))
        assert resp.status_code == 200, resp.text
        assert resp.text != ""
        assert "event: notification" not in resp.text

    own = await client.get(_STREAM, headers=auth(seed.guardian_token))
    assert own.status_code == 200, own.text
    assert "event: notification" in own.text
