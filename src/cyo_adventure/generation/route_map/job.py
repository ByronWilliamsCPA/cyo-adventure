"""Run one queued route-map job: read its choices, and make the book."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Final

from cyo_adventure.core.exceptions import ResourceNotFoundError
from cyo_adventure.generation.authoring_metadata import (
    PROSE_MODEL_KEY,
    PROSE_PROVIDER_KEY,
    ROUTE_MAP_BAND_KEY,
    ROUTE_MAP_SLUG_KEY,
)
from cyo_adventure.generation.metered import MeteredProvider
from cyo_adventure.generation.route_map.library import load_shelf
from cyo_adventure.generation.route_map.pipeline import (
    RouteMapJob,
    RouteMapLimits,
    write_route_map_story,
)
from cyo_adventure.generation.route_map.providers import (
    RouteMapProviders,
    StageModels,
    build_route_map_providers,
)
from cyo_adventure.generation.skeleton import load_skeleton
from cyo_adventure.generation.skeleton_match import resolve_skeleton_path

if TYPE_CHECKING:
    import uuid
    from collections.abc import Mapping

    from sqlalchemy.ext.asyncio import AsyncSession

    from cyo_adventure.core.config import Settings
    from cyo_adventure.generation.concept import ConceptBrief
    from cyo_adventure.generation.orchestrator import GenerationOutcome
    from cyo_adventure.generation.pii import PiiContext
    from cyo_adventure.generation.provider import GenerationProvider
    from cyo_adventure.generation.usage import UsageLedger

__all__ = [
    "RouteMapOrder",
    "is_route_map_job",
    "make_route_map_book",
    "stage_providers",
]

# Share of the job's time after which no further polishing starts, and the share at
# which a polishing call still in flight is given up. The rest is for moderation
# and for saving the book. Only the mend of a book the gate blocks, which would
# otherwise be lost, may run on to the last share.
_POLISH_SHARE: Final = 0.6
_CUTOFF_SHARE: Final = 0.75
_RESCUE_SHARE: Final = 0.9


@dataclass(frozen=True, slots=True)
class RouteMapOrder:
    """What the worker knows about one job.

    Attributes:
        job_id (uuid.UUID): The job, which also seeds the story sparks.
        family_id (uuid.UUID): The family the book is for.
        authoring (Mapping[str, object]): The job's stored choices.
        brief (ConceptBrief): The screened request.
        pii (PiiContext): Real child names that must never reach a provider.
        providers (RouteMapProviders): The backend for each stage.
    """

    job_id: uuid.UUID
    family_id: uuid.UUID
    authoring: Mapping[str, object]
    brief: ConceptBrief
    pii: PiiContext
    providers: RouteMapProviders


def _text(authoring: Mapping[str, object], key: str) -> str | None:
    """Read one optional string from a job's stored choices.

    Args:
        authoring: The stored choices.
        key: The key.

    Returns:
        str | None: The value, or None when it is absent or not a string.
    """
    value = authoring.get(key)
    return value if isinstance(value, str) else None


def is_route_map_job(authoring: Mapping[str, object] | None) -> bool:
    """Say whether a job is to be written on a route map.

    Args:
        authoring: The job's stored choices, or None.

    Returns:
        bool: True when it names a layout.
    """
    return authoring is not None and _text(authoring, ROUTE_MAP_SLUG_KEY) is not None


def stage_providers(
    settings: Settings,
    authoring: Mapping[str, object],
    ledger: UsageLedger,
    *,
    injected: GenerationProvider | None = None,
) -> RouteMapProviders:
    """Build the providers a job's stored choices name.

    Args:
        settings: Application settings.
        authoring: The stored choices.
        ledger: The job's ledger.
        injected: A provider to use for every stage instead, as tests do.

    Returns:
        RouteMapProviders: The metered providers.

    Raises:
        ConfigurationError: If a named backend cannot be built.
    """
    if injected is not None:
        return RouteMapProviders.single(MeteredProvider(injected, ledger=ledger))
    # #CRITICAL: security: both pairs were checked against the enabled allowlist
    # when the plan was made; here they are only read back. A stored value of the
    # wrong type is treated as absent, never passed on.
    # #VERIFY: tests/unit/test_route_map_job.py::
    # test_stage_providers_reads_both_pairs_back_from_the_job.
    return build_route_map_providers(
        settings,
        StageModels(
            plan_provider=_text(authoring, "provider"),
            plan_model=_text(authoring, "model"),
            prose_provider=_text(authoring, PROSE_PROVIDER_KEY),
            prose_model=_text(authoring, PROSE_MODEL_KEY),
        ),
        ledger,
    )


async def make_route_map_book(
    session: AsyncSession, settings: Settings, order: RouteMapOrder
) -> GenerationOutcome:
    """Make the book a route-map job asks for.

    Args:
        session: The worker's open session. Only read from.
        settings: Application settings.
        order: The job.

    Returns:
        GenerationOutcome: The outcome, for the worker to save.

    Raises:
        ResourceNotFoundError: If the job names no layout, or one that is gone.
        ValidationError: If the layout is not usable, or a prompt would carry a
            real child's details.
        ProviderError: If a backend the book cannot do without fails.
    """
    slug = _text(order.authoring, ROUTE_MAP_SLUG_KEY)
    if slug is None:
        msg = "the job names no route map"
        raise ResourceNotFoundError(msg)
    band = _text(order.authoring, ROUTE_MAP_BAND_KEY) or order.brief.age_band.value
    # #ASSUME: external-resources: the layout is read from the image the worker
    # runs, which can be older or newer than the one that planned the job.
    # A layout that is gone fails the job by name, before anything is spent.
    # #VERIFY: tests/unit/test_route_map_job.py::
    # test_make_route_map_book_a_layout_that_is_gone_is_named.
    try:
        skeleton = load_skeleton(resolve_skeleton_path(band, slug))
    except OSError as exc:
        msg = f"route map '{slug}' for ages {band} cannot be read"
        raise ResourceNotFoundError(msg) from exc
    shelf = await load_shelf(session, order.family_id)
    return await write_route_map_story(
        RouteMapJob(
            skeleton=skeleton,
            slug=slug,
            brief=order.brief,
            pii=order.pii,
            providers=order.providers,
            seed=str(order.job_id),
            shelf=shelf.cards,
            recent_sparks=shelf.recent_sparks,
            limits=RouteMapLimits(
                polish_deadline_seconds=_POLISH_SHARE
                * settings.generation_job_timeout_seconds,
                polish_cutoff_seconds=_CUTOFF_SHARE
                * settings.generation_job_timeout_seconds,
                rescue_cutoff_seconds=_RESCUE_SHARE
                * settings.generation_job_timeout_seconds,
            ),
        )
    )
