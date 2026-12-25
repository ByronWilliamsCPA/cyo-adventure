"""Tests for the deterministic plan and page checks, and for assembly."""

from __future__ import annotations

import json
from typing import Any

import pytest

from cyo_adventure.generation.route_map.assemble import assemble_story
from cyo_adventure.generation.route_map.checks import (
    PageProblem,
    WrittenPage,
    clamp_plan,
    has_placeholder,
    page_problems,
    plan_problems,
    read_pages,
)
from cyo_adventure.generation.route_map.mapping import build_route_map
from cyo_adventure.generation.route_map.plan import StoryPlan, parse_plan
from cyo_adventure.storybook.models import ContentFlagLevel, Storybook
from tests.unit.route_map_fakes import prose, small_skeleton, story_plan

pytestmark = pytest.mark.unit

ROUTE_MAP = build_route_map(small_skeleton())


def _plan(**overrides: Any) -> StoryPlan:
    plan, reasons = parse_plan(
        json.dumps(story_plan(ROUTE_MAP.to_payload(), **overrides))
    )
    assert plan is not None, reasons
    return plan


def _with_page(page_id: str, **changes: Any) -> StoryPlan:
    plan = _plan()
    page = plan.pages[page_id].model_copy(update=changes)
    return plan.model_copy(update={"pages": {**plan.pages, page_id: page}})


class TestPlanProblems:
    """Faults a writer could not work around."""

    def test_a_complete_plan_has_none(self) -> None:
        assert plan_problems(ROUTE_MAP, _plan()) == []

    def test_a_missing_page_is_fatal_and_named(self) -> None:
        plan = _plan()
        pages = {k: v for k, v in plan.pages.items() if k != "P03"}

        problems = plan_problems(ROUTE_MAP, plan.model_copy(update={"pages": pages}))

        assert problems == [PageProblem("P03", "is missing")]
        assert problems[0].fatal

    @pytest.mark.parametrize(
        ("options", "message"),
        [
            (("Only one",), "exactly 2 option label"),
            (("Run", "run"), "same label"),
        ],
    )
    def test_options_that_do_not_fit_the_map_are_fatal(
        self, options: tuple[str, ...], message: str
    ) -> None:
        (problem,) = plan_problems(ROUTE_MAP, _with_page("P01", options=options))

        assert message in problem.message
        assert problem.fatal

    def test_an_ending_without_a_title_is_fatal(self) -> None:
        (problem,) = plan_problems(ROUTE_MAP, _with_page("P05", ending_title=None))

        assert (problem.page, problem.fatal) == ("P05", True)

    def test_two_endings_with_one_title_are_reported_and_not_fatal(self) -> None:
        plan = _with_page("P06", ending_title=_plan().pages["P05"].ending_title)

        (problem,) = plan_problems(ROUTE_MAP, plan)

        assert (problem.page, problem.fatal) == ("P06", False)

    @pytest.mark.parametrize(
        "changes", [{"people": ("C9",)}, {"shows": ("F9",)}, {"needs": ("F9",)}]
    )
    def test_an_undefined_id_is_reported_and_not_fatal(
        self, changes: dict[str, tuple[str, ...]]
    ) -> None:
        (problem,) = plan_problems(ROUTE_MAP, _with_page("P02", **changes))

        assert not problem.fatal

    def test_a_need_only_some_routes_meet_is_reported_for_a_happened_fact(
        self,
    ) -> None:
        plan = _with_page("P04", needs=("F2",))
        facts = {
            "F1": plan.facts["F1"],
            "F2": plan.facts["F1"].model_copy(update={"kind": "happened"}),
        }
        shown = plan.pages["P02"].model_copy(update={"shows": ("F2",)})
        plan = plan.model_copy(
            update={"facts": facts, "pages": {**plan.pages, "P02": shown}}
        )

        (problem,) = plan_problems(ROUTE_MAP, plan)

        assert problem.page == "P04"
        assert "F2" in problem.message
        assert not problem.fatal

    def test_a_page_off_the_map_is_reported_and_not_fatal(self) -> None:
        plan = _plan()
        stray = {**plan.pages, "P77": plan.pages["P02"]}

        (problem,) = plan_problems(ROUTE_MAP, plan.model_copy(update={"pages": stray}))

        assert not problem.fatal


class TestClampPlan:
    """Labels a model may not choose freely."""

    def test_unknown_themes_and_flags_over_the_ceiling_are_brought_in(self) -> None:
        plan = _plan(
            themes=["friendship", "crypto", "friendship"],
            content_flags={"violence": "intense", "scariness": "mild", "peril": "none"},
        )

        held = clamp_plan(
            plan,
            allowed_themes={"friendship"},
            ceiling={
                "violence": ContentFlagLevel.MILD,
                "scariness": ContentFlagLevel.MODERATE,
                "peril": ContentFlagLevel.MILD,
            },
        )

        assert held.themes == ("friendship",)
        assert held.content_flags.model_dump(mode="json") == {
            "violence": "mild",
            "scariness": "mild",
            "peril": "none",
        }


class TestReadPages:
    """A writer's answer, one page at a time."""

    @pytest.mark.parametrize("wrapped", [True, False])
    def test_pages_are_read_with_or_without_a_wrapper(self, wrapped: bool) -> None:
        pages = {"P01": {"body": "You go.", "options": ["Run"]}}
        raw = json.dumps({"pages": pages} if wrapped else pages)

        assert read_pages(raw, ["P01"]) == {"P01": WrittenPage("You go.", ("Run",))}

    @pytest.mark.parametrize(
        "bad",
        [
            None,
            "text",
            {"options": []},
            {"body": "  "},
            {"body": 4},
            {"body": "x" * 12_001},
            {"body": "ok", "options": "Run"},
            {"body": "ok", "options": [3]},
            {"body": "ok", "options": [""]},
            {"body": "ok", "options": ["y" * 161]},
        ],
    )
    def test_one_unusable_page_costs_only_itself(self, bad: object) -> None:
        raw = json.dumps({"P01": bad, "P02": {"body": "You stay."}})

        assert set(read_pages(raw, ["P01", "P02"])) == {"P02"}

    def test_a_page_nobody_asked_for_is_ignored(self) -> None:
        raw = json.dumps({"P09": {"body": "Surprise."}})

        assert read_pages(raw, ["P01"]) == {}

    def test_an_unreadable_answer_gives_no_pages(self) -> None:
        assert read_pages("Sorry, I cannot.", ["P01"]) == {}


class TestPageProblems:
    """One finished page against its place on the map."""

    page = ROUTE_MAP.page("P01")

    def _problems(self, body: str, options: tuple[str, ...] = ("A", "B")) -> list[str]:
        found = page_problems(self.page, WrittenPage(body, options), longest=60)
        return [problem.message for problem in found]

    def test_a_page_of_the_right_length_is_fine(self) -> None:
        assert self._problems(prose(40)) == []

    def test_a_summary_and_an_overlong_page_are_both_reported(self) -> None:
        assert "should be about 40" in self._problems("You go home.")[0]
        assert "must stay under 60" in self._problems(prose(75))[0]

    def test_without_a_band_limit_the_page_length_still_has_one(self) -> None:
        found = page_problems(
            self.page, WrittenPage(prose(75), ("A", "B")), longest=None
        )

        assert "must stay under 64" in found[0].message

    def test_a_page_id_in_the_prose_or_a_label_is_reported(self) -> None:
        assert self._problems(prose(40) + " Go to P07.")
        assert self._problems(prose(40), ("Turn to P02", "B"))

    @pytest.mark.parametrize("text", ["<<FILL words=4>>", "Hi {~HERO:Emma~}"])
    def test_template_marks_are_recognized(self, text: str) -> None:
        assert has_placeholder(text)
        assert not has_placeholder("You {grin} at <Otis>.")


class TestAssembleStory:
    """The finished document."""

    def test_it_is_a_valid_storybook_with_the_map_kept_and_the_story_new(self) -> None:
        skeleton = small_skeleton()
        plan = _plan()
        pages = {
            page.page_id: WrittenPage(prose(40, n), plan.pages[page.page_id].options)
            for n, page in enumerate(ROUTE_MAP.pages)
        }

        document = assemble_story(ROUTE_MAP, skeleton, plan, pages)
        story = Storybook.model_validate(document)

        assert story.title == "The Goat Ferry"
        assert story.metadata.narrative_person == "second"
        assert story.metadata.themes == ["friendship"]
        assert story.metadata.content_flags.peril == "mild"
        assert story.metadata.ending_count == 3
        assert [choice.target for choice in story.nodes[0].choices] == ["P02", "P03"]
        ending = story.nodes[4].ending
        assert ending is not None
        assert (ending.kind, ending.title) == ("setback", "Finish no4")
        text = json.dumps(document)
        assert "old" not in text.lower().replace("cold", "")
        assert "n_cave_mouth" not in text
