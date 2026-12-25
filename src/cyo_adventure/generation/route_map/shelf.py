"""Story cards: a short record of what each finished book was about.

A planner told "be original" has nothing to be original against. A card is what
it is given instead: enough of a book to steer away from. For a family's own books
that is what the plan said (premise, setting, habit, names), stored with the
version's validation report. For everybody else's it is the title, the themes and
the opening lines of the approved book, which this family can already read: nobody
has looked at a plan, and it was made from another child's words.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, replace
from typing import TYPE_CHECKING, Final, cast

from cyo_adventure.core.exceptions import ValidationError
from cyo_adventure.generation.pii import assert_prompt_pii_safe
from cyo_adventure.storybook.sentinels import strip_sentinels

if TYPE_CHECKING:
    from collections.abc import Iterable

    from cyo_adventure.generation.pii import PiiContext
    from cyo_adventure.generation.route_map.plan import StoryPlan

__all__ = ["StoryCard", "card_of", "read_card", "shelf_text", "with_opening"]

_MAX_FIELD_CHARS: Final = 400
_MAX_LIST_ITEMS: Final = 24
_MAX_OPENING_CHARS: Final = 300


@dataclass(frozen=True, slots=True)
class StoryCard:
    """What a book was about, in a few lines.

    Attributes:
        title (str): The book's title.
        premise (str): The story in one sentence. Empty for a book written
            before cards existed.
        setting (str): Where it takes place.
        hero (str): What the reader played and what gets in their way.
        pressure (str): What made options cost something.
        shape (str): What kind of story it was.
        names (tuple[str, ...]): The names it used.
        themes (tuple[str, ...]): Its theme tags.
        sparks (tuple[str, ...]): The spark keys it was planned from.
        opening (str): How the approved book begins. Given when there is no
            premise to give.
    """

    title: str
    premise: str = ""
    setting: str = ""
    hero: str = ""
    pressure: str = ""
    shape: str = ""
    names: tuple[str, ...] = ()
    themes: tuple[str, ...] = ()
    sparks: tuple[str, ...] = ()
    opening: str = ""

    def to_report(self) -> dict[str, object]:
        """Render the card for storage.

        Returns:
            dict[str, object]: JSON-ready data that :func:`read_card` reads back.
        """
        return {
            key: list(cast("tuple[str, ...]", value))
            if isinstance(value, tuple)
            else value
            for key, value in cast("dict[str, object]", asdict(self)).items()
        }


def card_of(plan: StoryPlan, sparks: Iterable[str]) -> StoryCard:
    """Summarize a plan as a card.

    Args:
        plan: The finished plan.
        sparks: Keys of the sparks and narrator direction it was made from.

    Returns:
        StoryCard: The card.
    """
    return StoryCard(
        title=plan.title,
        premise=plan.premise,
        setting=plan.setting,
        hero=f"{plan.hero.who}; {plan.hero.habit}",
        pressure=plan.pressure,
        shape=plan.shape,
        names=tuple(person.name for person in plan.cast.values())[:_MAX_LIST_ITEMS],
        themes=plan.themes,
        sparks=tuple(sparks),
    )


def _strings(value: object) -> tuple[str, ...]:
    """Read a list of short strings, ignoring anything else in it.

    Args:
        value: The stored value.

    Returns:
        tuple[str, ...]: The strings.
    """
    if not isinstance(value, list):
        return ()
    return tuple(
        item[:_MAX_FIELD_CHARS]
        for item in cast("list[object]", value)[:_MAX_LIST_ITEMS]
        if isinstance(item, str)
    )


def with_opening(card: StoryCard, body: object) -> StoryCard:
    """Describe a book by how it begins when nothing better may be said of it.

    Args:
        card: The card.
        body: The first page of the approved book, of any shape.

    Returns:
        StoryCard: The card, with the opening added unless it has a premise. Name
        placeholders are replaced by the plain word they stand for.
    """
    if card.premise or not isinstance(body, str):
        return card
    text = " ".join(strip_sentinels(body).split())
    if len(text) > _MAX_OPENING_CHARS:
        text = text[:_MAX_OPENING_CHARS].rpartition(" ")[0] + " ..."
    return replace(card, opening=text)


def read_card(stored: object, *, title: str, themes: Iterable[str]) -> StoryCard:
    """Read a stored card, falling back to what every book has.

    Args:
        stored: The value under the report's card key, of any shape: reports from
            before cards existed have none.
        title: The book's title.
        themes: The book's theme tags.

    Returns:
        StoryCard: The card, or a bare one holding the title and themes.
    """
    base = StoryCard(title=title[:_MAX_FIELD_CHARS], themes=_strings(list(themes)))
    if not isinstance(stored, dict):
        return base
    fields = cast("dict[str, object]", stored)

    def text(key: str) -> str:
        value = fields.get(key)
        return value[:_MAX_FIELD_CHARS] if isinstance(value, str) else ""

    return StoryCard(
        title=base.title,
        premise=text("premise"),
        setting=text("setting"),
        hero=text("hero"),
        pressure=text("pressure"),
        shape=text("shape"),
        names=_strings(fields.get("names")),
        themes=base.themes,
        sparks=_strings(fields.get("sparks")),
    )


def shelf_text(cards: Iterable[StoryCard], pii: PiiContext) -> str:
    """Render cards for the planning prompt, one line of JSON each.

    Args:
        cards: The books to stay away from.
        pii: The family's real child names.

    Returns:
        str: The rendered shelf, or a line saying it is empty. A book whose card
        mentions a real child is left out: the egress guard would otherwise
        refuse the whole prompt, and with it every future book for that family.
    """
    lines: list[str] = []
    for card in cards:
        line = json.dumps(
            {
                key: value
                for key, value in card.to_report().items()
                if value and key != "sparks"
            },
            ensure_ascii=False,
        )
        # #CRITICAL: security: dropping the card is the safe direction. The guard
        # still screens the assembled prompt, so this only avoids a refusal; it
        # never lets a name through.
        # #VERIFY: tests/unit/test_route_map_parts.py::
        # test_shelf_text_card_naming_a_real_child_is_left_out.
        try:
            assert_prompt_pii_safe(line, forbidden=pii)
        except ValidationError:
            continue
        lines.append(line)
    return "\n".join(lines) or "(none yet)"
