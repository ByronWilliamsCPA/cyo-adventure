"""The at-rest half of the family-lane rule (`UW-C350`(b)).

``ck_provider_model_allowlist_enabled_family_lane`` says: an allowlist row whose
provider is outside the family lane may EXIST, but may not be ENABLED. It was
added by ``20260823160000`` and last set by
``20261225120000_permit_direct_anthropic_on_the_family_lane.sql``. These tests
build a database from the whole ``supabase/migrations/*.sql`` chain (so the
constraint is judged in the company of the rows the seed migrations actually
leave behind) and exercise the predicate from the outside, through raw SQL
rather than through the API router or the ORM, because a non-API writer is the
only thing this constraint exists to stop.

Five claims, one test each:

1. An ENABLED row naming a provider nobody has ruled on is rejected.
2. A DISABLED row naming the same provider is accepted by this constraint.
3. The rows the migration chain seeds satisfy the constraint, i.e. the ALTER
   does not fail on apply against a real database.
4. Those seeded rows are the ones ``DEFAULT_ALLOWLIST`` says they are.
5. The SQL literals in the constraint still agree with the Python constants
   they were copied from.

Since the 2026-12-25 amendment of D1 every provider the table may hold is
permitted to families, so claims 1 and 2 need a provider the sibling
``ck_provider_model_allowlist_provider`` constraint would refuse first. They
drop that sibling inside a transaction that is always rolled back, which is
exactly the state a migration adding a provider would create if its author
updated one constraint and forgot the other.

Test 5 is the drift detector. Per `AL-591`, a test that reads its expectation
from the same source as the code under test cannot discriminate; this one
reads ``FAMILY_LANE_PROVIDERS`` and ``ALLOWLIST_PROVIDERS`` from the Python
source and compares them against text Postgres deparsed from the migration,
which are genuinely two sources. Editing either constant alone fails it, and
so does editing the migration alone.
"""

from __future__ import annotations

import re
import uuid

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from cyo_adventure.generation.allowlist import ALLOWLIST_PROVIDERS, DEFAULT_ALLOWLIST
from cyo_adventure.generation.provider import FAMILY_LANE_PROVIDERS
from tests.integration._migration_utils import create_migrated_database

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

_CONSTRAINT = "ck_provider_model_allowlist_enabled_family_lane"

# A provider no one has ruled on. Not a member of either Python constant, which
# each test that uses it asserts, so the name cannot quietly become a real one.
_UNRULED_PROVIDER = "someday"

_PROVIDER_CHECK = "ck_provider_model_allowlist_provider"

# Lets the unruled provider reach the constraint under test. Always issued
# inside a transaction that is rolled back.
_ADMIT_ANY_PROVIDER = text(
    f"ALTER TABLE provider_model_allowlist DROP CONSTRAINT {_PROVIDER_CHECK}"
)

# Every quoted literal inside a deparsed CHECK expression. The constraint's
# only string literals ARE its permitted provider names, so this captures the
# whole permitted set; a literal added for some other purpose would show up
# here and fail the comparison loudly rather than be skipped.
_SQL_LITERAL_RE = re.compile(r"'([^']*)'")

_INSERT = text(
    "INSERT INTO provider_model_allowlist "
    "(id, provider, model_id, enabled, display_name) "
    "VALUES (:id, :provider, :model_id, :enabled, :display_name)"
)


def _expected_permitted_providers() -> list[str]:
    """The provider set an ENABLED allowlist row may name, derived from Python.

    Not ``FAMILY_LANE_PROVIDERS`` itself: that set contains ``mock``, which
    the sibling ``ck_provider_model_allowlist_provider`` constraint keeps out
    of this table entirely (a CI-only test double is never a billing backend).
    The set the constraint may legally name is therefore the intersection of
    the two, and naming ``mock`` in it would be dead text that reads as a
    permission.

    Returns:
        The permitted provider names, sorted.
    """
    return sorted(FAMILY_LANE_PROVIDERS & set(ALLOWLIST_PROVIDERS))


def _row_params(*, provider: str, model_id: str, enabled: bool) -> dict[str, object]:
    """Build bind parameters for one allowlist row.

    Args:
        provider: The row's provider name.
        model_id: The row's provider-native model id.
        enabled: The enabled state to write.

    Returns:
        A mapping suitable for ``_INSERT``.
    """
    return {
        "id": uuid.uuid4(),
        "provider": provider,
        "model_id": model_id,
        "enabled": enabled,
        "display_name": "written by raw SQL, bypassing the admin API",
    }


async def _constraint_definition(mig_url: str) -> str:
    """Read the live deparsed definition of the family-lane CHECK.

    Args:
        mig_url: URL of a database built by ``create_migrated_database``.

    Returns:
        The ``pg_get_constraintdef`` text for the constraint.

    Raises:
        AssertionError: If the migration chain left no such constraint.
    """
    engine = create_async_engine(mig_url, poolclass=NullPool)
    try:
        async with engine.connect() as conn:
            found = await conn.scalar(
                text(
                    "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
                    "WHERE conrelid = 'public.provider_model_allowlist'::regclass "
                    "AND conname = :name"
                ),
                {"name": _CONSTRAINT},
            )
    finally:
        await engine.dispose()
    assert found is not None, (
        f"{_CONSTRAINT} is absent after applying the full migration chain; "
        "20261225120000_permit_direct_anthropic_on_the_family_lane.sql did not "
        "take effect"
    )
    return str(found)


async def test_an_enabled_row_for_an_unruled_provider_is_rejected(pg_url: str) -> None:
    """A provider off the family list cannot be written enabled, by either verb.

    Both verbs matter and neither implies the other: the INSERT covers a fresh
    row written by a seed script, and the UPDATE covers switching on a row that
    was allowed to exist only because it was off.

    Args:
        pg_url: Public alias for the session-scoped testcontainers Postgres
            URL fixture (``tests/integration/conftest.py``).
    """
    assert _UNRULED_PROVIDER not in FAMILY_LANE_PROVIDERS
    assert _UNRULED_PROVIDER not in ALLOWLIST_PROVIDERS

    mig_url = await create_migrated_database(pg_url, "c350_enabled_rejected")
    engine = create_async_engine(mig_url, poolclass=NullPool)
    try:
        # Params and statement built OUTSIDE the raises blocks below. S5778
        # allows exactly one invocation in the body, and the reason is the
        # point of the test: if `_row_params` or `text` raised, a block
        # containing them would pass without `conn.execute` ever running, so
        # the constraint would go unproven. Same failure family as `AL-592`,
        # one layer down: there the wrong CONSTRAINT can satisfy the
        # assertion, here the wrong CALL can.
        enabled_params = _row_params(
            provider=_UNRULED_PROVIDER, model_id="m-1", enabled=True
        )
        disabled_params = _row_params(
            provider=_UNRULED_PROVIDER, model_id="m-2", enabled=False
        )
        reenable = text(
            "UPDATE provider_model_allowlist SET enabled = true "
            "WHERE provider = :provider"
        )

        async with engine.connect() as conn:
            await conn.execute(_ADMIT_ANY_PROVIDER)
            with pytest.raises(IntegrityError) as insert_err:
                await conn.execute(_INSERT, enabled_params)
            assert _CONSTRAINT in str(insert_err.value)
            await conn.rollback()

            await conn.execute(_ADMIT_ANY_PROVIDER)
            await conn.execute(_INSERT, disabled_params)
            with pytest.raises(IntegrityError) as update_err:
                await conn.execute(reenable, {"provider": _UNRULED_PROVIDER})
            assert _CONSTRAINT in str(update_err.value)
            await conn.rollback()
    finally:
        await engine.dispose()


async def test_a_disabled_row_for_an_unruled_provider_is_accepted(pg_url: str) -> None:
    """The rule is about being enabled, not about existing, and stays editable.

    This is the half that is easy to get wrong in the strict direction. The seed
    migration's ``ON CONFLICT DO NOTHING`` makes a DELETED row come back ENABLED
    on any replay (`AL-589`), so the durable way to withdraw a row is to disable
    it, and a constraint that rejected disabled rows would forbid that.

    Args:
        pg_url: Public alias for the session-scoped testcontainers Postgres
            URL fixture.
    """
    mig_url = await create_migrated_database(pg_url, "c350_disabled_accepted")
    engine = create_async_engine(mig_url, poolclass=NullPool)
    try:
        async with engine.connect() as conn:
            await conn.execute(_ADMIT_ANY_PROVIDER)
            await conn.execute(
                _INSERT,
                _row_params(provider=_UNRULED_PROVIDER, model_id="m-1", enabled=False),
            )
            # An edit that leaves the row disabled must also pass: the admin
            # surface has to stay able to relabel what was withdrawn.
            relabelled = await conn.execute(
                text(
                    "UPDATE provider_model_allowlist "
                    "SET display_name = :label WHERE provider = :provider"
                ),
                {"label": "withdrawn", "provider": _UNRULED_PROVIDER},
            )
            assert relabelled.rowcount == 1
            await conn.rollback()
    finally:
        await engine.dispose()


async def _seeded_rows(mig_url: str) -> dict[tuple[str, str], tuple[bool, str | None]]:
    """Read every allowlist row the migration chain left behind.

    Args:
        mig_url: URL of a database built by ``create_migrated_database``.

    Returns:
        ``(provider, model_id)`` to ``(enabled, display_name)``.
    """
    engine = create_async_engine(mig_url, poolclass=NullPool)
    try:
        async with engine.connect() as conn:
            rows = (
                await conn.execute(
                    text(
                        "SELECT provider, model_id, enabled, display_name "
                        "FROM provider_model_allowlist"
                    )
                )
            ).all()
    finally:
        await engine.dispose()
    return {(row[0], row[1]): (row[2], row[3]) for row in rows}


async def test_the_seeded_rows_satisfy_the_constraint(pg_url: str) -> None:
    """Applying the whole chain succeeds, and leaves rows in both states.

    ``create_migrated_database`` running to completion IS the proof that no
    pre-existing row violates the CHECK: the ALTER would abort the chain
    otherwise. The assertions below guard against that proof being vacuous, by
    requiring the table to hold both an enabled and a disabled row, so an empty
    or all-disabled table cannot pass.

    Args:
        pg_url: Public alias for the session-scoped testcontainers Postgres
            URL fixture.
    """
    mig_url = await create_migrated_database(pg_url, "c350_seeded_rows")
    rows = await _seeded_rows(mig_url)

    permitted = set(_expected_permitted_providers())
    offenders = [
        pair
        for pair, (enabled, _) in rows.items()
        if enabled and pair[0] not in permitted
    ]
    assert not offenders, f"seeded rows violate {_CONSTRAINT}: {offenders}"
    assert {enabled for enabled, _ in rows.values()} == {True, False}


async def test_the_seeded_rows_match_the_code_side_mirror(pg_url: str) -> None:
    """The migrations and ``DEFAULT_ALLOWLIST`` describe the same table.

    They are hand-synced by contract, and until this test the only automated tie
    was a row COUNT on the Python side, which a migration could contradict
    without anything failing.

    Args:
        pg_url: Public alias for the session-scoped testcontainers Postgres
            URL fixture.
    """
    mig_url = await create_migrated_database(pg_url, "c350_seed_mirror")
    rows = await _seeded_rows(mig_url)

    assert rows == {
        (seed.provider, seed.model_id): (seed.enabled, seed.display_name)
        for seed in DEFAULT_ALLOWLIST
    }


async def test_the_constraint_literals_match_the_python_lane_constants(
    pg_url: str,
) -> None:
    """The migration's SQL literals still name the Python-derived provider set.

    The constraint has to spell its permitted providers as SQL literals, which
    is a copy of a Python constant living where nothing imports it. This is
    the mechanical tie that makes the copy's drift a failing test rather than
    a stale comment: it compares the literals Postgres deparsed out of the
    applied migration against
    ``FAMILY_LANE_PROVIDERS & set(ALLOWLIST_PROVIDERS)`` read from the source.
    Adding a provider to either constant, or editing the migration alone,
    fails here naming both sides.

    Args:
        pg_url: Public alias for the session-scoped testcontainers Postgres
            URL fixture.
    """
    mig_url = await create_migrated_database(pg_url, "c350_literal_drift")
    definition = await _constraint_definition(mig_url)

    in_sql = sorted(set(_SQL_LITERAL_RE.findall(definition)))
    in_python = _expected_permitted_providers()
    assert in_sql == in_python, (
        f"{_CONSTRAINT} permits {in_sql}, but FAMILY_LANE_PROVIDERS "
        f"({sorted(FAMILY_LANE_PROVIDERS)}) intersected with "
        f"ALLOWLIST_PROVIDERS ({sorted(ALLOWLIST_PROVIDERS)}) is {in_python}. "
        "Update the constraint and "
        "db/models.py::_FAMILY_LANE_ENABLED_PROVIDER_VALUES together, "
        "in a NEW migration (the Supabase CLI tracks applied migrations by "
        "version, not by content, so editing an applied file is inert)."
    )

    # The predicate must be about the ENABLED state, not about existence. A
    # constraint spelled `provider IN (...)` alone would satisfy the literal
    # comparison above while forbidding the withdrawn rows outright.
    assert "enabled" in definition.lower(), (
        f"{_CONSTRAINT} does not mention `enabled`: {definition}"
    )
