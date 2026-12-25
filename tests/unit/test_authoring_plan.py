"""Unit tests for the authoring-plan service (validation, warnings, job creation)."""

from __future__ import annotations

import random
import uuid
from unittest.mock import AsyncMock, patch

import pytest
from pydantic import ValidationError as PydanticValidationError

from cyo_adventure.api.schemas import AuthoringPlanRequest
from cyo_adventure.core.exceptions import StateTransitionError, ValidationError
from cyo_adventure.db.models import (
    Concept,
    GenerationJob,
    PipelineEvent,
    StoryRequest,
)
from cyo_adventure.diversity.query import (
    DifferentiationLevel,
    SimilarityContext,
    StoryNeighbor,
)
from cyo_adventure.events import Actor, EventType
from cyo_adventure.generation import allowlist as allowlist_module
from cyo_adventure.generation.route_map.library import Shelf
from cyo_adventure.generation.skeleton_match import (
    candidates_for_cell,
    select_skeleton_for_cell,
)
from cyo_adventure.story_requests import authoring_plan
from cyo_adventure.story_requests.authoring_plan import (
    build_authoring_plan,
    eligibility_warnings,
)

# In-cell candidate lists (sorted, as candidates_for_cell returns them) for the
# two cells these tests exercise: 8-11/short/prose holds four production
# skeletons and 13-16/medium/prose holds three. The pick within a cell is a
# weighted-random draw over an unseedable SystemRandom, so tests assert
# membership in the cell rather than a single fixed slug.
_CELL_8_11_SHORT_PROSE = [
    "the-cave-of-echoes",
    "the-half-hour-call",
    "the-locked-carousel",
    "the-robot-fair-sabotage",
]


def _cell_13_16_medium_prose() -> list[str]:
    """The 13-16/medium/prose cell's live membership.

    Read from the selector rather than frozen as a list. These assertions are
    about WHICH CELL the plan resolved to, not about which books happen to be in
    it, and the frozen list broke on every skeleton authored into the cell
    (`UW-C304`).
    """
    from cyo_adventure.generation.skeleton_match import (
        candidates_for_cell,
    )

    return candidates_for_cell("13-16", "medium", "prose")


# The pair the accepted-path tests name. Literals rather than anything derived
# from `FAMILY_LANE_PROVIDERS`, so the expectation cannot move with the constant
# the production code reads (`AL-591`). Every provider an allowlist row may name
# is permitted to families since D1 was amended on 2026-12-25 (`UW-C346`), so the
# forbidden pair is forbidden only inside a test that narrows the list first.
_LANE_OK_PROVIDER = "openrouter"
_LANE_OK_MODEL = "deepseek/deepseek-v4-pro"
_LANE_FORBIDDEN_PROVIDER = "anthropic"
_LANE_FORBIDDEN_MODEL = "claude-sonnet-4-6"


class _FakeResult:
    """A no-op result for the recent-usage query; every test starts with no history."""

    def all(self) -> list[tuple[str | None]]:
        return []


class _FakeSession:
    """Minimal async session double for build_authoring_plan.

    build_authoring_plan now makes up to two scalar() calls in sequence: the
    idempotency lookup first, then (for mechanism='automated_provider') the
    allowlist check inside is_enabled_allowlist_pair. This fake dispatches by
    call order rather than inspecting the statement, mirroring the file's
    existing "ignore the statement" style. ``execute`` backs the recency
    query inside recent_skeleton_usage (WS-C PR2); every unit test starts
    with no history.
    """

    def __init__(
        self, *, existing_job: GenerationJob | None = None, allowlisted: bool = True
    ) -> None:
        self._existing_job = existing_job
        self._allowlisted = allowlisted
        self._scalar_calls = 0
        self.added: list[object] = []

    async def scalar(self, statement: object) -> object:
        """Return the existing-job seed first, then the allowlist stub."""
        _ = statement
        self._scalar_calls += 1
        if self._scalar_calls == 1:
            return self._existing_job
        return object() if self._allowlisted else None

    async def execute(self, statement: object) -> _FakeResult:
        """Return an empty recency result; every unit test starts with no history."""
        _ = statement
        return _FakeResult()

    def add(self, obj: object) -> None:
        """Record an added ORM instance."""
        self.added.append(obj)

    async def flush(self) -> None:
        """Assign a UUID to any tracked object still missing an id."""
        for obj in self.added:
            if getattr(obj, "id", None) is None:
                obj.id = uuid.uuid4()  # pyright: ignore[reportAttributeAccessIssue]


def _concept(band: str = "8-11") -> Concept:
    return Concept(
        id=uuid.uuid4(),
        family_id=uuid.uuid4(),
        brief={"age_band": band, "premise": "a fox finds a lantern"},
    )


def _request() -> StoryRequest:
    return StoryRequest(
        family_id=uuid.uuid4(),
        profile_id=uuid.uuid4(),
        request_text="a fox",
        status="approved",
    )


def _admin_actor() -> Actor:
    """Build the admin Actor that assigns the authoring plan in these tests."""
    return Actor(actor_id=uuid.uuid4(), actor_role="admin")


@pytest.mark.asyncio
async def test_fresh_generation_automated_provider_creates_queued_job() -> None:
    """The unchanged path: a queued job, no skeleton, no warnings."""
    session = _FakeSession()
    concept = _concept()
    result = await build_authoring_plan(
        session,
        _request(),
        concept,
        AuthoringPlanRequest(
            method="fresh_generation",
            mechanism="automated_provider",
            prep_model="openrouter/some-model",
            provider=_LANE_OK_PROVIDER,
            model=_LANE_OK_MODEL,
        ),
        actor=_admin_actor(),
    )
    assert result.job.status == "queued"
    assert result.job.concept_id == concept.id
    assert result.skeleton_slug is None
    assert result.warnings == []
    # Pin the metadata SHAPE: a fresh_generation automated_provider job carries
    # ONLY provider/model (no skeleton_slug), which is exactly what keeps the
    # worker routing it to generate_story rather than skeleton fill.
    assert result.job.authoring_metadata == {
        "provider": _LANE_OK_PROVIDER,
        "model": _LANE_OK_MODEL,
    }


@pytest.mark.asyncio
async def test_skeleton_fill_skill_parks_job_with_metadata() -> None:
    """The new path: an awaiting_manual_fill job carrying skeleton + theme_brief."""
    session = _FakeSession()
    concept = _concept("8-11")
    result = await build_authoring_plan(
        session,
        _request(),
        concept,
        AuthoringPlanRequest(
            method="skeleton_fill", mechanism="skill", prep_model="sonnet"
        ),
        actor=_admin_actor(),
    )
    assert result.job.status == "awaiting_manual_fill"
    assert result.skeleton_slug in _CELL_8_11_SHORT_PROSE
    metadata = result.job.authoring_metadata
    assert metadata is not None
    # A6/A7: the differentiation signal is persisted so it can reach the fill
    # prompt. Before this it stopped at a warning string and a log line, so
    # escalating a request changed nothing about the prose. The axis is drawn
    # deterministically from the request id, so it is stable per request but not
    # asserted to a literal here (the library may grow).
    assert metadata.pop("differentiation_level") == "tree"
    assert isinstance(metadata.pop("variation_axis"), str)
    # A first story for this family has no priors to differ from, and carries no
    # prior premise ever: only published titles and closed-vocabulary tags.
    assert metadata.pop("prior_titles") == []
    assert metadata.pop("prior_theme_tags") == []
    assert metadata == {
        "skeleton_slug": result.skeleton_slug,
        "skeleton_band": "8-11",
        # WS-7 D7: auto-pick persists the in-cell alternatives for the re-route.
        "skeleton_alternatives": _CELL_8_11_SHORT_PROSE,
        "theme_brief": concept.brief,
        "review_stage1_model": None,
        "review_stage2_model": None,
    }


def test_fresh_generation_with_skill_mechanism_is_rejected() -> None:
    """mechanism='skill' only makes sense with method='skeleton_fill'.

    The illegal pairing is now unrepresentable: the schema-level
    model_validator rejects it at construction (a pydantic ValidationError ->
    FastAPI 422), so it never reaches build_authoring_plan.
    """
    with pytest.raises(PydanticValidationError):
        AuthoringPlanRequest(
            method="fresh_generation", mechanism="skill", prep_model="sonnet"
        )


@pytest.mark.asyncio
async def test_skeleton_fill_automated_provider_creates_queued_job_with_metadata() -> (
    None
):
    """Plan 2: automated skeleton-fill prep is now supported and queued."""
    session = _FakeSession()
    concept = _concept("8-11")
    plan = AuthoringPlanRequest(
        method="skeleton_fill",
        mechanism="automated_provider",
        prep_model="openrouter/some-model",
        provider=_LANE_OK_PROVIDER,
        model=_LANE_OK_MODEL,
    )
    result = await build_authoring_plan(
        session, _request(), concept, plan, actor=_admin_actor()
    )
    assert result.job.status == "queued"
    assert result.skeleton_slug in _CELL_8_11_SHORT_PROSE
    metadata = result.job.authoring_metadata
    assert metadata is not None
    # A6/A7, same contract as the skill path above: the automated provider must
    # persist the differentiation signal too, or the fill it queues cannot act
    # on it.
    assert metadata.pop("differentiation_level") == "tree"
    assert isinstance(metadata.pop("variation_axis"), str)
    assert metadata.pop("prior_titles") == []
    assert metadata.pop("prior_theme_tags") == []
    assert metadata == {
        "provider": _LANE_OK_PROVIDER,
        "model": _LANE_OK_MODEL,
        "skeleton_slug": result.skeleton_slug,
        "skeleton_band": "8-11",
        # WS-7 D7: auto-pick persists the in-cell alternatives for the re-route.
        "skeleton_alternatives": _CELL_8_11_SHORT_PROSE,
        "theme_brief": concept.brief,
        "review_stage1_model": None,
        "review_stage2_model": None,
    }


@pytest.mark.asyncio
async def test_unrecognized_skill_model_is_rejected() -> None:
    """prep_model must be a real Claude Code session model for mechanism='skill'."""
    session = _FakeSession()
    request = _request()
    concept = _concept()
    plan = AuthoringPlanRequest(
        method="skeleton_fill", mechanism="skill", prep_model="gpt-4o"
    )
    actor = _admin_actor()
    with pytest.raises(ValidationError):
        await build_authoring_plan(session, request, concept, plan, actor=actor)


@pytest.mark.asyncio
async def test_existing_job_for_concept_is_conflict() -> None:
    """A second authoring-plan call for the same concept is a 409, not a duplicate job."""
    concept = _concept()
    existing = GenerationJob(id=uuid.uuid4(), concept_id=concept.id, status="queued")
    session = _FakeSession(existing_job=existing)
    request = _request()
    plan = AuthoringPlanRequest(
        method="fresh_generation",
        mechanism="automated_provider",
        prep_model="openrouter/some-model",
        provider=_LANE_OK_PROVIDER,
        model=_LANE_OK_MODEL,
    )
    actor = _admin_actor()
    with pytest.raises(StateTransitionError):
        await build_authoring_plan(session, request, concept, plan, actor=actor)


@pytest.mark.asyncio
async def test_no_matching_skeleton_for_band_is_rejected() -> None:
    """A band with no skeleton directory at all yields a 422, not a crash."""
    session = _FakeSession()
    request = _request()
    concept = _concept("99-100")
    plan = AuthoringPlanRequest(
        method="skeleton_fill", mechanism="skill", prep_model="sonnet"
    )
    actor = _admin_actor()
    with pytest.raises(ValidationError):
        await build_authoring_plan(session, request, concept, plan, actor=actor)


def test_eligibility_warnings_flags_haiku_on_hard_band() -> None:
    """haiku + a 10-13/13-16/16+ band skeleton_fill gets a non-blocking warning."""
    warnings = eligibility_warnings("skeleton_fill", "skill", "13-16", "haiku")
    assert len(warnings) == 1
    assert "haiku" in warnings[0]


def test_eligibility_warnings_silent_for_stronger_model() -> None:
    """The same band with opus produces no warning."""
    assert eligibility_warnings("skeleton_fill", "skill", "13-16", "opus") == []


def test_eligibility_warnings_silent_for_easy_band() -> None:
    """haiku on an easy band (8-11) produces no warning."""
    assert eligibility_warnings("skeleton_fill", "skill", "8-11", "haiku") == []


def test_automated_provider_requires_both_provider_and_model() -> None:
    """provider and model are both required at the schema boundary when
    mechanism='automated_provider'."""
    with pytest.raises(PydanticValidationError):
        AuthoringPlanRequest(
            method="fresh_generation",
            mechanism="automated_provider",
            prep_model="openrouter/some-model",
            provider="anthropic",
            # model omitted
        )


def test_provider_model_rejected_when_mechanism_not_automated_provider() -> None:
    """provider/model set on a mechanism='skill' request is rejected, not
    silently dropped: the inverse of the required-together rule so no invalid
    combination is representable at the boundary."""
    with pytest.raises(PydanticValidationError):
        AuthoringPlanRequest(
            method="skeleton_fill",
            mechanism="skill",
            prep_model="sonnet",
            provider=_LANE_OK_PROVIDER,
            model=_LANE_OK_MODEL,
        )


@pytest.mark.asyncio
async def test_unallowlisted_provider_model_is_rejected() -> None:
    """A provider/model pair that is not an enabled allowlist row is a 422.

    Names a family-lane provider deliberately, so the missing row is the only
    thing that can refuse it; the lane refusal is a separate test below.
    """
    session = _FakeSession(allowlisted=False)
    request = _request()
    concept = _concept()
    plan = AuthoringPlanRequest(
        method="fresh_generation",
        mechanism="automated_provider",
        prep_model="openrouter/some-model",
        provider=_LANE_OK_PROVIDER,
        model="not-a-real-model",
    )
    actor = _admin_actor()
    with pytest.raises(ValidationError):
        await build_authoring_plan(session, request, concept, plan, actor=actor)


@pytest.mark.asyncio
async def test_family_lane_forbidden_provider_is_rejected_though_the_row_is_enabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An enabled row for a forbidden provider is still refused (`UW-C350`(a)).

    ``allowlisted=True`` makes the fake session answer the allowlist query with
    a row, so the only thing left that can refuse this plan is the family-lane
    rule the service states at the call site. This is the no-database view of
    the same property `tests/integration/test_authoring_plan_api.py::
    test_family_lane_forbidden_pair_is_422` proves through the endpoint.
    """
    monkeypatch.setattr(
        allowlist_module, "FAMILY_LANE_PROVIDERS", frozenset({"openrouter"})
    )
    session = _FakeSession(allowlisted=True)
    plan = AuthoringPlanRequest(
        method="fresh_generation",
        mechanism="automated_provider",
        prep_model="openrouter/some-model",
        provider=_LANE_FORBIDDEN_PROVIDER,
        model=_LANE_FORBIDDEN_MODEL,
    )
    # Built outside the raises block: S5778 allows exactly one invocation in
    # the body, so a helper call in there could be the thing that raised.
    request = _request()
    concept = _concept()
    actor = _admin_actor()

    # `match=` on the provider, not a bare raise: `build_authoring_plan` has
    # several other ValidationError paths (an unknown skeleton slug, a
    # provider/model pair given for a mechanism that takes none), and a bare
    # raise would be satisfied by any of them.
    with pytest.raises(ValidationError, match=_LANE_FORBIDDEN_PROVIDER):
        await build_authoring_plan(session, request, concept, plan, actor=actor)

    assert not session.added, "nothing may be persisted for a refused plan"


@pytest.mark.asyncio
async def test_skeleton_fill_populates_alternatives() -> None:
    """The result carries every in-cell candidate, not just the pick."""
    session = _FakeSession()
    concept = _concept("8-11")
    result = await build_authoring_plan(
        session,
        _request(),
        concept,
        AuthoringPlanRequest(
            method="skeleton_fill", mechanism="skill", prep_model="sonnet"
        ),
        actor=_admin_actor(),
    )
    # 8-11/short/prose now has three production skeletons; the result carries
    # the full sorted cell and the pick is one of them.
    assert result.skeleton_alternatives == _CELL_8_11_SHORT_PROSE
    assert result.skeleton_slug in _CELL_8_11_SHORT_PROSE


@pytest.mark.asyncio
async def test_skeleton_fill_auto_pick_persists_alternatives_in_metadata() -> None:
    """WS-7 D7: an auto-pick job persists the in-cell alternatives for re-route."""
    session = _FakeSession()
    concept = _concept("8-11")
    result = await build_authoring_plan(
        session,
        _request(),
        concept,
        AuthoringPlanRequest(
            method="skeleton_fill", mechanism="skill", prep_model="sonnet"
        ),
        actor=_admin_actor(),
    )
    assert result.job.authoring_metadata is not None
    assert (
        result.job.authoring_metadata["skeleton_alternatives"] == _CELL_8_11_SHORT_PROSE
    )


@pytest.mark.asyncio
async def test_skeleton_fill_override_persists_empty_alternatives() -> None:
    """WS-7 D7: an admin override persists [] (a deliberate pick, never re-routed).

    Even though the request's own cell has in-cell candidates, an override is
    never silently re-routed, so the worker must see an empty alternatives list.
    """
    session = _FakeSession()
    concept = _concept("8-11")
    plan = AuthoringPlanRequest(
        method="skeleton_fill",
        mechanism="skill",
        prep_model="sonnet",
        skeleton_slug="the-sunspire-ascent",  # a real 13-16/medium/gamebook skeleton
    )
    result = await build_authoring_plan(
        session, _request(), concept, plan, actor=_admin_actor()
    )
    assert result.job.authoring_metadata is not None
    assert result.job.authoring_metadata["skeleton_alternatives"] == []


@pytest.mark.asyncio
async def test_fresh_generation_has_no_alternatives() -> None:
    session = _FakeSession()
    result = await build_authoring_plan(
        session,
        _request(),
        _concept(),
        AuthoringPlanRequest(
            method="fresh_generation",
            mechanism="automated_provider",
            prep_model="openrouter/some-model",
            provider=_LANE_OK_PROVIDER,
            model=_LANE_OK_MODEL,
        ),
        actor=_admin_actor(),
    )
    assert result.skeleton_alternatives == []


@pytest.mark.asyncio
async def test_skeleton_fill_honors_unconstrained_override() -> None:
    """An out-of-cell override is accepted with a warning, never blocked."""
    session = _FakeSession()
    concept = _concept("8-11")
    plan = AuthoringPlanRequest(
        method="skeleton_fill",
        mechanism="skill",
        prep_model="sonnet",
        skeleton_slug="the-sunspire-ascent",  # a real 13-16/medium/gamebook skeleton
    )
    result = await build_authoring_plan(
        session, _request(), concept, plan, actor=_admin_actor()
    )
    assert result.skeleton_slug == "the-sunspire-ascent"
    assert any("outside the request's cell" in w for w in result.warnings)
    # C1: the override's REAL band (13-16), not the request's band (8-11), is
    # persisted, so the fill paths later look for skeletons/13-16/... .
    assert result.job.authoring_metadata is not None
    assert result.job.authoring_metadata["skeleton_band"] == "13-16"


@pytest.mark.asyncio
async def test_skeleton_fill_weighted_pick_persists_request_band() -> None:
    """The non-override (weighted) path stores the request's own band."""
    session = _FakeSession()
    concept = _concept("8-11")
    result = await build_authoring_plan(
        session,
        _request(),
        concept,
        AuthoringPlanRequest(
            method="skeleton_fill", mechanism="skill", prep_model="sonnet"
        ),
        actor=_admin_actor(),
    )
    assert result.job.authoring_metadata is not None
    assert result.job.authoring_metadata["skeleton_band"] == "8-11"


@pytest.mark.asyncio
async def test_skeleton_fill_override_unknown_slug_is_rejected() -> None:
    session = _FakeSession()
    request = _request()
    concept = _concept("8-11")
    plan = AuthoringPlanRequest(
        method="skeleton_fill",
        mechanism="skill",
        prep_model="sonnet",
        skeleton_slug="does-not-exist-anywhere",
    )
    actor = _admin_actor()
    with pytest.raises(ValidationError):
        await build_authoring_plan(session, request, concept, plan, actor=actor)


@pytest.mark.asyncio
async def test_skeleton_fill_null_length_falls_back_to_short() -> None:
    """concept.brief with no "length" key at all still forms a cell (decision 3)."""
    session = _FakeSession()
    concept = Concept(
        id=uuid.uuid4(),
        family_id=uuid.uuid4(),
        brief={"age_band": "8-11", "premise": "a fox finds a lantern"},
    )
    result = await build_authoring_plan(
        session,
        _request(),
        concept,
        AuthoringPlanRequest(
            method="skeleton_fill", mechanism="skill", prep_model="sonnet"
        ),
        actor=_admin_actor(),
    )
    assert result.skeleton_slug in _CELL_8_11_SHORT_PROSE


@pytest.mark.asyncio
async def test_skeleton_fill_teen_band_null_length_falls_back_to_medium() -> None:
    """M1: a teen-band request with no length matches a real medium skeleton.

    13-16 has no "short" production skeleton, so the pre-fix default ("short")
    hits the empty-cell 422 for every null-length teen request; "medium" does
    not, and picks a real skeleton for the cell.
    """
    session = _FakeSession()
    concept = Concept(
        id=uuid.uuid4(),
        family_id=uuid.uuid4(),
        brief={"age_band": "13-16", "premise": "a teen finds a signal"},
    )
    result = await build_authoring_plan(
        session,
        _request(),
        concept,
        AuthoringPlanRequest(
            method="skeleton_fill", mechanism="skill", prep_model="sonnet"
        ),
        actor=_admin_actor(),
    )
    # 13-16/medium/prose now has three production skeletons; the pick is one.
    assert result.skeleton_slug in _cell_13_16_medium_prose()


@pytest.mark.asyncio
async def test_skeleton_fill_empty_cell_override_succeeds() -> None:
    """B1 headline: a valid admin override for a request whose OWN cell is empty
    must NOT hit the empty-cell 422 (decision C-6, unconstrained override).

    The request's cell ("99-100" has no skeleton directory at all) is empty, so
    the auto-pick path would 422; but a valid override slug names a real
    skeleton in another band and is accepted. The same empty cell WITHOUT an
    override still 422s.
    """
    concept = _concept("99-100")
    result = await build_authoring_plan(
        _FakeSession(),
        _request(),
        concept,
        AuthoringPlanRequest(
            method="skeleton_fill",
            mechanism="skill",
            prep_model="sonnet",
            skeleton_slug="the-cave-of-echoes",  # a real 8-11 skeleton
        ),
        actor=_admin_actor(),
    )
    assert result.skeleton_slug == "the-cave-of-echoes"
    assert result.job.authoring_metadata is not None
    # The override's REAL band (8-11) is persisted, not the request's empty cell.
    assert result.job.authoring_metadata["skeleton_band"] == "8-11"
    # The in-cell candidate list stays empty: the override is out-of-cell.
    assert result.skeleton_alternatives == []
    assert any("outside the request's cell" in w for w in result.warnings)

    # Same empty cell, NO override -> the empty-cell 422 still fires.
    fake_session = _FakeSession()
    empty_cell_request = _request()
    empty_cell_concept = _concept("99-100")
    empty_cell_plan = AuthoringPlanRequest(
        method="skeleton_fill", mechanism="skill", prep_model="sonnet"
    )
    empty_cell_actor = _admin_actor()
    with pytest.raises(ValidationError):
        await build_authoring_plan(
            fake_session,
            empty_cell_request,
            empty_cell_concept,
            empty_cell_plan,
            actor=empty_cell_actor,
        )


@pytest.mark.asyncio
async def test_skeleton_fill_defaulted_length_appends_warning() -> None:
    """F6: coercing an absent request length to a default surfaces a
    non-blocking warning (warn, never block)."""
    concept = Concept(
        id=uuid.uuid4(),
        family_id=uuid.uuid4(),
        brief={"age_band": "13-16", "premise": "a teen finds a signal"},
    )
    result = await build_authoring_plan(
        _FakeSession(),
        _request(),
        concept,
        AuthoringPlanRequest(
            method="skeleton_fill", mechanism="skill", prep_model="sonnet"
        ),
        actor=_admin_actor(),
    )
    assert any("defaulted to 'medium'" in w for w in result.warnings)
    assert result.skeleton_slug in _cell_13_16_medium_prose()


@pytest.mark.asyncio
async def test_skeleton_fill_specified_length_no_default_warning() -> None:
    """F6 inverse: an explicit request length adds no defaulted-length warning."""
    concept = Concept(
        id=uuid.uuid4(),
        family_id=uuid.uuid4(),
        brief={
            "age_band": "8-11",
            "length": "short",
            "premise": "a fox finds a lantern",
        },
    )
    result = await build_authoring_plan(
        _FakeSession(),
        _request(),
        concept,
        AuthoringPlanRequest(
            method="skeleton_fill", mechanism="skill", prep_model="sonnet"
        ),
        actor=_admin_actor(),
    )
    assert not any("defaulted to" in w for w in result.warnings)
    assert result.skeleton_slug in _CELL_8_11_SHORT_PROSE


def _sim_ctx(
    *,
    similar_count_per_slug: dict[str, int],
    recommendation: DifferentiationLevel,
    neighbors: tuple[StoryNeighbor, ...] = (),
) -> SimilarityContext:
    """Build a SimilarityContext for mocking `similarity_context` (WS-4).

    Only `similar_count_per_slug`, `recommendation`, and (for the A6 priors
    assertions) `neighbors` matter to build_authoring_plan's auto-pick path;
    the other fields are filled with innocuous defaults since nothing under
    test reads them.
    """
    return SimilarityContext(
        neighbors=neighbors,
        cell_theme_saturation=0.0,
        used_slugs=frozenset(),
        similar_count_per_slug=similar_count_per_slug,
        recommendation=recommendation,
    )


def _short_prose_8_11_concept() -> Concept:
    """A concept with an explicit length, so no defaulted-length warning
    pollutes the WS-4 warnings assertions below."""
    return Concept(
        id=uuid.uuid4(),
        family_id=uuid.uuid4(),
        brief={
            "age_band": "8-11",
            "length": "short",
            "premise": "a fox finds a lantern",
        },
    )


@pytest.mark.asyncio
async def test_skeleton_fill_auto_pick_passes_similar_usage_to_selection() -> None:
    """WS-4: the auto-pick path threads similarity_context's per-slug similar
    counts into select_skeleton_for_cell, de-weighting a saturated slug -- the
    same seed with and without similar_usage picks differently."""
    saturated_slug = _CELL_8_11_SHORT_PROSE[0]
    similar_counts = {saturated_slug: 5}
    ctx = _sim_ctx(
        similar_count_per_slug=similar_counts,
        recommendation=DifferentiationLevel.TREE,
    )
    session = _FakeSession()
    concept = _short_prose_8_11_concept()
    with (
        patch(
            "cyo_adventure.story_requests.authoring_plan.similarity_context",
            new=AsyncMock(return_value=ctx),
        ),
        patch(
            "cyo_adventure.story_requests.authoring_plan.random.SystemRandom",
            new=lambda: random.Random(42),
        ),
    ):
        result = await build_authoring_plan(
            session,
            _request(),
            concept,
            AuthoringPlanRequest(
                method="skeleton_fill", mechanism="skill", prep_model="sonnet"
            ),
            actor=_admin_actor(),
        )
    expected = select_skeleton_for_cell(
        _CELL_8_11_SHORT_PROSE,
        {},
        random.Random(42),
        similar_usage=similar_counts,
    )
    assert result.skeleton_slug == expected.slug
    # The blended weighting must pick differently from the legacy (no
    # similar_usage) weighting, proving the counts were actually threaded
    # through rather than ignored: uniform weights consume the RNG's draw
    # differently than the de-weighted [0.0625, 1, 1, ...].
    #
    # Swept over seeds rather than asserted on one. Whether a single seed
    # happens to separate the two weightings depends on how many skeletons the
    # cell holds, so a fixed seed silently stops testing anything the next time
    # the cell grows: seed 42 separated them at three skeletons and stopped
    # doing so at four, with the threading itself unchanged.
    assert any(
        select_skeleton_for_cell(_CELL_8_11_SHORT_PROSE, {}, random.Random(seed)).slug
        != select_skeleton_for_cell(
            _CELL_8_11_SHORT_PROSE,
            {},
            random.Random(seed),
            similar_usage=similar_counts,
        ).slug
        for seed in range(50)
    )


@pytest.mark.asyncio
async def test_skeleton_fill_persists_priors_theme_tags_not_request_tags() -> None:
    """I2: prior_theme_tags carries the PRIORS' tags, never the request's.

    "Themes already covered for this family" must describe the stories the
    family already holds so the fill differs FROM them. A regression fed it the
    current request's own signature instead, steering the fill away from the
    child's ask. This pins that a prior on the chosen skeleton contributes its
    OWN theme tags to the persisted metadata.
    """
    similar_counts = dict.fromkeys(_CELL_8_11_SHORT_PROSE, 0)
    with patch(
        "cyo_adventure.story_requests.authoring_plan.random.SystemRandom",
        new=lambda: random.Random(42),
    ):
        # The chosen slug is deterministic under this seed (same recipe the
        # weighting test above uses); place the prior on it so it survives the
        # chosen-skeleton filter.
        chosen = select_skeleton_for_cell(
            _CELL_8_11_SHORT_PROSE,
            {},
            random.Random(42),
            similar_usage=similar_counts,
        ).slug
        neighbor = StoryNeighbor(
            storybook_id="b1",
            version=1,
            skeleton_slug=chosen,
            theme_similarity=0.9,
            title="The Fox and the Old Lantern",
            theme_tags=("courage", "forest"),
        )
        ctx = _sim_ctx(
            similar_count_per_slug=similar_counts,
            recommendation=DifferentiationLevel.TREE,
            neighbors=(neighbor,),
        )
        with patch(
            "cyo_adventure.story_requests.authoring_plan.similarity_context",
            new=AsyncMock(return_value=ctx),
        ):
            result = await build_authoring_plan(
                _FakeSession(),
                _request(),
                _short_prose_8_11_concept(),
                AuthoringPlanRequest(
                    method="skeleton_fill", mechanism="skill", prep_model="sonnet"
                ),
                actor=_admin_actor(),
            )
    metadata = result.job.authoring_metadata
    assert metadata is not None
    assert result.skeleton_slug == chosen
    assert metadata["prior_titles"] == ["The Fox and the Old Lantern"]
    # The priors' own tags, sorted -- not tags derived from the request premise
    # "a fox finds a lantern".
    assert metadata["prior_theme_tags"] == ["courage", "forest"]


@pytest.mark.asyncio
async def test_skeleton_fill_auto_pick_tree_adds_no_warning() -> None:
    """DifferentiationLevel.TREE (plenty of untouched trees) adds no warning."""
    ctx = _sim_ctx(
        similar_count_per_slug=dict.fromkeys(_CELL_8_11_SHORT_PROSE, 0),
        recommendation=DifferentiationLevel.TREE,
    )
    session = _FakeSession()
    concept = _short_prose_8_11_concept()
    with patch(
        "cyo_adventure.story_requests.authoring_plan.similarity_context",
        new=AsyncMock(return_value=ctx),
    ):
        result = await build_authoring_plan(
            session,
            _request(),
            concept,
            AuthoringPlanRequest(
                method="skeleton_fill", mechanism="skill", prep_model="sonnet"
            ),
            actor=_admin_actor(),
        )
    assert result.warnings == []


@pytest.mark.asyncio
async def test_skeleton_fill_auto_pick_leaf_saturation_warns_and_logs() -> None:
    """DifferentiationLevel.LEAF (cell exhausted for this theme) appends the
    leaf-differentiation warning and emits the saturation log line."""
    ctx = _sim_ctx(
        similar_count_per_slug=dict.fromkeys(_CELL_8_11_SHORT_PROSE, 1),
        recommendation=DifferentiationLevel.LEAF,
    )
    session = _FakeSession()
    concept = _short_prose_8_11_concept()
    logged: list[tuple[str, dict[str, object]]] = []

    class _CapturingLogger:
        def info(self, event: str, **kwargs: object) -> None:
            logged.append((event, kwargs))

    with (
        patch(
            "cyo_adventure.story_requests.authoring_plan.similarity_context",
            new=AsyncMock(return_value=ctx),
        ),
        patch(
            "cyo_adventure.story_requests.authoring_plan.logger", new=_CapturingLogger()
        ),
    ):
        result = await build_authoring_plan(
            session,
            _request(),
            concept,
            AuthoringPlanRequest(
                method="skeleton_fill", mechanism="skill", prep_model="sonnet"
            ),
            actor=_admin_actor(),
        )
    assert any(
        "already been used for a similar-theme story" in w for w in result.warnings
    )
    assert any("relying on leaf-level differentiation" in w for w in result.warnings)
    assert len(logged) == 1
    event, kwargs = logged[0]
    assert event == "selection.cell_theme_saturated"
    assert kwargs["band"] == "8-11"
    assert kwargs["level"] == "leaf"


@pytest.mark.asyncio
async def test_skeleton_fill_auto_pick_catalog_saturation_warns_and_logs() -> None:
    """DifferentiationLevel.CATALOG (multiple similar-theme uses per skeleton)
    appends the catalog-growth warning and emits the saturation log line."""
    ctx = _sim_ctx(
        similar_count_per_slug=dict.fromkeys(_CELL_8_11_SHORT_PROSE, 2),
        recommendation=DifferentiationLevel.CATALOG,
    )
    session = _FakeSession()
    concept = _short_prose_8_11_concept()
    logged: list[tuple[str, dict[str, object]]] = []

    class _CapturingLogger:
        def info(self, event: str, **kwargs: object) -> None:
            logged.append((event, kwargs))

    with (
        patch(
            "cyo_adventure.story_requests.authoring_plan.similarity_context",
            new=AsyncMock(return_value=ctx),
        ),
        patch(
            "cyo_adventure.story_requests.authoring_plan.logger", new=_CapturingLogger()
        ),
    ):
        result = await build_authoring_plan(
            session,
            _request(),
            concept,
            AuthoringPlanRequest(
                method="skeleton_fill", mechanism="skill", prep_model="sonnet"
            ),
            actor=_admin_actor(),
        )
    assert any("saturated for this theme" in w for w in result.warnings)
    assert any(
        "consider authoring a new skeleton for the cell" in w for w in result.warnings
    )
    assert len(logged) == 1
    event, kwargs = logged[0]
    assert event == "selection.cell_theme_saturated"
    assert kwargs["level"] == "catalog"
    # WS-8 D1: the log line now also carries the full cell coordinate.
    assert kwargs["length"] == "short"
    assert kwargs["style"] == "prose"


@pytest.mark.asyncio
async def test_skeleton_fill_catalog_escalation_records_cell_saturated_event() -> None:
    """WS-8 D1 pin: a past-tree escalation persists exactly one enum-only
    CELL_SATURATED event, anchored to the request, with the four cell/level
    keys and no free text (the writer allowlist would reject anything else)."""
    ctx = _sim_ctx(
        similar_count_per_slug=dict.fromkeys(_CELL_8_11_SHORT_PROSE, 2),
        recommendation=DifferentiationLevel.CATALOG,
    )
    session = _FakeSession()
    concept = _short_prose_8_11_concept()
    request = _request()
    request.id = uuid.uuid4()
    with patch(
        "cyo_adventure.story_requests.authoring_plan.similarity_context",
        new=AsyncMock(return_value=ctx),
    ):
        await build_authoring_plan(
            session,
            request,
            concept,
            AuthoringPlanRequest(
                method="skeleton_fill", mechanism="skill", prep_model="sonnet"
            ),
            actor=_admin_actor(),
        )
    saturation_events = [
        obj
        for obj in session.added
        if isinstance(obj, PipelineEvent)
        and obj.event_type == str(EventType.CELL_SATURATED)
    ]
    assert len(saturation_events) == 1
    event = saturation_events[0]
    assert event.entity_type == "story_request"
    assert event.entity_id == str(request.id)
    assert event.actor_role == "system"
    assert event.actor_id is None
    assert event.payload == {
        "age_band": "8-11",
        "length": "short",
        "style": "prose",
        "level": "catalog",
    }


@pytest.mark.asyncio
async def test_skeleton_fill_tree_records_no_cell_saturated_event() -> None:
    """WS-8 D1: the TREE (no-saturation) path emits no CELL_SATURATED event."""
    ctx = _sim_ctx(
        similar_count_per_slug=dict.fromkeys(_CELL_8_11_SHORT_PROSE, 0),
        recommendation=DifferentiationLevel.TREE,
    )
    session = _FakeSession()
    concept = _short_prose_8_11_concept()
    with patch(
        "cyo_adventure.story_requests.authoring_plan.similarity_context",
        new=AsyncMock(return_value=ctx),
    ):
        await build_authoring_plan(
            session,
            _request(),
            concept,
            AuthoringPlanRequest(
                method="skeleton_fill", mechanism="skill", prep_model="sonnet"
            ),
            actor=_admin_actor(),
        )
    assert not any(
        isinstance(obj, PipelineEvent)
        and obj.event_type == str(EventType.CELL_SATURATED)
        for obj in session.added
    )


@pytest.mark.asyncio
async def test_skeleton_fill_auto_pick_family_id_none_is_unchanged() -> None:
    """WS-4 backward compat: family_id=None (admin/catalog request) short-
    circuits similarity_context's history load to empty, so every similar
    count is zero and no saturation warning appears -- identical to the
    pre-WS-4 behavior. Uses the real similarity_context (not mocked)."""
    session = _FakeSession()
    concept = _short_prose_8_11_concept()
    request = StoryRequest(
        family_id=None,
        profile_id=uuid.uuid4(),
        request_text="a fox",
        status="approved",
    )
    result = await build_authoring_plan(
        session,
        request,
        concept,
        AuthoringPlanRequest(
            method="skeleton_fill", mechanism="skill", prep_model="sonnet"
        ),
        actor=_admin_actor(),
    )
    assert result.skeleton_slug in _CELL_8_11_SHORT_PROSE
    assert result.warnings == []


# ---------------------------------------------------------------------------
# The per-family reuse cap surfaces when it cannot be honored (UW-C315)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_cell_the_family_has_read_out_warns_that_the_reuse_cap_lapsed() -> None:
    """An exhausted cell still produces a plan, and says the cap did not hold.

    The reuse cap relaxes rather than failing the request, so without this
    warning the one case that knowingly ships a same-skeleton repeat is the
    one case nobody is told about.
    """
    session = _FakeSession()
    concept = _short_prose_8_11_concept()
    with patch(
        "cyo_adventure.story_requests.authoring_plan.recent_skeleton_usage",
        new=AsyncMock(return_value=dict.fromkeys(_CELL_8_11_SHORT_PROSE, 1)),
    ):
        result = await build_authoring_plan(
            session,
            _request(),
            concept,
            AuthoringPlanRequest(
                method="skeleton_fill", mechanism="skill", prep_model="sonnet"
            ),
            actor=_admin_actor(),
        )
    assert result.skeleton_slug in _CELL_8_11_SHORT_PROSE
    assert any("already read every skeleton" in w for w in result.warnings)


@pytest.mark.asyncio
async def test_a_cell_with_room_left_warns_about_nothing() -> None:
    """The ordinary path stays silent; the warning marks a real compromise."""
    session = _FakeSession()
    concept = _short_prose_8_11_concept()
    with patch(
        "cyo_adventure.story_requests.authoring_plan.recent_skeleton_usage",
        new=AsyncMock(return_value={_CELL_8_11_SHORT_PROSE[0]: 1}),
    ):
        result = await build_authoring_plan(
            session,
            _request(),
            concept,
            AuthoringPlanRequest(
                method="skeleton_fill", mechanism="skill", prep_model="sonnet"
            ),
            actor=_admin_actor(),
        )
    assert result.skeleton_slug != _CELL_8_11_SHORT_PROSE[0]
    # The docstring claims silence, so assert silence: probing for one
    # absent substring would pass with any other warning present.
    assert result.warnings == []


def _route_map_plan(**changes: object) -> AuthoringPlanRequest:
    """A valid route_map plan, with any field changed."""
    fields: dict[str, object] = {
        "method": "route_map",
        "mechanism": "automated_provider",
        "prep_model": "planner",
        "provider": _LANE_OK_PROVIDER,
        "model": "planner",
    }
    return AuthoringPlanRequest.model_validate({**fields, **changes})


@pytest.mark.asyncio
async def test_route_map_picks_a_usable_layout_and_stores_it() -> None:
    """The job carries the layout under its own key, and is queued to run."""
    session = _FakeSession()

    result = await build_authoring_plan(
        session,
        _request(),
        _short_prose_8_11_concept(),
        _route_map_plan(prose_provider="modal", prose_model="writer"),
        actor=_admin_actor(),
    )

    assert result.skeleton_slug in result.skeleton_alternatives
    assert set(result.skeleton_alternatives) <= set(_CELL_8_11_SHORT_PROSE)
    assert result.job.status == "queued"
    assert result.job.authoring_metadata == {
        "provider": _LANE_OK_PROVIDER,
        "model": "planner",
        "route_map_slug": result.skeleton_slug,
        "route_map_band": "8-11",
        "prose_provider": "modal",
        "prose_model": "writer",
        "review_stage2_model": None,
    }
    assert result.warnings == []


@pytest.mark.asyncio
async def test_route_map_prefers_a_layout_the_family_has_not_had() -> None:
    """Fills and route maps both count as uses, so the one left over is picked."""
    fresh = _CELL_8_11_SHORT_PROSE[-1]
    fills = {_CELL_8_11_SHORT_PROSE[0]: 1}
    maps = dict.fromkeys(_CELL_8_11_SHORT_PROSE[1:-1], 1)
    module = "cyo_adventure.story_requests.authoring_plan"
    with (
        patch(f"{module}.recent_skeleton_usage", new=AsyncMock(return_value=fills)),
        patch(f"{module}.load_shelf", new=AsyncMock(return_value=Shelf(layouts=maps))),
    ):
        result = await build_authoring_plan(
            _FakeSession(),
            _request(),
            _short_prose_8_11_concept(),
            _route_map_plan(),
            actor=_admin_actor(),
        )

    assert result.skeleton_slug == fresh


@pytest.mark.asyncio
async def test_route_map_unallowlisted_writing_model_is_rejected() -> None:
    """The second model is checked like the first, and named in the refusal."""
    session = _FakeSession()
    request, concept, actor = _request(), _short_prose_8_11_concept(), _admin_actor()
    plan = _route_map_plan(prose_provider="modal", prose_model="unlisted")

    async def only_the_planner(
        _session: object, _provider: str, model: str, *, lane: str
    ) -> bool:
        assert lane == "family"
        return model == "planner"

    with (
        patch(
            "cyo_adventure.story_requests.authoring_plan.is_enabled_allowlist_pair",
            new=only_the_planner,
        ),
        pytest.raises(ValidationError, match="unlisted"),
    ):
        await build_authoring_plan(session, request, concept, plan, actor=actor)

    assert not session.added


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "changes",
    [
        {"review_stage2_model": "planner"},
        {
            "prose_provider": "openrouter",
            "prose_model": "writer",
            "review_stage2_model": "writer",
        },
    ],
)
async def test_route_map_refuses_the_reviewing_model_as_planner_or_writer(
    changes: dict[str, object],
) -> None:
    """Such a book could never be approved, so it is refused before it is paid for."""
    session = _FakeSession()
    request, concept, actor = _request(), _short_prose_8_11_concept(), _admin_actor()
    plan = _route_map_plan(provider="openrouter", **changes)
    live = authoring_plan.settings.model_copy(update={"review_provider": "openrouter"})

    with (
        patch.object(authoring_plan, "settings", live),
        pytest.raises(ValidationError, match="reviews this book"),
    ):
        await build_authoring_plan(session, request, concept, plan, actor=actor)

    assert not session.added


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("changes", "live", "why"),
    [
        (
            {"provider": "anthropic", "model": "claude-x-4-6"},
            {"review_openrouter_model": "anthropic/claude-x-4.6"},
            "reviews this book",
        ),
        (
            {"provider": "openrouter", "review_stage2_model": "vendor/standby"},
            {"openrouter_fallback_model": "vendor/standby"},
            "stands in for",
        ),
        (
            {"provider": "modal"},
            {"modal_model": "vendor/own", "review_openrouter_model": "vendor/own:free"},
            "reviews this book",
        ),
    ],
)
async def test_route_map_refuses_a_reviewer_that_may_stand_in_for_an_author(
    changes: dict[str, object], live: dict[str, object], why: str
) -> None:
    """The same model under another key, or behind the one that was picked."""
    session = _FakeSession()
    request, concept, actor = _request(), _short_prose_8_11_concept(), _admin_actor()
    settings = authoring_plan.settings.model_copy(
        update={
            "review_provider": "openrouter",
            "provider_fallback_enabled": True,
            **live,
        }
    )

    plan = _route_map_plan(**changes)

    with (
        patch.object(authoring_plan, "settings", settings),
        pytest.raises(ValidationError, match=why),
    ):
        await build_authoring_plan(session, request, concept, plan, actor=actor)

    assert not session.added


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("slug", "reason"),
    [("no-such-layout", "does not exist"), ("the-sunspire-ascent", "cannot be used")],
)
async def test_route_map_override_that_cannot_be_used_is_rejected(
    slug: str, reason: str
) -> None:
    """A named layout is refused with the reason, not swapped for another."""
    session = _FakeSession()
    request, concept, actor = _request(), _short_prose_8_11_concept(), _admin_actor()
    plan = _route_map_plan(skeleton_slug=slug)

    with pytest.raises(ValidationError, match=reason):
        await build_authoring_plan(session, request, concept, plan, actor=actor)

    assert not session.added


@pytest.mark.asyncio
async def test_route_map_override_from_another_cell_is_used_with_a_warning() -> None:
    """The band stored is the layout's own, which is where the worker looks."""
    slug = candidates_for_cell("5-8", "short", "prose")[0]

    result = await build_authoring_plan(
        _FakeSession(),
        _request(),
        _short_prose_8_11_concept(),
        _route_map_plan(skeleton_slug=slug),
        actor=_admin_actor(),
    )

    assert result.skeleton_slug == slug
    assert result.job.authoring_metadata is not None
    assert result.job.authoring_metadata["route_map_band"] == "5-8"
    assert any("outside the request's cell" in text for text in result.warnings)


@pytest.mark.asyncio
async def test_route_map_defaulted_length_appends_warning() -> None:
    """A request that never named a length says which one was assumed."""
    result = await build_authoring_plan(
        _FakeSession(),
        _request(),
        _concept(),
        _route_map_plan(),
        actor=_admin_actor(),
    )

    assert any("length was unspecified" in text for text in result.warnings)


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"mechanism": "skill", "provider": None, "model": None}, "skeleton_fill"),
        ({"prose_model": "writer"}, "given together"),
        ({"prose_provider": "modal"}, "given together"),
        (
            {
                "method": "fresh_generation",
                "prose_provider": "modal",
                "prose_model": "writer",
            },
            "only valid when method='route_map'",
        ),
    ],
)
def test_route_map_plan_illegal_combination_is_rejected(
    changes: dict[str, object], reason: str
) -> None:
    """A plan that names something nothing would use is refused whole."""
    with pytest.raises(PydanticValidationError, match=reason):
        _route_map_plan(**changes)
