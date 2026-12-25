"""Story sparks: starting points drawn so that books do not converge.

Left to itself a planner answers the same page of instructions with the same
story: a countdown, a hero who says yes too fast, a choice between owning up and
bluffing. The instructions cannot fix that by listing what to avoid, because the
next favourite takes the empty place. A spark per axis, drawn from the job's own
id and skipping what this family has read lately, moves each book to a different
corner before the planner starts.

A spark is a nudge about construction. It names no setting and no character, and
the prompt lets the planner drop one that fights the child's request.
"""

from __future__ import annotations

import hashlib
from typing import TYPE_CHECKING, Final, NamedTuple

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

__all__ = ["SPARK_AXES", "Spark", "draw_sparks"]


class Spark(NamedTuple):
    """One starting point.

    Attributes:
        key (str): Stable identifier, stored with the book.
        text (str): What the planner is told.
    """

    key: str
    text: str


SPARK_AXES: Final[Mapping[str, tuple[Spark, ...]]] = {
    "shape": (
        Spark("shape_rescue", "a rescue where the one being rescued has other ideas"),
        Spark("shape_contest", "a contest whose rules are worth arguing with"),
        Spark("shape_build", "making something that has to work by the end"),
        Spark("shape_mixup", "a mix-up that everybody else believes"),
        Spark("shape_guard", "looking after something that will not stay put"),
        Spark("shape_bargain", "a string of trades, each one harder to refuse"),
        Spark("shape_puzzle", "finding out who did a thing, and why they hid it"),
        Spark("shape_visit", "being the newcomer in a place with odd manners"),
        Spark("shape_swap", "two people doing each other's job for a day"),
        Spark("shape_return", "taking something back to where it belongs"),
        Spark("shape_show", "putting on a performance that keeps going wrong"),
        Spark("shape_feud", "standing between two sides who both have a point"),
        Spark("shape_hideout", "keeping somebody hidden in plain sight"),
        Spark("shape_expedition", "going farther than planned, with the wrong gear"),
    ),
    "pressure": (
        Spark(
            "press_trust", "each option raises or lowers how far one person trusts you"
        ),
        Spark("press_attention", "every loud thing you do draws more people to watch"),
        Spark("press_promise", "you have made two promises that cannot both be kept"),
        Spark("press_space", "there is only room to carry, or save, so much"),
        Spark("press_mess", "each fix makes a new and different mess"),
        Spark("press_secret", "more and more people nearly find out"),
        Spark("press_weather", "the place itself keeps changing under everybody"),
        Spark("press_favors", "help is easy to get and has to be paid back"),
        Spark("press_mood", "one large creature or crowd must be kept in a good mood"),
        Spark("press_parts", "something is coming apart one piece at a time"),
        Spark("press_company", "helpers join and leave depending on what you do"),
        Spark("press_clock", "one deadline, known from the start"),
    ),
    "habit": (
        Spark("habit_fix", "the reader's part cannot leave a broken thing alone"),
        Spark("habit_quiet", "the reader's part goes quiet when it matters most"),
        Spark("habit_plan", "the reader's part trusts plans more than people"),
        Spark("habit_joke", "the reader's part jokes when things get serious"),
        Spark("habit_alone", "the reader's part hates asking for help"),
        Spark("habit_fair", "the reader's part keeps score of what is fair"),
        Spark("habit_look", "the reader's part gets distracted by small wonders"),
        Spark("habit_boast", "the reader's part says a thing is easy before trying it"),
        Spark("habit_worry", "the reader's part imagines the worst, in great detail"),
        Spark("habit_collect", "the reader's part picks things up and keeps them"),
        Spark("habit_rules", "the reader's part follows rules past the point of sense"),
        Spark("habit_guess", "the reader's part finishes other people's sentences"),
    ),
    "company": (
        Spark("comp_rival", "a rival who is better at this and knows it"),
        Spark("comp_literal", "a helper who does exactly what they are told"),
        Spark("comp_crowd", "a small crowd with loud opinions"),
        Spark("comp_animal", "an animal with a plan of its own"),
        Spark("comp_younger", "somebody younger who notices everything"),
        Spark(
            "comp_retired", "somebody who used to be good at this and will not say so"
        ),
        Spark("comp_official", "somebody whose job is to stop this, and who is kind"),
        Spark("comp_twofaced", "somebody helpful who wants the opposite outcome"),
        Spark("comp_stranger", "a stranger who does not know how anything works here"),
        Spark("comp_pair", "two friends who have stopped speaking to each other"),
        Spark("comp_machine", "a contraption that nearly works"),
        Spark("comp_silent", "somebody who never speaks and is never misunderstood"),
    ),
    "opening": (
        Spark("open_argument", "open in the middle of an argument"),
        Spark("open_error", "open on a mistake the reader's part has just made"),
        Spark("open_job", "open halfway through an ordinary job"),
        Spark("open_delivery", "open on something arriving that nobody ordered"),
        Spark("open_silence", "open on something that has stopped and should not have"),
        Spark("open_dare", "open on being told it cannot be done"),
        Spark("open_blame", "open on the reader's part being blamed for something"),
        Spark("open_wait", "open in a queue, a waiting room or a long wait"),
        Spark("open_chase", "open already running"),
        Spark("open_gift", "open on being given a thing with a condition attached"),
    ),
}


def draw_sparks(seed: str, *, recent: Iterable[str] = ()) -> dict[str, Spark]:
    """Draw one spark per axis, the same way every time for one job.

    Args:
        seed: A stable per-job string.
        recent: Keys of sparks this family's recent books used. They are skipped
            while an axis has any other left.

    Returns:
        dict[str, Spark]: Axis name to spark.
    """
    used = frozenset(recent)
    out: dict[str, Spark] = {}
    for axis, library in SPARK_AXES.items():
        pool = tuple(spark for spark in library if spark.key not in used) or library
        # #ASSUME: data integrity: a keyed digest and not hash(), which Python
        # salts per process: a retried job would otherwise plan a different book.
        # #VERIFY: tests/unit/test_route_map_parts.py::
        # test_draw_sparks_same_seed_draws_the_same_sparks.
        digest = hashlib.blake2b(f"{axis}:{seed}".encode(), digest_size=8).digest()
        out[axis] = pool[int.from_bytes(digest, "big") % len(pool)]
    return out
