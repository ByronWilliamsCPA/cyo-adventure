"""Plan, write, and proofread one route-map book (ADR-033).

The stages, in order:

1. **Plan** the whole story against the bare map. One call, and up to two more
   to put right what :mod:`.checks` finds.
2. **Write** the pages from the plan, in as few calls as they fit in.
3. **Gate** the assembled book with the same validator every other book passes.
4. **Level** the reading difficulty, with the existing reading-level loop.
5. **Proofread** along the routes, mend the pages at fault, and look again.

Stages 1 to 3 make the book. Stages 4 and 5 make it better, so a failure there
costs polish and never the book: it goes to a person with what is known to be
wrong with it.
"""

from __future__ import annotations

import asyncio
import math
import time
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Final, Literal, cast

from cyo_adventure.core.exceptions import ProviderError, ValidationError
from cyo_adventure.diversity.similarity_vocab import THEME_TAGS
from cyo_adventure.generation.guarded import PiiGuardedProvider
from cyo_adventure.generation.orchestrator import GenerationOutcome
from cyo_adventure.generation.pii import assert_prompt_pii_safe
from cyo_adventure.generation.reading_level_loop import (
    ReadingLevelContext,
    measure_document,
    run_reading_level_loop,
)
from cyo_adventure.generation.route_map.assemble import (
    assemble_story,
    commissioned_document,
)
from cyo_adventure.generation.route_map.checks import (
    WrittenPage,
    clamp_plan,
    has_placeholder,
    page_problems,
    plan_problems,
    read_pages,
)
from cyo_adventure.generation.route_map.facts import reader_knowledge, settle_plan
from cyo_adventure.generation.route_map.mapping import build_route_map
from cyo_adventure.generation.route_map.plan import clean_text, parse_plan, patch_plan
from cyo_adventure.generation.route_map.prompts import (
    BookDraft,
    PlanRequest,
    build_check_prompt,
    build_mend_prompt,
    build_plan_prompt,
    build_plan_repair_prompt,
    build_write_prompt,
)
from cyo_adventure.generation.route_map.report import (
    PAGE_NOTE_RULE,
    ROUTE_MAP_REPORT_KEY,
)
from cyo_adventure.generation.route_map.shelf import StoryCard, card_of, shelf_text
from cyo_adventure.generation.route_map.slips import Slip, SlipReading, parse_slips
from cyo_adventure.generation.route_map.sparks import draw_sparks
from cyo_adventure.generation.route_map.spec import BookSpec, book_spec
from cyo_adventure.generation.skeleton import resolve_output_cap, story_fill_rate
from cyo_adventure.generation.variation import select_axis
from cyo_adventure.utils.logging import get_logger
from cyo_adventure.validator.gate import GateResult, run_gate

if TYPE_CHECKING:
    from collections.abc import Generator, Mapping, Sequence

    from cyo_adventure.generation.concept import ConceptBrief
    from cyo_adventure.generation.pii import PiiContext
    from cyo_adventure.generation.prompts import StagePrompt
    from cyo_adventure.generation.reading_level_loop import ReadingLevelResult
    from cyo_adventure.generation.route_map.checks import PageProblem
    from cyo_adventure.generation.route_map.mapping import RouteMap, RoutePage
    from cyo_adventure.generation.route_map.plan import StoryPlan
    from cyo_adventure.generation.route_map.providers import RouteMapProviders

__all__ = [
    "RouteMapJob",
    "RouteMapLimits",
    "write_route_map_story",
]

_logger = get_logger(__name__)

# Faults of one page that a person has to see before a child does. A page that
# runs long is only listed.
_NEEDS_PERSON: Final = frozenset({"too_short", "labels", "page_id"})
# How much further off its length a page may drift while something else on it is
# put right, as a share of that length.
_LENGTH_SLACK: Final = 0.1
# Sent in place of a fault the egress guard would refuse.
_UNSAYABLE_FAULT: Final = (
    "A route check found something here that does not fit. Compare the page with "
    "what its readers know, and put right whatever they could not have known."
)

Book = dict[str, WrittenPage]
CheckState = Literal["clean", "mended", "slips_left", "not_confirmed", "not_run"]


@dataclass(frozen=True, slots=True)
class RouteMapLimits:
    """How much work a job may do.

    Attributes:
        min_fill_rate (float): Share of the commissioned words below which a book
            goes to a person as thin.
        reading_level_passes (int): Passes of the reading-level loop.
        plan_attempts (int): Whole plans to ask for before giving up.
        plan_repairs (int): Repairs of one plan.
        write_rounds (int): Times a page that did not come back is asked for.
        check_rounds (int): Route checks. Every one but the last is followed by a
            mend, so 3 allows two mends. A clean check ends it early.
        batch_words (int): Words of prose to ask for in one call.
        mend_batch_pages (int): Pages to mend in one call.
        parallel_calls (int): Calls in flight at once.
        polish_deadline_seconds (float): Time after which no further polishing
            call starts.
        polish_cutoff_seconds (float): Time at which a polishing call still in
            flight is given up. A backend may take minutes to fail, and the
            finished book has to be saved before the job's own timeout.
        rescue_cutoff_seconds (float): The same, for the one mend a book the gate
            blocks gets. Such a book is not saved at all, so this may cut into
            the time kept for moderation.
    """

    min_fill_rate: float = 0.6
    reading_level_passes: int = 2
    plan_attempts: int = 2
    plan_repairs: int = 2
    write_rounds: int = 3
    check_rounds: int = 3
    batch_words: int = 9_000
    mend_batch_pages: int = 10
    parallel_calls: int = 4
    polish_deadline_seconds: float = 1_080.0
    polish_cutoff_seconds: float = 1_350.0
    rescue_cutoff_seconds: float = 1_620.0


@dataclass(frozen=True, slots=True)
class RouteMapJob:
    """Everything one book is made from.

    Attributes:
        skeleton (Mapping[str, object]): The catalog skeleton whose map is used.
        slug (str): That skeleton's slug, recorded with the book.
        brief (ConceptBrief): The screened request.
        pii (PiiContext): Real child names that must never reach a provider.
        providers (RouteMapProviders): The backend for each stage.
        seed (str): A stable per-job string.
        shelf (tuple[StoryCard, ...]): Books to stay away from, newest first.
        recent_sparks (tuple[str, ...]): Spark keys of the latest books made.
        limits (RouteMapLimits): How much work the job may do.
    """

    skeleton: Mapping[str, object]
    slug: str
    brief: ConceptBrief
    pii: PiiContext
    providers: RouteMapProviders
    seed: str
    shelf: tuple[StoryCard, ...] = ()
    recent_sparks: tuple[str, ...] = ()
    limits: RouteMapLimits = field(default_factory=RouteMapLimits)


@dataclass(frozen=True, slots=True)
class _Proof:
    """What the route check concluded.

    Attributes:
        book (Book): The book after mending.
        state (CheckState): How the check ended.
        found (tuple[Slip, ...]): Slips the first reading reported, all of them
            in the book as it was before any mending.
        left (tuple[Slip, ...]): Slips believed to remain.
        unread (int): Slips an editor reported that could not be read.
    """

    book: Book
    state: CheckState
    found: tuple[Slip, ...] = ()
    left: tuple[Slip, ...] = ()
    unread: int = 0

    @property
    def verdict(self) -> CheckState:
        """How the check ended, once what could not be read is counted in."""
        # #CRITICAL: data integrity: a fault nobody could read may be anywhere in
        # the book, and no later reading of single pages can settle it.
        # #VERIFY: tests/unit/test_route_map_pipeline.py::
        # test_a_fault_nobody_can_read_sends_the_book_to_a_person.
        if self.unread and self.state != "not_run":
            return "not_confirmed"
        return self.state

    @property
    def needs_person(self) -> bool:
        """Whether a person should look before the book counts as passed."""
        return self.verdict in {"not_confirmed", "not_run"} or any(
            slip.confuses_reader for slip in self.left
        )


class _Run:
    """One job in progress: its guarded providers, its clock, and its log."""

    def __init__(self, job: RouteMapJob) -> None:
        self.job = job
        self.limits = job.limits
        self.route_map: RouteMap = build_route_map(job.skeleton)
        self.spec: BookSpec = book_spec(job.skeleton)
        # #CRITICAL: security: the raw providers are wrapped here and not kept, so
        # no stage below can reach one without the guard.
        # #VERIFY: tests/unit/test_route_map_pipeline.py::
        # test_a_request_naming_a_real_child_never_reaches_a_provider.
        self.plan = PiiGuardedProvider(job.providers.plan, forbidden=job.pii)
        self.prose = PiiGuardedProvider(job.providers.prose, forbidden=job.pii)
        self.check = PiiGuardedProvider(job.providers.check, forbidden=job.pii)
        self.stage_log: list[str] = []
        self.repairs = 0
        self._started = time.monotonic()
        self._slots = asyncio.Semaphore(job.limits.parallel_calls)
        self._cutoff = job.limits.polish_cutoff_seconds

    @contextmanager
    def rescuing(self) -> Generator[None]:
        """Let calls run on into the time kept for moderation.

        Yields:
            None: For as long as a book that would otherwise be lost is mended.
        """
        self._cutoff = self.limits.rescue_cutoff_seconds
        try:
            yield
        finally:
            self._cutoff = self.limits.polish_cutoff_seconds

    def out_of_time(self) -> bool:
        """Say whether polishing has to stop.

        Returns:
            bool: True past the polish deadline. What is left of the job's own
            timeout belongs to the moderation stage that follows.
        """
        return self._elapsed() > self.limits.polish_deadline_seconds

    def _elapsed(self) -> float:
        """Return the seconds since the job began."""
        return time.monotonic() - self._started

    def level_seconds(self) -> float:
        """Return how long the reading-level loop may take.

        Returns:
            float: Half of what is left for polishing. The loop makes its calls
            one after another, and the route check behind it matters more.
        """
        return max(0.0, self.limits.polish_deadline_seconds - self._elapsed()) / 2

    async def polish(
        self, stage: str, provider: PiiGuardedProvider, prompt: StagePrompt
    ) -> str | None:
        """Make one call on a book that is already written.

        Args:
            stage: What to call it in the log.
            provider: The stage's guarded provider.
            prompt: The prompt.

        Returns:
            str | None: The completion text, or None when there was no answer.
        """
        # #CRITICAL: timing: the book is finished by now and is only saved after
        # this pipeline returns, so nothing here may cost it: not a backend that
        # fails or never answers, and not a guard that refuses what a model wrote.
        # #VERIFY: tests/unit/test_route_map_pipeline.py::
        # test_a_check_that_never_answers_costs_the_check_and_not_the_book and
        # test_a_slip_the_guard_refuses_does_not_cost_the_book.
        try:
            async with asyncio.timeout(max(0.0, self._cutoff - self._elapsed())):
                return await self.ask(provider, prompt)
        except ProviderError:
            self.stage_log.append(f"{stage}:unavailable")
        except TimeoutError:
            self.stage_log.append(f"{stage}:cut_off")
        except ValidationError:
            self.stage_log.append(f"{stage}:refused_by_guard")
        return None

    async def ask(self, provider: PiiGuardedProvider, prompt: StagePrompt) -> str:
        """Make one call.

        Args:
            provider: The stage's guarded provider.
            prompt: The prompt.

        Returns:
            str: The completion text.
        """
        # #ASSUME: external-resources: a call can take minutes and can fail. The
        # adapter owns its own deadline and retries; what reaches here is final.
        # #VERIFY: a stage that can do without the answer catches ProviderError.
        async with self._slots:
            completion = await provider.complete(
                system=prompt.system,
                prompt=prompt.user,
                max_tokens=resolve_output_cap(provider.model),
            )
        if completion.finish_reason == "length":
            self.stage_log.append("answer_cut_short")
        return completion.text

    def is_safe(self, text: str) -> bool:
        """Say whether model-written text could be sent back to a provider.

        A model can invent a name that happens to be a real child's, or a street
        address. The egress guard would refuse every later prompt quoting it, so
        it is found here, where the text can still be asked for again.

        Args:
            text: The text.

        Returns:
            bool: True when the guard would let it through.
        """
        try:
            assert_prompt_pii_safe(text, forbidden=self.job.pii)
        except ValidationError:
            return False
        return True


async def write_route_map_story(job: RouteMapJob) -> GenerationOutcome:
    """Make one book on a route map.

    Args:
        job: What to make it from.

    Returns:
        GenerationOutcome: ``passed`` for a book that cleared the gate and whose
        routes hold together; ``needs_review`` for one a person should look at,
        with ``clean_downgrade`` set when the gate itself had no objection;
        ``failed`` when no complete book could be made.

    Raises:
        ValidationError: If the skeleton is not usable, or a prompt would carry a
            real child's details.
        ProviderError: If planning or writing cannot reach its backend.
    """
    run = _Run(job)
    axis = select_axis(job.seed, exclude=job.recent_sparks)
    sparks = draw_sparks(job.seed, recent=job.recent_sparks)
    request = PlanRequest(
        brief=job.brief,
        shelf=shelf_text(_shelf_for(job), job.pii),
        sparks=sparks,
        theme_tags=tuple(sorted(THEME_TAGS)),
    )
    plan = await _make_plan(run, request)
    if plan is None:
        return _failed(run, "no usable story plan came back")
    draft = BookDraft(
        route_map=run.route_map,
        spec=run.spec,
        plan=plan,
        knowledge=reader_knowledge(run.route_map, plan),
        voice_note=axis.instruction,
    )
    book = await _write_book(run, draft)
    if book is None:
        return _failed(run, "some pages never came back from the writer")
    book = await _mend_lengths(run, draft, book)
    book, gate = await _gate_and_mend(run, draft, book)
    levels: ReadingLevelResult | None = None
    proof = _Proof(book=book, state="not_run")
    if not gate.blocked:
        levels = await _level(run, _document(run, draft, book), gate)
        if levels is not None:
            book, levels = _take_simpler_pages(run, draft, book, levels)
        proof = await _proofread(run, draft, book)
        proof, gate = _keep_only_clean_mends(run, draft, book, proof)
    card = card_of(plan, (*(spark.key for spark in sparks.values()), axis.key))
    return _finish(run, _document(run, draft, proof.book), gate, (levels, proof, card))


def _shelf_for(job: RouteMapJob) -> tuple[StoryCard, ...]:
    """Leave the book being continued off the list of books to stay away from.

    Args:
        job: The job.

    Returns:
        tuple[StoryCard, ...]: The shelf, without the earlier book when the
        request asks for what happens next.
    """
    earlier = job.brief.anchor_context
    if earlier is None:
        return job.shelf
    title = earlier.title.casefold()
    return tuple(card for card in job.shelf if card.title.casefold() != title)


async def _make_plan(run: _Run, request: PlanRequest) -> StoryPlan | None:
    """Get a plan the writer can work from.

    Args:
        run: The job in progress.
        request: The child's request and what to stay away from.

    Returns:
        StoryPlan | None: The settled plan, or None when none was usable.
    """
    for _ in range(run.limits.plan_attempts):
        raw = await run.ask(
            run.plan, build_plan_prompt(run.route_map, run.spec, request)
        )
        run.stage_log.append("plan")
        plan, reasons = parse_plan(raw)
        if plan is None:
            request = replace(request, retry_note=_retry_note(reasons))
            continue
        if not run.is_safe(plan.model_dump_json()):
            # The note says what to change and never which name was at fault: that
            # name is a real child's.
            run.stage_log.append("plan_discarded:personal_details")
            request = replace(
                request,
                retry_note=_retry_note(
                    ["Use unusual invented names, and give no addresses."]
                ),
            )
            continue
        plan = await _repair_plan(run, plan)
        if plan is not None:
            return settle_plan(
                run.route_map,
                clamp_plan(plan, allowed_themes=THEME_TAGS, ceiling=run.spec.ceiling),
            )
        request = replace(
            request, retry_note=_retry_note(["It did not cover the route map."])
        )
    return None


def _retry_note(reasons: Sequence[str]) -> str:
    """Tell the planner why its last answer was thrown away.

    Args:
        reasons: What was wrong.

    Returns:
        str: The note.
    """
    return "\n".join(
        [
            "",
            "## Your last answer could not be used",
            "",
            *(f"- {reason}" for reason in reasons),
        ]
    )


async def _repair_plan(run: _Run, plan: StoryPlan) -> StoryPlan | None:
    """Have a plan's faults put right.

    Args:
        run: The job in progress.
        plan: The parsed plan.

    Returns:
        StoryPlan | None: A plan that covers the map, or None when it still does
        not. Faults that can be settled without a model are worth one request
        and no more.
    """
    for attempt in range(run.limits.plan_repairs):
        problems = plan_problems(run.route_map, plan)
        if not problems or (attempt and not any(p.fatal for p in problems)):
            return plan
        run.repairs += 1
        run.stage_log.append(f"plan_repair:{len(problems)}")
        try:
            raw = await run.ask(
                run.plan, build_plan_repair_prompt(run.route_map, plan, problems)
            )
        except ProviderError:
            run.stage_log.append("plan_repair:unavailable")
            break
        patched = patch_plan(plan, raw)
        # A repair that loses a page's options would sink a plan that was good
        # enough to write from, so it has to leave the plan no worse.
        if (
            patched is not None
            and _fatal_count(run, patched) <= sum(p.fatal for p in problems)
            and run.is_safe(patched.model_dump_json())
        ):
            plan = patched
    if _fatal_count(run, plan):
        return None
    return plan


def _fatal_count(run: _Run, plan: StoryPlan) -> int:
    """Count the faults that stop a plan from being written.

    Args:
        run: The job in progress.
        plan: The plan.

    Returns:
        int: How many there are.
    """
    return sum(problem.fatal for problem in plan_problems(run.route_map, plan))


def _batches(
    route_map: RouteMap, page_ids: Sequence[str], words: int
) -> list[list[str]]:
    """Split pages into calls of roughly equal length.

    Args:
        route_map: The map.
        page_ids: The pages, in reading order.
        words: The most words to ask for at once.

    Returns:
        list[list[str]]: The batches, in reading order.
    """
    sizes = [max(1, route_map.page(page_id).words) for page_id in page_ids]
    calls = max(1, math.ceil(sum(sizes) / words))
    share = sum(sizes) / calls
    out: list[list[str]] = [[]]
    filled = 0
    for page_id, size in zip(page_ids, sizes, strict=True):
        if out[-1] and filled >= share * len(out):
            out.append([])
        out[-1].append(page_id)
        filled += size
    return out


def _fit_labels(
    page: RoutePage, written: WrittenPage, labels: tuple[str, ...]
) -> WrittenPage:
    """Make sure a page has exactly the options the map gives it.

    Args:
        page: The map position.
        written: What the writer returned.
        labels: Labels known to fit: the plan's for a first draft, and the ones
            already in the book for a mend.

    Returns:
        WrittenPage: The page, with those labels put back when the writer's own
        do not fit.
    """
    if page.ending is not None:
        return replace(written, options=())
    distinct = {label.casefold() for label in written.options}
    if len(written.options) == len(page.options) == len(distinct):
        return written
    return replace(written, options=labels)


def _usable(run: _Run, written: WrittenPage) -> bool:
    """Say whether a page may stand in the book at all.

    Args:
        run: The job in progress.
        written: The page.

    Returns:
        bool: False for text carrying template marks or personal details.
    """
    text = "\n".join((written.body, *written.options))
    return not has_placeholder(text) and run.is_safe(text)


async def _write_round(
    run: _Run, draft: BookDraft, batches: Sequence[Sequence[str]]
) -> tuple[Book, ProviderError | None]:
    """Ask for several batches of pages at once.

    Args:
        run: The job in progress.
        draft: The plan and what readers know.
        batches: The pages, one list per call.

    Returns:
        tuple[Book, ProviderError | None]: The usable pages, and the last failure
        when some batch did not come back.

    Raises:
        ProviderError: If no batch came back: a backend that is down is not worth
            asking again.
    """
    # #CRITICAL: concurrency: the batches run together and share nothing but the
    # ledger, which only ever appends. Results are merged after all of them are
    # back, so no batch can see or overwrite another's pages, and one that fails
    # leaves the others' paid-for pages standing.
    # #VERIFY: tests/unit/test_route_map_pipeline.py::
    # test_a_long_book_is_written_in_batches and
    # ::test_a_batch_that_fails_is_asked_for_again_and_costs_no_other.
    answers = await asyncio.gather(
        *(run.ask(run.prose, build_write_prompt(draft, batch)) for batch in batches),
        return_exceptions=True,
    )
    pages: Book = {}
    failures: list[ProviderError] = []
    for batch, answer in zip(batches, answers, strict=True):
        if isinstance(answer, ProviderError):
            failures.append(answer)
            continue
        if isinstance(answer, BaseException):
            raise answer
        for page_id, written in read_pages(answer, batch).items():
            planned = draft.plan.pages[page_id].options
            fitted = _fit_labels(run.route_map.page(page_id), written, planned)
            if _usable(run, fitted):
                pages[page_id] = fitted
    if failures:
        run.stage_log.append(f"write:{len(failures)}_batches_unavailable")
    if len(failures) == len(batches):
        raise failures[-1]
    return pages, failures[-1] if failures else None


async def _write_book(run: _Run, draft: BookDraft) -> Book | None:
    """Have every page written.

    Args:
        run: The job in progress.
        draft: The plan and what readers know.

    Returns:
        Book | None: The whole book, or None when a page never came back.

    Raises:
        ProviderError: If a page is still missing because the backend failed.
    """
    book: Book = {}
    size = run.limits.batch_words
    failure: ProviderError | None = None
    for _ in range(run.limits.write_rounds):
        todo = [p for p in run.route_map.page_ids if p not in book]
        if not todo:
            return book
        batches = _batches(run.route_map, todo, size)
        run.stage_log.append(f"write:{len(todo)}_pages_in_{len(batches)}")
        pages, failure = await _write_round(run, draft, batches)
        book |= pages
        # A page that did not come back was usually lost to a cut-off answer.
        size = max(1, size // 2)
    if all(page_id in book for page_id in run.route_map.page_ids):
        return book
    if failure is not None:
        raise failure
    return None


def _is_no_worse(
    run: _Run, page_id: str, before: WrittenPage, after: WrittenPage
) -> bool:
    """Say whether a rewritten page may replace the one in the book.

    Args:
        run: The job in progress.
        page_id: The page.
        before: The page in the book.
        after: The rewrite.

    Returns:
        bool: False when the rewrite has a sort of fault the page did not have, or
        is still too short or too long and further off than it was. Counting
        faults is not enough: a stub has only one.
    """
    page = run.route_map.page(page_id)
    old, new = (
        {p.kind for p in page_problems(page, text, longest=run.spec.longest_page)}
        for text in (before, after)
    )
    if not new <= old:
        return False
    if new.isdisjoint({"too_short", "too_long"}):
        return True
    was_off, is_off = (
        abs(len(text.body.split()) - page.words) for text in (before, after)
    )
    return is_off <= was_off + page.words * _LENGTH_SLACK


async def _mend(
    run: _Run, draft: BookDraft, book: Book, faults: Mapping[str, Sequence[str]]
) -> Book:
    """Have single pages put right, keeping only what is no worse.

    Args:
        run: The job in progress.
        draft: The plan and what readers know.
        book: The book.
        faults: Page id to what is wrong with it.

    Returns:
        Book: The changed pages only. Without an answer nothing changes.
    """
    ids = [page_id for page_id in run.route_map.page_ids if page_id in faults]
    step = run.limits.mend_batch_pages
    batches = [ids[i : i + step] for i in range(0, len(ids), step)]

    async def one(batch: list[str]) -> dict[str, WrittenPage]:
        prompt = build_mend_prompt(draft, book, {p: faults[p] for p in batch})
        raw = await run.polish("mend", run.prose, prompt)
        return {} if raw is None else read_pages(raw, batch)

    run.repairs += 1
    answers = await asyncio.gather(*(one(batch) for batch in batches))
    changed: Book = {}
    for answer in answers:
        for page_id, written in answer.items():
            before = book[page_id]
            fitted = _fit_labels(run.route_map.page(page_id), written, before.options)
            if (
                fitted != before
                and _is_no_worse(run, page_id, before, fitted)
                and _usable(run, fitted)
            ):
                changed[page_id] = fitted
    run.stage_log.append(f"mend:{len(changed)}_of_{len(ids)}")
    return changed


async def _mend_lengths(run: _Run, draft: BookDraft, book: Book) -> Book:
    """Have pages rewritten that are far too short, far too long, or marked.

    Args:
        run: The job in progress.
        draft: The plan and what readers know.
        book: The book as first written.

    Returns:
        Book: The book, with whatever could be mended.
    """
    faults = {
        page.page_id: [problem.message for problem in found]
        for page in run.route_map.pages
        if (
            found := page_problems(
                page, book[page.page_id], longest=run.spec.longest_page
            )
        )
    }
    if not faults or run.out_of_time():
        return book
    return {**book, **await _mend(run, draft, book, faults)}


def _document(run: _Run, draft: BookDraft, book: Book) -> dict[str, object]:
    """Assemble the book as it stands.

    Args:
        run: The job in progress.
        draft: The plan.
        book: The book.

    Returns:
        dict[str, object]: The Storybook document.
    """
    return assemble_story(run.route_map, run.job.skeleton, draft.plan, book)


def _book_of(document: Mapping[str, object]) -> Book:
    """Read the pages back out of a document.

    Args:
        document: A document this pipeline assembled.

    Returns:
        Book: Page id to text.
    """
    out: Book = {}
    for node in cast("list[dict[str, object]]", document["nodes"]):
        choices = cast("list[dict[str, object]]", node["choices"])
        out[str(node["id"])] = WrittenPage(
            body=str(node["body"]),
            options=tuple(str(choice["label"]) for choice in choices),
        )
    return out


async def _gate_and_mend(
    run: _Run, draft: BookDraft, book: Book
) -> tuple[Book, GateResult]:
    """Run the validator, and mend once if it blocks on particular pages.

    Args:
        run: The job in progress.
        draft: The plan and what readers know.
        book: The book.

    Returns:
        tuple[Book, GateResult]: The book and its result.
    """
    gate = run_gate(_document(run, draft, book), "standard", context="fill_result")
    run.stage_log.append("gate:blocked" if gate.blocked else "gate:clean")
    if not gate.blocked:
        return book, gate
    faults: dict[str, list[str]] = {}
    for finding in gate.report.errors:
        if finding.node_id is not None and finding.node_id in book:
            faults.setdefault(finding.node_id, []).append(finding.message)
    if not faults:
        return book, gate
    # #CRITICAL: timing: a blocked book is never saved, so this mend may start past
    # the polish deadline and run past its cutoff. It still ends before the job's
    # own timeout, which would leave no report at all.
    # #VERIFY: tests/unit/test_route_map_pipeline.py::
    # test_a_blocked_book_is_mended_even_when_time_is_up.
    with run.rescuing():
        mended = {**book, **await _mend(run, draft, book, faults)}
    return mended, run_gate(
        _document(run, draft, mended), "standard", context="fill_result"
    )


async def _level(
    run: _Run, document: dict[str, object], gate: GateResult
) -> ReadingLevelResult | None:
    """Bring pages that read too hard down toward the band's grade.

    Pages that read too easily are left alone. Making a finished page harder
    means padding it, and blind readers preferred the page without the padding
    every time (`AL-769`).

    Args:
        run: The job in progress.
        document: The book.
        gate: Its gate result, which must not be blocked.

    Returns:
        ReadingLevelResult | None: The result, or None when the stage did not
        run. The book is then kept as it was.
    """
    if run.out_of_time() or run.limits.reading_level_passes <= 0:
        return None
    try:
        async with asyncio.timeout(run.level_seconds()):
            return await run_reading_level_loop(
                document,
                gate,
                ReadingLevelContext(
                    provider=run.prose,
                    max_passes=run.limits.reading_level_passes,
                    stage_log=run.stage_log,
                    only_simplify=True,
                ),
            )
    except ProviderError:
        run.stage_log.append("reading_level:unavailable")
    except TimeoutError:
        run.stage_log.append("reading_level:cut_off")
    except ValidationError:
        run.stage_log.append("reading_level:refused_by_guard")
    return None


def _take_simpler_pages(
    run: _Run, draft: BookDraft, book: Book, levels: ReadingLevelResult
) -> tuple[Book, ReadingLevelResult]:
    """Take over the pages the reading-level loop rewrote, if they may stand.

    The loop checks grade and length. It knows nothing of the marks and names
    that every other page a model wrote is checked for here.

    Args:
        run: The job in progress.
        draft: The plan.
        book: The book before the loop.
        levels: The loop's result.

    Returns:
        tuple[Book, ReadingLevelResult]: The book, with each simpler page that
        passes the usual checks, and the loop's result as it applies to that book.
    """
    taken = dict(book)
    refused = 0
    for page_id, simpler in _book_of(levels.doc).items():
        before = book[page_id]
        page = replace(before, body=str(clean_text(simpler.body)))
        if page == before:
            continue
        if _is_no_worse(run, page_id, before, page) and _usable(run, page):
            taken[page_id] = page
        else:
            refused += 1
    changed = sum(taken[page_id] != book[page_id] for page_id in book)
    document = _document(run, draft, taken)
    gate = run_gate(document, "standard", context="fill_result")
    undone = bool(changed) and gate.blocked
    if undone:
        taken, refused, changed = book, refused + changed, 0
        document = _document(run, draft, book)
        gate = run_gate(document, "standard", context="fill_result")
    # #CRITICAL: data integrity: the loop measured its own document. The report is
    # stored beside the book, so it has to describe the pages that were kept.
    # #VERIFY: tests/unit/test_route_map_pipeline.py::
    # test_the_reading_level_report_describes_the_book_that_was_kept.
    return taken, replace(
        levels,
        doc=document,
        gate=gate,
        after=measure_document(document),
        nodes_revised=changed,
        nodes_dropped=levels.nodes_dropped + refused,
        discarded_for_gate=levels.discarded_for_gate or undone,
    )


async def _read_routes(
    run: _Run, draft: BookDraft, book: Book, only: Sequence[str]
) -> SlipReading | None:
    """Have the book read along its routes once.

    Args:
        run: The job in progress.
        draft: The plan and what readers know.
        book: The book.
        only: Pages to report on; empty for all.

    Returns:
        SlipReading | None: The slips, or None when no usable reading came back.
    """
    if run.out_of_time():
        run.stage_log.append("route_check:out_of_time")
        return None
    prompt = build_check_prompt(draft, book, only)
    raw = await run.polish("route_check", run.check, prompt)
    if raw is None:
        return None
    reading = parse_slips(raw, run.route_map, only)
    if reading is None:
        run.stage_log.append("route_check:unreadable")
        return None
    run.stage_log.append(f"route_check:{len(reading.slips)}")
    if reading.unread:
        run.stage_log.append(f"route_check:{reading.unread}_unreadable")
    return reading


async def _proofread(run: _Run, draft: BookDraft, book: Book) -> _Proof:
    """Read the book along its routes, mend what is wrong, and look again.

    Args:
        run: The job in progress.
        draft: The plan and what readers know.
        book: The book.

    Returns:
        _Proof: The mended book and what is known about it.
    """
    first = await _read_routes(run, draft, book, ())
    if first is None:
        return _Proof(book=book, state="not_run")
    found, unread = first.slips, first.unread
    slips = list(found)
    if not slips:
        return _Proof(book=book, state="clean")
    for _ in range(run.limits.check_rounds - 1):
        if run.out_of_time():
            run.stage_log.append("mend:out_of_time")
            break
        faults: dict[str, list[str]] = {}
        for slip in slips:
            fault = slip.as_fault()
            faults.setdefault(slip.mend_page, []).append(
                fault if run.is_safe(fault) else _UNSAYABLE_FAULT
            )
        changed = await _mend(run, draft, book, faults)
        if not changed:
            break
        book = {**book, **changed}
        untouched = [slip for slip in slips if slip.mend_page not in changed]
        # Read again: every mended page, the ones after it, which a mend can break,
        # and every page whose trouble was meant to be mended somewhere else.
        reread = set(changed)
        reread |= {o.to for p in changed for o in run.route_map.page(p).options}
        reread |= {slip.page for slip in slips if slip.mend_page in changed}
        scope = [p for p in run.route_map.page_ids if p in reread]
        again = await _read_routes(run, draft, book, scope)
        if again is None:
            return _Proof(book, "not_confirmed", found, tuple(untouched), unread)
        unread += again.unread
        # #CRITICAL: data integrity: a slip still waiting for its mend comes back
        # from the second reading and is listed once. Anything else that reading
        # says about the page is another fault, however alike the two may look.
        # #VERIFY: tests/unit/test_route_map_pipeline.py::
        # test_a_worse_fault_is_not_hidden_by_a_lesser_one_on_its_page.
        known = {_same_slip(slip) for slip in untouched}
        slips = [*untouched, *(s for s in again.slips if _same_slip(s) not in known)]
        if not slips:
            return _Proof(book, "mended", found, unread=unread)
    return _Proof(book, "slips_left", found, tuple(slips), unread)


def _same_slip(slip: Slip) -> tuple[str, str, str, bool]:
    """Return what makes a slip the same one when an editor words it anew.

    Args:
        slip: The slip.

    Returns:
        tuple[str, str, str, bool]: Its page, kind, page to mend, and weight.
    """
    return slip.page, slip.kind, slip.mend_page, slip.confuses_reader


def _keep_only_clean_mends(
    run: _Run, draft: BookDraft, before: Book, proof: _Proof
) -> tuple[_Proof, GateResult]:
    """Gate the mended book, and go back if the mending broke it.

    Args:
        run: The job in progress.
        draft: The plan.
        before: The book as it was when the gate last passed it.
        proof: The route check's result.

    Returns:
        tuple[_Proof, GateResult]: The result to keep, and the gate result of
        exactly the book it holds.
    """
    gate = run_gate(
        _document(run, draft, proof.book), "standard", context="fill_result"
    )
    if not gate.blocked or proof.book == before:
        return proof, gate
    run.stage_log.append("route_check:mends_undone")
    # What the first reading found is all back, so it is all reported.
    undone = replace(proof, book=before, state="slips_left", left=proof.found)
    return undone, run_gate(
        _document(run, draft, before), "standard", context="fill_result"
    )


def _failed(run: _Run, reason: str) -> GenerationOutcome:
    """Report a job that produced no book.

    Args:
        run: The job in progress.
        reason: Why, in words fit for an admin.

    Returns:
        GenerationOutcome: The failed outcome.
    """
    _logger.warning("route_map.failed", slug=run.job.slug, reason=reason)
    return GenerationOutcome(
        status="failed",
        storybook=None,
        report={
            "ok": False,
            "findings": [
                {
                    "rule_id": "RM-1",
                    "severity": "error",
                    "story_id": run.job.slug,
                    "message": reason,
                    "node_id": None,
                    "choice_id": None,
                }
            ],
            ROUTE_MAP_REPORT_KEY: {"map": run.job.slug},
        },
        attempts=run.repairs,
        stage_log=run.stage_log,
    )


def _page_finding(run: _Run, problem: PageProblem) -> dict[str, object]:
    """Phrase a page that could not be put right as a finding for the reviewer.

    Args:
        run: The job in progress.
        problem: What is wrong with the page.

    Returns:
        dict[str, object]: The finding.
    """
    return {
        "rule_id": PAGE_NOTE_RULE,
        "severity": "warning",
        "story_id": run.job.slug,
        "message": f"{problem.page} {problem.message}",
        "node_id": problem.page,
        "choice_id": None,
    }


def _finish(
    run: _Run,
    document: dict[str, object],
    gate: GateResult,
    made: tuple[ReadingLevelResult | None, _Proof, StoryCard],
) -> GenerationOutcome:
    """Decide what the finished book's status is, and write its report.

    Args:
        run: The job in progress.
        document: The final document.
        gate: Its gate result.
        made: The reading-level result, the route check's result, and the card.

    Returns:
        GenerationOutcome: The outcome.
    """
    levels, proof, card = made
    fill_rate = story_fill_rate(
        commissioned_document(run.route_map, run.job.skeleton), document
    )
    thin = fill_rate is not None and fill_rate < run.limits.min_fill_rate
    odd_pages = [
        problem
        for page in run.route_map.pages
        for problem in page_problems(
            page, proof.book[page.page_id], longest=run.spec.longest_page
        )
    ]
    broken = any(problem.kind in _NEEDS_PERSON for problem in odd_pages)
    clean = not gate.blocked and not gate.safety_flagged
    # #CRITICAL: data integrity: `clean_downgrade` is what lets a book reach a
    # person at all, and it must mean the gate had no objection. A thin book or
    # an unproven route is a matter of quality; a blocked or safety-flagged book
    # is not, and must keep reading as one.
    # #VERIFY: tests/unit/test_route_map_pipeline.py::
    # test_a_book_with_slips_left_goes_to_a_person and
    # ::test_a_blocked_book_is_never_marked_clean.
    downgrade = clean and (thin or broken or proof.needs_person)
    report: dict[str, object] = {
        **gate.report.to_dict(),
        "findings": [
            *(_page_finding(run, problem) for problem in odd_pages),
            *cast("list[object]", gate.report.to_dict()["findings"]),
        ],
        "gate_context": gate.context,
        ROUTE_MAP_REPORT_KEY: {
            "map": run.job.slug,
            "pages": len(run.route_map.pages),
            "card": card.to_report(),
            "check": proof.verdict,
            "slips_found": len(proof.found),
            "slips_left": [slip.model_dump() for slip in proof.left],
            "plan_model": run.plan.model,
            "prose_model": run.prose.model,
        },
    }
    if fill_rate is not None:
        report["fill_rate"] = round(fill_rate, 4)
        report["fill_rate_floor"] = run.limits.min_fill_rate
        if thin and clean:
            report["fill_rate_downgrade"] = True
    if levels is not None:
        report["reading_level"] = levels.to_report()
    _logger.info(
        "route_map.finished",
        slug=run.job.slug,
        check=proof.verdict,
        slips_found=len(proof.found),
        slips_left=len(proof.left),
        repairs=run.repairs,
    )
    return GenerationOutcome(
        status="passed" if clean and not downgrade else "needs_review",
        storybook=document,
        report=report,
        attempts=run.repairs,
        stage_log=run.stage_log,
        clean_downgrade=downgrade,
    )
