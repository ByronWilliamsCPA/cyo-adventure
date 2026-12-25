"""Tests for running a queued route-map job and for picking its layout."""

from __future__ import annotations

import json
import random
import uuid
from typing import Any

import pytest

from cyo_adventure.core.config import Settings
from cyo_adventure.core.exceptions import ResourceNotFoundError
from cyo_adventure.generation.pii import PiiContext
from cyo_adventure.generation.route_map import catalog, job
from cyo_adventure.generation.route_map.catalog import (
    layout_blocker,
    least_used,
    usable_layouts,
)
from cyo_adventure.generation.route_map.job import (
    RouteMapOrder,
    is_route_map_job,
    make_route_map_book,
    stage_providers,
)
from cyo_adventure.generation.route_map.library import load_shelf
from cyo_adventure.generation.route_map.providers import (
    RouteMapProviders,
    StageModels,
)
from cyo_adventure.generation.route_map.report import (
    after_rewrite,
    carry_over,
    route_map_block,
)
from cyo_adventure.generation.skeleton_match import candidates_for_cell
from cyo_adventure.generation.usage import UsageLedger
from tests.unit.route_map_fakes import ScriptedAuthor, request_brief, slip

pytestmark = pytest.mark.unit

CELL = ("8-11", "short", "prose")
LAYOUT = "the-half-hour-call"


class _Rows:
    """A result holding fixed rows."""

    def __init__(self, rows: list[tuple[Any, ...]]) -> None:
        self._rows = rows

    def all(self) -> list[tuple[Any, ...]]:
        """Return the rows."""
        return self._rows


class _ShelfSession:
    """Answers the two shelf queries in order: readable books, latest books."""

    def __init__(
        self,
        readable: list[tuple[Any, ...]] | None = None,
        latest: list[tuple[Any, ...]] | None = None,
    ) -> None:
        self._answers = [_Rows(readable or []), _Rows(latest or [])]

    async def execute(self, _statement: object) -> _Rows:
        """Return the next answer."""
        return self._answers.pop(0)


def _order(author: ScriptedAuthor, **authoring: Any) -> RouteMapOrder:
    return RouteMapOrder(
        job_id=uuid.UUID(int=7),
        family_id=uuid.uuid4(),
        authoring=authoring,
        brief=request_brief(),
        pii=PiiContext(child_names=frozenset({"Emma"})),
        providers=RouteMapProviders.single(author),
    )


class TestChoosingALayout:
    """Which skeletons may be used, and in what order."""

    def test_usable_layouts_lists_the_cell_minus_what_is_blocked(self) -> None:
        everything = usable_layouts(*CELL, max_pages=700)

        assert everything
        assert set(everything) <= set(candidates_for_cell(*CELL))
        assert usable_layouts(*CELL, max_pages=10) == []

    def test_usable_layouts_one_unreadable_file_does_not_empty_the_cell(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        real = catalog.candidates_for_cell
        monkeypatch.setattr(
            catalog, "candidates_for_cell", lambda *cell: [*real(*cell), "gone"]
        )

        usable = usable_layouts(*CELL, max_pages=130)

        assert usable
        assert "gone" not in usable
        assert layout_blocker(CELL[0], "gone", max_pages=130) == (
            "its file cannot be read"
        )

    def test_least_used_goes_round_all_of_them_before_repeating(self) -> None:
        rng = random.Random(1)
        used: dict[str, int] = {}
        for _ in range(9):
            slug = least_used(["a", "b", "c"], used, rng)
            used[slug] = used.get(slug, 0) + 1

        assert used == {"a": 3, "b": 3, "c": 3}


class TestReadingAJob:
    """The stored choices."""

    @pytest.mark.parametrize(
        ("authoring", "expected"),
        [
            (None, False),
            ({}, False),
            ({"skeleton_slug": "x"}, False),
            ({"route_map_slug": None}, False),
            ({"route_map_slug": "x"}, True),
        ],
    )
    def test_is_route_map_job(
        self, authoring: dict[str, object] | None, expected: bool
    ) -> None:
        assert is_route_map_job(authoring) is expected

    def test_stage_providers_reads_both_pairs_back_from_the_job(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        asked: list[StageModels] = []
        monkeypatch.setattr(
            job,
            "build_route_map_providers",
            lambda _settings, models, _ledger: asked.append(models),
        )
        stored = {
            "provider": "anthropic",
            "model": "big",
            "prose_provider": "openrouter",
            "prose_model": 4,
        }

        stage_providers(Settings(), stored, UsageLedger())

        assert asked == [StageModels("anthropic", "big", "openrouter", None)]

    def test_stage_providers_an_injected_provider_serves_every_stage(self) -> None:
        author, ledger = ScriptedAuthor(), UsageLedger()

        built = stage_providers(Settings(), {}, ledger, injected=author)

        assert built.plan is built.prose is built.check
        assert built.prose.model == author.model


@pytest.mark.asyncio
class TestMakingTheBook:
    """From stored choices to an outcome."""

    async def test_make_route_map_book_uses_the_named_layout_and_the_shelf(
        self,
    ) -> None:
        author = ScriptedAuthor()
        shelf = _ShelfSession(
            readable=[("The Tin Whale", ["friendship"], "You wake.", None, None)],
            latest=[("s1", {"route_map": {"card": {"sparks": ["shape_feud"]}}})],
        )

        outcome = await make_route_map_book(
            shelf,  # pyright: ignore[reportArgumentType]
            Settings(),
            _order(author, route_map_slug=LAYOUT, route_map_band="8-11"),
        )

        assert outcome.status == "passed"
        assert route_map_block(outcome.report)["map"] == LAYOUT
        assert "The Tin Whale" in author.calls[0][1]

    async def test_make_route_map_book_a_layout_that_is_gone_is_named(self) -> None:
        order = _order(ScriptedAuthor(), route_map_slug="gone", route_map_band="8-11")
        session, settings = _ShelfSession(), Settings()

        with pytest.raises(ResourceNotFoundError, match="gone"):
            await make_route_map_book(
                session,  # pyright: ignore[reportArgumentType]
                settings,
                order,
            )

    async def test_make_route_map_book_without_a_layout_is_refused(self) -> None:
        order = _order(ScriptedAuthor())
        session, settings = _ShelfSession(), Settings()

        with pytest.raises(ResourceNotFoundError, match="names no route map"):
            await make_route_map_book(
                session,  # pyright: ignore[reportArgumentType]
                settings,
                order,
            )


@pytest.mark.asyncio
class TestTheShelf:
    """What is made of the rows the database returns."""

    async def test_load_shelf_tolerates_rows_of_any_shape(self) -> None:
        session = _ShelfSession(
            readable=[
                (None, None, None, None, None),
                (4, "x", 4, {}, None),
                ("Bare", None, ["x"], {"route_map": "x"}, None),
                ("Odd", ["play", 4], "", {"route_map": {"card": {"names": 4}}}, None),
            ],
            latest=[
                ("s1", {"route_map": {"map": 4, "card": None}}),
                ("s2", {"route_map": None}),
            ],
        )

        shelf = await load_shelf(session, None)  # pyright: ignore[reportArgumentType]

        assert [(card.title, card.themes) for card in shelf.cards] == [
            ("Bare", ()),
            ("Odd", ("play",)),
        ]
        assert (shelf.recent_sparks, shelf.layouts) == ((), {})

    async def test_load_shelf_counts_a_book_with_two_versions_once(self) -> None:
        report = {"route_map": {"map": "m", "card": {"sparks": ["a"]}}}
        session = _ShelfSession(latest=[("s1", report), ("s1", report), ("s2", report)])

        shelf = await load_shelf(session, None)  # pyright: ignore[reportArgumentType]

        assert shelf.layouts == {"m": 2}
        assert shelf.recent_sparks == ("a", "a")


class TestCarryOver:
    """The block outlives the validator result beside it."""

    def test_carry_over_keeps_the_block_and_replaces_the_rest(self) -> None:
        before = {"ok": True, "findings": [1], "route_map": {"map": "m"}}

        after = carry_over(before, {"ok": False, "findings": []})

        assert after == {"ok": False, "findings": [], "route_map": {"map": "m"}}

    def test_carry_over_drops_the_slips_of_a_rewritten_page_only(self) -> None:
        left = [slip("P02"), slip("P04"), "odd"]
        before = {"route_map": {"check": "slips_left", "slips_left": left}}

        after = carry_over(before, {"ok": True}, rewritten="P02")

        assert route_map_block(after)["slips_left"] == [slip("P04"), "odd"]
        assert before["route_map"]["slips_left"] == left

    def test_carry_over_drops_a_slip_when_the_page_to_change_was_changed(self) -> None:
        left = [slip("P04", mend_page="P02")]
        before = {"route_map": {"check": "slips_left", "slips_left": left}}

        after = route_map_block(carry_over(before, {"ok": True}, rewritten="P02"))

        assert (after["check"], after["slips_left"]) == ("not_confirmed", [])

    @pytest.mark.parametrize("check", ["clean", "mended"])
    def test_carry_over_an_edited_book_is_no_longer_called_checked(
        self, check: str
    ) -> None:
        before = {"route_map": {"check": check, "slips_left": []}}

        edited = carry_over(before, {"ok": True}, rewritten="P02")
        screened = carry_over(before, {"ok": True})

        assert route_map_block(edited)["check"] == "not_confirmed"
        assert route_map_block(screened)["check"] == check

    def test_carry_over_forgets_the_card_of_a_book_a_person_has_edited(self) -> None:
        card = {"premise": "A goat called Bo", "names": ["Bo"], "sparks": ["k1"]}
        before = {"route_map": {"check": "clean", "card": card}}

        after = carry_over(before, {"ok": True}, rewritten="P02")

        assert route_map_block(after)["card"] == {"sparks": ["k1"]}

    @pytest.mark.parametrize("fresh", [{"ok": True}, {"ok": True, "findings": ["new"]}])
    def test_carry_over_keeps_the_notes_on_pages_nobody_has_touched(
        self, fresh: dict[str, Any]
    ) -> None:
        """No later validator run can say again that a page is a stub."""
        notes = [{"rule_id": "RM-2", "node_id": page} for page in ("P02", "P04")]
        stale = {"rule_id": "RL-13", "node_id": "P04"}
        before = {"findings": [*notes, stale, "odd"], "route_map": {"map": "m"}}

        edited = carry_over(before, fresh, rewritten="P02")
        screened = carry_over(before, fresh)

        assert edited["findings"] == [notes[1], *fresh.get("findings", [])]
        assert screened["findings"] == [*notes, *fresh.get("findings", [])]

    @pytest.mark.parametrize("before", [None, {}, {"route_map": None}])
    def test_carry_over_adds_nothing_to_any_other_book(
        self, before: dict[str, object] | None
    ) -> None:
        assert carry_over(before, {"ok": True}) == {"ok": True}


def test_after_rewrite_touches_only_a_book_with_a_route_check() -> None:
    checked = {"ok": True, "route_map": {"check": "mended", "map": "m"}}

    assert after_rewrite(None) is None
    assert after_rewrite({"ok": True}) == {"ok": True}
    assert route_map_block(after_rewrite(checked)) == {
        "check": "not_confirmed",
        "map": "m",
    }


def test_a_stored_block_is_plain_json() -> None:
    stored = json.loads(json.dumps({"route_map": {"slips_left": [slip("P02")]}}))

    assert route_map_block(stored)["slips_left"] == [slip("P02")]
