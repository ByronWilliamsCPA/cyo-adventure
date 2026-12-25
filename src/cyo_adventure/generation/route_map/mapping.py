"""Reduce a catalog skeleton to a bare route map: positions and consequences.

A skeleton carries two different things in one file. One is a graph: which page
leads where, how long each page is, which options close off which endings. The
other is a story: beats, slot tables, option labels, ending titles. The graph is
what makes a branching book work and is safe to reuse; the story is what makes
two books from the same skeleton read as one book in two costumes.

This module keeps the first and drops the second. Page ids are renumbered
(``P01`` onward, in reading order), because the catalog's own node ids name
events (``n_cave_mouth``) and would hand the old story to the new author.

The map is pure data computed from the graph. It makes no provider call and
reads no file.
"""

from __future__ import annotations

from collections import Counter, deque
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal, cast

import networkx as nx

from cyo_adventure.core.exceptions import ValidationError
from cyo_adventure.generation.skeleton import commissioned_words_by_node

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

__all__ = [
    "EndingSlot",
    "OptionImpact",
    "RouteMap",
    "RouteOption",
    "RoutePage",
    "build_route_map",
    "route_map_blocker",
]

PageKind = Literal["start", "decision", "passage", "ending"]


@dataclass(frozen=True, slots=True)
class OptionImpact:
    """What taking one option does to the rest of the read.

    Attributes:
        endings_still_possible (Mapping[str, int]): Reachable endings counted by
            valence.
        closes_off (Mapping[str, int]): Endings this option puts out of reach,
            counted by valence. Empty when it costs nothing.
        rejoins_at (str | None): The first page every sibling option can also
            reach, or None when the option never meets them again.
        pages_before_rejoin (int | None): How many steps the option stays on its
            own before that page.
        fewest_pages_to_an_ending (int): The shortest remaining read.
    """

    endings_still_possible: Mapping[str, int]
    closes_off: Mapping[str, int]
    rejoins_at: str | None
    pages_before_rejoin: int | None
    fewest_pages_to_an_ending: int


@dataclass(frozen=True, slots=True)
class RouteOption:
    """One way onward from a page.

    Attributes:
        to (str): The page this option leads to.
        impact (OptionImpact | None): What it changes, or None when the page
            offers no choice.
    """

    to: str
    impact: OptionImpact | None = None


@dataclass(frozen=True, slots=True)
class EndingSlot:
    """What sort of ending an ending page must be.

    Attributes:
        kind (str): The ending kind (``success``, ``setback``, ...).
        valence (str): ``positive``, ``neutral`` or ``negative``.
    """

    kind: str
    valence: str


@dataclass(frozen=True, slots=True)
class RoutePage:
    """One position on the map.

    Attributes:
        page_id (str): The opaque id (``P01``).
        kind (PageKind): What sort of position this is.
        words (int): The commissioned length.
        arrive_from (tuple[str, ...]): Pages that lead here, one entry per
            option, as ``P02.1``.
        options (tuple[RouteOption, ...]): Ways onward, in catalog order.
        ending (EndingSlot | None): The ending this page must be, if any.
        revisitable (bool): Whether a reader can come back to this page.
    """

    page_id: str
    kind: PageKind
    words: int
    arrive_from: tuple[str, ...]
    options: tuple[RouteOption, ...]
    ending: EndingSlot | None
    revisitable: bool


@dataclass(frozen=True, slots=True)
class RouteMap:
    """A skeleton with its story removed.

    Attributes:
        pages (tuple[RoutePage, ...]): Every page, in reading order; the first is
            the start.
        predecessors (Mapping[str, frozenset[str]]): Page to the pages leading
            straight to it.
    """

    pages: tuple[RoutePage, ...]
    predecessors: Mapping[str, frozenset[str]]

    @property
    def page_ids(self) -> tuple[str, ...]:
        """Every page id, in reading order."""
        return tuple(page.page_id for page in self.pages)

    @property
    def total_words(self) -> int:
        """The commissioned length of the whole book."""
        return sum(page.words for page in self.pages)

    def page(self, page_id: str) -> RoutePage:
        """Return one page by id.

        Args:
            page_id: The opaque page id.

        Returns:
            RoutePage: The page.

        Raises:
            ValidationError: If the map holds no such page.
        """
        for page in self.pages:
            if page.page_id == page_id:
                return page
        msg = "no such page on this route map"
        raise ValidationError(msg, field="page_id")

    def after(self, page_id: str) -> frozenset[str]:
        """Return every page a reader can still come to from a page.

        Args:
            page_id: The page to start from.

        Returns:
            frozenset[str]: Page ids. The page itself is among them only when it
            sits on a loop.
        """
        onward = {
            page.page_id: tuple(option.to for option in page.options)
            for page in self.pages
        }
        seen: set[str] = set()
        queue = deque(onward.get(page_id, ()))
        while queue:
            current = queue.popleft()
            if current not in seen:
                seen.add(current)
                queue.extend(onward[current])
        return frozenset(seen)

    def to_payload(self) -> list[dict[str, object]]:
        """Render the map for a planning prompt.

        Returns:
            list[dict[str, object]]: One plain mapping per page. Keys that carry
            nothing are left out, because a map of a hundred pages is read by a
            model that is billed for every one of them.
        """
        return [_page_payload(page) for page in self.pages]


def _page_payload(page: RoutePage) -> dict[str, object]:
    """Render one page of the map.

    Args:
        page: The page to render.

    Returns:
        dict[str, object]: The page as plain JSON-ready data.
    """
    out: dict[str, object] = {
        "id": page.page_id,
        "type": page.kind,
        "words": page.words,
        "arrive_from": list(page.arrive_from),
    }
    if page.revisitable:
        out["reader_can_return"] = True
    if page.ending is not None:
        out["ending"] = {"kind": page.ending.kind, "valence": page.ending.valence}
        return out
    options: list[dict[str, object]] = []
    for option in page.options:
        entry: dict[str, object] = {"to": option.to}
        impact = option.impact
        if impact is not None:
            entry["endings_still_possible"] = dict(impact.endings_still_possible)
            if impact.closes_off:
                entry["closes_off"] = dict(impact.closes_off)
            entry["rejoins_other_options_at"] = impact.rejoins_at or "never"
            if impact.pages_before_rejoin is not None:
                entry["pages_before_rejoin"] = impact.pages_before_rejoin
            entry["fewest_pages_to_an_ending"] = impact.fewest_pages_to_an_ending
        options.append(entry)
    out["options"] = options
    return out


def _nodes(skeleton: Mapping[str, object]) -> dict[str, dict[str, object]]:
    """Index a skeleton's nodes by id, in file order.

    Args:
        skeleton: The decoded skeleton document.

    Returns:
        dict[str, dict[str, object]]: Node id to node.
    """
    raw = skeleton.get("nodes")
    if not isinstance(raw, list):
        return {}
    out: dict[str, dict[str, object]] = {}
    for node in cast("list[object]", raw):
        if isinstance(node, dict):
            mapping = cast("dict[str, object]", node)
            node_id = mapping.get("id")
            if isinstance(node_id, str):
                out[node_id] = mapping
    return out


def _choices(node: Mapping[str, object]) -> list[dict[str, object]]:
    """Return a node's choices as mappings, or an empty list.

    Args:
        node: The node to read.

    Returns:
        list[dict[str, object]]: The node's choices.
    """
    raw = node.get("choices")
    if not isinstance(raw, list):
        return []
    return [
        cast("dict[str, object]", item)
        for item in cast("list[object]", raw)
        if isinstance(item, dict)
    ]


def _targets(node: Mapping[str, object]) -> list[str]:
    """Return a node's onward targets in choice order.

    Args:
        node: The node to read.

    Returns:
        list[str]: Target node ids.
    """
    return [str(choice["target"]) for choice in _choices(node) if "target" in choice]


def route_map_blocker(skeleton: Mapping[str, object], *, max_pages: int) -> str | None:
    """Say why a skeleton cannot be used as a route map, or None when it can.

    Args:
        skeleton: The decoded skeleton document.
        max_pages: The most pages a route-map book may have.

    Returns:
        str | None: A short reason fit to show an admin, or None.
    """
    nodes = _nodes(skeleton)
    if not nodes:
        return "it has no pages"
    if len(nodes) > max_pages:
        return f"it has {len(nodes)} pages and the limit is {max_pages}"
    # A variable is a mechanic with a story meaning ("you have the lantern").
    # Stripping the story leaves a rule nobody can explain to a reader, and
    # keeping it would carry the old story over in the one place it still binds.
    has_state = bool(skeleton.get("variables")) or any(
        node.get("on_enter")
        or any(c.get("condition") or c.get("effects") for c in _choices(node))
        for node in nodes.values()
    )
    if has_state:
        return "it tracks story state, which carries meaning from its original story"
    raw = skeleton.get("metadata")
    metadata = cast("dict[str, object]", raw) if isinstance(raw, dict) else {}
    if metadata.get("production_eligible") is False:
        return "it is a test layout and no book made from it could be published"
    if metadata.get("series"):
        return "it is one book of a fixed series"
    return None


def _reading_order(nodes: Mapping[str, dict[str, object]], start: str) -> list[str]:
    """Order nodes breadth-first from the start, so ids rise as a reader goes.

    Args:
        nodes: Node id to node.
        start: The start node's id.

    Returns:
        list[str]: Reachable node ids.
    """
    order: list[str] = []
    seen = {start}
    queue = deque([start])
    while queue:
        current = queue.popleft()
        order.append(current)
        for target in _targets(nodes[current]):
            if target in nodes and target not in seen:
                seen.add(target)
                queue.append(target)
    return order


@dataclass(frozen=True, slots=True)
class _GraphFacts:
    """Everything the impact of an option is computed from.

    Attributes:
        ids (Mapping[str, str]): Node id to opaque page id.
        distance (Mapping[str, Mapping[str, int]]): Node to every node it can
            reach, with the fewest steps to get there. Includes itself at 0.
        valence (Mapping[str, str]): Ending node to its valence.
    """

    ids: Mapping[str, str]
    distance: Mapping[str, Mapping[str, int]]
    valence: Mapping[str, str]

    def endings_from(self, node_id: str) -> frozenset[str]:
        """Return the endings reachable from a node.

        Args:
            node_id: The node to start at.

        Returns:
            frozenset[str]: Ending node ids.
        """
        return frozenset(n for n in self.distance[node_id] if n in self.valence)

    def count(self, endings: frozenset[str]) -> dict[str, int]:
        """Count endings by valence, in a stable order.

        Args:
            endings: The endings to count.

        Returns:
            dict[str, int]: Valence to how many.
        """
        return dict(sorted(Counter(self.valence[e] for e in endings).items()))


def _impact(
    graph: _GraphFacts, source: str, targets: Sequence[str], index: int
) -> OptionImpact:
    """Work out what one option of a decision changes.

    Args:
        graph: The computed graph facts.
        source: The decision node.
        targets: Every option's target, in order.
        index: Which option to describe.

    Returns:
        OptionImpact: The option's consequences.
    """
    target = targets[index]
    here = graph.distance[target]
    reachable = graph.endings_from(target)
    others = [t for i, t in enumerate(targets) if i != index and t != target]
    rejoins: str | None = None
    steps: int | None = None
    if others:
        common = set(here)
        for other in others:
            common &= set(graph.distance[other])
        if common:
            meeting = min(common, key=lambda n: (here[n], graph.ids[n]))
            rejoins, steps = graph.ids[meeting], here[meeting]
    return OptionImpact(
        endings_still_possible=graph.count(reachable),
        closes_off=graph.count(graph.endings_from(source) - reachable),
        rejoins_at=rejoins,
        pages_before_rejoin=steps,
        fewest_pages_to_an_ending=min(here[e] for e in reachable) + 1,
    )


def _ending_slot(node: Mapping[str, object]) -> EndingSlot | None:
    """Read an ending node's fixed kind and valence.

    Args:
        node: The node to read.

    Returns:
        EndingSlot | None: The slot, or None for a page that is not an ending.
    """
    raw = node.get("ending")
    if node.get("is_ending") is not True or not isinstance(raw, dict):
        return None
    ending = cast("dict[str, object]", raw)
    return EndingSlot(
        kind=str(ending.get("kind", "")), valence=str(ending.get("valence", ""))
    )


def _checked_graph(
    nodes: Mapping[str, dict[str, object]], start: str
) -> tuple[nx.DiGraph[str], list[str]]:
    """Build the page graph and refuse one a reader could get lost in.

    Args:
        nodes: Node id to node.
        start: The start node's id.

    Returns:
        tuple[nx.DiGraph[str], list[str]]: The graph, and its nodes in reading
        order.

    Raises:
        ValidationError: If an option leads nowhere or a page cannot be reached.
    """
    graph: nx.DiGraph[str] = nx.DiGraph()
    graph.add_nodes_from(nodes)
    for node_id, node in nodes.items():
        for target in _targets(node):
            if target not in nodes:
                msg = "skeleton has an option leading to a page that does not exist"
                raise ValidationError(msg, field="nodes")
            graph.add_edge(node_id, target)
    order = _reading_order(nodes, start)
    if len(order) != len(nodes):
        msg = "skeleton has pages no reader can reach"
        raise ValidationError(msg, field="nodes")
    return graph, order


def _looping_nodes(graph: nx.DiGraph[str]) -> frozenset[str]:
    """Find the pages a reader can come back to.

    Args:
        graph: The page graph.

    Returns:
        frozenset[str]: Node ids on at least one loop.
    """
    return frozenset(
        node_id
        for component in nx.strongly_connected_components(graph)
        for node_id in component
        if len(component) > 1 or graph.has_edge(node_id, node_id)
    )


def _page_kind(ending: EndingSlot | None, options: int, *, is_start: bool) -> PageKind:
    """Name what sort of position a page is.

    Args:
        ending: The page's ending slot, if it is one.
        options: How many ways lead onward.
        is_start: Whether the book opens here.

    Returns:
        PageKind: The kind.
    """
    if ending is not None:
        return "ending"
    if is_start:
        return "start"
    return "decision" if options > 1 else "passage"


def build_route_map(skeleton: Mapping[str, object]) -> RouteMap:
    """Reduce a skeleton to positions, routes, and what each option costs.

    No story text survives: not a body, a label, a title, a beat, or a node id.

    Args:
        skeleton: A decoded skeleton that :func:`route_map_blocker` accepts.

    Returns:
        RouteMap: The bare map.

    Raises:
        ValidationError: If the graph is not one a reader can always finish: a
            missing start, a target that does not exist, a page nothing leads
            to, or a page no ending can be reached from. Catalog admission
            already rules these out, so meeting one means the file was edited
            around the gate.
    """
    nodes = _nodes(skeleton)
    start = skeleton.get("start_node")
    if not isinstance(start, str) or start not in nodes:
        msg = "skeleton has no usable start page"
        raise ValidationError(msg, field="start_node")
    graph, order = _checked_graph(nodes, start)
    width = max(2, len(str(len(order))))
    ids = {node_id: f"P{i:0{width}d}" for i, node_id in enumerate(order, start=1)}
    endings = {n: slot for n in order if (slot := _ending_slot(nodes[n])) is not None}
    facts = _GraphFacts(
        ids=ids,
        distance={
            n: cast(
                "dict[str, int]", dict(nx.single_source_shortest_path_length(graph, n))
            )
            for n in order
        },
        valence={n: slot.valence for n, slot in endings.items()},
    )
    if any(not facts.endings_from(n) for n in order):
        msg = "skeleton has a page no ending can be reached from"
        raise ValidationError(msg, field="nodes")

    looping = _looping_nodes(graph)
    targets = {n: _targets(nodes[n]) for n in order}
    arrivals: dict[str, list[str]] = {n: [] for n in order}
    for node_id in order:
        for position, target in enumerate(targets[node_id], start=1):
            arrivals[target].append(f"{ids[node_id]}.{position}")
    words = commissioned_words_by_node(dict(skeleton))
    pages = tuple(
        RoutePage(
            page_id=ids[n],
            kind=_page_kind(endings.get(n), len(targets[n]), is_start=n == start),
            words=words.get(n, 0),
            arrive_from=tuple(arrivals[n]),
            options=tuple(
                RouteOption(
                    to=ids[target],
                    impact=(
                        _impact(facts, n, targets[n], i)
                        if len(targets[n]) > 1
                        else None
                    ),
                )
                for i, target in enumerate(targets[n])
            ),
            ending=endings.get(n),
            revisitable=n in looping,
        )
        for n in order
    )
    return RouteMap(
        pages=pages,
        predecessors={
            page.page_id: frozenset(a.split(".")[0] for a in page.arrive_from)
            for page in pages
        },
    )
