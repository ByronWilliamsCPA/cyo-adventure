"""Integration tests for directional family-connection admin CRUD (WS-J).

Exercises ``/api/v1/admin/family-connections``: the 403 gate, the create/
list/delete round trip, the one-way (non-symmetric) contract, self-connection
rejection, and the duplicate-pair conflict.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, cast

import pytest
from sqlalchemy import select

from cyo_adventure.db.models import ChildProfile, FamilyConnection, User

from ._event_assertions import assert_single_event, fetch_events
from .conftest import Seed, Stranger, auth

if TYPE_CHECKING:
    import uuid

    from httpx import AsyncClient
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

_CONNECTIONS = "/api/v1/admin/family-connections"


async def _other_family_id(client: AsyncClient, seed: Seed) -> str:
    resp = await client.post(
        "/api/v1/admin/families",
        headers=auth(seed.admin_token),
        json={"name": "Connection Target"},
    )
    assert resp.status_code == 201
    return cast("str", resp.json()["id"])


async def test_guardian_gets_403(client: AsyncClient, seed: Seed) -> None:
    """A non-admin guardian is refused list/create (403)."""
    list_resp = await client.get(_CONNECTIONS, headers=auth(seed.guardian_token))
    assert list_resp.status_code == 403

    create_resp = await client.post(
        _CONNECTIONS,
        headers=auth(seed.guardian_token),
        json={
            "family_id": str(seed.family_id),
            "connected_family_id": str(seed.family_id),
        },
    )
    assert create_resp.status_code == 403


async def test_create_list_delete_roundtrip(client: AsyncClient, seed: Seed) -> None:
    """A created connection appears in the list and can be deleted."""
    target = await _other_family_id(client, seed)

    create = await client.post(
        _CONNECTIONS,
        headers=auth(seed.admin_token),
        json={"family_id": str(seed.family_id), "connected_family_id": target},
    )
    assert create.status_code == 201, create.text
    connection_id = create.json()["id"]

    listing = await client.get(_CONNECTIONS, headers=auth(seed.admin_token))
    assert listing.status_code == 200
    ids = [row["id"] for row in listing.json()["connections"]]
    assert connection_id in ids

    delete_resp = await client.delete(
        f"{_CONNECTIONS}/{connection_id}", headers=auth(seed.admin_token)
    )
    assert delete_resp.status_code == 204

    listing_after = await client.get(_CONNECTIONS, headers=auth(seed.admin_token))
    ids_after = [row["id"] for row in listing_after.json()["connections"]]
    assert connection_id not in ids_after


async def test_dual_role_owner_connecting_own_family_is_stamped_admin(
    client: AsyncClient,
    sessions: async_sessionmaker[AsyncSession],
    seed: Seed,
) -> None:
    """A dual-role adult connecting their OWN family is audited as admin (#453).

    A connection spans two families, so there is no single own-family
    relationship for ``acting_role()`` to reflect; the admin-only route stamps
    the capacity that authorized it. Pins the decision documented at the call
    site in ``api/family_connections.py``.
    """
    target = await _other_family_id(client, seed)
    create = await client.post(
        _CONNECTIONS,
        headers=auth(seed.dual_token),
        json={"family_id": str(seed.family_id), "connected_family_id": target},
    )
    assert create.status_code == 201, create.text

    await assert_single_event(
        sessions,
        event_type="family_connection_changed",
        entity_type="family_connection",
        actor_role="admin",
    )


async def test_dual_role_owner_disconnecting_own_family_is_stamped_admin(
    client: AsyncClient,
    sessions: async_sessionmaker[AsyncSession],
    seed: Seed,
) -> None:
    """Removing a connection is audited as admin, like creating one (#453).

    Deletion also tombstones attached disclosure consents, so its audit row is
    the record of who withdrew a cross-family disclosure. Uses ``fetch_events``
    rather than ``assert_single_event`` because create and delete share the
    ``family_connection_changed`` type, so the removal is the second row, not
    the only one; asserting on the last row is what makes this test specific to
    the delete handler.
    """
    target = await _other_family_id(client, seed)
    create = await client.post(
        _CONNECTIONS,
        headers=auth(seed.dual_token),
        json={"family_id": str(seed.family_id), "connected_family_id": target},
    )
    assert create.status_code == 201, create.text

    delete_resp = await client.delete(
        f"{_CONNECTIONS}/{create.json()['id']}", headers=auth(seed.dual_token)
    )
    assert delete_resp.status_code == 204, delete_resp.text

    events = await fetch_events(sessions, "family_connection_changed")
    assert len(events) == 2, f"expected create + delete, found {len(events)}"
    removal = events[-1]
    assert removal.payload["action"] == "removed"
    assert removal.actor_role == "admin"


async def test_directional_not_symmetric(client: AsyncClient, seed: Seed) -> None:
    """family_id -> connected_family_id does not imply the reverse row."""
    target = await _other_family_id(client, seed)

    resp = await client.post(
        _CONNECTIONS,
        headers=auth(seed.admin_token),
        json={"family_id": str(seed.family_id), "connected_family_id": target},
    )
    assert resp.status_code == 201

    # The reverse direction is a DIFFERENT, still-unwritten pair.
    reverse = await client.post(
        _CONNECTIONS,
        headers=auth(seed.admin_token),
        json={"family_id": target, "connected_family_id": str(seed.family_id)},
    )
    assert reverse.status_code == 201

    listing = await client.get(_CONNECTIONS, headers=auth(seed.admin_token))
    pairs = {
        (row["family_id"], row["connected_family_id"])
        for row in listing.json()["connections"]
    }
    assert (str(seed.family_id), target) in pairs
    assert (target, str(seed.family_id)) in pairs


async def test_self_connection_rejected(client: AsyncClient, seed: Seed) -> None:
    """A family cannot connect to itself (422)."""
    resp = await client.post(
        _CONNECTIONS,
        headers=auth(seed.admin_token),
        json={
            "family_id": str(seed.family_id),
            "connected_family_id": str(seed.family_id),
        },
    )
    assert resp.status_code == 422


async def test_duplicate_connection_conflicts(client: AsyncClient, seed: Seed) -> None:
    """Creating the same directional pair twice is rejected (409)."""
    target = await _other_family_id(client, seed)
    body = {"family_id": str(seed.family_id), "connected_family_id": target}

    first = await client.post(_CONNECTIONS, headers=auth(seed.admin_token), json=body)
    assert first.status_code == 201

    second = await client.post(_CONNECTIONS, headers=auth(seed.admin_token), json=body)
    assert second.status_code == 409


async def test_unknown_family_is_404(client: AsyncClient, seed: Seed) -> None:
    """A well-formed but nonexistent family id 404s rather than FK-erroring."""
    resp = await client.post(
        _CONNECTIONS,
        headers=auth(seed.admin_token),
        json={
            "family_id": str(seed.family_id),
            "connected_family_id": "00000000-0000-0000-0000-000000000000",
        },
    )
    assert resp.status_code == 404


async def _connection_between_a_and_b(
    sessions: async_sessionmaker[AsyncSession], seed: Seed, *, consented: bool
) -> uuid.UUID:
    """Insert a connection with family A viewing family B; return its id."""
    async with sessions() as session:
        other = await session.get(ChildProfile, seed.other_child_profile_id)
        assert other is not None
        row = FamilyConnection(
            family_id=seed.family_id, connected_family_id=other.family_id
        )
        if consented:
            users = await session.execute(select(User.authn_subject, User.id))
            ids = dict(users.tuples().all())
            row.consented_by_viewer_user_id = ids["guardian-a"]
            row.consented_by_viewer_at = datetime.now(UTC)
            row.consented_by_sharer_user_id = ids["guardian-b"]
            row.consented_by_sharer_at = datetime.now(UTC)
        session.add(row)
        await session.commit()
        return row.id


async def _consent_columns(
    sessions: async_sessionmaker[AsyncSession], connection_id: uuid.UUID
) -> tuple[object, object, object, object]:
    """Return the four consent columns of one connection."""
    async with sessions() as session:
        row = await session.get(FamilyConnection, connection_id)
        assert row is not None
        return (
            row.consented_by_viewer_user_id,
            row.consented_by_viewer_at,
            row.consented_by_sharer_user_id,
            row.consented_by_sharer_at,
        )


async def test_third_family_guardian_cannot_consent_to_a_connection(
    client: AsyncClient,
    sessions: async_sessionmaker[AsyncSession],
    seed: Seed,
    stranger: Stranger,
) -> None:
    connection_id = await _connection_between_a_and_b(sessions, seed, consented=False)

    resp = await client.post(
        f"/api/v1/family-connections/{connection_id}/consent",
        headers=auth(stranger.guardian_token),
    )

    assert resp.status_code == 403, resp.text
    assert await _consent_columns(sessions, connection_id) == (None, None, None, None)
    assert await fetch_events(sessions, "family_connection_changed") == []


async def test_third_family_guardian_cannot_revoke_a_connections_consent(
    client: AsyncClient,
    sessions: async_sessionmaker[AsyncSession],
    seed: Seed,
    stranger: Stranger,
) -> None:
    connection_id = await _connection_between_a_and_b(sessions, seed, consented=True)
    before = await _consent_columns(sessions, connection_id)

    resp = await client.delete(
        f"/api/v1/family-connections/{connection_id}/consent",
        headers=auth(stranger.guardian_token),
    )

    assert resp.status_code == 403, resp.text
    assert None not in before
    assert await _consent_columns(sessions, connection_id) == before
    assert await fetch_events(sessions, "family_connection_changed") == []


async def test_mine_list_never_shows_another_pairs_connection(
    client: AsyncClient,
    sessions: async_sessionmaker[AsyncSession],
    seed: Seed,
    stranger: Stranger,
) -> None:
    """GET /family-connections/mine holds only connections of the caller's family."""
    connection_id = await _connection_between_a_and_b(sessions, seed, consented=False)

    third = await client.get(
        "/api/v1/family-connections/mine", headers=auth(stranger.guardian_token)
    )
    assert third.status_code == 200, third.text
    assert third.json()["connections"] == []

    # Control: a party to the connection does see it.
    party = await client.get(
        "/api/v1/family-connections/mine", headers=auth(seed.guardian_token)
    )
    assert party.status_code == 200, party.text
    assert str(connection_id) in party.text
