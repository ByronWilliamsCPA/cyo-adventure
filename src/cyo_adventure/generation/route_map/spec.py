"""What an age band allows, gathered once for every route-map prompt and check."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from cyo_adventure.core.exceptions import ValidationError
from cyo_adventure.storybook.models import (
    ContentFlagLevel,
    EndingKind,
    NarrativeStyle,
    StoryMetadata,
)
from cyo_adventure.validator.band_profile import profile_for, words_per_node_profile

if TYPE_CHECKING:
    from collections.abc import Mapping

__all__ = ["BookSpec", "book_spec"]


@dataclass(frozen=True, slots=True)
class BookSpec:
    """The limits one book is written inside.

    Attributes:
        age_band (str): The band (``8-11``).
        reading_grade (float): Target Flesch-Kincaid grade.
        gamebook (bool): Whether the cell is the terse gamebook style.
        ceiling (Mapping[str, ContentFlagLevel]): Strongest allowed level per
            content flag.
        deaths_allowed (bool): Whether an ending may be a death.
        longest_page (int | None): The band's absolute word limit for a page.
    """

    age_band: str
    reading_grade: float
    gamebook: bool
    ceiling: Mapping[str, ContentFlagLevel]
    deaths_allowed: bool
    longest_page: int | None


def book_spec(skeleton: Mapping[str, object]) -> BookSpec:
    """Read a skeleton's band and look up what that band allows.

    Args:
        skeleton: The decoded skeleton.

    Returns:
        BookSpec: The limits.

    Raises:
        ValidationError: If the metadata does not parse, or names a band with no
            policy. Either means the catalog file is not one admission accepted.
    """
    try:
        metadata = StoryMetadata.model_validate(skeleton.get("metadata"))
    except ValueError as exc:
        msg = "skeleton metadata is not valid"
        raise ValidationError(msg, field="metadata") from exc
    band = metadata.age_band.value
    profile = profile_for(band)
    if profile is None:
        msg = "skeleton names an age band with no policy"
        raise ValidationError(msg, field="age_band", value=band)
    words = words_per_node_profile(band, metadata.narrative_style.value)
    return BookSpec(
        age_band=band,
        reading_grade=metadata.reading_level.target,
        gamebook=metadata.narrative_style is NarrativeStyle.GAMEBOOK,
        ceiling=profile.content_ceiling,
        deaths_allowed=EndingKind.DEATH not in profile.forbidden_ending_kinds,
        longest_page=None if words is None else words[3],
    )
