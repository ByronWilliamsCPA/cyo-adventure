"""Tests for what every reader of a page is certain to know."""

from __future__ import annotations

import itertools
import json
import random
from typing import Any

import pytest

from cyo_adventure.generation.route_map.checks import plan_problems
from cyo_adventure.generation.route_map.facts import (
    known_on_arrival,
    reader_knowledge,
    settle_plan,
)
from cyo_adventure.generation.route_map.mapping import RouteMap, build_route_map
from cyo_adventure.generation.route_map.plan import StoryPlan, parse_plan
from tests.unit.route_map_fakes import skeleton_node, small_skeleton, story_plan

pytestmark = pytest.mark.unit


def _plan(route_map: RouteMap, pages: dict[str, dict[str, Any]]) -> StoryPlan:
    """A plan with two facts and two people, some pages overridden."""
    raw = story_plan(
        route_map.to_payload(),
        cast={
            "C1": {"name": "Otis", "who": "a goat", "wants": "quiet"},
            "C2": {"name": "Bram", "who": "a duck", "wants": "bread"},
        },
        facts={
            "F1": {"text": "Ducks ride free.", "kind": "always"},
            "F2": {"text": "You promised Bram a crust.", "kind": "happened"},
        },
    )
    for page_id, page in raw["pages"].items():
        page.update({"people": [], "shows": [], "needs": []})
        page.update(pages.get(page_id, {}))
    plan, reasons = parse_plan(json.dumps(raw))
    assert plan is not None, reasons
    return plan


def _walks(route_map: RouteMap, length: int) -> dict[str, list[tuple[str, ...]]]:
    """Every walk from the start up to a length, grouped by where it arrives."""
    out: dict[str, list[tuple[str, ...]]] = {route_map.page_ids[0]: [()]}
    frontier: list[tuple[str, ...]] = [(route_map.page_ids[0],)]
    for _ in range(length):
        frontier = [
            (*walk, option.to)
            for walk in frontier
            for option in route_map.page(walk[-1]).options
        ]
        for walk in frontier:
            out.setdefault(walk[-1], []).append(walk[:-1])
    return out


class TestKnownOnArrival:
    """The computation itself."""

    def test_a_thing_shown_on_one_branch_is_possible_and_not_certain(self) -> None:
        route_map = build_route_map(small_skeleton())
        known = known_on_arrival(route_map, {"P02": frozenset({"F1"})})

        assert known["P04"] == (frozenset(), frozenset({"F1"}))

    def test_a_thing_shown_on_both_branches_is_certain(self) -> None:
        route_map = build_route_map(small_skeleton())
        shown = {"P02": frozenset({"F1"}), "P03": frozenset({"F1"})}

        assert known_on_arrival(route_map, shown)["P04"][0] == {"F1"}

    def test_a_page_does_not_count_as_known_what_it_shows_itself(self) -> None:
        route_map = build_route_map(small_skeleton())
        known = known_on_arrival(route_map, {"P04": frozenset({"F1"})})

        assert known["P04"][1] == frozenset()
        assert known["P06"][0] == {"F1"}

    def test_nothing_is_certain_on_a_start_page_even_when_it_can_be_revisited(
        self,
    ) -> None:
        skeleton = small_skeleton(
            [
                skeleton_node("n_a", ["n_b"]),
                skeleton_node("n_b", ["n_a", "n_c"]),
                skeleton_node("n_c", [], valence="positive"),
            ]
        )
        known = known_on_arrival(build_route_map(skeleton), {"P02": frozenset({"F1"})})

        assert known["P01"] == (frozenset(), frozenset({"F1"}))

    def test_no_facts_at_all_is_not_an_error(self) -> None:
        route_map = build_route_map(small_skeleton())

        assert set(known_on_arrival(route_map, {}).values()) == {
            (frozenset(), frozenset())
        }

    @pytest.mark.parametrize("seed", range(25))
    def test_it_agrees_with_walking_every_route_of_a_random_map(
        self, seed: int
    ) -> None:
        # Deliberately includes loops: the answer there is a fixed point, which
        # is easy to compute consistently and wrong.
        rng = random.Random(seed)
        size = 6
        nodes = [
            skeleton_node(
                f"n{i}",
                [f"n{i + 1}", f"n{rng.randrange(size)}"][: rng.randint(1, 2)],
            )
            for i in range(size)
        ]
        nodes.append(skeleton_node(f"n{size}", [], valence="positive"))
        route_map = build_route_map(small_skeleton(nodes))
        shown = {
            page: frozenset(f for f in ("F1", "F2", "F3") if rng.random() < 0.3)
            for page in route_map.page_ids
        }

        known = known_on_arrival(route_map, shown)

        for page, walks in _walks(route_map, 11).items():
            seen = [
                frozenset(itertools.chain.from_iterable(shown[p] for p in walk))
                for walk in walks
            ]
            assert known[page][0] == frozenset.intersection(*seen), page
            assert known[page][1] == frozenset.union(*seen), page


class TestReaderKnowledge:
    """Facts and people together."""

    def test_someone_met_on_one_route_only_is_listed_as_maybe_met(self) -> None:
        route_map = build_route_map(small_skeleton())
        plan = _plan(route_map, {"P01": {"people": ["C1"]}, "P03": {"people": ["C2"]}})

        known = reader_knowledge(route_map, plan)["P04"]

        assert (known.people, known.maybe_people) == ({"C1"}, {"C2"})


class TestSettlePlan:
    """Making every need met without a model."""

    def test_an_always_fact_is_told_again_where_it_is_needed(self) -> None:
        route_map = build_route_map(small_skeleton())
        plan = _plan(route_map, {"P02": {"shows": ["F1"]}, "P04": {"needs": ["F1"]}})

        page = settle_plan(route_map, plan).pages["P04"]

        assert (page.shows, page.needs) == (("F1",), ())

    def test_a_happened_fact_not_every_reader_has_is_no_longer_needed(self) -> None:
        route_map = build_route_map(small_skeleton())
        plan = _plan(route_map, {"P02": {"shows": ["F2"]}, "P04": {"needs": ["F2"]}})

        page = settle_plan(route_map, plan).pages["P04"]

        assert (page.shows, page.needs) == ((), ())

    def test_a_need_every_route_meets_is_left_alone(self) -> None:
        route_map = build_route_map(small_skeleton())
        plan = _plan(route_map, {"P01": {"shows": ["F2"]}, "P04": {"needs": ["F2"]}})

        assert settle_plan(route_map, plan).pages["P04"].needs == ("F2",)

    def test_undefined_ids_and_pages_off_the_map_are_dropped(self) -> None:
        route_map = build_route_map(small_skeleton())
        plan = _plan(
            route_map,
            {"P02": {"people": ["C1", "C9"], "shows": ["F9"], "needs": ["F8"]}},
        )
        stray = plan.model_copy(
            update={"pages": {**plan.pages, "P99": plan.pages["P02"]}}
        )

        settled = settle_plan(route_map, stray)

        assert "P99" not in settled.pages
        assert settled.pages["P02"].people == ("C1",)
        assert settled.pages["P02"].shows == settled.pages["P02"].needs == ()

    def test_a_settled_plan_has_no_problem_left_that_a_model_need_not_fix(self) -> None:
        route_map = build_route_map(small_skeleton())
        plan = _plan(
            route_map,
            {
                "P02": {"shows": ["F2"], "people": ["C7"]},
                "P04": {"needs": ["F1", "F2", "F7"]},
            },
        )
        assert plan_problems(route_map, plan)

        assert plan_problems(route_map, settle_plan(route_map, plan)) == []
