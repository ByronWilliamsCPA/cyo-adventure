"""Integration tests for the profiles API (C4a-2).

List scoping follows the authorization matrix: a guardian sees every profile
in their own family, a child sees only their own, and nobody sees another
family's rows.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import pytest
from sqlalchemy import select

from cyo_adventure.core.config import settings
from cyo_adventure.db.models import (
    ChildProfile,
    Completion,
    Family,
    KwsVerification,
    StorybookAssignment,
    User,
)
from tests.integration.conftest import Seed, Stranger, auth, mint_device_token

if TYPE_CHECKING:
    from httpx import AsyncClient
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker


@pytest.mark.integration
@pytest.mark.asyncio
async def test_list_requires_authentication(client: AsyncClient) -> None:
    """GET /profiles without a bearer is a 401."""
    resp = await client.get("/api/v1/profiles")
    assert resp.status_code == 401


@pytest.mark.integration
@pytest.mark.asyncio
async def test_guardian_lists_own_family_profiles(
    client: AsyncClient, seed: Seed
) -> None:
    """A guardian sees all of their family's profiles and nothing else."""
    resp = await client.get("/api/v1/profiles", headers=auth(seed.guardian_token))
    assert resp.status_code == 200, resp.text
    profiles = resp.json()["profiles"]
    assert [p["display_name"] for p in profiles] == ["Reader A"]
    row = profiles[0]
    assert row["id"] == str(seed.child_profile_id)
    assert row["age_band"] == "10-13"
    assert row["reading_level_cap"] == pytest.approx(99.0)
    assert row["avatar"] is None
    assert row["tts_enabled"] is False
    assert "created_at" in row


@pytest.mark.integration
@pytest.mark.asyncio
async def test_child_lists_only_own_profile(client: AsyncClient, seed: Seed) -> None:
    """A child token resolves to exactly its own profile."""
    resp = await client.get("/api/v1/profiles", headers=auth(seed.child_token))
    assert resp.status_code == 200, resp.text
    profiles = resp.json()["profiles"]
    assert [p["id"] for p in profiles] == [str(seed.child_profile_id)]


@pytest.mark.integration
@pytest.mark.asyncio
async def test_device_grant_lists_own_family_profiles(
    client: AsyncClient, seed: Seed
) -> None:
    """A device grant lists its own family's profiles, shaped like the guardian view.

    ADR-014 phase 2: the kid picker needs name/avatar/has_pin for every
    profile in the authorized device's family, without a live guardian
    bearer. Another family's profile must never appear.
    """
    device_token = await mint_device_token(client, seed.guardian_token)
    resp = await client.get("/api/v1/profiles", headers=auth(device_token))
    assert resp.status_code == 200, resp.text
    profiles = resp.json()["profiles"]
    ids = {p["id"] for p in profiles}
    assert str(seed.child_profile_id) in ids
    assert str(seed.other_child_profile_id) not in ids

    row = next(p for p in profiles if p["id"] == str(seed.child_profile_id))
    assert row["display_name"] == "Reader A"
    assert "avatar" in row
    assert "has_pin" in row


@pytest.mark.integration
@pytest.mark.asyncio
async def test_profileless_child_gets_empty_list(
    client: AsyncClient, seed: Seed
) -> None:
    """A child with no assigned profile gets an empty list, not an error."""
    del seed  # fixture seeds the child-noprofile user
    resp = await client.get("/api/v1/profiles", headers=auth("child-noprofile"))
    assert resp.status_code == 200, resp.text
    assert resp.json()["profiles"] == []


@pytest.mark.integration
@pytest.mark.asyncio
async def test_guardian_creates_profile(client: AsyncClient, seed: Seed) -> None:
    """A guardian creates a profile; it is echoed back and then listed."""
    resp = await client.post(
        "/api/v1/profiles",
        json={"display_name": "  Nova  ", "age_band": "5-8", "avatar": "fox"},
        headers=auth(seed.guardian_token),
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["display_name"] == "Nova"  # whitespace stripped
    assert body["age_band"] == "5-8"
    assert body["reading_level_cap"] == pytest.approx(99.0)
    assert body["avatar"] == "fox"
    assert body["tts_enabled"] is False

    listed = await client.get("/api/v1/profiles", headers=auth(seed.guardian_token))
    names = [p["display_name"] for p in listed.json()["profiles"]]
    assert names == ["Reader A", "Nova"]


@pytest.mark.integration
@pytest.mark.asyncio
async def test_child_cannot_create_profile(client: AsyncClient, seed: Seed) -> None:
    """A child token is rejected with 403 before any write."""
    resp = await client.post(
        "/api/v1/profiles",
        json={"display_name": "Nova", "age_band": "5-8"},
        headers=auth(seed.child_token),
    )
    assert resp.status_code == 403


@pytest.mark.integration
@pytest.mark.asyncio
async def test_create_profile_requires_recorded_consent(
    client: AsyncClient,
    sessions: async_sessionmaker[AsyncSession],
    seed: Seed,
) -> None:
    """A guardian with no recorded VPC consent cannot create a profile (400).

    Phase 2 / ADR-018 D1: seed's own guardians are pre-consented (see
    conftest.py::_consented) so this test seeds its own, deliberately
    unconsented, guardian instead.
    """
    _ = seed
    async with sessions() as session:
        family = Family(name="Unconsented Family")
        session.add(family)
        await session.flush()
        session.add(
            User(
                family_id=family.id,
                role="guardian",
                authn_subject="unconsented-guardian",
            )
        )
        await session.commit()

    resp = await client.post(
        "/api/v1/profiles",
        json={"display_name": "Nova", "age_band": "5-8"},
        headers=auth("unconsented-guardian"),
    )
    assert resp.status_code == 400, resp.text


async def _verify_guardian(
    sessions: async_sessionmaker[AsyncSession],
    authn_subject: str,
    *,
    kws_environment: str = "test",
    status: str = "verified",
) -> None:
    """Write the verification row a completed KWS flow would have left behind.

    Constructed directly rather than driven through the send leg: the gate
    under test reads the row, and going through KWS would put an HTTP double
    between these tests and the thing they are actually asserting.

    Args:
        sessions: The session factory fixture.
        authn_subject: The guardian to attribute the attempt to.
        kws_environment: Which environment produced it.
        status: The attempt's resolution.
    """
    async with sessions() as session:
        user_id = await session.scalar(
            select(User.id).where(User.authn_subject == authn_subject)
        )
        assert user_id is not None, authn_subject
        session.add(
            KwsVerification(
                id=uuid.uuid4(),
                user_id=user_id,
                kws_environment=kws_environment,
                status=status,
                requested_at=datetime.now(UTC),
                resolved_at=(
                    None if status == "sent" else datetime.now(UTC) - timedelta(hours=1)
                ),
                enabled_methods=["credit_card"],
                location="US",
            )
        )
        await session.commit()


@pytest.mark.integration
@pytest.mark.asyncio
async def test_create_profile_requires_a_usable_verification_when_required(
    client: AsyncClient, seed: Seed, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A consent record alone stops being enough once verification is required.

    The seeded guardians are pre-consented and have never verified, which is
    exactly the shape of an account that predates ADR-018 D1's verification
    leg, so this also pins what happens to the installed base when the flag
    is switched on: blocked until they verify, never silently admitted.
    """
    monkeypatch.setattr(settings, "kws_verification_required", True)
    monkeypatch.setattr(settings, "kws_accept_test_evidence", True)

    resp = await client.post(
        "/api/v1/profiles",
        json={"display_name": "Nova", "age_band": "5-8"},
        headers=auth(seed.guardian_token),
    )

    assert resp.status_code == 400, resp.text
    assert "verification" in resp.text


@pytest.mark.integration
@pytest.mark.asyncio
async def test_create_profile_allows_a_verified_guardian(
    client: AsyncClient,
    sessions: async_sessionmaker[AsyncSession],
    seed: Seed,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A verified, consented guardian passes both halves of the gate."""
    monkeypatch.setattr(settings, "kws_verification_required", True)
    monkeypatch.setattr(settings, "kws_environment", "test")
    monkeypatch.setattr(settings, "kws_accept_test_evidence", True)
    await _verify_guardian(sessions, seed.guardian_token)

    resp = await client.post(
        "/api/v1/profiles",
        json={"display_name": "Nova", "age_band": "5-8"},
        headers=auth(seed.guardian_token),
    )

    assert resp.status_code == 201, resp.text


@pytest.mark.integration
@pytest.mark.asyncio
async def test_create_profile_refuses_test_evidence_that_was_not_opted_into(
    client: AsyncClient,
    sessions: async_sessionmaker[AsyncSession],
    seed: Seed,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The same verified row stops counting when Test evidence is not accepted.

    The pair with the test above is the point: identical database state, and
    the answer flips on ``kws_accept_test_evidence`` alone. That is what makes
    the setting a control rather than a label, and it is the property O-123
    requires to ship in the same change as the gate that reads it.
    """
    monkeypatch.setattr(settings, "kws_verification_required", True)
    monkeypatch.setattr(settings, "kws_environment", "test")
    monkeypatch.setattr(settings, "kws_accept_test_evidence", False)
    await _verify_guardian(sessions, seed.guardian_token)

    resp = await client.post(
        "/api/v1/profiles",
        json={"display_name": "Nova", "age_band": "5-8"},
        headers=auth(seed.guardian_token),
    )

    assert resp.status_code == 400, resp.text


@pytest.mark.integration
@pytest.mark.asyncio
async def test_create_profile_ignores_an_unresolved_verification(
    client: AsyncClient,
    sessions: async_sessionmaker[AsyncSession],
    seed: Seed,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Starting a verification is not completing one.

    A ``sent`` row means an email went out, nothing more; the parent may
    never open it. Counting one would let anyone who can trigger the send
    satisfy the gate without a verification ever happening.
    """
    monkeypatch.setattr(settings, "kws_verification_required", True)
    monkeypatch.setattr(settings, "kws_environment", "test")
    monkeypatch.setattr(settings, "kws_accept_test_evidence", True)
    await _verify_guardian(sessions, seed.guardian_token, status="sent")

    resp = await client.post(
        "/api/v1/profiles",
        json={"display_name": "Nova", "age_band": "5-8"},
        headers=auth(seed.guardian_token),
    )

    assert resp.status_code == 400, resp.text


@pytest.mark.integration
@pytest.mark.asyncio
async def test_update_profile_toggles_processing_restricted(
    client: AsyncClient, seed: Seed
) -> None:
    """PATCH .../profiles/{id} sets and clears the Article 18/21 restrict flag."""
    restrict = await client.patch(
        f"/api/v1/profiles/{seed.child_profile_id}",
        json={"processing_restricted": True},
        headers=auth(seed.guardian_token),
    )
    assert restrict.status_code == 200, restrict.text
    assert restrict.json()["processing_restricted"] is True

    unrestrict = await client.patch(
        f"/api/v1/profiles/{seed.child_profile_id}",
        json={"processing_restricted": False},
        headers=auth(seed.guardian_token),
    )
    assert unrestrict.status_code == 200, unrestrict.text
    assert unrestrict.json()["processing_restricted"] is False


@pytest.mark.integration
@pytest.mark.asyncio
async def test_create_rejects_unknown_age_band(client: AsyncClient, seed: Seed) -> None:
    """An age band outside the six-band vocabulary is a 422."""
    resp = await client.post(
        "/api/v1/profiles",
        json={"display_name": "Nova", "age_band": "4-6"},
        headers=auth(seed.guardian_token),
    )
    assert resp.status_code == 422


@pytest.mark.integration
@pytest.mark.asyncio
async def test_create_rejects_unknown_fields(client: AsyncClient, seed: Seed) -> None:
    """extra=forbid rejects unmodeled body fields."""
    resp = await client.post(
        "/api/v1/profiles",
        json={"display_name": "Nova", "age_band": "5-8", "family_id": "x"},
        headers=auth(seed.guardian_token),
    )
    assert resp.status_code == 422


@pytest.mark.integration
@pytest.mark.asyncio
async def test_guardian_updates_caps_and_clears_avatar(
    client: AsyncClient, seed: Seed
) -> None:
    """PATCH updates provided fields; explicit null clears the avatar."""
    guardian = auth(seed.guardian_token)
    created = await client.post(
        "/api/v1/profiles",
        json={"display_name": "Nova", "age_band": "5-8", "avatar": "fox"},
        headers=guardian,
    )
    pid = created.json()["id"]

    resp = await client.patch(
        f"/api/v1/profiles/{pid}",
        json={"reading_level_cap": 4.5, "age_band": "8-11", "avatar": None},
        headers=guardian,
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["reading_level_cap"] == pytest.approx(4.5)
    assert body["age_band"] == "8-11"
    assert body["avatar"] is None
    assert body["display_name"] == "Nova"  # untouched field survives


@pytest.mark.integration
@pytest.mark.asyncio
async def test_update_omitting_avatar_keeps_it(client: AsyncClient, seed: Seed) -> None:
    """A PATCH that omits avatar leaves the stored avatar unchanged."""
    guardian = auth(seed.guardian_token)
    created = await client.post(
        "/api/v1/profiles",
        json={"display_name": "Nova", "age_band": "5-8", "avatar": "owl"},
        headers=guardian,
    )
    pid = created.json()["id"]

    resp = await client.patch(
        f"/api/v1/profiles/{pid}", json={"tts_enabled": True}, headers=guardian
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["avatar"] == "owl"
    assert resp.json()["tts_enabled"] is True


@pytest.mark.integration
@pytest.mark.asyncio
async def test_create_defaults_reduce_motion_to_false(
    client: AsyncClient, seed: Seed
) -> None:
    """A profile created with no reduce_motion field defaults to off."""
    resp = await client.post(
        "/api/v1/profiles",
        json={"display_name": "Nova", "age_band": "5-8"},
        headers=auth(seed.guardian_token),
    )
    assert resp.status_code == 201, resp.text
    assert resp.json()["reduce_motion"] is False


@pytest.mark.integration
@pytest.mark.asyncio
async def test_guardian_sets_and_clears_reduce_motion(
    client: AsyncClient, seed: Seed
) -> None:
    """A guardian can set reduce_motion on create and flip it via PATCH."""
    guardian = auth(seed.guardian_token)
    created = await client.post(
        "/api/v1/profiles",
        json={"display_name": "Nova", "age_band": "5-8", "reduce_motion": True},
        headers=guardian,
    )
    assert created.status_code == 201, created.text
    assert created.json()["reduce_motion"] is True
    pid = created.json()["id"]

    resp = await client.patch(
        f"/api/v1/profiles/{pid}", json={"reduce_motion": False}, headers=guardian
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["reduce_motion"] is False


@pytest.mark.integration
@pytest.mark.asyncio
async def test_guardian_cannot_update_other_familys_profile(
    client: AsyncClient, seed: Seed
) -> None:
    """Cross-family PATCH is a 403 (authorize_profile), leaking nothing."""
    resp = await client.patch(
        f"/api/v1/profiles/{seed.other_child_profile_id}",
        json={"reading_level_cap": 1.0},
        headers=auth(seed.guardian_token),
    )
    assert resp.status_code == 403


@pytest.mark.integration
@pytest.mark.asyncio
async def test_child_cannot_update_profile(client: AsyncClient, seed: Seed) -> None:
    """A child may not change their own caps."""
    resp = await client.patch(
        f"/api/v1/profiles/{seed.child_profile_id}",
        json={"reading_level_cap": 99.0},
        headers=auth(seed.child_token),
    )
    assert resp.status_code == 403


@pytest.mark.integration
@pytest.mark.asyncio
async def test_update_rejects_malformed_uuid(client: AsyncClient, seed: Seed) -> None:
    """A non-UUID path id is a 422 from parse_uuid."""
    resp = await client.patch(
        "/api/v1/profiles/not-a-uuid",
        json={"tts_enabled": True},
        headers=auth(seed.guardian_token),
    )
    assert resp.status_code == 422


@pytest.mark.integration
@pytest.mark.asyncio
async def test_update_ignores_explicit_null_on_non_avatar_fields(
    client: AsyncClient, seed: Seed
) -> None:
    """Explicit null on a non-avatar field is silently ignored (is not None gate)."""
    guardian = auth(seed.guardian_token)
    created = await client.post(
        "/api/v1/profiles",
        json={"display_name": "Nova", "age_band": "5-8"},
        headers=guardian,
    )
    pid = created.json()["id"]

    resp = await client.patch(
        f"/api/v1/profiles/{pid}",
        json={"age_band": None},
        headers=guardian,
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["age_band"] == "5-8"  # unchanged, null was ignored


@pytest.mark.integration
@pytest.mark.asyncio
async def test_update_rejects_unknown_fields(client: AsyncClient, seed: Seed) -> None:
    """extra=forbid rejects unmodeled body fields on PATCH too."""
    resp = await client.patch(
        f"/api/v1/profiles/{seed.child_profile_id}",
        json={"family_id": "x"},
        headers=auth(seed.guardian_token),
    )
    assert resp.status_code == 422


@pytest.mark.integration
@pytest.mark.asyncio
async def test_create_requires_authentication(client: AsyncClient) -> None:
    """POST /profiles without a bearer is a 401."""
    resp = await client.post(
        "/api/v1/profiles", json={"display_name": "Nova", "age_band": "5-8"}
    )
    assert resp.status_code == 401


@pytest.mark.integration
@pytest.mark.asyncio
async def test_update_requires_authentication(client: AsyncClient, seed: Seed) -> None:
    """PATCH /profiles/{id} without a bearer is a 401."""
    resp = await client.patch(
        f"/api/v1/profiles/{seed.child_profile_id}", json={"tts_enabled": True}
    )
    assert resp.status_code == 401


@pytest.mark.integration
@pytest.mark.asyncio
async def test_admin_cannot_create_profile(client: AsyncClient, seed: Seed) -> None:
    """An admin token is rejected with 403; profile writes are guardian-only."""
    resp = await client.post(
        "/api/v1/profiles",
        json={"display_name": "Nova", "age_band": "5-8"},
        headers=auth(seed.admin_token),
    )
    assert resp.status_code == 403


@pytest.mark.integration
@pytest.mark.asyncio
async def test_admin_cannot_update_profile(client: AsyncClient, seed: Seed) -> None:
    """An admin token may not change caps either (guardian-only writes)."""
    resp = await client.patch(
        f"/api/v1/profiles/{seed.child_profile_id}",
        json={"reading_level_cap": 1.0},
        headers=auth(seed.admin_token),
    )
    assert resp.status_code == 403


@pytest.mark.integration
@pytest.mark.asyncio
async def test_admin_list_is_empty(client: AsyncClient, seed: Seed) -> None:
    """An admin resolves no profile set, so the list is empty, not an error."""
    del seed  # fixture seeds the admin-a user
    resp = await client.get("/api/v1/profiles", headers=auth("admin-a"))
    assert resp.status_code == 200, resp.text
    assert resp.json()["profiles"] == []


@pytest.mark.integration
@pytest.mark.asyncio
async def test_create_rejects_unknown_avatar(client: AsyncClient, seed: Seed) -> None:
    """An avatar id outside the illustrated catalog is a 422 (closed vocabulary)."""
    resp = await client.post(
        "/api/v1/profiles",
        json={"display_name": "Nova", "age_band": "5-8", "avatar": "not-a-glyph"},
        headers=auth(seed.guardian_token),
    )
    assert resp.status_code == 422


@pytest.mark.integration
@pytest.mark.asyncio
async def test_create_display_name_length_boundaries(
    client: AsyncClient, seed: Seed
) -> None:
    """Names of 1 and 120 chars pass; 121 chars and whitespace-only are 422."""
    guardian = auth(seed.guardian_token)
    ok_short = await client.post(
        "/api/v1/profiles",
        json={"display_name": "N", "age_band": "5-8"},
        headers=guardian,
    )
    assert ok_short.status_code == 201, ok_short.text
    ok_long = await client.post(
        "/api/v1/profiles",
        json={"display_name": "x" * 120, "age_band": "5-8"},
        headers=guardian,
    )
    assert ok_long.status_code == 201, ok_long.text
    too_long = await client.post(
        "/api/v1/profiles",
        json={"display_name": "x" * 121, "age_band": "5-8"},
        headers=guardian,
    )
    assert too_long.status_code == 422
    whitespace_only = await client.post(
        "/api/v1/profiles",
        json={"display_name": "   ", "age_band": "5-8"},
        headers=guardian,
    )
    assert whitespace_only.status_code == 422


@pytest.mark.integration
@pytest.mark.asyncio
async def test_create_reading_cap_boundaries(client: AsyncClient, seed: Seed) -> None:
    """Caps of 0.0 and 99.0 pass; below 0 and above 99 are 422."""
    guardian = auth(seed.guardian_token)
    at_zero = await client.post(
        "/api/v1/profiles",
        json={"display_name": "Nova", "age_band": "5-8", "reading_level_cap": 0.0},
        headers=guardian,
    )
    assert at_zero.status_code == 201, at_zero.text
    assert at_zero.json()["reading_level_cap"] == pytest.approx(0.0)
    at_max = await client.post(
        "/api/v1/profiles",
        json={"display_name": "Nova2", "age_band": "5-8", "reading_level_cap": 99.0},
        headers=guardian,
    )
    assert at_max.status_code == 201, at_max.text
    below_zero = await client.post(
        "/api/v1/profiles",
        json={"display_name": "Nova3", "age_band": "5-8", "reading_level_cap": -0.5},
        headers=guardian,
    )
    assert below_zero.status_code == 422
    above_max = await client.post(
        "/api/v1/profiles",
        json={"display_name": "Nova4", "age_band": "5-8", "reading_level_cap": 99.5},
        headers=guardian,
    )
    assert above_max.status_code == 422


@pytest.mark.integration
@pytest.mark.asyncio
async def test_update_rejects_unknown_age_band(client: AsyncClient, seed: Seed) -> None:
    """PATCH with an age band outside the vocabulary is a 422, like POST."""
    resp = await client.patch(
        f"/api/v1/profiles/{seed.child_profile_id}",
        json={"age_band": "4-6"},
        headers=auth(seed.guardian_token),
    )
    assert resp.status_code == 422


@pytest.mark.integration
@pytest.mark.asyncio
async def test_update_display_name(client: AsyncClient, seed: Seed) -> None:
    """PATCH can rename a profile; whitespace is stripped like on create."""
    resp = await client.patch(
        f"/api/v1/profiles/{seed.child_profile_id}",
        json={"display_name": "  Reader A Prime  "},
        headers=auth(seed.guardian_token),
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["display_name"] == "Reader A Prime"


# ---------------------------------------------------------------------------
# P6-07: optional picker PIN (guardian set/clear; write-only hash)
# ---------------------------------------------------------------------------


@pytest.mark.integration
@pytest.mark.asyncio
async def test_set_pin_marks_profile_has_pin(client: AsyncClient, seed: Seed) -> None:
    """A guardian sets a PIN; has_pin flips to true in the echo and the list."""
    guardian = auth(seed.guardian_token)
    created = await client.post(
        "/api/v1/profiles",
        json={"display_name": "Nova", "age_band": "5-8"},
        headers=guardian,
    )
    assert created.status_code == 201, created.text
    assert created.json()["has_pin"] is False  # no PIN by default
    pid = created.json()["id"]

    resp = await client.patch(
        f"/api/v1/profiles/{pid}", json={"pin": "4321"}, headers=guardian
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["has_pin"] is True

    listed = await client.get("/api/v1/profiles", headers=guardian)
    by_id = {p["id"]: p for p in listed.json()["profiles"]}
    assert by_id[pid]["has_pin"] is True


@pytest.mark.integration
@pytest.mark.asyncio
async def test_clear_pin_via_explicit_null(client: AsyncClient, seed: Seed) -> None:
    """An explicit ``"pin": null`` removes the PIN; omitting it keeps it."""
    guardian = auth(seed.guardian_token)
    pid = str(seed.child_profile_id)
    await client.patch(
        f"/api/v1/profiles/{pid}", json={"pin": "4321"}, headers=guardian
    )

    untouched = await client.patch(
        f"/api/v1/profiles/{pid}", json={"tts_enabled": True}, headers=guardian
    )
    assert untouched.status_code == 200, untouched.text
    assert untouched.json()["has_pin"] is True  # omitted pin left unchanged

    cleared = await client.patch(
        f"/api/v1/profiles/{pid}", json={"pin": None}, headers=guardian
    )
    assert cleared.status_code == 200, cleared.text
    assert cleared.json()["has_pin"] is False


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_pin",
    ["123", "123456789", "12a4", "    ", "", "12 34"],
)
async def test_update_rejects_malformed_pin(
    client: AsyncClient, seed: Seed, bad_pin: str
) -> None:
    """Anything but 4-8 ASCII digits is a 422 (PinCode boundary)."""
    resp = await client.patch(
        f"/api/v1/profiles/{seed.child_profile_id}",
        json={"pin": bad_pin},
        headers=auth(seed.guardian_token),
    )
    assert resp.status_code == 422, resp.text


@pytest.mark.integration
@pytest.mark.security
@pytest.mark.asyncio
async def test_malformed_pin_422_never_echoes_submitted_value(
    client: AsyncClient, seed: Seed
) -> None:
    """The 422 body must not repeat the submitted PIN candidate (CWE-209).

    FastAPI's default RequestValidationError handler echoes the raw submitted
    value in each error's ``input`` field; the app-wide handler in ``app.py``
    strips it (keeping ``type``/``loc``/``msg``) so a near-miss PIN, which is
    credential material, can never leak through a validation error.
    """
    candidate = "998877665"  # 9 digits: fails PinCode's max_length, near-miss
    resp = await client.patch(
        f"/api/v1/profiles/{seed.child_profile_id}",
        json={"pin": candidate},
        headers=auth(seed.guardian_token),
    )
    assert resp.status_code == 422, resp.text
    assert candidate not in resp.text
    detail = resp.json()["detail"]
    assert detail, "expected at least one validation error entry"
    for entry in detail:
        assert "input" not in entry
        assert "ctx" not in entry
        assert set(entry) == {"type", "loc", "msg"}


@pytest.mark.integration
@pytest.mark.asyncio
async def test_guardian_cannot_set_pin_on_other_familys_profile(
    client: AsyncClient, seed: Seed
) -> None:
    """Cross-family PIN set is a 403 like any other cross-family PATCH."""
    resp = await client.patch(
        f"/api/v1/profiles/{seed.other_child_profile_id}",
        json={"pin": "4321"},
        headers=auth(seed.guardian_token),
    )
    assert resp.status_code == 403


@pytest.mark.integration
@pytest.mark.asyncio
async def test_child_cannot_set_own_pin(client: AsyncClient, seed: Seed) -> None:
    """A child token may not set or clear a picker PIN (guardian-only write)."""
    resp = await client.patch(
        f"/api/v1/profiles/{seed.child_profile_id}",
        json={"pin": "4321"},
        headers=auth(seed.child_token),
    )
    assert resp.status_code == 403


@pytest.mark.integration
@pytest.mark.asyncio
async def test_pin_hash_never_serialized(client: AsyncClient, seed: Seed) -> None:
    """No profile response ever contains the stored hash, only has_pin.

    Asserts on the RAW response body text, not parsed keys, so an accidental
    rename or nesting of the credential field cannot slip past the check.
    """
    guardian = auth(seed.guardian_token)
    pid = str(seed.child_profile_id)

    patched = await client.patch(
        f"/api/v1/profiles/{pid}", json={"pin": "4321"}, headers=guardian
    )
    assert patched.status_code == 200, patched.text
    assert "pin_hash" not in patched.text
    assert "pbkdf2" not in patched.text

    listed = await client.get("/api/v1/profiles", headers=guardian)
    assert listed.status_code == 200, listed.text
    assert "pin_hash" not in listed.text
    assert "pbkdf2" not in listed.text

    as_child = await client.get("/api/v1/profiles", headers=auth(seed.child_token))
    assert as_child.status_code == 200, as_child.text
    assert "pin_hash" not in as_child.text
    assert "pbkdf2" not in as_child.text


@pytest.mark.integration
@pytest.mark.asyncio
async def test_create_with_content_flag_caps_and_banned_themes(
    client: AsyncClient, seed: Seed
) -> None:
    """G2: a guardian sets per-child flag caps and banned themes on create."""
    resp = await client.post(
        "/api/v1/profiles",
        json={
            "display_name": "Nova",
            "age_band": "8-11",
            "content_flag_caps": {"violence": "none", "scariness": "mild"},
            "banned_themes": ["Spiders", "  Magic  "],
        },
        headers=auth(seed.guardian_token),
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["content_flag_caps"] == {
        "violence": "none",
        "scariness": "mild",
        "peril": None,
    }
    # whitespace-trimmed and lowercased at the API boundary.
    assert body["banned_themes"] == ["spiders", "magic"]


@pytest.mark.integration
@pytest.mark.asyncio
async def test_create_defaults_g2_fields_to_empty(
    client: AsyncClient, seed: Seed
) -> None:
    """A create body with no G2 fields yields no caps and no banned themes."""
    resp = await client.post(
        "/api/v1/profiles",
        json={"display_name": "Nova", "age_band": "8-11"},
        headers=auth(seed.guardian_token),
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["content_flag_caps"] == {
        "violence": None,
        "scariness": None,
        "peril": None,
    }
    assert body["banned_themes"] == []


@pytest.mark.integration
@pytest.mark.asyncio
async def test_create_rejects_unknown_content_flag_level(
    client: AsyncClient, seed: Seed
) -> None:
    """A content_flag_caps value outside the closed vocabulary is a 422."""
    resp = await client.post(
        "/api/v1/profiles",
        json={
            "display_name": "Nova",
            "age_band": "8-11",
            "content_flag_caps": {"violence": "extreme"},
        },
        headers=auth(seed.guardian_token),
    )
    assert resp.status_code == 422


@pytest.mark.integration
@pytest.mark.asyncio
async def test_create_rejects_banned_theme_with_control_characters(
    client: AsyncClient, seed: Seed
) -> None:
    """A banned theme carrying disallowed characters is a 422, not silently kept."""
    resp = await client.post(
        "/api/v1/profiles",
        json={
            "display_name": "Nova",
            "age_band": "8-11",
            "banned_themes": ["spiders\x07;drop table"],
        },
        headers=auth(seed.guardian_token),
    )
    assert resp.status_code == 422


@pytest.mark.integration
@pytest.mark.asyncio
async def test_create_rejects_more_than_twenty_banned_themes(
    client: AsyncClient, seed: Seed
) -> None:
    """More than 20 banned themes is a 422 (mirrors ConceptBrief.content_nogo's cap)."""
    resp = await client.post(
        "/api/v1/profiles",
        json={
            "display_name": "Nova",
            "age_band": "8-11",
            "banned_themes": [f"theme{i}" for i in range(21)],
        },
        headers=auth(seed.guardian_token),
    )
    assert resp.status_code == 422


@pytest.mark.integration
@pytest.mark.asyncio
async def test_update_content_flag_caps_replaces_wholesale(
    client: AsyncClient, seed: Seed
) -> None:
    """PATCH content_flag_caps replaces the stored caps, it does not merge."""
    guardian = auth(seed.guardian_token)
    created = await client.post(
        "/api/v1/profiles",
        json={
            "display_name": "Nova",
            "age_band": "8-11",
            "content_flag_caps": {"violence": "none", "scariness": "mild"},
        },
        headers=guardian,
    )
    pid = created.json()["id"]

    resp = await client.patch(
        f"/api/v1/profiles/{pid}",
        json={"content_flag_caps": {"peril": "mild"}},
        headers=guardian,
    )
    assert resp.status_code == 200, resp.text
    # violence/scariness are gone, not carried over: a wholesale replace.
    assert resp.json()["content_flag_caps"] == {
        "violence": None,
        "scariness": None,
        "peril": "mild",
    }


@pytest.mark.integration
@pytest.mark.asyncio
async def test_update_content_flag_caps_clears_via_explicit_null(
    client: AsyncClient, seed: Seed
) -> None:
    """PATCH with an explicit null clears every content-flag cap."""
    guardian = auth(seed.guardian_token)
    created = await client.post(
        "/api/v1/profiles",
        json={
            "display_name": "Nova",
            "age_band": "8-11",
            "content_flag_caps": {"violence": "none"},
        },
        headers=guardian,
    )
    pid = created.json()["id"]

    resp = await client.patch(
        f"/api/v1/profiles/{pid}", json={"content_flag_caps": None}, headers=guardian
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["content_flag_caps"] == {
        "violence": None,
        "scariness": None,
        "peril": None,
    }


@pytest.mark.integration
@pytest.mark.asyncio
async def test_update_banned_themes_clears_via_explicit_null(
    client: AsyncClient, seed: Seed
) -> None:
    """PATCH with an explicit null clears the banned-themes list."""
    guardian = auth(seed.guardian_token)
    created = await client.post(
        "/api/v1/profiles",
        json={
            "display_name": "Nova",
            "age_band": "8-11",
            "banned_themes": ["spiders"],
        },
        headers=guardian,
    )
    pid = created.json()["id"]

    resp = await client.patch(
        f"/api/v1/profiles/{pid}", json={"banned_themes": None}, headers=guardian
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["banned_themes"] == []


@pytest.mark.integration
@pytest.mark.asyncio
async def test_update_omitting_g2_fields_keeps_them_unchanged(
    client: AsyncClient, seed: Seed
) -> None:
    """A PATCH that omits the G2 fields entirely leaves them untouched."""
    guardian = auth(seed.guardian_token)
    created = await client.post(
        "/api/v1/profiles",
        json={
            "display_name": "Nova",
            "age_band": "8-11",
            "content_flag_caps": {"violence": "none"},
            "banned_themes": ["spiders"],
        },
        headers=guardian,
    )
    pid = created.json()["id"]

    resp = await client.patch(
        f"/api/v1/profiles/{pid}", json={"display_name": "Nova II"}, headers=guardian
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["content_flag_caps"]["violence"] == "none"
    assert body["banned_themes"] == ["spiders"]


@pytest.mark.integration
@pytest.mark.asyncio
async def test_create_and_update_envelope_fields(
    client: AsyncClient, seed: Seed
) -> None:
    """G3 envelope fields round-trip on create, apply on PATCH, null clears."""
    guardian = auth(seed.guardian_token)
    created = await client.post(
        "/api/v1/profiles",
        json={
            "display_name": "Vega",
            "age_band": "8-11",
            "request_auto_approve": True,
            "monthly_request_envelope": 3,
        },
        headers=guardian,
    )
    assert created.status_code == 201, created.text
    body = created.json()
    assert body["request_auto_approve"] is True
    assert body["monthly_request_envelope"] == 3
    pid = body["id"]

    toggled = await client.patch(
        f"/api/v1/profiles/{pid}",
        json={"request_auto_approve": False},
        headers=guardian,
    )
    assert toggled.status_code == 200, toggled.text
    assert toggled.json()["request_auto_approve"] is False
    assert toggled.json()["monthly_request_envelope"] == 3

    cleared = await client.patch(
        f"/api/v1/profiles/{pid}",
        json={"monthly_request_envelope": None},
        headers=guardian,
    )
    assert cleared.status_code == 200, cleared.text
    assert cleared.json()["monthly_request_envelope"] is None


# ---------------------------------------------------------------------------
# W1.4: GET /profiles/story-status (profile-picker "new story ready!" pill,
# design review 4.1 / kid-appeal-implementation-plan.md).
# ---------------------------------------------------------------------------


async def _add_sibling(sessions: async_sessionmaker[AsyncSession], seed: Seed) -> str:
    """Add a second Family A child profile with NO storybook assignment.

    Mirrors ``test_assignments_api.py::_add_sibling``, trimmed to just the
    profile id this module's tests need (no sibling login token).

    Args:
        sessions: The session factory bound to the test engine.
        seed: The seeded fixture data (supplies the Family A id).

    Returns:
        str: The new sibling profile's id.
    """
    async with sessions() as session:
        sibling = ChildProfile(
            family_id=seed.family_id, display_name="Reader A2", age_band="10-13"
        )
        session.add(sibling)
        await session.commit()
        return str(sibling.id)


@pytest.mark.integration
@pytest.mark.asyncio
async def test_story_status_requires_authentication(client: AsyncClient) -> None:
    """GET /profiles/story-status without a bearer is a 401."""
    resp = await client.get("/api/v1/profiles/story-status")
    assert resp.status_code == 401


@pytest.mark.integration
@pytest.mark.asyncio
async def test_story_status_true_for_assignment_within_seven_days(
    client: AsyncClient, seed: Seed
) -> None:
    """The seed's own (freshly created) assignment reads has_new_story=True."""
    resp = await client.get(
        "/api/v1/profiles/story-status", headers=auth(seed.guardian_token)
    )
    assert resp.status_code == 200, resp.text
    statuses = resp.json()["statuses"]
    row = next(s for s in statuses if s["profile_id"] == str(seed.child_profile_id))
    assert row["has_new_story"] is True
    # Boolean-only: no title, no storybook id, no count ever leaks here.
    assert set(row.keys()) == {"profile_id", "has_new_story"}


@pytest.mark.integration
@pytest.mark.asyncio
async def test_story_status_false_for_profile_with_no_assignment(
    client: AsyncClient, seed: Seed, sessions: async_sessionmaker[AsyncSession]
) -> None:
    """A sibling profile with no assignment at all reads has_new_story=False."""
    sibling_id = await _add_sibling(sessions, seed)
    resp = await client.get(
        "/api/v1/profiles/story-status", headers=auth(seed.guardian_token)
    )
    assert resp.status_code == 200, resp.text
    statuses = resp.json()["statuses"]
    row = next(s for s in statuses if s["profile_id"] == sibling_id)
    assert row["has_new_story"] is False


@pytest.mark.integration
@pytest.mark.asyncio
async def test_story_status_excludes_assignment_older_than_seven_days(
    client: AsyncClient, seed: Seed, sessions: async_sessionmaker[AsyncSession]
) -> None:
    """An assignment created more than 7 days ago no longer counts as "new".

    #ASSUME: data-integrity: the 7-day fallback window
    (``api/profiles.py::_NEW_STORY_WINDOW``) is exercised directly here by
    backdating the seed's own assignment row, since the API itself always
    stamps ``created_at`` at insert time (there is no "assign as of a past
    date" endpoint to call instead).
    """
    async with sessions() as session:
        row = await session.get(
            StorybookAssignment, (seed.child_profile_id, seed.storybook_id)
        )
        assert row is not None
        row.created_at = datetime.now(UTC) - timedelta(days=8)
        await session.commit()

    resp = await client.get(
        "/api/v1/profiles/story-status", headers=auth(seed.guardian_token)
    )
    assert resp.status_code == 200, resp.text
    statuses = resp.json()["statuses"]
    row_view = next(
        s for s in statuses if s["profile_id"] == str(seed.child_profile_id)
    )
    assert row_view["has_new_story"] is False


@pytest.mark.integration
@pytest.mark.asyncio
async def test_story_status_cross_family_profile_never_appears(
    client: AsyncClient, seed: Seed
) -> None:
    """Family A's guardian never sees Family B's profile in the response."""
    resp = await client.get(
        "/api/v1/profiles/story-status", headers=auth(seed.guardian_token)
    )
    assert resp.status_code == 200, resp.text
    ids = {s["profile_id"] for s in resp.json()["statuses"]}
    assert str(seed.other_child_profile_id) not in ids


@pytest.mark.integration
@pytest.mark.asyncio
async def test_story_status_device_grant_scoped_to_own_family(
    client: AsyncClient, seed: Seed
) -> None:
    """A device grant sees its own family's pill state and no other family's.

    Mirrors ``test_device_grant_lists_own_family_profiles``: the picker
    (pre-child-session, holding only a device grant) is the primary caller
    this endpoint exists for.
    """
    device_token = await mint_device_token(client, seed.guardian_token)
    resp = await client.get("/api/v1/profiles/story-status", headers=auth(device_token))
    assert resp.status_code == 200, resp.text
    statuses = resp.json()["statuses"]
    ids = {s["profile_id"] for s in statuses}
    assert str(seed.child_profile_id) in ids
    assert str(seed.other_child_profile_id) not in ids
    row = next(s for s in statuses if s["profile_id"] == str(seed.child_profile_id))
    assert row["has_new_story"] is True


@pytest.mark.integration
@pytest.mark.asyncio
async def test_story_status_child_scoped_to_own_profile(
    client: AsyncClient, seed: Seed
) -> None:
    """A child token resolves to exactly its own profile's pill status."""
    resp = await client.get(
        "/api/v1/profiles/story-status", headers=auth(seed.child_token)
    )
    assert resp.status_code == 200, resp.text
    statuses = resp.json()["statuses"]
    assert [s["profile_id"] for s in statuses] == [str(seed.child_profile_id)]


@pytest.mark.integration
@pytest.mark.asyncio
async def test_admin_story_status_is_empty(client: AsyncClient, seed: Seed) -> None:
    """An admin-only token resolves no profile set, so the list is empty."""
    del seed  # fixture seeds the admin-a user
    resp = await client.get("/api/v1/profiles/story-status", headers=auth("admin-a"))
    assert resp.status_code == 200, resp.text
    assert resp.json()["statuses"] == []


# ---------------------------------------------------------------------------
# W3.4 gamification settings (kid-appeal-implementation-plan.md; gamification-
# recommendation-2026-08-01.md section 4)
# ---------------------------------------------------------------------------


@pytest.mark.integration
@pytest.mark.asyncio
async def test_create_defaults_gamification_fields_to_band_default_state(
    client: AsyncClient, seed: Seed
) -> None:
    """A create body with no gamification fields stores null/true/false."""
    resp = await client.post(
        "/api/v1/profiles",
        json={"display_name": "Nova", "age_band": "8-11"},
        headers=auth(seed.guardian_token),
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    # Raw stored values: null means "no override, follow the P-A band
    # default" -- resolution happens only in GET /me/progress.
    assert body["ring_enabled"] is None
    assert body["ring_goal_days"] is None
    assert body["badges_enabled"] is True
    assert body["time_capture_paused"] is False


@pytest.mark.integration
@pytest.mark.asyncio
async def test_update_ring_settings_round_trips(
    client: AsyncClient, seed: Seed
) -> None:
    """PATCH sets ring_enabled/ring_goal_days/badges_enabled/time_capture_paused."""
    guardian = auth(seed.guardian_token)
    created = await client.post(
        "/api/v1/profiles",
        json={"display_name": "Nova", "age_band": "5-8"},
        headers=guardian,
    )
    pid = created.json()["id"]

    resp = await client.patch(
        f"/api/v1/profiles/{pid}",
        json={
            "ring_enabled": True,
            "ring_goal_days": 4,
            "badges_enabled": False,
            "time_capture_paused": True,
        },
        headers=guardian,
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["ring_enabled"] is True
    assert body["ring_goal_days"] == 4
    assert body["badges_enabled"] is False
    assert body["time_capture_paused"] is True


@pytest.mark.integration
@pytest.mark.asyncio
async def test_update_ring_settings_explicit_null_clears_to_band_default(
    client: AsyncClient, seed: Seed
) -> None:
    """An explicit null on ring_enabled/ring_goal_days clears back to null."""
    guardian = auth(seed.guardian_token)
    created = await client.post(
        "/api/v1/profiles",
        json={
            "display_name": "Nova",
            "age_band": "5-8",
            "ring_enabled": True,
            "ring_goal_days": 5,
        },
        headers=guardian,
    )
    pid = created.json()["id"]

    resp = await client.patch(
        f"/api/v1/profiles/{pid}",
        json={"ring_enabled": None, "ring_goal_days": None},
        headers=guardian,
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["ring_enabled"] is None
    assert body["ring_goal_days"] is None


@pytest.mark.integration
@pytest.mark.asyncio
async def test_update_ring_goal_days_rejects_above_six(
    client: AsyncClient, seed: Seed
) -> None:
    """A goal above 6 is a 422: the recommendation's one-guaranteed-free-day cap."""
    guardian = auth(seed.guardian_token)
    created = await client.post(
        "/api/v1/profiles",
        json={"display_name": "Nova", "age_band": "8-11"},
        headers=guardian,
    )
    pid = created.json()["id"]

    resp = await client.patch(
        f"/api/v1/profiles/{pid}",
        json={"ring_goal_days": 7},
        headers=guardian,
    )
    assert resp.status_code == 422


@pytest.mark.integration
@pytest.mark.asyncio
async def test_progress_never_includes_another_familys_reading(
    client: AsyncClient,
    sessions: async_sessionmaker[AsyncSession],
    seed: Seed,
    stranger: Stranger,
) -> None:
    """GET /me/progress counts the calling child's own rows only."""
    async with sessions() as session:
        session.add(
            Completion(
                child_profile_id=seed.child_profile_id,
                storybook_id=seed.storybook_id,
                version=seed.version,
                ending_id="e_treasure_found",
            )
        )
        await session.commit()

    for token in (seed.other_child_token, stranger.child_token):
        resp = await client.get("/api/v1/me/progress", headers=auth(token))
        assert resp.status_code == 200, resp.text
        assert resp.json()["books"] == []
        assert resp.json()["totals"] == {"books_finished": 0, "endings_found": 0}

    own = await client.get("/api/v1/me/progress", headers=auth(seed.child_token))
    assert own.status_code == 200, own.text
    assert own.json()["totals"]["endings_found"] == 1
