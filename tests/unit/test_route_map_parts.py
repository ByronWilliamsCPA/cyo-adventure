"""Tests for the smaller parts: sparks, story cards, slips, stage providers."""

from __future__ import annotations

import json
from typing import Any

import pytest

from cyo_adventure.core.config import Settings
from cyo_adventure.core.exceptions import ConfigurationError, ValidationError
from cyo_adventure.generation.pii import PiiContext
from cyo_adventure.generation.route_map import providers
from cyo_adventure.generation.route_map.mapping import build_route_map
from cyo_adventure.generation.route_map.plan import parse_plan
from cyo_adventure.generation.route_map.providers import (
    RouteMapProviders,
    StageModels,
    build_route_map_providers,
)
from cyo_adventure.generation.route_map.shelf import (
    StoryCard,
    card_of,
    read_card,
    shelf_text,
)
from cyo_adventure.generation.route_map.slips import (
    Slip,
    parse_slips,
    route_can_be_walked,
)
from cyo_adventure.generation.route_map.sparks import SPARK_AXES, draw_sparks
from cyo_adventure.generation.route_map.spec import book_spec
from cyo_adventure.generation.usage import UsageLedger
from tests.unit.route_map_fakes import (
    ScriptedAuthor,
    slip,
    small_skeleton,
    story_plan,
)

pytestmark = pytest.mark.unit

ROUTE_MAP = build_route_map(small_skeleton())
NOBODY = PiiContext(child_names=frozenset())


class TestSparks:
    """Starting points that keep books apart."""

    def test_draw_sparks_same_seed_draws_the_same_sparks(self) -> None:
        assert draw_sparks("job-1") == draw_sparks("job-1")

    def test_draw_sparks_seeds_reach_every_spark(self) -> None:
        drawn = {
            spark.key for n in range(400) for spark in draw_sparks(str(n)).values()
        }

        assert drawn == {s.key for library in SPARK_AXES.values() for s in library}

    def test_draw_sparks_recent_ones_are_skipped(self) -> None:
        first = draw_sparks("job")
        second = draw_sparks("job", recent=[spark.key for spark in first.values()])

        assert not {s.key for s in first.values()} & {s.key for s in second.values()}

    def test_draw_sparks_an_exhausted_axis_starts_over(self) -> None:
        everything = [spark.key for library in SPARK_AXES.values() for spark in library]

        assert draw_sparks("job", recent=everything) == draw_sparks("job")

    def test_spark_keys_are_unique(self) -> None:
        keys = [spark.key for library in SPARK_AXES.values() for spark in library]

        assert len(keys) == len(set(keys))


class TestStoryCards:
    """What a later book is told about an earlier one."""

    def _card(self) -> StoryCard:
        plan, _ = parse_plan(json.dumps(story_plan(ROUTE_MAP.to_payload())))
        assert plan is not None
        return card_of(plan, ["shape_feud"])

    def test_a_card_survives_being_stored(self) -> None:
        card = self._card()
        stored = json.loads(json.dumps(card.to_report()))

        assert read_card(stored, title=card.title, themes=card.themes) == card
        assert card.names == ("Otis",)

    @pytest.mark.parametrize("stored", [None, "x", 4, [], {"names": "Otis"}])
    def test_a_book_without_a_usable_card_still_has_its_title(
        self, stored: object
    ) -> None:
        card = read_card(stored, title="The Old Cave", themes=["mystery"])

        assert card == StoryCard(title="The Old Cave", themes=("mystery",))

    def test_shelf_text_lists_what_a_book_was_about_and_not_its_sparks(self) -> None:
        text = shelf_text([self._card(), StoryCard(title="Bare")], NOBODY)

        assert "A goat runs a ferry" in text
        assert "shape_feud" not in text
        assert text.splitlines()[1] == '{"title": "Bare"}'

    def test_shelf_text_card_naming_a_real_child_is_left_out(self) -> None:
        cards = [StoryCard(title="Emma and the Goat"), StoryCard(title="Bare")]

        text = shelf_text(cards, PiiContext(child_names=frozenset({"Emma"})))

        assert text == '{"title": "Bare"}'

    def test_shelf_text_empty_shelf_says_so(self) -> None:
        assert shelf_text([], NOBODY) == "(none yet)"


class TestSlips:
    """Claims checked before anyone acts on them."""

    @pytest.mark.parametrize(
        ("route", "page", "walkable"),
        [
            ("P01 > P02 > P04", "P04", True),
            ("P01 > P04", "P04", True),
            ("P01 > P03", "P05", True),
            ("", "P04", True),
            ("by the river", "P04", True),
            ("P01 > P02 > P05", "P05", False),
            ("P04 > P02", "P02", False),
            ("P01 > P44 > P04", "P04", False),
        ],
    )
    def test_route_can_be_walked(self, route: str, page: str, walkable: bool) -> None:
        assert route_can_be_walked(ROUTE_MAP, route, page) is walkable

    def test_parse_slips_keeps_the_believable_ones(self) -> None:
        raw = json.dumps(
            {
                "slips": [
                    slip("P04", route="P01 > P02 > P04"),
                    slip("P05", route="P01 > P02 > P05"),
                    slip("P88"),
                    slip("P04", kind="boring"),
                    "not a slip",
                ]
            }
        )

        reading = parse_slips(raw, ROUTE_MAP)

        assert reading is not None
        assert [(s.page, s.kind) for s in reading.slips] == [
            ("P04", "unknown_fact"),
            ("P04", "contradiction"),
        ]

    def test_parse_slips_counts_the_faults_it_cannot_read(self) -> None:
        """One readable fault does not make the others go away."""
        raw = json.dumps({"slips": [slip("P02"), slip("the last page"), "P04 is odd"]})

        reading = parse_slips(raw, ROUTE_MAP)

        assert reading is not None
        assert [s.page for s in reading.slips] == ["P02"]
        assert reading.unread == 2

    @pytest.mark.parametrize("page", ["P4", "p04", "Page 4", "page #4", 4, " 4 "])
    def test_parse_slips_reads_a_page_however_it_is_written(self, page: object) -> None:
        entry = {**slip("P04", route="page 1 > p2 > P4"), "page": page}
        raw = json.dumps({"slips": [entry]})

        reading = parse_slips(raw, ROUTE_MAP)

        assert reading is not None
        assert [(s.page, s.mend_page) for s in reading.slips] == [("P04", "P04")]
        assert reading.unread == 0

    def test_parse_slips_reads_an_untidy_editor(self) -> None:
        """A slip told loosely is still a slip."""
        entry = slip(
            "P04, the dock",
            kind="Unknown Fact",
            route=["P01", "P02"],
            quote=None,
            why="long " * 400,
            confuses_reader="no",
        )

        reading = parse_slips(json.dumps({"slips": [entry]}), ROUTE_MAP)

        assert reading is not None
        found = reading.slips[0]
        assert (found.page, found.kind, found.route) == (
            "P04",
            "unknown_fact",
            "P01 > P02",
        )
        assert (found.quote, found.confuses_reader) == ("", False)
        assert len(found.why) <= 600

    @pytest.mark.parametrize("entry", ["Otis is new here", {"page": 4}, slip("")])
    def test_parse_slips_an_answer_of_nothing_readable_is_not_a_clean_book(
        self, entry: object
    ) -> None:
        assert parse_slips(json.dumps({"slips": [entry]}), ROUTE_MAP) is None

    def test_parse_slips_a_page_nobody_asked_about_is_ignored(self) -> None:
        raw = json.dumps({"slips": [slip("P04"), slip("P02")]})

        reading = parse_slips(raw, ROUTE_MAP, ["P02"])

        assert reading is not None
        assert [s.page for s in reading.slips] == ["P02"]

    @pytest.mark.parametrize(
        ("named", "mended"),
        [
            ("P02", "P02"),
            ("P04", "P04"),
            ("", "P04"),
            ("P44", "P04"),
            ("P05", "P04"),
            ("the option on P02", "P02"),
            ("the last page", "P04"),
        ],
    )
    def test_parse_slips_a_mend_goes_only_to_a_page_that_leads_there(
        self, named: str, mended: str
    ) -> None:
        raw = json.dumps({"slips": [slip("P04", mend_page=named)]})

        reading = parse_slips(raw, ROUTE_MAP)

        assert reading is not None
        assert [(s.page, s.mend_page) for s in reading.slips] == [("P04", mended)]

    def test_as_fault_for_an_earlier_page_says_where_the_trouble_shows(self) -> None:
        fault = Slip.model_validate(slip("P04", mend_page="P02")).as_fault()

        assert fault.startswith("The trouble shows on P04. This reader never met")
        assert 'The words on P04: "says Otis".' in fault

    @pytest.mark.parametrize("raw", ["", "All good!", "[]", "{}", '{"slips": 0}'])
    def test_parse_slips_an_unreadable_answer_is_not_a_clean_book(
        self, raw: str
    ) -> None:
        assert parse_slips(raw, ROUTE_MAP) is None

    def test_as_fault_says_what_is_wrong_where_and_for_whom(self) -> None:
        text = Slip.model_validate(slip("P04", route="P01 > P02")).as_fault()

        for part in ("never met Otis", '"says Otis"', "P01 > P02", "Say who Otis is"):
            assert part in text
        bare = Slip.model_validate(slip("P04", quote="", fix=""))
        assert bare.as_fault() == "This reader never met Otis."


class TestStageProviders:
    """Which backend answers which stage."""

    def _built(
        self, monkeypatch: pytest.MonkeyPatch, models: StageModels
    ) -> tuple[list[dict[str, Any]], RouteMapProviders, UsageLedger]:
        made: list[dict[str, Any]] = []

        def fake(settings: Settings, **kwargs: Any) -> ScriptedAuthor:
            made.append({"effort": settings.anthropic_effort, **kwargs})
            return ScriptedAuthor()

        monkeypatch.setattr(providers, "build_provider", fake)
        settings = Settings(
            route_map_plan_effort="high",
            route_map_prose_effort="low",
            route_map_check_effort="medium",
        )
        ledger = UsageLedger()
        return made, build_route_map_providers(settings, models, ledger), ledger

    def test_each_stage_thinks_as_hard_as_its_own_setting(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        made, _, _ = self._built(monkeypatch, StageModels("anthropic", "m1"))

        assert [leg["effort"] for leg in made] == ["high", "low", "medium"]
        assert {leg["model_override"] for leg in made} == {"m1"}

    def test_a_second_model_writes_and_the_first_plans_and_checks(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        models = StageModels("anthropic", "big", "openrouter", "small")
        made, _, _ = self._built(monkeypatch, models)

        assert [(m["provider_override"], m["model_override"]) for m in made] == [
            ("anthropic", "big"),
            ("openrouter", "small"),
            ("anthropic", "big"),
        ]

    def test_every_stage_is_built_on_the_family_lane(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        models = StageModels("anthropic", "big", "openrouter", "small")
        made, _, _ = self._built(monkeypatch, models)

        assert [leg["lane"] for leg in made] == ["family"] * 3

    @pytest.mark.asyncio
    async def test_all_stages_bill_to_the_same_job(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _, built, ledger = self._built(monkeypatch, StageModels())

        for leg in (built.plan, built.prose, built.check):
            await leg.complete(
                system="You are a continuity editor", prompt="x", max_tokens=5
            )

        assert ledger.snapshot().call_count == 3

    def test_a_backend_without_its_key_is_refused_by_name(self) -> None:
        settings = Settings(anthropic_api_key=None)
        models = StageModels("anthropic", "claude-opus-5-6")
        ledger = UsageLedger()

        with pytest.raises(ConfigurationError):
            build_route_map_providers(settings, models, ledger)


class TestBookSpec:
    """The band's limits."""

    def test_book_spec_young_band_is_stricter_than_a_teen_one(self) -> None:
        young, teen = small_skeleton(), small_skeleton()
        young["metadata"]["age_band"] = "3-5"
        teen["metadata"]["age_band"] = "13-16"

        young_spec, teen_spec = book_spec(young), book_spec(teen)

        assert young_spec.ceiling["violence"] == "none"
        assert not young_spec.deaths_allowed
        assert teen_spec.deaths_allowed
        assert young_spec.longest_page == 90

    def test_book_spec_broken_metadata_is_refused(self) -> None:
        with pytest.raises(ValidationError, match="metadata is not valid"):
            book_spec({"metadata": {"age_band": "8-11"}})
