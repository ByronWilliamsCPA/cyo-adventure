"""Tests for reducing a skeleton to a bare route map."""

from __future__ import annotations

import json
from typing import Any

import pytest

from cyo_adventure.core.exceptions import ValidationError
from cyo_adventure.generation.route_map.assemble import commissioned_document
from cyo_adventure.generation.route_map.mapping import (
    build_route_map,
    route_map_blocker,
)
from cyo_adventure.generation.skeleton import load_skeleton, story_fill_rate
from cyo_adventure.generation.skeleton_match import (
    candidates_for_cell,
    resolve_skeleton_path,
)
from cyo_adventure.validator.gate import run_gate
from tests.unit.route_map_fakes import skeleton_node, small_skeleton

pytestmark = pytest.mark.unit


def _loop_skeleton() -> dict[str, Any]:
    """a -> b; b -> a, c(end)."""
    return small_skeleton(
        [
            skeleton_node("n_a", ["n_b"]),
            skeleton_node("n_b", ["n_a", "n_c"]),
            skeleton_node("n_c", [], valence="positive"),
        ]
    )


class TestWhatTheMapKeeps:
    """Positions, routes and consequences."""

    def test_pages_are_numbered_in_reading_order_from_the_start(self) -> None:
        route_map = build_route_map(small_skeleton())

        assert route_map.page_ids == ("P01", "P02", "P03", "P04", "P05", "P06", "P07")
        assert [page.kind for page in route_map.pages] == [
            "start",
            "passage",
            "decision",
            "decision",
            "ending",
            "ending",
            "ending",
        ]

    def test_an_option_reports_what_it_closes_off_and_where_it_rejoins(self) -> None:
        by_river, by_ladder = build_route_map(small_skeleton()).page("P01").options

        assert by_river.impact is not None
        assert by_ladder.impact is not None
        assert by_river.impact.closes_off == {"negative": 1}
        assert by_ladder.impact.closes_off == {}
        assert by_river.impact.endings_still_possible == {"neutral": 1, "positive": 1}
        assert (by_river.impact.rejoins_at, by_river.impact.pages_before_rejoin) == (
            "P04",
            1,
        )
        assert by_river.impact.fewest_pages_to_an_ending == 3
        assert by_ladder.impact.fewest_pages_to_an_ending == 2

    def test_options_that_never_meet_again_say_so(self) -> None:
        win, shrug = build_route_map(small_skeleton()).page("P04").options

        assert win.impact is not None
        assert shrug.impact is not None
        assert win.impact.rejoins_at is None
        assert win.impact.pages_before_rejoin is None

    def test_two_options_to_one_page_rejoin_nothing_and_do_not_crash(self) -> None:
        skeleton = small_skeleton(
            [
                skeleton_node("n_a", ["n_b", "n_b"]),
                skeleton_node("n_b", [], valence="positive"),
            ]
        )

        first, second = build_route_map(skeleton).page("P01").options

        assert first == second
        assert build_route_map(skeleton).page("P02").arrive_from == ("P01.1", "P01.2")

    def test_a_lone_onward_option_carries_no_impact(self) -> None:
        (only,) = build_route_map(small_skeleton()).page("P02").options

        assert only.impact is None

    def test_a_page_on_a_loop_is_marked_as_one_a_reader_can_return_to(self) -> None:
        route_map = build_route_map(_loop_skeleton())

        assert [page.revisitable for page in route_map.pages] == [True, True, False]
        assert route_map.to_payload()[0]["reader_can_return"] is True

    def test_after_lists_everything_still_ahead(self) -> None:
        route_map = build_route_map(small_skeleton())
        loop = build_route_map(_loop_skeleton())

        assert route_map.after("P02") == {"P04", "P06", "P07"}
        assert route_map.after("P05") == frozenset()
        assert "P01" in loop.after("P01")

    def test_ids_stay_the_same_width_past_ninety_nine_pages(self) -> None:
        nodes = [skeleton_node(f"n{i}", [f"n{i + 1}"]) for i in range(119)]
        nodes.append(skeleton_node("n119", [], valence="positive"))

        ids = build_route_map(small_skeleton(nodes)).page_ids

        assert (ids[0], ids[-1]) == ("P001", "P120")


class TestWhatTheMapDrops:
    """No trace of the original story."""

    @pytest.mark.parametrize("cell", [("8-11", "short"), ("5-8", "medium")])
    def test_no_catalog_text_or_node_id_survives(self, cell: tuple[str, str]) -> None:
        for slug in candidates_for_cell(*cell, "prose"):
            skeleton = load_skeleton(resolve_skeleton_path(cell[0], slug))
            if route_map_blocker(skeleton, max_pages=200) is not None:
                continue
            route_map = build_route_map(skeleton)
            rendered = json.dumps(
                [route_map.to_payload(), commissioned_document(route_map, skeleton)]
            )
            for node in skeleton["nodes"]:
                assert f'"{node["id"]}"' not in rendered
                assert node["body"] not in rendered
                for choice in node.get("choices") or []:
                    assert choice["label"] not in rendered
            assert str(skeleton["title"]) not in rendered


class TestTheCommissionedDocument:
    """The bare document the length measurement reads."""

    def test_it_asks_for_exactly_the_words_the_skeleton_did(self) -> None:
        skeleton = small_skeleton()
        document = commissioned_document(build_route_map(skeleton), skeleton)

        assert build_route_map(skeleton).total_words == 7 * 40
        assert story_fill_rate(document, document) is not None

    @pytest.mark.parametrize("band", ["3-5", "5-8", "8-11"])
    def test_every_short_production_layout_still_passes_the_gate(
        self, band: str
    ) -> None:
        usable = 0
        for slug in candidates_for_cell(band, "short", "prose"):
            skeleton = load_skeleton(resolve_skeleton_path(band, slug))
            if route_map_blocker(skeleton, max_pages=130) is not None:
                continue
            usable += 1
            document = commissioned_document(build_route_map(skeleton), skeleton)
            result = run_gate(document, "standard", context="skeleton")
            assert not result.blocked, (slug, result.report.errors)
        assert usable >= 3


class TestWhichSkeletonsAreRefused:
    """Reasons fit for an admin to read."""

    def test_a_plain_skeleton_is_accepted(self) -> None:
        assert route_map_blocker(small_skeleton(), max_pages=7) is None

    def test_a_skeleton_over_the_page_limit_is_refused_with_both_numbers(self) -> None:
        reason = route_map_blocker(small_skeleton(), max_pages=6)

        assert reason == "it has 7 pages and the limit is 6"

    @pytest.mark.parametrize("where", ["variables", "on_enter", "condition", "effects"])
    def test_a_skeleton_with_story_state_is_refused(self, where: str) -> None:
        skeleton = small_skeleton()
        if where == "variables":
            skeleton["variables"] = [{"name": "has_lamp"}]
        elif where == "on_enter":
            skeleton["nodes"][1]["on_enter"] = [{"op": "set"}]
        else:
            skeleton["nodes"][0]["choices"][0][where] = {"==": [1, 1]}

        reason = route_map_blocker(skeleton, max_pages=50)

        assert reason is not None
        assert "story state" in reason

    def test_a_series_book_and_a_test_layout_are_refused(self) -> None:
        series, prototype = small_skeleton(), small_skeleton()
        series["metadata"]["series"] = {"series_id": "s"}
        prototype["metadata"]["production_eligible"] = False

        assert "series" in str(route_map_blocker(series, max_pages=50))
        assert "test layout" in str(route_map_blocker(prototype, max_pages=50))

    @pytest.mark.parametrize("nodes", [None, [], ["not a node"], [{"body": "x"}]])
    def test_a_document_with_no_pages_is_refused(self, nodes: object) -> None:
        assert route_map_blocker({"nodes": nodes}, max_pages=5) == "it has no pages"


class TestGraphsAReaderCouldGetLostIn:
    """Files edited around catalog admission."""

    @pytest.mark.parametrize(
        ("skeleton", "message"),
        [
            ({**small_skeleton(), "start_node": "n_nowhere"}, "start page"),
            (
                small_skeleton([skeleton_node("n_a", ["n_missing"])]),
                "does not exist",
            ),
            (
                small_skeleton(
                    [
                        skeleton_node("n_a", [], valence="positive"),
                        skeleton_node("n_island", [], valence="neutral"),
                    ]
                ),
                "no reader can reach",
            ),
            (
                small_skeleton(
                    [
                        skeleton_node("n_a", ["n_b", "n_c"]),
                        skeleton_node("n_b", ["n_b"]),
                        skeleton_node("n_c", [], valence="positive"),
                    ]
                ),
                "no ending can be reached",
            ),
        ],
    )
    def test_a_broken_graph_is_refused(
        self, skeleton: dict[str, Any], message: str
    ) -> None:
        with pytest.raises(ValidationError, match=message):
            build_route_map(skeleton)

    def test_asking_for_a_page_off_the_map_is_refused(self) -> None:
        route_map = build_route_map(small_skeleton())

        with pytest.raises(ValidationError, match="no such page"):
            route_map.page("P99")
