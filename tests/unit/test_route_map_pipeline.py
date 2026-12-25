"""Tests for making a whole route-map book, with a scripted author."""

from __future__ import annotations

import json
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
    pages_to_mend,
    prose,
    request_brief,
    skeleton_node,
    slip,
    small_skeleton,
    story_plan,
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

    async def test_the_reading_level_stage_runs_when_it_is_on(self) -> None:
        author = ScriptedAuthor()

        outcome, _ = await _run(author, limits=RouteMapLimits(reading_level_passes=1))

        assert author.count("reading_level") > 0
        assert "reading_level" in outcome.report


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
        assert (outcome.status, detail["check"]) == ("needs_review", "not_confirmed")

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

        author = ScriptedAuthor(reading_level=level)

        outcome, detail = await _run(
            author, limits=RouteMapLimits(reading_level_passes=1)
        )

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
