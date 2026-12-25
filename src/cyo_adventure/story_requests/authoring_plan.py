"""Service layer for the authoring-plan decision.

An admin picks a method (skeleton_fill/fresh_generation/route_map), a mechanism
(skill/automated_provider), and a prep model for an approved story request.
This module validates that choice, matches a skeleton when needed, and
creates the GenerationJob row -- enqueued immediately for the automated
fresh-generation path, or parked at "awaiting_manual_fill" for the skill
mechanism (resumed later via generation/import_cli.py --job).
"""

from __future__ import annotations

import asyncio
import random
import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from sqlalchemy import select

from cyo_adventure.core.config import settings
from cyo_adventure.core.exceptions import StateTransitionError, ValidationError
from cyo_adventure.db.models import GenerationJob
from cyo_adventure.diversity.query import DifferentiationLevel, similarity_context
from cyo_adventure.events import Actor, EventType, record_event
from cyo_adventure.generation.allowlist import is_enabled_allowlist_pair
from cyo_adventure.generation.authoring_metadata import (
    DIFFERENTIATION_LEVEL_KEY,
    PRIOR_THEME_TAGS_KEY,
    PRIOR_TITLES_KEY,
    PROSE_MODEL_KEY,
    PROSE_PROVIDER_KEY,
    ROUTE_MAP_BAND_KEY,
    ROUTE_MAP_SLUG_KEY,
    SKELETON_ALTERNATIVES_KEY,
    SKELETON_BAND_KEY,
    SKELETON_SLUG_KEY,
    VARIATION_AXIS_KEY,
    SkeletonAuthoringMetadata,
)
from cyo_adventure.generation.provider import models_that_may_answer
from cyo_adventure.generation.route_map.catalog import (
    layout_blocker,
    least_used,
    usable_layouts,
)
from cyo_adventure.generation.route_map.library import load_shelf
from cyo_adventure.generation.skeleton_match import (
    candidates_for_cell,
    find_skeleton_metadata,
    recent_skeleton_usage,
    select_skeleton_for_cell,
    skeleton_matches_cell,
    theme_overlap_for_candidates,
)
from cyo_adventure.generation.variation import select_axis
from cyo_adventure.moderation.review_provider import resolve_review_settings
from cyo_adventure.utils.logging import get_logger

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from cyo_adventure.api.schemas import (
        AuthoringMechanism,
        AuthoringMethod,
        AuthoringPlanRequest,
    )
    from cyo_adventure.db.models import Concept, StoryRequest
    from cyo_adventure.generation.skeleton_match import Selection

logger = get_logger(__name__)

# The only Claude Code session models valid for mechanism="skill" (the
# cyo-author skill runs inside a Claude Code session, never inside an
# automated GenerationProvider backend).
# #ASSUME: data-integrity: this list is a static mirror of the model catalog
# in the global CLAUDE.md "Model Selection" table (short aliases + full ids).
# #VERIFY: keep in sync by hand when the catalog adds or renames a model; no
# automated check ties the two together.
SKILL_MECHANISM_MODELS = frozenset(
    {
        "sonnet",
        "opus",
        "fable",
        "haiku",
        "claude-sonnet-5",
        "claude-opus-4-8",
        "claude-fable-5",
        "claude-haiku-4-5-20251001",
    }
)

# Bands where a low-effort skill model is more likely to under-deliver on a
# skeleton fill: medium-high/high difficulty starts at 10-13. Starting
# heuristic, not calibrated data; warns only, never blocks. See ADR-011
# (docs/planning/adr/adr-011-story-scale-framework.md) for the shipped
# reading-band scale model this heuristic approximates.
_HARD_BANDS = frozenset({"10-13", "13-16", "16+"})

# The lightest Claude Code model; paired with _HARD_BANDS below.
_LOW_EFFORT_SKILL_MODEL = "haiku"


@dataclass(frozen=True, slots=True)
class AuthoringPlanResult:
    """Everything the endpoint needs to build its response.

    Attributes:
        job: The newly created (and flushed) GenerationJob row.
        skeleton_slug: The matched or overridden skeleton's slug, or None
            for fresh_generation. For route_map it is the skeleton whose
            layout is used; none of its story is.
        warnings: Non-blocking eligibility and override-mismatch warnings.
        skeleton_alternatives: Every in-cell production-eligible skeleton
            slug (WS-C PR2), or an empty list for fresh_generation. This is
            the IN-CELL candidate list only: an admin out-of-cell override's
            ``skeleton_slug`` may NOT appear here (and the list may even be
            empty when the request's own cell has no skeleton). The UI should
            treat ``skeleton_slug`` as the authoritative selection, not assume
            it is a member of ``skeleton_alternatives``.
    """

    job: GenerationJob
    skeleton_slug: str | None
    warnings: list[str]
    skeleton_alternatives: list[str] = field(default_factory=list)


def _band_of(concept: Concept) -> str:
    """Return the concept brief's age_band, defaulting to "" if malformed.

    Args:
        concept: The concept row backing this authoring-plan decision.

    Returns:
        str: The stored age_band string, or "" if the brief is malformed.
    """
    # #ASSUME: data-integrity: Concept.brief is loosely-typed JSON written
    # through ConceptBrief.model_validate at approval time, so the key should
    # always be a valid AgeBand string; read defensively anyway.
    # #VERIFY: brief_from_request always stamps age_band from a validated
    # ChildProfile.age_band (story_requests/brief.py).
    band = concept.brief.get("age_band") if isinstance(concept.brief, dict) else None
    return band if isinstance(band, str) else ""


_DEFAULT_LENGTH = "short"
_DEFAULT_STYLE = "prose"

# Bands with no "short" production skeleton (ADR-011); a null-length request
# in one of these bands must default to "medium" instead, or cell formation
# hits the empty-cell 422 even though a real skeleton exists for the band.
_TEEN_BANDS = frozenset({"13-16", "16+"})


def _length_of(concept: Concept, band: str) -> str:
    """Return the concept brief's length, band-aware for a null/absent value.

    #ASSUME: data-integrity: request.length is nullable (WS-B #164);
    brief_from_request carries that null straight onto ConceptBrief.length,
    so concept.brief["length"] may be a literal JSON null, or the key may be
    absent entirely for a pre-length-field concept (both observed in
    existing test fixtures). Cell formation must always have a length axis
    to match against, so either case collapses to a default rather than
    failing to form a cell: "medium" for the teen bands (13-16, 16+), which
    have no "short" skeleton on disk, and "short" for every other band.
    #VERIFY: test_skeleton_fill_null_length_falls_back_to_short (non-teen)
    and the teen null-length test in test_authoring_plan.py.
    """
    value = concept.brief.get("length") if isinstance(concept.brief, dict) else None
    if isinstance(value, str):
        return value
    return "medium" if band in _TEEN_BANDS else _DEFAULT_LENGTH


def _length_defaulted(concept: Concept) -> bool:
    """Return whether _length_of had to substitute a default length.

    Mirrors _length_of's own check on concept.brief so the caller can surface
    a non-blocking warning (finding F6) only when a default was actually
    applied, without changing _length_of's return signature.

    Args:
        concept: The concept row backing this authoring-plan decision.

    Returns:
        True if the brief carries no string length (null or absent), so
        _length_of will coerce a band-aware default; False otherwise.
    """
    # #ASSUME: data-integrity: same loosely-typed JSON boundary as _length_of;
    # a non-str value (JSON null or an absent key) is exactly the case that
    # triggers the default, so it is the case that warrants the warning.
    # #VERIFY: test_skeleton_fill_defaulted_length_appends_warning (warns) and
    # test_skeleton_fill_specified_length_no_default_warning (silent).
    value = concept.brief.get("length") if isinstance(concept.brief, dict) else None
    return not isinstance(value, str)


def _style_of(concept: Concept) -> str:
    """Return the concept brief's narrative_style, defaulting to "prose".

    ConceptBrief.narrative_style itself defaults to NarrativeStyle.PROSE, so
    a missing/malformed value here mirrors that same default rather than
    inventing a new one.
    """
    # #ASSUME: data-integrity: Concept.brief is loosely-typed JSON written
    # through ConceptBrief.model_validate at approval time, so narrative_style
    # should always be a valid NarrativeStyle string; read defensively anyway
    # (mirrors _length_of at the same ORM/JSON boundary).
    # #VERIFY: brief_from_request always stamps narrative_style from a
    # validated ConceptBrief.narrative_style (story_requests/brief.py); a
    # non-str value collapses to _DEFAULT_STYLE rather than failing.
    value = (
        concept.brief.get("narrative_style")
        if isinstance(concept.brief, dict)
        else None
    )
    return value if isinstance(value, str) else _DEFAULT_STYLE


def eligibility_warnings(
    method: AuthoringMethod, mechanism: AuthoringMechanism, band: str, prep_model: str
) -> list[str]:
    """Return non-blocking warnings for a possibly-poor-fit model choice.

    Args:
        method: The chosen authoring method.
        mechanism: The chosen authoring mechanism.
        band: The concept's age band.
        prep_model: The admin-chosen prep model identifier.

    Returns:
        list[str]: Zero or more human-readable warnings. Never raises; the
        admin retains full control over which model runs.
    """
    warnings: list[str] = []
    if (
        method == "skeleton_fill"
        and mechanism == "skill"
        and band in _HARD_BANDS
        and prep_model == _LOW_EFFORT_SKILL_MODEL
    ):
        warnings.append(
            f"{_LOW_EFFORT_SKILL_MODEL} may produce lower-fidelity fills for "
            f"{band} skeletons; consider opus or fable for this band."
        )
    return warnings


async def _automated_provider_metadata(
    session: AsyncSession, plan: AuthoringPlanRequest
) -> SkeletonAuthoringMetadata | None:
    """Validate an automated_provider choice and return its authoring_metadata.

    Returns ``None`` for any non-automated_provider mechanism (nothing to
    persist). For ``automated_provider``, validates the admin-chosen
    provider/model against the enabled allowlist and returns the metadata dict
    to store on the job. Extracted from ``build_authoring_plan`` to keep that
    function's cognitive complexity within budget.

    Args:
        session: The request session (caller owns the transaction).
        plan: The admin's authoring-plan choice.

    Returns:
        The ``{provider, model}`` metadata for an automated_provider job, or
        ``None`` when the mechanism is not automated_provider.

    Raises:
        ValidationError: If provider/model are absent, or name a pair that is
            not an enabled allowlist entry (-> 422).
    """
    if plan.mechanism != "automated_provider":
        return None
    if plan.provider is None or plan.model is None:
        # Unreachable given AuthoringPlanRequest's own model_validator; this
        # narrows the type for BasedPyright without a bare `assert` (a
        # security-critical invariant should never rely on a statement `-O`
        # can strip).
        msg = "provider and model are both required when mechanism='automated_provider'"
        raise ValidationError(msg, field="provider", value=plan.provider)
    # #CRITICAL: security: provider/model are untrusted admin input. The schema
    # validator only guarantees both fields are PRESENT, not that they name a
    # real, enabled backend; this is the check that keeps a free-string model
    # id out of billing, run BEFORE anything is persisted to authoring_metadata
    # or reaches a provider.
    # #VERIFY: test_unallowlisted_provider_model_is_rejected and
    # test_automated_provider_unallowlisted_model_is_422.
    #
    # lane="family" is stated rather than defaulted, so the reason travels
    # with the call, the way generation/worker.py states it for
    # build_provider. An authoring plan is always built against an approved
    # story request a guardian raised for their own family, and the job it
    # creates is run by the worker on the family lane, so this endpoint is
    # asking the family-lane question. Deciding it here rather than inheriting
    # the default also means the answer stops depending on which default the
    # helper happens to carry.
    await _require_allowlisted(session, plan.provider, plan.model, field="model")
    return SkeletonAuthoringMetadata(provider=plan.provider, model=plan.model)


async def _require_allowlisted(
    session: AsyncSession, provider: str, model: str, *, field: str
) -> None:
    """Refuse a provider/model pair family work may not use.

    Args:
        session: The request session.
        provider: The backend.
        model: Its model id.
        field: The request field to name in the refusal.

    Raises:
        ValidationError: If the pair is not an enabled allowlist entry on the
            family lane (-> 422).
    """
    if not await is_enabled_allowlist_pair(session, provider, model, lane="family"):
        msg = (
            f"provider '{provider}' / model '{model}' is not an enabled allowlist entry"
        )
        raise ValidationError(msg, field=field, value=model)


@dataclass(frozen=True, slots=True)
class _Differentiation:
    """The differentiation signal, on its way to the fill prompt (A6).

    Attributes:
        level: The ``DifferentiationLevel`` value, or ``None`` on the override
            path where no similarity context is computed.
        prior_titles: Published titles of this family's prior stories on the
            chosen skeleton. Titles only, deliberately: a prior story's premise
            is another child's request text and must never reach this fill.
        prior_theme_tags: Canonical similarity tags those stories carry, from
            the closed vocabulary, so this is not free text either.
    """

    level: str | None = None
    prior_titles: tuple[str, ...] = ()
    prior_theme_tags: tuple[str, ...] = ()


def _repetition_warnings(
    selection: Selection, level: DifferentiationLevel
) -> list[str]:
    """Return the reviewer-facing warnings about a repetitive pick.

    Two independent repetition signals, kept together because they are read
    together: the hard same-skeleton reuse cap having lapsed, and the softer
    same-theme saturation of the cell. Extracted from the caller so adding a
    signal does not push it over the complexity limit again.

    Args:
        selection: The pick returned by ``select_skeleton_for_cell``.
        level: The WS-4 differentiation level recommended for this request.

    Returns:
        Zero to two non-blocking warning strings, most severe first.
    """
    warnings: list[str] = []
    if selection.reuse_cap_relaxed:
        # The one path that knowingly serves a family a second book off a
        # skeleton they have already read. Measured convergence for such a
        # pair is 96.3 shared four-grams per 1000 leaf words against a budget
        # of 4.0 (`UW-C315`), so a reviewer has to see it here rather than
        # learn it from a reader who says the book felt familiar.
        warnings.append(
            "this family has already read every skeleton in this cell within "
            "the recency window; the same-skeleton reuse cap could not be "
            "honored and this book may read as a near-duplicate."
        )
    if level is DifferentiationLevel.LEAF:
        warnings.append(
            "every skeleton in this cell has already been used for a "
            "similar-theme story for this family; relying on leaf-level "
            "differentiation."
        )
    elif level is DifferentiationLevel.CATALOG:
        warnings.append(
            "this cell is saturated for this theme (multiple similar-theme "
            "stories per skeleton); consider authoring a new skeleton for "
            "the cell."
        )
    return warnings


async def _resolve_skeleton_fill(
    session: AsyncSession,
    plan: AuthoringPlanRequest,
    concept: Concept,
    request: StoryRequest,
    *,
    band: str,
) -> tuple[str, str, list[str], list[str], _Differentiation]:
    """Resolve the skeleton for a skeleton_fill plan: override or auto-pick.

    Extracted from build_authoring_plan to keep that function's cognitive
    complexity within budget (SonarQube python:S3776). Two paths:

    - Override (``plan.skeleton_slug`` set): decision C-6 unconstrained
      override. The slug is resolved and validated FIRST and used even when the
      request's own cell is empty, so a valid admin override for an empty-cell
      request is never blocked by the empty-cell guard (finding B1). Only the
      real band of the override is persisted, and out-of-cell / non-eligible
      picks add a non-blocking warning.
    - Auto-pick (no override): the empty-cell guard applies HERE, then a
      recency- and similarity-weighted pick is drawn from the in-cell
      candidates (WS-4): a candidate the family already used for a
      similar-theme request is de-weighted more heavily than a plain recent
      use, via diversity.query.similarity_context feeding
      select_skeleton_for_cell's ``similar_usage``. A cell that is
      theme-saturated (every candidate already used for a similar theme, or
      more than one used twice) adds a non-blocking warning and an
      informational log line, escalating differentiation to the leaf level
      per docs/planning/story-flexibility-plan.md's WS-4 section rather than
      silently repeating a tree.

    Args:
        session: The request session (caller owns the transaction).
        plan: The admin's authoring-plan choice.
        concept: The request's linked concept (source of length/style/band).
        request: The approved story request (source of family_id for
            recency and theme-similarity history).
        band: The concept's already-resolved age band.

    Returns:
        A ``(skeleton_slug, skeleton_band, skeleton_alternatives, warnings)``
        tuple. ``skeleton_band`` is the chosen skeleton's REAL band.
        ``skeleton_alternatives`` is the in-cell candidate list (possibly empty
        for an out-of-cell override). ``warnings`` are non-blocking.

    Raises:
        ValidationError: On an override skeleton_slug that does not exist on
            disk (-> 422); on an ambiguous or corrupt override slug (raised by
            find_skeleton_metadata); or, on the auto-pick path only, when no
            production-eligible skeleton exists for the request's cell (-> 422).
    """
    length = _length_of(concept, band)
    style = _style_of(concept)
    # #EDGE: external-resources: candidates_for_cell scans the skeleton library
    # off disk synchronously; run it off the event loop so a large library does
    # not block other requests. Deliberately NOT cached (unit tests monkeypatch
    # _SKELETON_ROOT, which a module-level cache would defeat).
    skeleton_alternatives = await asyncio.to_thread(
        candidates_for_cell, band, length, style
    )
    warnings: list[str] = []
    if _length_defaulted(concept):
        warnings.append(
            f"request length was unspecified; defaulted to '{length}' for "
            f"band '{band}'."
        )

    if plan.skeleton_slug is not None:
        # #CRITICAL: security: the override is unconstrained (decision C-6),
        # but only among skeletons that actually exist on disk; an unknown slug
        # never silently proceeds as if it had matched. Resolved FIRST, before
        # the auto-pick empty-cell guard, so a valid override for a request
        # whose own cell is empty is accepted rather than spuriously 422'd
        # (finding B1). find_skeleton_metadata itself scans disk synchronously.
        # #VERIFY: test_skeleton_fill_override_unknown_slug_is_rejected and
        # test_skeleton_fill_empty_cell_override_succeeds.
        override_metadata = await asyncio.to_thread(
            find_skeleton_metadata, plan.skeleton_slug
        )
        if override_metadata is None:
            msg = f"skeleton_slug '{plan.skeleton_slug}' does not exist"
            raise ValidationError(msg, field="skeleton_slug", value=plan.skeleton_slug)
        skeleton_slug = plan.skeleton_slug
        # #ASSUME: data-integrity: records the override skeleton's REAL band
        # (not the request's band) so the band-scoped fill paths
        # (worker.py::_run_skeleton_fill, import_story.py::resume_manual_fill)
        # build skeletons/<band>/<slug>.json from the skeleton's own directory,
        # not the request's; a cross-band override otherwise looks for the file
        # under the wrong band and the fill job fails at runtime.
        # #VERIFY: test_skeleton_fill_honors_unconstrained_override's metadata
        # assertion, plus the cross-band worker fill test in
        # tests/integration/test_generation_worker.py.
        skeleton_band = str(override_metadata.age_band)
        if not override_metadata.production_eligible:
            warnings.append(
                f"skeleton_slug override '{skeleton_slug}' is not production-eligible."
            )
        elif not skeleton_matches_cell(
            override_metadata, band=band, length=length, style=style
        ):
            warnings.append(
                f"skeleton_slug override '{skeleton_slug}' is outside the "
                f"request's cell (band='{band}', length='{length}', "
                f"style='{style}')."
            )
        # Override path: no similarity context is computed, so there is no
        # differentiation signal to carry. The fill prompt says so explicitly
        # rather than implying the structure is new to the family.
        return (
            skeleton_slug,
            skeleton_band,
            skeleton_alternatives,
            warnings,
            _Differentiation(),
        )

    # Auto-pick path: the empty-cell guard applies ONLY here (an override above
    # is legitimately allowed to name a slug for an empty own-cell).
    if not skeleton_alternatives:
        msg = (
            f"no production-eligible skeleton available for band '{band}', "
            f"length '{length}', style '{style}'"
        )
        raise ValidationError(msg, field="band", value=band)
    recent_usage = await recent_skeleton_usage(session, request.family_id)
    # #ASSUME: external-resources: a second live database query (WS-4), the
    # family's theme-similarity history against this cell, via
    # diversity.query.similarity_context -> diversity.history.load_family_history.
    # request.family_id=None (an admin/catalog request) short-circuits inside
    # load_family_history to an empty history with no query issued, so
    # cell_theme_saturation stays 0 and similar_count_per_slug stays all-zero:
    # identical to the pre-WS-4 behavior, no new warning, no behavior change.
    # #VERIFY: test_skeleton_fill_family_id_none_auto_pick_is_unchanged pins
    # this backward-compat path in tests/unit/test_authoring_plan.py.
    sim_ctx = await similarity_context(
        session,
        family_id=request.family_id,
        brief=concept.brief if isinstance(concept.brief, dict) else {},
        cell_slugs=skeleton_alternatives,
    )
    # W2.2 (D5, design review 2.5): steer the in-cell pick toward skeletons
    # whose curated themes overlap the child's own premise, so a cave request
    # draws the cave skeleton instead of a reskin. Zero overlap everywhere
    # reproduces the pre-W2.2 recency-weighted pick exactly.
    theme_overlap = theme_overlap_for_candidates(
        request.request_text or "", band, skeleton_alternatives
    )
    selection = select_skeleton_for_cell(
        skeleton_alternatives,
        recent_usage,
        random.SystemRandom(),
        similar_usage=sim_ctx.similar_count_per_slug,
        theme_overlap=theme_overlap,
    )
    warnings.extend(_repetition_warnings(selection, sim_ctx.recommendation))
    if sim_ctx.recommendation is not DifferentiationLevel.TREE:
        # A signal for the WS-8 catalog flywheel (design section 4.1): how often a
        # cell escalates past tree-level differentiation is the "this cell needs a
        # new skeleton" pressure the flywheel consumes. Persisted as an enum-only
        # CELL_SATURATED event so the trigger has a durable, PII-free denominator
        # (distinct requests per cell) without ever recording which theme saturated
        # the cell (OWASP LLM01: the payload allowlist forbids free text).
        logger.info(
            "selection.cell_theme_saturated",
            band=band,
            length=length,
            style=style,
            level=sim_ctx.recommendation.value,
        )
        # #ASSUME: data-integrity: the event anchors to the request (entity_id),
        # giving the trigger a distinct-request denominator, while the payload
        # carries only closed-vocabulary enum values; the request anchor is the
        # row FK, never payload content.
        # #VERIFY: test round-trips a CELL_SATURATED event and asserts a non-enum
        # or extra payload key is rejected by the writer (tests/unit).
        await record_event(
            session,
            Actor.system(),
            entity_type="story_request",
            entity_id=str(request.id),
            event_type=EventType.CELL_SATURATED,
            payload={
                "age_band": band,
                "length": length,
                "style": style,
                "level": sim_ctx.recommendation.value,
            },
        )
    # A6: carry the signal to the fill instead of only warning and logging it.
    # Restricted to priors on the CHOSEN skeleton, since that is what the fill is
    # being asked to differ from; a prior on a different tree is already distinct
    # structurally and naming it would just dilute the instruction.
    prior = [
        neighbor
        for neighbor in sim_ctx.neighbors
        if neighbor.skeleton_slug == selection.slug and neighbor.title
    ]
    # A6: "themes already covered" must be the PRIORS' own tags, so the fill is
    # steered to differ FROM stories the family already holds. Feeding the
    # current request's tags here (an earlier bug) steered the fill away from
    # the very theme the child just asked for. Union across the chosen-skeleton
    # priors, matching the same set prior_titles names.
    prior_theme_tags = tuple(
        sorted({tag for neighbor in prior for tag in neighbor.theme_tags})
    )
    differentiation = _Differentiation(
        level=sim_ctx.recommendation.value,
        prior_titles=tuple(dict.fromkeys(neighbor.title for neighbor in prior)),
        prior_theme_tags=prior_theme_tags,
    )
    return selection.slug, band, skeleton_alternatives, warnings, differentiation


def _model_key(model: str) -> str:
    """Reduce a model id to what is the same for it on every backend.

    Args:
        model: The id, such as ``vendor/name-4.6:free`` or ``name-4-6-20260101``.

    Returns:
        str: The bare name, without vendor, variant, or release date.
    """
    name = model.rpartition("/")[2].partition(":")[0].casefold().replace(".", "-")
    return re.sub(r"-20\d{6}$", "", name)


def _refuse_the_reviewer_as_author(plan: AuthoringPlanRequest) -> None:
    """Refuse a route_map plan whose reviewer may also plan or write the book.

    Args:
        plan: The admin's authoring-plan choice.

    Raises:
        ValidationError: If the reviewing model is named for a stage, or stands
            behind the one that is (-> 422).
    """
    # #CRITICAL: security: a review by a model that planned or wrote the book does
    # not count, and a book without one that counts cannot be approved. Titles and
    # some option labels are the planner's own words, so both stages are compared,
    # and here rather than after the book has been paid for. A model is the same one
    # whichever key it is reached with, and the backend's own fallback models may
    # answer in place of the one that was picked.
    # #VERIFY: tests/unit/test_authoring_plan.py::
    # test_route_map_refuses_the_reviewing_model_as_planner_or_writer and
    # ::test_route_map_refuses_a_reviewer_that_may_stand_in_for_an_author.
    review = resolve_review_settings(settings, plan.review_stage2_model)
    if review.review_provider != "openrouter":
        return
    reviewer = review.review_openrouter_model
    stages = (
        ("model", plan.provider, plan.model),
        ("prose_model", plan.prose_provider, plan.prose_model),
    )
    for blamed, provider, model in stages:
        if provider is None or model is None:
            continue
        named, *behind = models_that_may_answer(settings, provider, model)
        if _model_key(named) == _model_key(reviewer):
            msg = (
                f"'{reviewer}' reviews this book, so it cannot also plan or write "
                "it: choose another model"
            )
        elif _model_key(reviewer) in {_model_key(other) for other in behind}:
            msg = (
                f"'{reviewer}' reviews this book, and it also stands in for "
                f"'{model}' when that one does not answer: choose another reviewing "
                "model"
            )
        else:
            continue
        raise ValidationError(msg, field=blamed, value=reviewer)


async def _resolve_route_map(
    session: AsyncSession,
    plan: AuthoringPlanRequest,
    concept: Concept,
    request: StoryRequest,
    *,
    band: str,
) -> tuple[SkeletonAuthoringMetadata, list[str], list[str]]:
    """Choose the layout and the writing model of a route_map plan (ADR-033).

    Args:
        session: The request session (caller owns the transaction).
        plan: The admin's authoring-plan choice.
        concept: The request's linked concept.
        request: The approved story request.
        band: The concept's already-resolved age band.

    Returns:
        tuple[SkeletonAuthoringMetadata, list[str], list[str]]: What the job stores
        beside ``provider``/``model``, every usable layout of the request's cell,
        and non-blocking warnings.

    Raises:
        ValidationError: If the writing model is not allowlisted, a named layout
            does not exist or cannot be used, the cell has no usable layout, or
            the reviewing model would also plan or write the book (-> 422).
    """
    # #CRITICAL: security: the writing pair is a second model the job will call
    # with a family's request in the prompt, so it passes the same allowlist and
    # lane check as the first.
    # #VERIFY: tests/unit/test_authoring_plan.py::
    # test_route_map_unallowlisted_writing_model_is_rejected.
    if plan.prose_provider is not None and plan.prose_model is not None:
        await _require_allowlisted(
            session, plan.prose_provider, plan.prose_model, field="prose_model"
        )
    _refuse_the_reviewer_as_author(plan)
    length, style = _length_of(concept, band), _style_of(concept)
    warnings: list[str] = []
    if _length_defaulted(concept):
        warnings.append(
            f"request length was unspecified; defaulted to '{length}' for "
            f"band '{band}'."
        )
    limit = settings.route_map_max_pages
    # #EDGE: external-resources: both lookups read skeleton files from disk, so
    # they run off the event loop, like the skeleton_fill path's.
    # #VERIFY: tests/unit/test_authoring_plan.py::
    # test_route_map_picks_a_usable_layout_and_stores_it.
    layouts = await asyncio.to_thread(
        usable_layouts, band, length, style, max_pages=limit
    )
    if plan.skeleton_slug is not None:
        slug = plan.skeleton_slug
        metadata = await asyncio.to_thread(find_skeleton_metadata, slug)
        if metadata is None:
            msg = f"skeleton_slug '{slug}' does not exist"
            raise ValidationError(msg, field="skeleton_slug", value=slug)
        layout_band = str(metadata.age_band)
        blocker = await asyncio.to_thread(
            layout_blocker, layout_band, slug, max_pages=limit
        )
        if blocker is not None:
            msg = f"skeleton '{slug}' cannot be used as a route map: {blocker}"
            raise ValidationError(msg, field="skeleton_slug", value=slug)
        if slug not in layouts:
            warnings.append(
                f"skeleton_slug override '{slug}' is outside the request's cell "
                f"(band='{band}', length='{length}', style='{style}'); the book "
                f"will be written for ages {layout_band}."
            )
    elif layouts:
        shelf = await load_shelf(session, request.family_id)
        used = dict(shelf.layouts)
        fills = await recent_skeleton_usage(session, request.family_id)
        for name, count in fills.items():
            used[name] = used.get(name, 0) + count
        slug, layout_band = least_used(layouts, used, random.SystemRandom()), band
    else:
        msg = (
            f"no route map available for band '{band}', length '{length}', "
            f"style '{style}': every layout there has more than {limit} pages, "
            "tracks story state, or belongs to a series. Use skeleton_fill."
        )
        raise ValidationError(msg, field="method", value=plan.method)
    return (
        SkeletonAuthoringMetadata(
            {
                ROUTE_MAP_SLUG_KEY: slug,
                ROUTE_MAP_BAND_KEY: layout_band,
                PROSE_PROVIDER_KEY: plan.prose_provider,
                PROSE_MODEL_KEY: plan.prose_model,
                "review_stage2_model": plan.review_stage2_model,
            }
        ),
        layouts,
        warnings,
    )


async def build_authoring_plan(
    session: AsyncSession,
    request: StoryRequest,
    concept: Concept,
    plan: AuthoringPlanRequest,
    *,
    actor: Actor,
) -> AuthoringPlanResult:
    """Validate an authoring-plan choice and create the GenerationJob row.

    Args:
        session: The request session (caller owns the transaction).
        request: The approved story request (status already checked by the caller).
        concept: The request's linked concept.
        plan: The admin's method/mechanism/prep_model choice.
        actor: The admin assigning the plan, recorded on the pipeline event.

    Returns:
        AuthoringPlanResult: The created job, matched or overridden skeleton
        slug (if any), every in-cell skeleton_alternatives, and any
        non-blocking eligibility/override warnings.

    Raises:
        ValidationError: On an unrecognized skill-mechanism model (-> 422),
            no matching production skeleton for the concept's cell (-> 422),
            an admin skeleton_slug override that names a skeleton not present
            on disk, or a route_map plan with no usable layout (-> 422). The illegal fresh_generation + skill
            pairing is rejected earlier, at the schema boundary
            (AuthoringPlanRequest._skill_requires_skeleton_fill), so it never
            reaches this function.
        StateTransitionError: If a GenerationJob already exists for this
            concept (-> 409, idempotency guard).
    """
    method, mechanism, prep_model = plan.method, plan.mechanism, plan.prep_model

    # #CRITICAL: concurrency: relies on the caller holding a FOR UPDATE lock on
    # `request` (mirrors service.approve_story_request's contract) so two
    # concurrent authoring-plan calls for the same request cannot both pass
    # this existence check and both insert a GenerationJob for the same concept.
    # #VERIFY: api/story_requests.py::create_authoring_plan loads the request
    # with for_update=True before calling this function.
    existing = await session.scalar(
        select(GenerationJob).where(GenerationJob.concept_id == concept.id)
    )
    if existing is not None:
        msg = f"a generation job already exists for concept '{concept.id}'"
        raise StateTransitionError(msg)

    if mechanism == "skill" and prep_model not in SKILL_MECHANISM_MODELS:
        msg = f"prep_model '{prep_model}' is not a recognized Claude Code session model"
        raise ValidationError(msg, field="prep_model", value=prep_model)

    authoring_metadata = await _automated_provider_metadata(session, plan)

    band = _band_of(concept)
    skeleton_slug: str | None = None
    skeleton_band: str | None = None
    skeleton_alternatives: list[str] = []
    skeleton_warnings: list[str] = []
    differentiation = _Differentiation()
    if method == "skeleton_fill":
        (
            skeleton_slug,
            skeleton_band,
            skeleton_alternatives,
            skeleton_warnings,
            differentiation,
        ) = await _resolve_skeleton_fill(session, plan, concept, request, band=band)
    elif method == "route_map":
        choices, skeleton_alternatives, skeleton_warnings = await _resolve_route_map(
            session, plan, concept, request, band=band
        )
        skeleton_slug = choices.get(ROUTE_MAP_SLUG_KEY)
        authoring_metadata = authoring_metadata or SkeletonAuthoringMetadata()
        authoring_metadata.update(choices)

    warnings = eligibility_warnings(method, mechanism, band, prep_model)
    warnings.extend(skeleton_warnings)

    if method == "skeleton_fill":
        status = "awaiting_manual_fill" if mechanism == "skill" else "queued"
        # WS-7 D7 (design section 6.2): persist the in-cell alternatives for the
        # worker's bounded re-route, but ONLY on the auto-pick path. An admin
        # override (plan.skeleton_slug set) is a deliberate pick and must never
        # be silently re-routed, so it persists [] regardless of what in-cell
        # candidates _resolve_skeleton_fill happened to enumerate.
        persisted_alternatives = (
            [] if plan.skeleton_slug is not None else skeleton_alternatives
        )
        # A7: draw one craft axis, seeded on the request id so a re-run
        # reproduces it. Deterministic on purpose: a randomly-drawn axis would
        # confound every before-and-after comparison of its effect.
        axis = select_axis(str(request.id))
        # Annotated, not bare: SkeletonAuthoringMetadata is the declared shape
        # of this dict, and applying it here is what keeps the two in step. It
        # was documentation-only until 2026-07-31 (UW-F22 d) and had drifted by
        # four keys and four nullabilities, because nothing checked it.
        skeleton_metadata: SkeletonAuthoringMetadata = {
            **(authoring_metadata or SkeletonAuthoringMetadata()),
            SKELETON_SLUG_KEY: skeleton_slug,
            SKELETON_BAND_KEY: skeleton_band,
            SKELETON_ALTERNATIVES_KEY: persisted_alternatives,
            DIFFERENTIATION_LEVEL_KEY: differentiation.level,
            VARIATION_AXIS_KEY: axis.key,
            PRIOR_TITLES_KEY: list(differentiation.prior_titles),
            PRIOR_THEME_TAGS_KEY: list(differentiation.prior_theme_tags),
            "theme_brief": concept.brief,
            "review_stage1_model": plan.review_stage1_model,
            "review_stage2_model": plan.review_stage2_model,
        }
        job = GenerationJob(
            concept_id=concept.id,
            status=status,
            model=prep_model,
            # dict(): the JSONB column is dict[str, object]; a TypedDict is not
            # assignable to it (mutable-value invariance), so the shape is
            # checked here and widened at the boundary.
            authoring_metadata=dict(skeleton_metadata),
        )
    else:
        job = GenerationJob(
            concept_id=concept.id,
            status="queued",
            model=prep_model,
            authoring_metadata=(
                dict(authoring_metadata) if authoring_metadata is not None else None
            ),
        )

    session.add(job)
    await session.flush()

    # #CRITICAL: external-resources: this writes a PipelineEvent row inside the
    # caller's transaction; a failure here must roll the job creation back, not
    # be swallowed (mirrors record_event's own contract).
    # #VERIFY: no try/except around this call; failures propagate to the
    # unit-of-work started by api/story_requests.py::create_authoring_plan.
    await record_event(
        session,
        actor,
        entity_type="generation_job",
        entity_id=str(job.id),
        event_type=EventType.PLAN_ASSIGNED,
        to_state=job.status,
        payload={"job_status": job.status, "plan_kind": plan.method},
    )
    return AuthoringPlanResult(
        job=job,
        skeleton_slug=skeleton_slug,
        warnings=warnings,
        skeleton_alternatives=skeleton_alternatives,
    )
