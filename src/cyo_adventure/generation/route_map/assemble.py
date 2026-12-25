"""Turn a map, a plan and written pages into a Storybook document.

Page ids become node ids. The catalog's own node ids name events from the
original story, so carrying them over would leave that story's outline inside
every book built on its map.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, cast

from cyo_adventure.storybook.models import SCHEMA_VERSION

if TYPE_CHECKING:
    from collections.abc import Mapping

    from cyo_adventure.generation.route_map.checks import WrittenPage
    from cyo_adventure.generation.route_map.mapping import RouteMap, RoutePage
    from cyo_adventure.generation.route_map.plan import StoryPlan

__all__ = ["assemble_story", "commissioned_document"]

# The metadata a map may keep: facts about its size and shape, never its story.
_KEPT_METADATA = (
    "age_band",
    "reading_level",
    "tier",
    "estimated_minutes",
    "ending_count",
    "topology",
    "length",
    "narrative_style",
    "production_eligible",
)
_DRAFT_ID = "s_route_map"


def _kept_metadata(skeleton: Mapping[str, object]) -> dict[str, object]:
    """Copy the parts of a skeleton's metadata that describe the map alone.

    Args:
        skeleton: The decoded skeleton.

    Returns:
        dict[str, object]: The kept metadata.
    """
    raw = skeleton.get("metadata")
    metadata = cast("dict[str, object]", raw) if isinstance(raw, dict) else {}
    return {key: metadata[key] for key in _KEPT_METADATA if key in metadata}


def _node(
    page: RoutePage, body: str, labels: tuple[str, ...], ending_title: str
) -> dict[str, object]:
    """Build one node.

    Args:
        page: The map position.
        body: The page's text.
        labels: Option labels in map order.
        ending_title: The ending's title; unused on other pages.

    Returns:
        dict[str, object]: The node, in the Storybook schema.
    """
    node: dict[str, object] = {
        "id": page.page_id,
        "body": body,
        "is_ending": page.ending is not None,
    }
    if page.ending is not None:
        node["choices"] = []
        node["ending"] = {
            "id": f"{page.page_id}_end",
            "kind": page.ending.kind,
            "valence": page.ending.valence,
            "title": ending_title,
        }
        return node
    node["choices"] = [
        {"id": f"{page.page_id}_{n}", "label": label, "target": option.to}
        for n, (option, label) in enumerate(
            zip(page.options, labels, strict=True), start=1
        )
    ]
    return node


def commissioned_document(
    route_map: RouteMap, skeleton: Mapping[str, object]
) -> dict[str, object]:
    """Build the bare document whose bodies say only how long each page should be.

    It exists so the pipeline's existing length measurement works on a route-map
    book unchanged: it carries the map's page ids and the catalog's commissioned
    word counts, and no story text.

    Args:
        route_map: The map.
        skeleton: The skeleton the map came from.

    Returns:
        dict[str, object]: A skeleton-shaped document.
    """
    return {
        "schema_version": SCHEMA_VERSION,
        "id": _DRAFT_ID,
        "version": 1,
        "title": "Route map",
        "metadata": {**_kept_metadata(skeleton), "narrative_person": "second"},
        "variables": [],
        "start_node": route_map.pages[0].page_id,
        "nodes": [
            _node(
                page,
                f"<<FILL role={page.kind} words={page.words} beats=''>>",
                tuple(f"Option {n}" for n, _ in enumerate(page.options, start=1)),
                f"Ending {page.page_id}",
            )
            for page in route_map.pages
        ],
    }


def assemble_story(
    route_map: RouteMap,
    skeleton: Mapping[str, object],
    plan: StoryPlan,
    pages: Mapping[str, WrittenPage],
) -> dict[str, object]:
    """Assemble the finished book.

    Connections, ending kinds and size come from the map; every word a reader
    sees comes from the plan or the written pages.

    Args:
        route_map: The map.
        skeleton: The skeleton the map came from, for its size and shape only.
        plan: The story plan.
        pages: Page id to finished text. Must cover the whole map.

    Returns:
        dict[str, object]: The book as a Storybook document.
    """
    document = commissioned_document(route_map, skeleton)
    metadata = cast("dict[str, object]", document["metadata"])
    metadata["themes"] = list(plan.themes)
    metadata["content_flags"] = plan.content_flags.model_dump(mode="json")
    document["title"] = plan.title
    document["nodes"] = [
        _node(
            page,
            pages[page.page_id].body,
            pages[page.page_id].options,
            plan.pages[page.page_id].ending_title or plan.title,
        )
        for page in route_map.pages
    ]
    return document
