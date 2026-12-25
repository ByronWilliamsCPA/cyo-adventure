"""The story plan: everything about a route-map book except its prose.

One planning call invents the whole story against a bare map. Its answer is
untrusted model output, so it is parsed into the models here and nothing
downstream touches the raw text.

The plan carries one thing an ordinary outline does not: a list of story facts,
and for each page which facts it shows the reader and which it leans on. That is
what lets :mod:`~cyo_adventure.generation.route_map.facts` work out, without a
model, whether a page trusts the reader to remember something their route never
showed them.
"""

from __future__ import annotations

import json
import re
from typing import Annotated, Literal, cast

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    StringConstraints,
)
from pydantic import (
    ValidationError as PydanticValidationError,
)

from cyo_adventure.storybook.models import ContentFlags

__all__ = [
    "PlannedPage",
    "StoryFact",
    "StoryHero",
    "StoryPerson",
    "StoryPlan",
    "clean_text",
    "parse_json_object",
    "parse_plan",
    "patch_plan",
]

# A dash used as punctuation, with any space around it. House style forbids the
# character everywhere, story text included, and models reach for it constantly.
_DASH_RE = re.compile(r"\s*\u2014\s*")
_CUT_OFF_SPEECH_RE = re.compile(r"\s*\u2014\s*(?=[\"\u201d'\u2019]|$)", re.MULTILINE)
_FENCE_RE = re.compile(r"\A\s*```[a-zA-Z]*\s*\n(.*?)\n?\s*```\s*\Z", re.DOTALL)


# A small whole number standing on its own: not part of a time, a price, a decimal
# or a code.
_SMALL_NUMBER_RE = re.compile(r"(?<![\w.,:/$\u00a3\u20ac#-])\d{1,2}(?![\w:/%-]|[.,]\d)")
_ONES = [
    "zero",
    "one",
    "two",
    "three",
    "four",
    "five",
    "six",
    "seven",
    "eight",
    "nine",
    "ten",
    "eleven",
    "twelve",
    "thirteen",
    "fourteen",
    "fifteen",
    "sixteen",
    "seventeen",
    "eighteen",
    "nineteen",
]
_TENS = ["twenty", "thirty", "forty", "fifty", "sixty", "seventy", "eighty", "ninety"]


def _number_word(match: re.Match[str]) -> str:
    """Spell out one small number.

    Args:
        match: The matched digits.

    Returns:
        str: The number in words.
    """
    value = int(match.group())
    if value < len(_ONES):
        return _ONES[value]
    tens, ones = divmod(value, 10)
    return _TENS[tens - 2] + (f"-{_ONES[ones]}" if ones else "")


def clean_text(value: object) -> object:
    """Trim a string, spell out small numbers, and replace forbidden dashes.

    A dash that cuts speech off becomes an ellipsis; any other becomes a comma.
    Numbers are spelled out because children's prose does so, and because the
    egress guard reads "7 through the same way" as a street address: one harmless
    phrase like that would have the whole book refused.

    Args:
        value: The raw field value.

    Returns:
        object: The cleaned string, or the value unchanged when it is not one,
        so the field's own type check reports it.
    """
    if not isinstance(value, str):
        return value
    text = _DASH_RE.sub(", ", _CUT_OFF_SPEECH_RE.sub("...", value))
    return _SMALL_NUMBER_RE.sub(_number_word, text).strip()


# Bounds are generous: they exist so a runaway answer cannot be replayed into
# every later prompt, not to shape the writing.
_Line = Annotated[
    str, BeforeValidator(clean_text), StringConstraints(min_length=1, max_length=600)
]
_Text = Annotated[
    str, BeforeValidator(clean_text), StringConstraints(min_length=1, max_length=2_000)
]
_Label = Annotated[
    str, BeforeValidator(clean_text), StringConstraints(min_length=1, max_length=160)
]
_Id = Annotated[str, StringConstraints(strip_whitespace=True, max_length=12)]


class _PlanModel(BaseModel):
    """Base for plan parts: unknown keys are dropped, not refused.

    A stray extra key costs nothing, and refusing a whole paid-for plan over one
    would.
    """

    model_config = ConfigDict(extra="ignore", frozen=True)


class StoryHero(_PlanModel):
    """The reader's own part.

    There is deliberately no name: the book speaks to the reader as "you" in
    every age band (owner decision D14), so a name here could only leak into
    the prose.

    Attributes:
        who (str): What the reader is in this story.
        wants (str): The one specific thing they want.
        habit (str): What about them gets in the way.
    """

    who: _Line
    wants: _Line
    habit: _Line


class StoryPerson(_PlanModel):
    """Somebody other than the reader.

    Attributes:
        name (str): What the story calls them.
        who (str): How they would strike a stranger, so a page can introduce
            them.
        wants (str): What they are after.
    """

    name: _Label
    who: _Line
    wants: _Line


class StoryFact(_PlanModel):
    """Something a page may lean on.

    Attributes:
        text (str): The fact, in one sentence.
        kind (Literal["always", "happened"]): ``always`` is true on every route
            and may be told anywhere. ``happened`` is true only for a reader who
            was there.
    """

    text: _Line
    kind: Literal["always", "happened"]


class PlannedPage(_PlanModel):
    """What one page is for.

    Attributes:
        purpose (str): What happens, in a few sentences.
        options (tuple[str, ...]): Option labels, in map order.
        people (tuple[str, ...]): Ids of cast members on or named by the page.
        shows (tuple[str, ...]): Fact ids this page makes plain to the reader.
        needs (tuple[str, ...]): Fact ids this page expects the reader to know.
        ending_title (str | None): The title of an ending page.
    """

    purpose: _Text
    options: tuple[_Label, ...] = ()
    people: tuple[_Id, ...] = ()
    shows: tuple[_Id, ...] = ()
    needs: tuple[_Id, ...] = ()
    ending_title: _Label | None = None


class StoryPlan(_PlanModel):
    """A complete story, short of its prose.

    Attributes:
        title (str): The book's title.
        premise (str): The story in one sentence.
        voice (str): How the narrator sounds.
        setting (str): Where and when, in this story's own terms.
        hero (StoryHero): The reader's part.
        cast (dict[str, StoryPerson]): Cast id to person.
        pressure (str): What makes each option cost something.
        shape (str): What kind of story it is.
        facts (dict[str, StoryFact]): Fact id to fact.
        themes (tuple[str, ...]): Theme tags.
        content_flags (ContentFlags): How strong the content is meant to be.
        pages (dict[str, PlannedPage]): Page id to page.
    """

    title: _Label
    premise: _Line
    voice: _Line
    setting: _Line
    hero: StoryHero
    cast: dict[_Id, StoryPerson] = Field(default_factory=dict)
    pressure: _Line
    shape: _Line
    facts: dict[_Id, StoryFact] = Field(default_factory=dict)
    themes: tuple[str, ...] = ()
    content_flags: ContentFlags = Field(default_factory=ContentFlags)
    pages: dict[_Id, PlannedPage]


def parse_json_object(raw: str) -> dict[str, object] | None:
    """Decode a model's answer into a JSON object, or None when it is not one.

    Args:
        raw: The completion text.

    Returns:
        dict[str, object] | None: The decoded object. A single surrounding
        Markdown fence is tolerated, because several backends add one whatever
        the prompt says.
    """
    fenced = _FENCE_RE.match(raw)
    text = fenced.group(1) if fenced else raw
    # #CRITICAL: data integrity: `raw` is untrusted model output. A deeply nested
    # payload raises RecursionError, and a number of thousands of digits a plain
    # ValueError, which JSONDecodeError is a kind of.
    # #VERIFY: tests/unit/test_route_map_plan.py::
    # test_parse_json_object_deeply_nested_input_returns_none.
    try:
        parsed: object = json.loads(text)  # pyright: ignore[reportAny]
    except (ValueError, RecursionError):
        return None
    if not isinstance(parsed, dict):
        return None
    return cast("dict[str, object]", parsed)


def parse_plan(raw: str) -> tuple[StoryPlan | None, list[str]]:
    """Parse a planning answer.

    Args:
        raw: The completion text.

    Returns:
        tuple[StoryPlan | None, list[str]]: The plan, or None with the reasons
        it could not be read. Reasons name the field and the rule only; they
        never echo the offending text, which goes back into a prompt.
    """
    decoded = parse_json_object(raw)
    if decoded is None:
        return None, ["The answer was not one complete JSON object."]
    try:
        return StoryPlan.model_validate(decoded), []
    except PydanticValidationError as exc:
        return None, [
            f"{'.'.join(str(part) for part in error['loc'])}: {error['type']}"
            for error in exc.errors(include_input=False, include_url=False)
        ][:40]


def patch_plan(plan: StoryPlan, raw: str) -> StoryPlan | None:
    """Apply a repair answer to a plan.

    Args:
        plan: The plan to change.
        raw: The completion text, holding only the changed pages, facts and
            people, each one complete.

    Returns:
        StoryPlan | None: The changed plan, or None when the answer cannot be
        read. The caller keeps the plan it had.
    """
    decoded = parse_json_object(raw)
    if decoded is None:
        return None
    merged = cast("dict[str, object]", plan.model_dump(mode="json"))
    for part in ("pages", "facts", "cast"):
        changes = decoded.get(part)
        if isinstance(changes, dict):
            merged[part] = {
                **cast("dict[str, object]", merged[part]),
                **cast("dict[str, object]", changes),
            }
    try:
        return StoryPlan.model_validate(merged)
    except PydanticValidationError:
        return None
