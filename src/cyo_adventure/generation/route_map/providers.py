"""Which backend answers each stage of a route-map job.

Planning is where the story is made and wants the strongest model. Writing from
a finished plan does not, and is most of the words. So a job may name two models,
and each stage thinks as hard as its own setting says.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from cyo_adventure.generation.metered import MeteredProvider
from cyo_adventure.generation.provider import build_provider

if TYPE_CHECKING:
    from cyo_adventure.core.config import EffortLevel, Settings
    from cyo_adventure.generation.provider import GenerationProvider
    from cyo_adventure.generation.usage import UsageLedger

__all__ = ["RouteMapProviders", "StageModels", "build_route_map_providers"]


@dataclass(frozen=True, slots=True)
class StageModels:
    """The backends an admin chose for a job.

    Attributes:
        plan_provider (str | None): Backend that plans and checks.
        plan_model (str | None): Its model.
        prose_provider (str | None): Backend that writes and mends, or None to
            use the planning one.
        prose_model (str | None): Its model.
    """

    plan_provider: str | None = None
    plan_model: str | None = None
    prose_provider: str | None = None
    prose_model: str | None = None


@dataclass(frozen=True, slots=True)
class RouteMapProviders:
    """One provider per stage.

    Attributes:
        plan (GenerationProvider): Plans the story and repairs the plan.
        prose (GenerationProvider): Writes and mends pages.
        check (GenerationProvider): Reads the finished book along its routes.
    """

    plan: GenerationProvider
    prose: GenerationProvider
    check: GenerationProvider

    @classmethod
    def single(cls, provider: GenerationProvider) -> RouteMapProviders:
        """Use one provider for every stage.

        Args:
            provider: The provider.

        Returns:
            RouteMapProviders: The same provider three times.
        """
        return cls(plan=provider, prose=provider, check=provider)


def build_route_map_providers(
    settings: Settings, models: StageModels, ledger: UsageLedger
) -> RouteMapProviders:
    """Build the stage providers for one job.

    Args:
        settings: Application settings.
        models: The backends the job names.
        ledger: The job's ledger. All three stages meter into it, so the cost
            recorded on the job row is the cost of the whole book.

    Returns:
        RouteMapProviders: The metered providers.

    Raises:
        ConfigurationError: If a named backend is unknown, not permitted for
            family work, or missing its credential.
    """

    def leg(
        provider: str | None, model: str | None, effort: EffortLevel
    ) -> MeteredProvider:
        # #CRITICAL: security: every route-map job is family work, so each stage
        # states the lane. A second model must not be a way around the first
        # one's restriction.
        # #VERIFY: tests/unit/test_route_map_parts.py::
        # test_every_stage_is_built_on_the_family_lane.
        return MeteredProvider(
            build_provider(
                settings.model_copy(update={"anthropic_effort": effort}),
                provider_override=provider,
                model_override=model,
                lane="family",
            ),
            ledger=ledger,
        )

    prose = (
        (models.prose_provider, models.prose_model)
        if models.prose_provider is not None
        else (models.plan_provider, models.plan_model)
    )
    return RouteMapProviders(
        plan=leg(
            models.plan_provider, models.plan_model, settings.route_map_plan_effort
        ),
        prose=leg(*prose, settings.route_map_prose_effort),
        check=leg(
            models.plan_provider, models.plan_model, settings.route_map_check_effort
        ),
    )
