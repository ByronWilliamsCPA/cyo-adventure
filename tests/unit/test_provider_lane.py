# SPDX-FileCopyrightText: 2026 Byron Williams <byronawilliams@gmail.com>
#
# SPDX-License-Identifier: MIT
"""The provider lane rule: who triggered a job constrains which leg it may use.

Ruled 2026-08-23 (D1 in ``generation-review-workstream-plan-2026-08-22.md``,
tracked at ``UW-C346``) and amended 2026-12-25. The original ruling kept
family-triggered jobs off the direct Anthropic leg because the operator's only
Anthropic account was a personal subscription; the amendment readmits the leg
now that it bills an API key. Every live provider is therefore permitted today,
and what these tests hold onto is the MECHANISM: a provider nobody has ruled on
is refused for families, by default, before any credentialled client is built.

The control is a parameter on :func:`build_provider` rather than a check at its
call sites, and it defaults to the RESTRICTIVE lane, so a future call site that
forgets to state a lane is restricted rather than permitted.
"""

from __future__ import annotations

import pytest

from cyo_adventure.core.config import Settings
from cyo_adventure.core.exceptions import ConfigurationError
from cyo_adventure.generation import provider as provider_module
from cyo_adventure.generation.provider import build_provider
from cyo_adventure.generation.providers import (
    AnthropicProvider,
    FallbackProvider,
    ModalProvider,
)

_MODAL = {
    "modal_base_url": "https://example.modal.run",
    "modal_model": "deepseek/deepseek-v4-pro",
}


@pytest.fixture
def anthropic_unlisted(monkeypatch: pytest.MonkeyPatch) -> None:
    """Take one real provider off the family list, standing in for a new one.

    No live provider is off the list any more, so the rule has nothing to refuse
    unless the list is narrowed. Narrowing it, rather than inventing a provider
    name, keeps the refusal distinguishable from the unknown-provider error.
    """
    monkeypatch.setattr(
        provider_module,
        "FAMILY_LANE_PROVIDERS",
        frozenset({"mock", "openrouter", "modal"}),
    )


@pytest.mark.usefixtures("anthropic_unlisted")
class TestFamilyLaneRefusesAnUnlistedProvider:
    """A kid- or guardian-triggered job cannot reach a leg nobody listed."""

    def test_the_global_default_alone_cannot_reach_an_unlisted_leg(self) -> None:
        """A misconfigured global setting is refused, not obeyed."""
        settings = Settings(
            generation_provider="anthropic", anthropic_api_key="sk-ant-test"
        )

        with pytest.raises(ConfigurationError) as excinfo:
            build_provider(settings)

        assert "anthropic" in str(excinfo.value)
        assert "family" in str(excinfo.value)

    def test_an_override_cannot_reach_an_unlisted_leg_either(self) -> None:
        """Defence in depth: the per-job override is refused on this lane too."""
        settings = Settings(
            generation_provider="openrouter",
            openrouter_api_key="or-test",
            anthropic_api_key="sk-ant-test",
        )

        with pytest.raises(ConfigurationError, match="not permitted on the 'family'"):
            build_provider(settings, provider_override="anthropic", lane="family")

    def test_the_restrictive_lane_is_the_default(self) -> None:
        """Omitting the lane must fail closed, not open."""
        settings = Settings(
            generation_provider="anthropic", anthropic_api_key="sk-ant-test"
        )

        with pytest.raises(ConfigurationError, match="not permitted on the 'family'"):
            build_provider(settings)

    def test_the_refusal_comes_before_the_credential_is_looked_at(self) -> None:
        """An unlisted leg is refused as unlisted even with no key configured."""
        settings = Settings(generation_provider="anthropic", anthropic_api_key=None)

        with pytest.raises(ConfigurationError, match="not permitted on the 'family'"):
            build_provider(settings)


class TestFamilyLanePermitsTheDirectAnthropicLeg:
    """The 2026-12-25 amendment: families may use the operator's API key."""

    def test_a_job_override_builds_the_direct_leg(self) -> None:
        """The path a family job takes when an admin picks a direct model."""
        settings = Settings(
            generation_provider="openrouter",
            openrouter_api_key="or-test",
            anthropic_api_key="sk-ant-test",
        )

        built = build_provider(
            settings,
            provider_override="anthropic",
            model_override="claude-opus-5-6",
            lane="family",
        )

        assert isinstance(built, AnthropicProvider)
        assert built.model == "claude-opus-5-6"

    def test_a_missing_key_still_fails_by_name(self) -> None:
        """Permission is not a credential: an unset key is the operator's to fix."""
        settings = Settings(generation_provider="mock", anthropic_api_key=None)

        with pytest.raises(ConfigurationError, match="ANTHROPIC_API_KEY is not set"):
            build_provider(settings, provider_override="anthropic")


class TestFamilyLanePermitsTheRoutedLegs:
    """OpenRouter and Modal are both acceptable for a family-triggered job."""

    def test_openrouter_is_permitted(self) -> None:
        """The primary leg builds normally on the restricted lane."""
        settings = Settings(
            generation_provider="openrouter",
            openrouter_api_key="or-test",
            provider_fallback_enabled=False,
        )

        assert build_provider(settings, lane="family") is not None

    def test_modal_is_permitted(self) -> None:
        """Modal is the second acceptable routed leg, not an admin-only one."""
        settings = Settings(generation_provider="modal", **_MODAL)

        assert isinstance(build_provider(settings, lane="family"), ModalProvider)

    def test_mock_is_permitted(self) -> None:
        """The test double is reachable on every lane; it makes no calls."""
        settings = Settings(generation_provider="mock")

        assert build_provider(settings, lane="family") is not None

    def test_a_permitted_cascade_still_reaches_its_modal_backstop(self) -> None:
        """The lane check must not disturb the three-leg cascade it wraps."""
        settings = Settings(
            generation_provider="openrouter", openrouter_api_key="or-test", **_MODAL
        )

        built = build_provider(settings, lane="family")

        assert isinstance(built, FallbackProvider)
        assert isinstance(built.legs[-1], ModalProvider)


@pytest.mark.usefixtures("anthropic_unlisted")
class TestAdminLaneIsUnconstrained:
    """An admin choosing an allowlisted pair out of band is not lane-limited."""

    def test_anthropic_builds_on_the_admin_lane(self) -> None:
        """The admin lane adds no constraint of its own."""
        settings = Settings(
            generation_provider="anthropic", anthropic_api_key="sk-ant-test"
        )

        assert isinstance(build_provider(settings, lane="admin"), AnthropicProvider)

    def test_an_unknown_provider_is_still_rejected_on_the_admin_lane(self) -> None:
        """The lane rule adds a constraint; it removes none."""
        settings = Settings(generation_provider="mock")

        with pytest.raises(ConfigurationError, match="unknown generation_provider"):
            build_provider(settings, provider_override="nope", lane="admin")
