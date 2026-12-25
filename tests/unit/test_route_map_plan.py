"""Tests for reading a planning answer and cleaning its text."""

from __future__ import annotations

import json
from typing import Any

import pytest

from cyo_adventure.generation.pii import PiiContext, assert_prompt_pii_safe
from cyo_adventure.generation.route_map.mapping import build_route_map
from cyo_adventure.generation.route_map.plan import (
    clean_text,
    parse_json_object,
    parse_plan,
    patch_plan,
)
from tests.unit.route_map_fakes import small_skeleton, story_plan

pytestmark = pytest.mark.unit

DASH = chr(0x2014)


def _raw_plan(**overrides: Any) -> dict[str, Any]:
    rows = build_route_map(small_skeleton()).to_payload()
    return story_plan(rows, **overrides)


class TestCleanText:
    """House style applied to model text."""

    @pytest.mark.parametrize(
        ("raw", "clean"),
        [
            (f"The goat {DASH} a big one {DASH} sat.", "The goat, a big one, sat."),
            (f'"But I{DASH}" says Otis.', '"But I..." says Otis.'),
            (f"He stops {DASH}", "He stops..."),
            ("  plain  ", "plain"),
        ],
    )
    def test_clean_text_dash_is_replaced(self, raw: str, clean: str) -> None:
        assert clean_text(raw) == clean

    @pytest.mark.parametrize(
        ("raw", "clean"),
        [
            ("You have 3 days and 12 ducks.", "You have three days and twelve ducks."),
            ("Lane 42.", "Lane forty-two."),
            ("Count to 90!", "Count to ninety!"),
            ("It is 3:45 and costs $5 or 1.5.", "It is 3:45 and costs $5 or 1.5."),
            ("In 1987 room 214 burned.", "In 1987 room 214 burned."),
            ("The P14 badge", "The P14 badge"),
        ],
    )
    def test_clean_text_small_numbers_are_spelled_out(
        self, raw: str, clean: str
    ) -> None:
        assert clean_text(raw) == clean

    def test_clean_text_a_harmless_phrase_no_longer_reads_as_an_address(self) -> None:
        nobody = PiiContext(child_names=frozenset())
        cleaned = clean_text("You send Mole 7 through the same way.")

        assert isinstance(cleaned, str)
        assert_prompt_pii_safe(cleaned, forbidden=nobody)

    def test_clean_text_leaves_other_types_for_the_field_to_refuse(self) -> None:
        assert clean_text(7) == 7


class TestParseJsonObject:
    """Untrusted model output."""

    @pytest.mark.parametrize("fence", ["{}", "```json\n{}\n```", "```\n{}\n```\n"])
    def test_parse_json_object_one_surrounding_fence_is_tolerated(
        self, fence: str
    ) -> None:
        assert parse_json_object(fence.format('{"a": 1}')) == {"a": 1}

    @pytest.mark.parametrize("raw", ["", "not json", "[1]", '{"a": 1', "null"])
    def test_parse_json_object_anything_else_returns_none(self, raw: str) -> None:
        assert parse_json_object(raw) is None

    def test_parse_json_object_deeply_nested_input_returns_none(self) -> None:
        assert parse_json_object("[" * 200_000) is None


class TestParsePlan:
    """The whole plan."""

    def test_parse_plan_a_good_answer_is_read_and_extras_are_dropped(self) -> None:
        plan, reasons = parse_plan(json.dumps(_raw_plan(surprise="ignored")))

        assert reasons == []
        assert plan is not None
        assert plan.title == "The Goat Ferry"
        assert not hasattr(plan, "surprise")

    def test_parse_plan_a_cut_off_answer_says_so(self) -> None:
        plan, reasons = parse_plan(json.dumps(_raw_plan())[:-40])

        assert plan is None
        assert "one complete JSON object" in reasons[0]

    def test_parse_plan_reasons_name_the_field_and_never_echo_its_text(self) -> None:
        secret = "Emma lives here " * 60
        plan, reasons = parse_plan(json.dumps(_raw_plan(premise=secret, title="")))

        assert plan is None
        assert {reason.split(":")[0] for reason in reasons} == {"premise", "title"}
        assert "Emma" not in " ".join(reasons)


class TestPatchPlan:
    """Applying a repair."""

    def test_patch_plan_changes_only_what_the_answer_names(self) -> None:
        plan, _ = parse_plan(json.dumps(_raw_plan()))
        assert plan is not None
        fixed = {"purpose": "New.", "options": ["Go on"], "needs": ["F2"]}

        patched = patch_plan(
            plan,
            json.dumps(
                {
                    "pages": {"P02": fixed},
                    "facts": {"F2": {"text": "Ducks bite.", "kind": "happened"}},
                }
            ),
        )

        assert patched is not None
        assert patched.pages["P02"].purpose == "New."
        assert patched.pages["P03"] == plan.pages["P03"]
        assert set(patched.facts) == {"F1", "F2"}
        assert patched.cast == plan.cast

    @pytest.mark.parametrize("raw", ["nope", '{"pages": {"P02": {"purpose": 4}}}'])
    def test_patch_plan_an_unusable_answer_returns_none(self, raw: str) -> None:
        plan, _ = parse_plan(json.dumps(_raw_plan()))
        assert plan is not None

        assert patch_plan(plan, raw) is None
