"""Tests for making a whole route-map book, with a scripted author."""

from __future__ import annotations

import asyncio
import json
import re
from dataclasses import replace
from typing import TYPE_CHECKING, Any

import pytest

from cyo_adventure.core.exceptions import ProviderError, ValidationError
from cyo_adventure.generation.concept import AnchorContext
from cyo_adventure.generation.pii import PiiContext
from cyo_adventure.generation.route_map import pipeline
from cyo_adventure.generation.route_map.pipeline import (
    RouteMapJob,
    RouteMapLimits,
    write_route_map_story,
)
from cyo_adventure.generation.route_map.providers import RouteMapProviders
from cyo_adventure.generation.route_map.report import ROUTE_MAP_REPORT_KEY
from cyo_adventure.generation.route_map.shelf import StoryCard
from cyo_adventure.generation.skeleton import load_skeleton
from cyo_adventure.generation.skeleton_match import resolve_skeleton_path
from cyo_adventure.validator.report import (
    Severity,
    ValidationFinding,
    ValidationReport,
)
from tests.unit.route_map_fakes import (
    ScriptedAuthor,
    map_rows,
    mend_pages,
    pages_to_mend,
    prose,
    request_brief,
    skeleton_node,
    slip,
    small_skeleton,
    story_plan,
    write_hard_pages,
    write_pages,
)

if TYPE_CHECKING:
    from cyo_adventure.generation.orchestrator import GenerationOutcome

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]

EMMA = PiiContext(child_names=frozenset({"Emma"}))


def _layout() -> dict[str, Any]:
    """A real catalog layout the standard gate accepts."""
    return load_skeleton(resolve_skeleton_path("8-11", "the-half-hour-call"))


def _job(author: ScriptedAuthor, **overrides: Any) -> RouteMapJob:
    fields: dict[str, Any] = {
        "skeleton": _layout(),
        "slug": "the-half-hour-call",
        "brief": request_brief(),
        "pii": EMMA,
        "providers": RouteMapProviders.single(author),
        "seed": "job-1",
        "limits": RouteMapLimits(reading_level_passes=0),
    }
    return RouteMapJob(**{**fields, **overrides})


async def _run(
    author: ScriptedAuthor, **overrides: Any
) -> tuple[GenerationOutcome, dict[str, Any]]:
    outcome = await write_route_map_story(_job(author, **overrides))
    detail = outcome.report[ROUTE_MAP_REPORT_KEY]
    assert isinstance(detail, dict)
    return outcome, detail


def _bodies(outcome: GenerationOutcome) -> dict[str, str]:
    assert outcome.storybook is not None
    nodes: Any = outcome.storybook["nodes"]
    return {node["id"]: node["body"] for node in nodes}


class TestABookThatGoesWell:
    """One plan, one writing call, one check."""

    async def test_it_passes_in_three_calls(self) -> None:
        author = ScriptedAuthor()

        outcome, detail = await _run(author)

        assert outcome.status == "passed"
        assert not outcome.clean_downgrade
        assert [stage for stage, _ in author.calls] == ["plan", "write", "check"]
        assert (detail["check"], detail["slips_found"]) == ("clean", 0)
        assert outcome.report["ok"] is True
        assert outcome.report["fill_rate"] == pytest.approx(1.0, abs=0.2)

    async def test_nothing_of_the_catalog_story_is_sent_or_kept(self) -> None:
        author = ScriptedAuthor()

        outcome, _ = await _run(author)

        skeleton = _layout()
        everything = json.dumps([author.calls, author.systems, outcome.storybook])
        for node in skeleton["nodes"]:
            assert f'"{node["id"]}"' not in everything
            assert node["body"][:60] not in everything
        assert skeleton["title"] not in everything

    async def test_the_report_carries_a_card_for_later_books(self) -> None:
        _, detail = await _run(ScriptedAuthor())

        assert detail["map"] == "the-half-hour-call"
        assert detail["card"]["premise"] == "A goat runs a ferry and loses a duck."
        assert len(detail["card"]["sparks"]) == 6

    async def test_a_later_book_is_shown_the_shelf_and_draws_other_sparks(
        self,
    ) -> None:
        _, first = await _run(ScriptedAuthor())
        author = ScriptedAuthor()

        _, second = await _run(
            author,
            shelf=(StoryCard(title="The Tin Whale"),),
            recent_sparks=tuple(first["card"]["sparks"]),
        )

        assert "The Tin Whale" in author.calls[0][1]
        assert not set(first["card"]["sparks"]) & set(second["card"]["sparks"])

    async def test_a_sequel_is_not_told_to_stay_away_from_its_own_first_book(
        self,
    ) -> None:
        author = ScriptedAuthor()
        first = AnchorContext(title="Goat One", character_names=["Otis"])

        await _run(
            author,
            brief=request_brief(anchor_context=first),
            shelf=(StoryCard(title="GOAT ONE"), StoryCard(title="The Tin Whale")),
        )

        prompt = author.calls[0][1]
        assert "GOAT ONE" not in prompt
        assert "Goat One" in prompt
        assert "The Tin Whale" in prompt

    async def test_a_long_book_is_written_in_batches(self) -> None:
        author = ScriptedAuthor()

        outcome, _ = await _run(
            author, limits=RouteMapLimits(reading_level_passes=0, batch_words=1_000)
        )

        assert outcome.status == "passed"
        assert author.count("write") > 3

    async def test_pages_that_read_too_hard_are_simplified(self) -> None:
        author = ScriptedAuthor(write=write_hard_pages)

        outcome, _ = await _run(author, limits=RouteMapLimits(reading_level_passes=1))

        assert author.count("reading_level") > 0
        assert "reading_level" in outcome.report

    @pytest.mark.parametrize("name", ["Emma", "Otis"])
    async def test_the_reading_level_report_describes_the_book_that_was_kept(
        self, name: str
    ) -> None:
        """A page the loop simplified may still be turned down afterwards."""

        def level(prompt: str, _nth: int) -> str:
            ids = set(re.findall(r"\bP\d\d\b", prompt))
            return json.dumps({page: f"{name} nods. " + prose(60) for page in ids})

        author = ScriptedAuthor(write=write_hard_pages, reading_level=level)

        outcome, _ = await _run(author, limits=RouteMapLimits(reading_level_passes=1))

        report: Any = outcome.report["reading_level"]
        kept = "Otis nods." in json.dumps(outcome.storybook)
        assert author.count("reading_level") > 0
        assert "Emma" not in json.dumps(outcome.storybook)
        assert kept is (name == "Otis")
        assert (report["nodes_revised"] > 0) is kept
        assert (report["after"]["grade"] < report["before"]["grade"]) is kept
        assert report["degraded"] is not kept

    async def test_pages_that_read_too_easily_are_measured_and_left_alone(
        self,
    ) -> None:
        """Making a finished page harder pads it."""
        author = ScriptedAuthor()

        outcome, _ = await _run(author, limits=RouteMapLimits(reading_level_passes=1))

        level: Any = outcome.report["reading_level"]
        assert level["before"]["in_band"] < 1
        assert author.count("reading_level") == 0


class TestPlansThatNeedWork:
    """Stage one."""

    async def test_an_unreadable_plan_is_asked_for_again_with_the_reason(self) -> None:
        def plan(prompt: str, nth: int) -> str:
            return "Sure!" if nth == 0 else json.dumps(story_plan(map_rows(prompt)))

        author = ScriptedAuthor(plan=plan)

        outcome, _ = await _run(author)

        assert outcome.status == "passed"
        assert "could not be used" in author.calls[1][1]

    async def test_a_plan_using_a_real_childs_name_is_thrown_away_unnamed(
        self,
    ) -> None:
        def plan(prompt: str, nth: int) -> str:
            raw = story_plan(map_rows(prompt))
            if nth == 0:
                raw["cast"]["C1"]["name"] = "Emma"
            return json.dumps(raw)

        author = ScriptedAuthor(plan=plan)

        outcome, _ = await _run(author)

        assert outcome.status == "passed"
        assert author.count("plan") == 2
        assert "Emma" not in json.dumps([author.calls, outcome.storybook])

    async def test_a_plan_missing_a_page_is_repaired_not_replaced(self) -> None:
        def plan(prompt: str, _nth: int) -> str:
            raw = story_plan(map_rows(prompt))
            del raw["pages"]["P03"]
            return json.dumps(raw)

        def repair(prompt: str, _nth: int) -> str:
            assert "P03 is missing" in prompt
            return json.dumps(
                {"pages": {"P03": story_plan(map_rows(prompt))["pages"]["P03"]}}
            )

        author = ScriptedAuthor(plan=plan, plan_repair=repair)

        outcome, _ = await _run(author)

        assert outcome.status == "passed"
        assert (author.count("plan"), author.count("plan_repair")) == (1, 1)

    async def test_a_repair_that_breaks_the_plan_is_not_taken(self) -> None:
        """The plan was good enough to write from before it was "repaired"."""

        def plan(prompt: str, _nth: int) -> str:
            raw = story_plan(map_rows(prompt))
            raw["pages"]["P02"]["needs"] = ["F9"]
            return json.dumps(raw)

        def repair(prompt: str, _nth: int) -> str:
            page = story_plan(map_rows(prompt))["pages"]["P01"]
            return json.dumps({"pages": {"P01": {**page, "options": []}}})

        author = ScriptedAuthor(plan=plan, plan_repair=repair)

        outcome, _ = await _run(author)

        assert outcome.status == "passed"
        assert author.count("plan") == 1

    async def test_a_fault_that_needs_no_model_is_worth_one_request_only(
        self,
    ) -> None:
        def plan(prompt: str, _nth: int) -> str:
            raw = story_plan(map_rows(prompt))
            raw["pages"]["P02"]["needs"] = ["F9"]
            return json.dumps(raw)

        author = ScriptedAuthor(plan=plan)

        outcome, _ = await _run(author)

        assert outcome.status == "passed"
        assert (author.count("plan"), author.count("plan_repair")) == (1, 1)

    async def test_no_usable_plan_fails_without_writing_a_word(self) -> None:
        author = ScriptedAuthor(plan=lambda _prompt, _nth: "no")

        outcome, detail = await _run(author)

        assert (outcome.status, outcome.storybook) == ("failed", None)
        assert author.count("write") == 0
        assert detail == {"map": "the-half-hour-call"}
        findings: Any = outcome.report["findings"]
        assert "no usable story plan" in findings[0]["message"]

    async def test_a_plan_that_never_covers_the_map_fails(self) -> None:
        def plan(prompt: str, _nth: int) -> str:
            raw = story_plan(map_rows(prompt))
            del raw["pages"]["P03"]
            return json.dumps(raw)

        author = ScriptedAuthor(plan=plan)

        outcome, _ = await _run(author)

        assert outcome.status == "failed"
        assert (author.count("plan"), author.count("plan_repair")) == (2, 4)


def _pages_asked_for(prompt: str) -> str:
    """Return the JSON of the pages a writing prompt asks for."""
    block = prompt.split("## Pages to write\n", 1)[1]
    return block.split("<<<UNTRUSTED_USER_INPUT\n", 1)[1].split(
        "\n>>>END_UNTRUSTED_USER_INPUT", 1
    )[0]


class TestPagesThatNeedWork:
    """Stage two."""

    async def test_only_the_pages_that_did_not_come_back_are_asked_for_again(
        self,
    ) -> None:
        def write(prompt: str, nth: int) -> str:
            pages = json.loads(write_pages(prompt))
            if nth == 0:
                del pages["P02"]
                pages["P03"]["body"] = "<<FILL words=10>>"
                pages["P04"]["body"] += " Emma waves."
            return json.dumps(pages)

        author = ScriptedAuthor(write=write)

        outcome, _ = await _run(author)

        assert outcome.status == "passed"
        second = author.calls[2][1].split("## Pages to write", 1)[1]
        assert [p for p in ("P02", "P03", "P04", "P05") if f'"{p}":' in second] == [
            "P02",
            "P03",
            "P04",
        ]
        assert "Emma" not in json.dumps(outcome.storybook)

    async def test_labels_that_do_not_fit_the_map_give_way_to_the_plans(self) -> None:
        def write(prompt: str, _nth: int) -> str:
            pages = json.loads(write_pages(prompt))
            for page in pages.values():
                page["options"] = ["Same", "same", "Extra"]
            return json.dumps(pages)

        outcome, _ = await _run(ScriptedAuthor(write=write))

        assert outcome.storybook is not None
        nodes: Any = outcome.storybook["nodes"]
        labels = [choice["label"] for node in nodes for choice in node["choices"]]
        assert labels
        assert all(label.startswith("Take way") for label in labels)
        assert all(not node["choices"] for node in nodes if node["is_ending"])

    async def test_a_page_that_never_comes_back_fails_the_book(self) -> None:
        def write(prompt: str, _nth: int) -> str:
            pages = json.loads(write_pages(prompt))
            pages.pop("P02", None)
            return json.dumps(pages)

        outcome, _ = await _run(ScriptedAuthor(write=write))

        assert outcome.status == "failed"

    async def test_a_page_far_too_short_is_mended(self) -> None:
        def write(prompt: str, _nth: int) -> str:
            pages = json.loads(write_pages(prompt))
            pages["P02"]["body"] = "You go on."
            return json.dumps(pages)

        author = ScriptedAuthor(write=write)

        outcome, _ = await _run(author)

        assert set(pages_to_mend(author.calls[2][1])) == {"P02"}
        assert _bodies(outcome)["P02"].startswith("You nod.")

    async def test_a_batch_that_fails_is_asked_for_again_and_costs_no_other(
        self,
    ) -> None:
        def write(prompt: str, nth: int) -> str:
            if nth == 1:
                msg = "backend is down"
                raise ProviderError(msg)
            return write_pages(prompt)

        author = ScriptedAuthor(write=write)
        limits = RouteMapLimits(reading_level_passes=0, batch_words=1_000)

        outcome, _ = await _run(author, limits=limits)

        assert outcome.status == "passed"
        assert "write:1_batches_unavailable" in outcome.stage_log
        asked = [prompt for stage, prompt in author.calls if stage == "write"]
        again = set(json.loads(_pages_asked_for(asked[-1])))
        first = set(json.loads(_pages_asked_for(asked[0])))
        assert not again & first

    async def test_a_backend_that_is_down_is_not_asked_for_a_book_twice(self) -> None:
        def write(_prompt: str, _nth: int) -> str:
            msg = "backend is down"
            raise ProviderError(msg)

        author = ScriptedAuthor(write=write)
        job = _job(author)

        with pytest.raises(ProviderError):
            await write_route_map_story(job)

        assert author.count("write") == 1

    async def test_a_page_that_stays_a_stub_is_shown_to_a_person(self) -> None:
        """The rest of the book is full length, so the word count hides it."""

        def write(prompt: str, _nth: int) -> str:
            pages = json.loads(write_pages(prompt))
            pages["P02"]["body"] = "You go on."
            return json.dumps(pages)

        author = ScriptedAuthor(write=write, mend=lambda _p, _n: "{}")

        outcome, _ = await _run(author)

        findings: Any = outcome.report["findings"]
        noted = [f for f in findings if f["rule_id"] == "RM-2"]
        assert (outcome.status, outcome.clean_downgrade) == ("needs_review", True)
        assert [f["node_id"] for f in noted] == ["P02"]
        assert "runs 3 words" in noted[0]["message"]

    async def test_a_book_that_stays_thin_goes_to_a_person(self) -> None:
        def write(prompt: str, _nth: int) -> str:
            pages = json.loads(write_pages(prompt))
            for page in pages.values():
                page["body"] = prose(20)
            return json.dumps(pages)

        author = ScriptedAuthor(write=write, mend=lambda _p, _n: "{}")

        outcome, _ = await _run(author)

        assert outcome.status == "needs_review"
        if outcome.clean_downgrade:
            assert outcome.report["fill_rate_downgrade"] is True
        else:
            assert outcome.report["ok"] is False


class TestTheRouteCheck:
    """Stage five."""

    async def test_a_slip_is_mended_and_only_that_neighborhood_reread(self) -> None:
        def check(_prompt: str, nth: int) -> str:
            return json.dumps({"slips": [slip("P02")] if nth == 0 else []})

        author = ScriptedAuthor(check=check)

        outcome, detail = await _run(author)

        assert outcome.status == "passed"
        assert (detail["check"], detail["slips_found"]) == ("mended", 1)
        assert _bodies(outcome)["P02"].startswith("You nod.")
        assert [s for s, _ in author.calls[2:]] == ["check", "mend", "check"]
        assert "report only on these pages: P02" in author.calls[-1][1]

    async def test_a_slip_can_be_mended_on_an_earlier_page(self) -> None:
        """An option that promises too much is put right where it is offered."""

        def check(_prompt: str, nth: int) -> str:
            found = [slip("P04", mend_page="P01")] if nth == 0 else []
            return json.dumps({"slips": found})

        author = ScriptedAuthor(check=check)

        outcome, detail = await _run(author)

        assert detail["check"] == "mended"
        assert _bodies(outcome)["P01"].startswith("You nod.")
        assert not _bodies(outcome)["P04"].startswith("You nod.")
        reread = author.calls[-1][1]
        assert "report only on these pages: P01, P02, P04" in reread

    async def test_a_slip_whose_mend_was_refused_is_listed_once(self) -> None:
        """The second reading may word an old slip differently."""

        def check(_prompt: str, nth: int) -> str:
            again = [slip("P02", why="Who is Otis?")]
            return json.dumps(
                {"slips": [slip("P02"), slip("P04")] if not nth else again}
            )

        def mend(prompt: str, _nth: int) -> str:
            pages = json.loads(mend_pages(prompt))
            return json.dumps({k: v for k, v in pages.items() if k == "P04"})

        author = ScriptedAuthor(check=check, mend=mend)

        _, detail = await _run(author)

        assert [s["page"] for s in detail["slips_left"]] == ["P02"]

    async def test_a_worse_fault_is_not_hidden_by_a_lesser_one_on_its_page(
        self,
    ) -> None:
        """Two faults of one kind on one page are two faults."""
        lesser = slip("P04", mend_page="P01", confuses_reader=False)
        worse = slip("P04", why="Who is this?")

        def mend(prompt: str, _nth: int) -> str:
            pages = json.loads(mend_pages(prompt))
            return json.dumps({k: v for k, v in pages.items() if k == "P04"})

        author = ScriptedAuthor(
            check=lambda _p, n: json.dumps(
                {"slips": [worse] if n else [lesser, worse]}
            ),
            mend=mend,
        )

        outcome, detail = await _run(author)

        assert (outcome.status, detail["check"]) == ("needs_review", "slips_left")
        assert [s["confuses_reader"] for s in detail["slips_left"]] == [False, True]

    @pytest.mark.parametrize("nth_unread", [0, 1])
    async def test_a_fault_nobody_can_read_sends_the_book_to_a_person(
        self, nth_unread: int
    ) -> None:
        """Whatever was mended, that fault is still in the book somewhere."""

        def check(_prompt: str, nth: int) -> str:
            found = [slip("P02")] if nth == 0 else []
            if nth == nth_unread:
                found = [slip("P02"), slip("somewhere near the end")]
            return json.dumps({"slips": found})

        outcome, detail = await _run(ScriptedAuthor(check=check))

        assert (outcome.status, outcome.clean_downgrade) == ("needs_review", True)
        assert detail["check"] == "not_confirmed"
        assert "route_check:1_unreadable" in outcome.stage_log

    async def test_a_slip_found_on_the_second_reading_is_mended_too(self) -> None:
        """A mend can break the page after it, so finding that is not the end."""
        rounds = [[slip("P02")], [slip("P04")], []]

        def check(_prompt: str, nth: int) -> str:
            return json.dumps({"slips": rounds[nth]})

        author = ScriptedAuthor(check=check)

        outcome, detail = await _run(author)

        assert [outcome.status, detail["check"]] == ["passed", "mended"]
        assert [author.count("check"), author.count("mend")] == [3, 2]

    async def test_a_book_with_slips_left_goes_to_a_person(self) -> None:
        author = ScriptedAuthor(
            check=lambda _p, _n: json.dumps({"slips": [slip("P02")]})
        )

        outcome, detail = await _run(author)

        assert outcome.status == "needs_review"
        assert outcome.clean_downgrade
        assert detail["check"] == "slips_left"
        assert detail["slips_left"][0]["page"] == "P02"

    async def test_slips_no_reader_would_trip_on_do_not_hold_a_book_back(self) -> None:
        small = json.dumps({"slips": [slip("P02", confuses_reader=False)]})

        outcome, detail = await _run(ScriptedAuthor(check=lambda _p, _n: small))

        assert outcome.status == "passed"
        assert len(detail["slips_left"]) == 1

    async def test_a_slip_on_an_impossible_route_costs_no_mend(self) -> None:
        impossible = json.dumps({"slips": [slip("P02", route="P09 > P01 > P02")]})
        author = ScriptedAuthor(check=lambda _p, _n: impossible)

        outcome, detail = await _run(author)

        assert outcome.status == "passed"
        assert detail["check"] == "clean"
        assert author.count("mend") == 0

    async def test_an_unreadable_check_is_never_called_clean(self) -> None:
        outcome, detail = await _run(ScriptedAuthor(check=lambda _p, _n: "Looks good!"))

        assert (outcome.status, outcome.clean_downgrade) == ("needs_review", True)
        assert detail["check"] == "not_run"

    async def test_a_backend_failure_while_checking_does_not_lose_the_book(
        self,
    ) -> None:
        def check(_prompt: str, _nth: int) -> str:
            msg = "backend is down"
            raise ProviderError(msg)

        outcome, detail = await _run(ScriptedAuthor(check=check))

        assert (outcome.status, outcome.clean_downgrade) == ("needs_review", True)
        assert outcome.storybook is not None
        assert detail["check"] == "not_run"

    async def test_a_backend_failure_on_the_second_reading_is_not_a_confirmation(
        self,
    ) -> None:
        def check(_prompt: str, nth: int) -> str:
            if nth:
                msg = "backend is down"
                raise ProviderError(msg)
            return json.dumps({"slips": [slip("P02")]})

        outcome, detail = await _run(ScriptedAuthor(check=check))

        assert outcome.status == "needs_review"
        assert detail["check"] == "not_confirmed"

    async def test_a_backend_failure_while_mending_leaves_the_slip_listed(
        self,
    ) -> None:
        def mend(_prompt: str, _nth: int) -> str:
            msg = "backend is down"
            raise ProviderError(msg)

        author = ScriptedAuthor(
            check=lambda _p, _n: json.dumps({"slips": [slip("P02")]}), mend=mend
        )

        outcome, detail = await _run(author)

        assert outcome.status == "needs_review"
        assert detail["check"] == "slips_left"

    @pytest.mark.parametrize(
        "body", ["Emma nods. " + prose(90), "<<FILL>> " + prose(90), "You nod."]
    )
    async def test_a_mend_that_is_worse_is_not_taken(self, body: str) -> None:
        def mend(prompt: str, _nth: int) -> str:
            return json.dumps({page: {"body": body} for page in pages_to_mend(prompt)})

        author = ScriptedAuthor(
            check=lambda _p, _n: json.dumps({"slips": [slip("P02")]}), mend=mend
        )

        outcome, detail = await _run(author)

        assert body not in _bodies(outcome).values()
        assert detail["check"] == "slips_left"

    async def test_mends_that_break_the_gate_are_undone(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        real = pipeline.run_gate

        def gate(document: Any, *args: Any, **kwargs: Any) -> Any:
            result = real(document, *args, **kwargs)
            if "You nod." in json.dumps(document):
                broken = small_skeleton([skeleton_node("n_a", ["n_gone"])])
                return real(broken, *args, **kwargs)
            return result

        monkeypatch.setattr(pipeline, "run_gate", gate)
        author = ScriptedAuthor(
            check=lambda _p, n: json.dumps({"slips": [] if n else [slip("P02")]})
        )

        outcome, detail = await _run(author)

        assert "You nod." not in json.dumps(outcome.storybook)
        assert outcome.report["ok"] is True
        assert (outcome.status, detail["check"]) == ("needs_review", "slips_left")
        assert [s["page"] for s in detail["slips_left"]] == ["P02"]

    async def test_a_check_that_never_answers_costs_the_check_and_not_the_book(
        self,
    ) -> None:
        class Silent(ScriptedAuthor):
            async def complete(self, **call: Any) -> Any:
                if call["system"].startswith("You are a continuity editor"):
                    await asyncio.sleep(60)
                return await super().complete(**call)

        limits = RouteMapLimits(reading_level_passes=0, polish_cutoff_seconds=1.5)

        outcome, detail = await _run(Silent(), limits=limits)

        assert outcome.storybook is not None
        assert (outcome.status, outcome.clean_downgrade) == ("needs_review", True)
        assert detail["check"] == "not_run"
        assert "route_check:cut_off" in outcome.stage_log

    async def test_a_slip_the_guard_refuses_does_not_cost_the_book(self) -> None:
        """An editor may quote a real child's name back, and it must not be sent."""
        named = json.dumps({"slips": [slip("P02", why="Who is Emma?")]})
        author = ScriptedAuthor(check=lambda _p, n: '{"slips": []}' if n else named)

        outcome, detail = await _run(author)

        assert (outcome.status, detail["check"]) == ("passed", "mended")
        assert "Emma" not in json.dumps(author.calls)
        faults = pages_to_mend(author.calls[3][1])["P02"]["faults"]
        assert "does not fit" in faults[0]

    async def test_no_mend_starts_once_the_clock_has_run_out(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        late: list[bool] = []

        def check(_prompt: str, _nth: int) -> str:
            late.append(True)
            return json.dumps({"slips": [slip("P02")]})

        monkeypatch.setattr(pipeline._Run, "out_of_time", lambda _self: bool(late))
        author = ScriptedAuthor(check=check)

        outcome, detail = await _run(author)

        assert (author.count("check"), author.count("mend")) == (1, 0)
        assert (outcome.status, detail["check"]) == ("needs_review", "slips_left")
        assert "mend:out_of_time" in outcome.stage_log

    async def test_out_of_time_the_book_is_kept_and_marked_unchecked(self) -> None:
        author = ScriptedAuthor()

        outcome, detail = await _run(
            author, limits=RouteMapLimits(polish_deadline_seconds=-1.0)
        )

        assert [stage for stage, _ in author.calls] == ["plan", "write"]
        assert (outcome.status, outcome.clean_downgrade) == ("needs_review", True)
        assert detail["check"] == "not_run"


class TestTheGate:
    """The same validator every other book passes."""

    @pytest.mark.parametrize(
        ("rescue_until", "mended"), [(1_620.0, True), (0.0, False)]
    )
    async def test_a_blocked_book_is_mended_even_when_time_is_up(
        self, monkeypatch: pytest.MonkeyPatch, rescue_until: float, mended: bool
    ) -> None:
        """A blocked book is never saved, so leaving it blocked would lose it."""

        class Slow(ScriptedAuthor):
            async def complete(self, **call: Any) -> Any:
                await asyncio.sleep(0.01)
                return await super().complete(**call)

        real = pipeline.run_gate

        def gate(document: Any, *args: Any, **kwargs: Any) -> Any:
            result = real(document, *args, **kwargs)
            if "You nod." in json.dumps(document):
                return result
            report = ValidationReport()
            report.add(
                ValidationFinding(
                    rule_id="X-1",
                    severity=Severity.ERROR,
                    story_id="s",
                    message="page is wrong",
                    node_id="P02",
                )
            )
            return replace(result, report=report, blocked=True)

        monkeypatch.setattr(pipeline, "run_gate", gate)
        limits = RouteMapLimits(
            polish_deadline_seconds=-1.0,
            polish_cutoff_seconds=0.0,
            rescue_cutoff_seconds=rescue_until,
        )

        outcome, _ = await _run(Slow(), limits=limits)

        assert outcome.clean_downgrade is mended
        assert ("mend:1_of_1" in outcome.stage_log) is mended
        assert ("mend:cut_off" in outcome.stage_log) is not mended

    async def test_pages_the_gate_blocks_on_are_mended_once(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        real = pipeline.run_gate

        def gate(document: Any, *args: Any, **kwargs: Any) -> Any:
            result = real(document, *args, **kwargs)
            if "You nod." in json.dumps(document):
                return result
            report = ValidationReport()
            report.add(
                ValidationFinding(
                    rule_id="X-1",
                    severity=Severity.ERROR,
                    story_id="s",
                    message="page is wrong",
                    node_id="P02",
                )
            )
            return replace(result, report=report, blocked=True)

        monkeypatch.setattr(pipeline, "run_gate", gate)
        author = ScriptedAuthor()

        outcome, _ = await _run(author)

        assert outcome.status == "passed"
        assert pages_to_mend(author.calls[2][1])["P02"]["faults"] == ["page is wrong"]

    async def test_a_backend_failure_while_leveling_keeps_the_book(self) -> None:
        def level(_prompt: str, _nth: int) -> str:
            msg = "backend is down"
            raise ProviderError(msg)

        author = ScriptedAuthor(write=write_hard_pages, reading_level=level)

        outcome, detail = await _run(
            author, limits=RouteMapLimits(reading_level_passes=1)
        )

        assert author.count("reading_level") == 1
        assert outcome.status == "passed"
        assert detail["check"] == "clean"

    async def test_a_blocked_book_is_never_marked_clean(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        real = pipeline.run_gate
        broken = small_skeleton([skeleton_node("n_a", ["n_gone"])])
        monkeypatch.setattr(
            pipeline, "run_gate", lambda _doc, *a, **k: real(broken, *a, **k)
        )
        author = ScriptedAuthor()

        outcome, detail = await _run(author)

        assert outcome.status == "needs_review"
        assert not outcome.clean_downgrade
        assert outcome.report["ok"] is False
        assert detail["check"] == "not_run"
        assert author.count("check") == 0


class TestPrivacy:
    """The guard sits in front of every stage."""

    async def test_a_request_naming_a_real_child_never_reaches_a_provider(
        self,
    ) -> None:
        author = ScriptedAuthor()
        job = _job(author, brief=request_brief(premise="Emma finds a goat"))

        with pytest.raises(ValidationError):
            await write_route_map_story(job)

        assert author.calls == []

    async def test_a_heros_name_from_the_request_is_not_sent(self) -> None:
        author = ScriptedAuthor()

        await _run(author)

        assert "Zephyrine" not in json.dumps(author.calls)


async def test_two_jobs_with_one_seed_are_given_the_same_start() -> None:
    first, second = ScriptedAuthor(), ScriptedAuthor()

    await write_route_map_story(_job(first))
    await write_route_map_story(_job(second))

    assert first.calls[0] == second.calls[0]
