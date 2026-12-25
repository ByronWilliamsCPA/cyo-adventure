"""Plan, write, and proofread one route-map book (ADR-030).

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
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Literal, cast

from cyo_adventure.core.exceptions import ProviderError, ValidationError
from cyo_adventure.diversity.similarity_vocab import THEME_TAGS
from cyo_adventure.generation.guarded import PiiGuardedProvider
from cyo_adventure.generation.orchestrator import GenerationOutcome
from cyo_adventure.generation.pii import assert_prompt_pii_safe
from cyo_adventure.generation.reading_level_loop import (
    ReadingLevelContext,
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
from cyo_adventure.generation.route_map.plan import parse_plan, patch_plan
from cyo_adventure.generation.route_map.prompts import (
    BookDraft,
    PlanRequest,
    build_check_prompt,
    build_mend_prompt,
    build_plan_prompt,
    build_plan_repair_prompt,
    build_write_prompt,
)
from cyo_adventure.generation.route_map.report import ROUTE_MAP_REPORT_KEY
from cyo_adventure.generation.route_map.shelf import StoryCard, card_of, shelf_text
from cyo_adventure.generation.route_map.slips import Slip, parse_slips
from cyo_adventure.generation.route_map.sparks import draw_sparks
from cyo_adventure.generation.route_map.spec import BookSpec, book_spec
from cyo_adventure.generation.skeleton import resolve_output_cap, story_fill_rate
from cyo_adventure.generation.variation import select_axis
from cyo_adventure.utils.logging import get_logger
from cyo_adventure.validator.gate import GateResult, run_gate

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from cyo_adventure.generation.concept import ConceptBrief
    from cyo_adventure.generation.pii import PiiContext
    from cyo_adventure.generation.prompts import StagePrompt
    from cyo_adventure.generation.reading_level_loop import ReadingLevelResult
    from cyo_adventure.generation.route_map.mapping import RouteMap
    from cyo_adventure.generation.route_map.plan import StoryPlan
    from cyo_adventure.generation.route_map.providers import RouteMapProviders

__all__ = [
    "RouteMapJob",
    "RouteMapLimits",
    "write_route_map_story",
]

_logger = get_logger(__name__)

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
            mend, so 2 means check, mend, check.
        batch_words (int): Words of prose to ask for in one call.
        mend_batch_pages (int): Pages to mend in one call.
        parallel_calls (int): Calls in flight at once.
        polish_deadline_seconds (float): Time after which no further polishing
            stage starts.
    """

    min_fill_rate: float = 0.6
    reading_level_passes: int = 2
    plan_attempts: int = 2
    plan_repairs: int = 2
    write_rounds: int = 3
    check_rounds: int = 2
    batch_words: int = 9_000
    mend_batch_pages: int = 10
    parallel_calls: int = 4
    polish_deadline_seconds: float = 1_080.0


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
        found (int): Slips the first reading reported.
        left (tuple[Slip, ...]): Slips believed to remain.
    """

    book: Book
    state: CheckState
    found: int
    left: tuple[Slip, ...]

    @property
    def needs_person(self) -> bool:
        """Whether a person should look before the book counts as passed."""
        return self.state in {"not_confirmed", "not_run"} or any(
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

    def out_of_time(self) -> bool:
        """Say whether polishing has to stop.

        Returns:
            bool: True past the polish deadline. What is left of the job's own
            timeout belongs to the moderation stage that follows.
        """
        return time.monotonic() - self._started > self.limits.polish_deadline_seconds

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
    proof = _Proof(book=book, state="not_run", found=0, left=())
    if not gate.blocked:
        levels = await _level(run, _document(run, draft, book), gate)
        if levels is not None:
            book = _book_of(levels.doc)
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
        raw = await run.ask(
            run.plan, build_plan_repair_prompt(run.route_map, plan, problems)
        )
        patched = patch_plan(plan, raw)
        if patched is not None and run.is_safe(patched.model_dump_json()):
            plan = patched
    if any(p.fatal for p in plan_problems(run.route_map, plan)):
        return None
    return plan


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


def _fit_labels(draft: BookDraft, page_id: str, written: WrittenPage) -> WrittenPage:
    """Make sure a page has exactly the options the map gives it.

    Args:
        draft: The book so far.
        page_id: The page.
        written: What the writer returned.

    Returns:
        WrittenPage: The page, with the plan's labels put back when the writer's
        do not fit. The plan's own labels always do.
    """
    planned = draft.plan.pages[page_id].options
    page = draft.route_map.page(page_id)
    if page.ending is not None:
        return replace(written, options=())
    distinct = {label.casefold() for label in written.options}
    if len(written.options) == len(page.options) == len(distinct):
        return written
    return replace(written, options=planned)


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


async def _write_book(run: _Run, draft: BookDraft) -> Book | None:
    """Have every page written.

    Args:
        run: The job in progress.
        draft: The plan and what readers know.

    Returns:
        Book | None: The whole book, or None when a page never came back.
    """
    book: Book = {}
    size = run.limits.batch_words
    for _ in range(run.limits.write_rounds):
        todo = [p for p in run.route_map.page_ids if p not in book]
        if not todo:
            break
        batches = _batches(run.route_map, todo, size)
        run.stage_log.append(f"write:{len(todo)}_pages_in_{len(batches)}")
        # #CRITICAL: concurrency: the batches run together and share nothing but
        # the ledger, which only ever appends. Results are merged after all of
        # them are back, so no batch can see or overwrite another's pages.
        # #VERIFY: tests/unit/test_route_map_pipeline.py::
        # test_a_long_book_is_written_in_batches.
        answers = await asyncio.gather(
            *(run.ask(run.prose, build_write_prompt(draft, batch)) for batch in batches)
        )
        for batch, raw in zip(batches, answers, strict=True):
            for page_id, written in read_pages(raw, batch).items():
                fitted = _fit_labels(draft, page_id, written)
                if _usable(run, fitted):
                    book[page_id] = fitted
        # A page that did not come back was usually lost to a cut-off answer.
        size = max(1, size // 2)
    if any(page_id not in book for page_id in run.route_map.page_ids):
        return None
    return book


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
        Book: The changed pages only. A backend that cannot be reached changes
        nothing.
    """
    ids = [page_id for page_id in run.route_map.page_ids if page_id in faults]
    step = run.limits.mend_batch_pages
    batches = [ids[i : i + step] for i in range(0, len(ids), step)]

    async def one(batch: list[str]) -> dict[str, WrittenPage]:
        try:
            raw = await run.ask(
                run.prose,
                build_mend_prompt(draft, book, {p: faults[p] for p in batch}),
            )
        except ProviderError:
            run.stage_log.append("mend_unavailable")
            return {}
        return read_pages(raw, batch)

    run.repairs += 1
    answers = await asyncio.gather(*(one(batch) for batch in batches))
    changed: Book = {}
    for answer in answers:
        for page_id, written in answer.items():
            fitted = _fit_labels(draft, page_id, written)
            page = run.route_map.page(page_id)
            before = page_problems(page, book[page_id], longest=run.spec.longest_page)
            after = page_problems(page, fitted, longest=run.spec.longest_page)
            if (
                fitted != book[page_id]
                and len(after) <= len(before)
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
    mended = {**book, **await _mend(run, draft, book, faults)}
    return mended, run_gate(
        _document(run, draft, mended), "standard", context="fill_result"
    )


async def _level(
    run: _Run, document: dict[str, object], gate: GateResult
) -> ReadingLevelResult | None:
    """Bring pages that read too hard or too easy toward the band's grade.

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
        return await run_reading_level_loop(
            document,
            gate,
            ReadingLevelContext(
                provider=run.prose,
                max_passes=run.limits.reading_level_passes,
                stage_log=run.stage_log,
            ),
        )
    except ProviderError:
        run.stage_log.append("reading_level:unavailable")
        return None


async def _read_routes(
    run: _Run, draft: BookDraft, book: Book, only: Sequence[str]
) -> list[Slip] | None:
    """Have the book read along its routes once.

    Args:
        run: The job in progress.
        draft: The plan and what readers know.
        book: The book.
        only: Pages to report on; empty for all.

    Returns:
        list[Slip] | None: The slips, or None when no usable reading came back.
    """
    if run.out_of_time():
        run.stage_log.append("route_check:out_of_time")
        return None
    try:
        raw = await run.ask(run.check, build_check_prompt(draft, book, only))
    except ProviderError:
        run.stage_log.append("route_check:unavailable")
        return None
    slips = parse_slips(raw, run.route_map, only)
    run.stage_log.append(
        "route_check:unreadable" if slips is None else f"route_check:{len(slips)}"
    )
    return slips


async def _proofread(run: _Run, draft: BookDraft, book: Book) -> _Proof:
    """Read the book along its routes, mend what is wrong, and look again.

    Args:
        run: The job in progress.
        draft: The plan and what readers know.
        book: The book.

    Returns:
        _Proof: The mended book and what is known about it.
    """
    slips = await _read_routes(run, draft, book, ())
    if slips is None:
        return _Proof(book=book, state="not_run", found=0, left=())
    found = len(slips)
    if not slips:
        return _Proof(book=book, state="clean", found=0, left=())
    for _ in range(run.limits.check_rounds - 1):
        faults: dict[str, list[str]] = {}
        for slip in slips:
            faults.setdefault(slip.page, []).append(slip.as_fault())
        changed = await _mend(run, draft, book, faults)
        if not changed:
            break
        book = {**book, **changed}
        untouched = [slip for slip in slips if slip.page not in changed]
        # A mended page can break the one after it, so that one is read again too.
        follow = {
            option.to for p in changed for option in run.route_map.page(p).options
        }
        scope = [p for p in run.route_map.page_ids if p in changed or p in follow]
        again = await _read_routes(run, draft, book, scope)
        if again is None:
            return _Proof(book, "not_confirmed", found, tuple(untouched))
        slips = [*untouched, *(s for s in again if s not in untouched)]
        if not slips:
            return _Proof(book=book, state="mended", found=found, left=())
    return _Proof(book=book, state="slips_left", found=found, left=tuple(slips))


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
    undone = replace(proof, book=before, state="not_confirmed")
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
    clean = not gate.blocked and not gate.safety_flagged
    # #CRITICAL: data integrity: `clean_downgrade` is what lets a book reach a
    # person at all, and it must mean the gate had no objection. A thin book or
    # an unproven route is a matter of quality; a blocked or safety-flagged book
    # is not, and must keep reading as one.
    # #VERIFY: tests/unit/test_route_map_pipeline.py::
    # test_a_book_with_slips_left_goes_to_a_person and
    # ::test_a_blocked_book_is_never_marked_clean.
    downgrade = clean and (thin or proof.needs_person)
    report: dict[str, object] = {
        **gate.report.to_dict(),
        "gate_context": gate.context,
        ROUTE_MAP_REPORT_KEY: {
            "map": run.job.slug,
            "pages": len(run.route_map.pages),
            "card": card.to_report(),
            "check": proof.state,
            "slips_found": proof.found,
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
        check=proof.state,
        slips_found=proof.found,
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
