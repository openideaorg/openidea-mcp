"""Build the MCP Server, register tools and resource handlers."""
from __future__ import annotations

import asyncio
import json
import re
from typing import Any

from mcp.server import Server
from mcp.types import (
    Resource as MCPResource,
    TextContent,
    Tool,
)

from . import paging
from .client import OpenIdeaClient
from .models import Resource, ResourceType

URI_PREFIX = "openidea://"

SEARCH_PRESETS: dict[str, ResourceType] = {
    "search_papers": ResourceType.paper,
    "search_code": ResourceType.code,
    "search_datasets": ResourceType.dataset,
    "search_models": ResourceType.model,
    "search_hardware": ResourceType.hardware,
    "search_videos": ResourceType.video,
}

CITATION_STYLES = ("markdown", "apa", "bibtex")

# Muse is the primary client for this server; Lab handoffs carry this hint.
SUGGESTED_MODEL = "muse-spark-1.3-contributor"

_PRESET_BLURB: dict[ResourceType, str] = {
    ResourceType.paper: "research papers (e.g. OpenAlex, arXiv)",
    ResourceType.code: "code repositories (e.g. GitHub, GitLab, Software Heritage)",
    ResourceType.dataset: "datasets (e.g. Zenodo, CKAN, Figshare, Kaggle)",
    ResourceType.model: "ML models (e.g. HuggingFace)",
    ResourceType.hardware: "open hardware designs",
    ResourceType.video: "videos (e.g. YouTube)",
}

_USAGE = (
    " Ask for as many results as the task needs: `max_results` goes up to 500"
    " (default 50). In the default `auto` mode the tool pages through results"
    " for you and stops once they stop being relevant (relevance below"
    " `min_relevance`, default 0.35; set 0 to keep everything), so a large"
    " `max_results` is cheap when only a few results match. Use `mode: \"page\"`"
    " with `page` or `cursor` to fetch one page at a time instead. To restrict"
    " providers, pass `sources` (e.g. [\"arxiv\", \"openalex\"]); call"
    " `list_sources` for the names and packs this server offers. Results are"
    " compact (title, url, year, source, relevance, short description, first"
    " authors); pass `detail: \"full\"` for complete records."
)

_SEARCH_PROPERTIES: dict[str, Any] = {
    "query": {"type": "string", "description": "Search query."},
    "max_results": {
        "type": "integer",
        "default": paging.DEFAULT_MAX_RESULTS,
        "minimum": 1,
        "maximum": paging.MAX_RESULTS_CAP,
        "description": "Most results to return (up to 500). Auto mode may return fewer if relevance runs out.",
    },
    "min_relevance": {
        "type": "number",
        "default": paging.DEFAULT_MIN_RELEVANCE,
        "minimum": 0,
        "maximum": 1,
        "description": "Drop results below this 0..1 relevance and stop paging when a whole page falls below it. 0 disables.",
    },
    "mode": {
        "type": "string",
        "enum": ["auto", "page"],
        "default": "auto",
        "description": "auto: page until max_results or results stop being relevant. page: fetch a single page (use page/cursor).",
    },
    "sources": {
        "type": "array",
        "items": {"type": "string"},
        "description": "Only search these providers, e.g. [\"arxiv\", \"github\"]. See list_sources.",
    },
    "page": {"type": "integer", "minimum": 1, "description": "Page number (page mode)."},
    "cursor": {"type": "string", "description": "next_cursor from a previous response (page mode, or to continue)."},
    "detail": {
        "type": "string",
        "enum": ["compact", "full"],
        "default": "compact",
        "description": "compact: key fields only. full: every field the server returns.",
    },
    "limit": {
        "type": "integer",
        "minimum": 1,
        "maximum": paging.MAX_RESULTS_CAP,
        "description": "Deprecated alias for max_results.",
    },
}

_BASE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": _SEARCH_PROPERTIES,
    "required": ["query"],
}

_ALL_SCHEMA: dict[str, Any] = {
    **_BASE_SCHEMA,
    "properties": {
        **_SEARCH_PROPERTIES,
        "types": {
            "type": "array",
            "items": {"type": "string", "enum": [t.value for t in ResourceType]},
            "description": "Only these resource types. Each type is searched in parallel and the results are merged by relevance.",
        },
    },
}

_RESOURCE_REF_SCHEMA = {
    "type": "object",
    "properties": {
        "ref": {
            "type": "string",
            "description": "Resource id (e.g. 'openalex:W2741809807') or openidea:// URI.",
        },
    },
    "required": ["ref"],
}

_CITATION_SCHEMA = {
    "type": "object",
    "properties": {
        **_RESOURCE_REF_SCHEMA["properties"],
        "style": {
            "type": "string",
            "enum": list(CITATION_STYLES),
            "default": "markdown",
            "description": "Citation format for paper/lab-note use.",
        },
    },
    "required": ["ref"],
}

_RESOLVE_SCHEMA = {
    "type": "object",
    "properties": {
        "ref": {
            "type": "string",
            "description": "DOI, arXiv id, OpenAlex id, title, or openidea:// URI to resolve to the canonical paper record.",
        },
        "limit": {"type": "integer", "default": 5, "minimum": 1, "maximum": 20},
    },
    "required": ["ref"],
}

_NEIGHBOURS_SCHEMA = {
    "type": "object",
    "properties": {
        "ref": {
            "type": "string",
            "description": "Seed paper id (e.g. 'openalex:W2741809807') or openidea:// URI.",
        },
        "limit": {"type": "integer", "default": 10, "minimum": 1, "maximum": 50},
        "depth": {
            "type": "integer",
            "default": 1,
            "minimum": 1,
            "maximum": 2,
            "description": "Graph expansion depth. Currently 1-hop is expanded; depth=2 is accepted and noted for forward-compat.",
        },
    },
    "required": ["ref"],
}

_HANDOFF_SCHEMA = {
    "type": "object",
    "properties": {
        "topic": {
            "type": "string",
            "description": "Lab project topic / research question the handoff belongs to.",
        },
        "refs": {
            "type": "array",
            "items": {"type": "string"},
            "description": "Paper ids or openidea:// URIs to include (resolved + cited).",
        },
        "notes": {
            "type": "string",
            "description": "Free-text context from the researcher (hypothesis, constraints, next steps).",
        },
        "style": {
            "type": "string",
            "enum": list(CITATION_STYLES),
            "default": "markdown",
            "description": "Citation format embedded in the handoff bundle.",
        },
    },
    "required": ["topic", "refs"],
}


def clamp_limit(value: object, default: int = 20) -> int:
    """Coerce a limit argument to an int clamped to 1..100.

    JSON-Schema enforcement depends on the client, so harden it here too.
    """
    if value is None:
        return default
    try:
        n = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        raise ValueError(f"`limit` must be an integer 1..100; got {value!r}")
    return max(1, min(100, n))


def parse_page(value: object) -> int | None:
    """Coerce a page argument to a positive int, or None when omitted."""
    if value is None:
        return None
    try:
        n = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        raise ValueError(f"`page` must be a positive integer; got {value!r}")
    if n < 1:
        raise ValueError(f"`page` must be a positive integer; got {value!r}")
    return n


def strip_resource_ref(ref: str) -> str:
    """Accept a bare id ('openalex:W42') or an openidea:// URI; return the id."""
    ref = (ref or "").strip()
    if not ref:
        raise ValueError("`ref` is required (resource id or openidea:// URI).")
    if ref.startswith(URI_PREFIX):
        ref = ref[len(URI_PREFIX):]
    if not ref:
        raise ValueError("`ref` is required (resource id or openidea:// URI).")
    return ref


def _author_list(resource: Resource) -> str:
    authors = resource.authors or []
    if not authors:
        return "n.a."
    if len(authors) <= 3:
        return ", ".join(authors)
    return ", ".join(authors[:3]) + ", et al."


def format_citation(resource: Resource, style: str = "markdown") -> str:
    """Format a Resource as a citation for papers/lab notes (pure function)."""
    if style not in CITATION_STYLES:
        raise ValueError(f"Unknown citation style {style!r}; expected one of {CITATION_STYLES}.")
    authors = _author_list(resource)
    year = str(resource.year) if resource.year is not None else "n.d."
    if style == "apa":
        return f"{authors} ({year}). {resource.title}. {resource.source}. {resource.url}"
    if style == "bibtex":
        key = resource.id.replace(":", "_").replace("/", "_")
        fields = [f"  title={{{resource.title}}}"]
        if resource.authors:
            fields.append(f"  author={{{' and '.join(resource.authors)}}}")
        if resource.year is not None:
            fields.append(f"  year={{{resource.year}}}")
        fields.append(f"  url={{{resource.url}}}")
        fields.append(f"  note={{{resource.id}; via Open Idea ({resource.source})}}")
        return f"@misc{{{key},\n" + ",\n".join(fields) + "\n}"
    # markdown (default): lab-note friendly one-liner
    return f"**{resource.title}** — {authors} ({year}). [{resource.source}]({resource.url})"


def merge_resources(lists: list[list[Resource]]) -> tuple[list[Resource], dict]:
    """Dedupe per-type result lists by id (order-preserving) + merged coverage."""
    seen: set[str] = set()
    merged: list[Resource] = []
    requested: list[str] = []
    received: dict[str, int] = {}
    unique_before = 0
    for sub in lists:
        unique_before += len(sub)
        for r in sub:
            received[r.source] = received.get(r.source, 0) + 1
            if r.source not in requested:
                requested.append(r.source)
            if r.id in seen:
                continue
            seen.add(r.id)
            merged.append(r)
    coverage = {
        "requestedProviders": requested,
        "receivedCounts": received,
        "uniqueBefore": unique_before,
        "uniqueAfter": len(merged),
        "merged": unique_before - len(merged),
    }
    return merged, coverage


def normalize_paper_ref(ref: str) -> str:
    """Strip URI scheme, DOI/arXiv prefixes, and URL wrappers to a bare ref."""
    ref = strip_resource_ref(ref)
    lowered = ref.lower()
    for prefix in ("https://doi.org/", "http://doi.org/", "https://arxiv.org/abs/", "doi:", "arxiv:"):
        if lowered.startswith(prefix):
            ref = ref[len(prefix):]
            lowered = ref.lower()
            break
    return ref.strip()


def candidate_ids_for_ref(ref: str) -> list[str]:
    """Ordered candidate canonical ids to try direct-fetch for a paper ref.

    Pure function so resolution order is unit-testable without HTTP.
    """
    base = normalize_paper_ref(ref)
    cands: list[str] = [base]
    low = base.lower()
    if low.startswith("10.") and "/" in base:
        # DOI shape (10.xxxx/...) — try the doi:-namespaced id as well.
        namespaced = f"doi:{base}"
        if namespaced not in cands:
            cands.append(namespaced)
    if low.startswith("w") and base[1:2].isdigit():
        # Bare OpenAlex id ("W2741809807") — try the namespaced form.
        namespaced = f"openalex:{base}"
        if namespaced not in cands:
            cands.append(namespaced)
    if re.fullmatch(r"\d{4}\.\d{4,5}(v\d+)?", base):
        namespaced = f"arxiv:{base}"
        if namespaced not in cands:
            cands.append(namespaced)
    # De-dupe preserving order.
    seen: set[str] = set()
    out: list[str] = []
    for c in cands:
        if c not in seen:
            seen.add(c)
            out.append(c)
    return out


def seed_search_queries(seed: Resource, max_words: int = 12) -> list[str]:
    """Fallback search queries for graph expansion when seed.meta has no links.

    Pure function: title-first, then first-author + title-head.
    """
    words = seed.title.split()
    title_q = " ".join(words[:max_words])
    queries = [title_q]
    if seed.authors:
        head = " ".join(words[:6])
        author_q = f"{seed.authors[0]} {head}".strip()
        if author_q and author_q not in queries:
            queries.append(author_q)
    return queries


def meta_link_ids(seed: Resource) -> list[str]:
    """Collect neighbour ids from seed.meta link fields (references/cited_by/related)."""
    meta = seed.meta or {}
    ids: list[str] = []
    for key in ("references", "cited_by", "citedBy", "related", "related_ids", "neighbours", "neighbors"):
        val = meta.get(key)
        if isinstance(val, list):
            for item in val:
                if isinstance(item, str) and item.strip():
                    ids.append(item.strip())
                elif isinstance(item, dict):
                    for k in ("id", "ref", "uri"):
                        if isinstance(item.get(k), str) and item[k].strip():
                            ids.append(item[k].strip())
                            break
    # De-dupe preserving order, excluding the seed itself.
    seen: set[str] = set()
    out: list[str] = []
    for i in ids:
        if i == seed.id or i in seen:
            continue
        seen.add(i)
        out.append(i)
    return out


def build_handoff_markdown(
    topic: str,
    entries: list[tuple[Resource, str]],
    notes: str = "",
    missing: list[str] | None = None,
) -> str:
    """Build the Lab-ready markdown bundle (pure function)."""
    missing = missing or []
    lines = [
        f"# Lab handoff: {topic}",
        "",
        f"_Suggested model: {SUGGESTED_MODEL} (Muse)_",
        "",
        "## Papers",
        "",
    ]
    if not entries:
        lines.append("_No papers resolved — add refs and re-run._")
    for r, cite in entries:
        lines.append(f"- {cite}")
        lines.append(f"  - id: `{r.id}` · url: {r.url}")
    lines += ["", "## Notes", "", notes.strip() or "_No notes provided._", ""]
    if missing:
        lines += ["## Unresolved refs", ""]
        lines += [f"- `{m}`" for m in missing]
        lines.append("")
    lines += [
        "## Suggested next steps in Lab",
        "",
        "1. Create (or open) the Lab project for this topic and paste this bundle into the project brief.",
        "2. Ask Muse to expand each paper into problem/method/results/limits.",
        "3. File follow-up `graph_neighbours` expansions as Lab tasks.",
        "",
    ]
    return "\n".join(lines)


async def resolve_paper_ref(client: OpenIdeaClient, ref: str, limit: int = 5) -> dict:
    """Resolve a DOI/arXiv/OpenAlex/title ref to the canonical paper record.

    Strategy: try direct id fetches in candidate order, else fall back to a
    paper-type search and return the top hit plus candidates.
    """
    try:
        limit = int(limit)
    except (TypeError, ValueError):
        raise ValueError(f"`limit` must be an integer 1..20; got {limit!r}")
    limit = max(1, min(20, limit))
    raw = (ref or "").strip()
    if not raw:
        raise ValueError("`ref` is required (DOI, arXiv id, OpenAlex id, title, or openidea:// URI).")
    for cid in candidate_ids_for_ref(raw):
        # get_resource returns None on 404 (miss → try next candidate) and
        # raises on 401/429/5xx so auth/transport failures still surface.
        hit = await client.get_resource(cid)
        if hit is not None:
            return {
                "resolved": hit.model_dump(mode="json", exclude_none=True),
                "method": "direct",
                "candidateIds": [cid],
            }
    # Fallback: free-text paper search; titles/DOIs usually surface the record.
    resp = await client.search(normalize_paper_ref(raw), type=ResourceType.paper, limit=limit)
    if not resp.results:
        raise ValueError(f"No paper found for {raw!r}")
    top, rest = resp.results[0], resp.results[1:]
    return {
        "resolved": top.model_dump(mode="json", exclude_none=True),
        "method": "search",
        "candidateIds": candidate_ids_for_ref(raw),
        "candidates": [r.model_dump(mode="json", exclude_none=True) for r in rest],
    }


async def neighbourhood_for(
    client: OpenIdeaClient, ref: str, limit: int = 10, depth: int = 1
) -> dict:
    """Return the 1-hop graph neighbourhood for a seed paper.

    Prefers explicit links in seed.meta; falls back to title/author search so
    the tool is useful even when the backend ships no graph endpoint yet.
    """
    try:
        limit = int(limit)
    except (TypeError, ValueError):
        raise ValueError(f"`limit` must be an integer 1..50; got {limit!r}")
    limit = max(1, min(50, limit))
    try:
        depth = int(depth)
    except (TypeError, ValueError):
        raise ValueError(f"`depth` must be 1 or 2; got {depth!r}")
    if depth < 1 or depth > 2:
        raise ValueError(f"`depth` must be 1 or 2; got {depth!r}")
    seed_id = strip_resource_ref(ref)
    seed = await client.get_resource(seed_id)
    if seed is None:
        raise ValueError(f"No resource found for {seed_id!r}")
    linked = meta_link_ids(seed)[: limit * 2]
    neighbours: list[Resource] = []
    strategy = "search"
    if linked:
        fetched = await asyncio.gather(*[client.get_resource(i) for i in linked])
        seen: set[str] = {seed.id}
        for r in fetched:
            if r is None or r.id in seen:
                continue
            seen.add(r.id)
            neighbours.append(r)
        strategy = "meta"
    if not neighbours:
        queries = seed_search_queries(seed)
        subs = await asyncio.gather(*[
            client.search(q, type=ResourceType.paper, limit=limit) for q in queries
        ])
        merged, _ = merge_resources([s.results for s in subs])
        neighbours = [r for r in merged if r.id != seed.id][:limit]
    else:
        neighbours = neighbours[:limit]
    payload: dict = {
        "seed": seed.model_dump(mode="json", exclude_none=True),
        "neighbours": [r.model_dump(mode="json", exclude_none=True) for r in neighbours],
        "strategy": strategy,
        "depth": depth,
    }
    if depth == 2:
        payload["note"] = "depth=2 accepted; expansion is currently 1-hop (2-hop fan-out lands with the backend graph endpoint)."
    return payload


async def lab_handoff_bundle(
    client: OpenIdeaClient,
    topic: str,
    refs: list[str],
    notes: str = "",
    style: str = "markdown",
) -> dict:
    """Fetch + cite each ref and assemble the Lab project handoff bundle."""
    topic = (topic or "").strip()
    if not topic:
        raise ValueError("`topic` is required (Lab project topic / research question).")
    if not refs:
        raise ValueError("`refs` must list at least one paper id or openidea:// URI.")
    if style not in CITATION_STYLES:
        raise ValueError(f"Unknown citation style {style!r}; expected one of {CITATION_STYLES}.")
    if notes is None:
        notes = ""
    elif not isinstance(notes, str):
        notes = str(notes)
    for r in refs:
        if not isinstance(r, str) or not r.strip():
            raise ValueError("`refs` must list at least one paper id or openidea:// URI.")
    cleaned = [strip_resource_ref(r) for r in refs]
    # De-dupe preserving order.
    seen: set[str] = set()
    ordered: list[str] = []
    for c in cleaned:
        if c not in seen:
            seen.add(c)
            ordered.append(c)
    fetched = await asyncio.gather(*[client.get_resource(c) for c in ordered])
    entries: list[tuple[Resource, str]] = []
    missing: list[str] = []
    resolved_json: list[dict] = []
    for cid, r in zip(ordered, fetched):
        if r is None:
            missing.append(cid)
            continue
        cite = format_citation(r, style)
        entries.append((r, cite))
        resolved_json.append(r.model_dump(mode="json", exclude_none=True))
    markdown = build_handoff_markdown(topic, entries, notes, missing)
    return {
        "topic": topic,
        "suggestedModel": SUGGESTED_MODEL,
        "markdown": markdown,
        "citations": [c for _, c in entries],
        "resolved": resolved_json,
        "missing": missing,
    }


def _dump_response(response) -> str:
    return json.dumps(response.model_dump(mode="json", exclude_none=True))

_EMPTY_SCHEMA: dict[str, Any] = {"type": "object", "properties": {}}

SOURCES_UNSUPPORTED = (
    "This Open Idea server does not provide /api/v1/sources yet, so the source"
    " list is unavailable. Search still works. You can still pass provider names"
    " in `sources` (e.g. openalex, arxiv, github, huggingface, zenodo); results"
    " are filtered to those providers on this side."
)


def _text(payload: Any) -> list[TextContent]:
    return [TextContent(type="text", text=json.dumps(payload, ensure_ascii=False))]


def _parse_sources(raw: Any) -> list[str] | None:
    if raw is None:
        return None
    items = raw.split(",") if isinstance(raw, str) else list(raw)
    cleaned = [str(s).strip() for s in items if str(s).strip()]
    return cleaned or None


def _search_options(arguments: dict[str, Any]) -> dict[str, Any]:
    raw_max = arguments.get("max_results", arguments.get("limit", paging.DEFAULT_MAX_RESULTS))
    max_results = max(1, min(int(raw_max), paging.MAX_RESULTS_CAP))
    min_relevance = float(arguments.get("min_relevance", paging.DEFAULT_MIN_RELEVANCE))
    min_relevance = max(0.0, min(min_relevance, 1.0))
    mode = arguments.get("mode", "auto")
    if mode not in ("auto", "page"):
        raise ValueError("`mode` must be \"auto\" or \"page\".")
    page = arguments.get("page")
    return {
        "max_results": max_results,
        "min_relevance": min_relevance,
        "mode": mode,
        "sources": _parse_sources(arguments.get("sources")),
        "page": int(page) if page is not None else None,
        "cursor": arguments.get("cursor") or None,
    }


def _detail(arguments: dict[str, Any]) -> str:
    detail = arguments.get("detail", "compact")
    if detail not in ("compact", "full"):
        raise ValueError("`detail` must be \"compact\" or \"full\".")
    return detail


async def run_search(
    client: OpenIdeaClient,
    query: str,
    types: list[ResourceType] | None,
    arguments: dict[str, Any],
) -> dict[str, Any]:
    """Execute a search tool call and build its JSON payload."""
    opts = _search_options(arguments)
    detail = _detail(arguments)

    if types and len(types) > 1:
        if opts["cursor"]:
            raise ValueError("`cursor` belongs to a single type; pass one type with it.")
        merged, by_type = await paging.collect_many(client, query, types, **opts)
        trimmed = len(merged) > opts["max_results"]
        merged = merged[: opts["max_results"]]
        return {
            "query": query,
            "total_returned": len(merged),
            "stopped_because": paging.STOP_MAX_RESULTS if trimmed else "per_type",
            "results": [paging.render(s, detail) for s in merged],
            "next_cursor": None,
            "by_type": by_type,
        }

    got = await paging.collect(client, query, type=types[0] if types else None, **opts)
    payload: dict[str, Any] = {
        "query": query,
        "total_returned": len(got.results),
        "stopped_because": got.stopped_because,
        "results": [paging.render(s, detail) for s in got.results],
        "next_cursor": got.next_cursor,
    }
    if got.total_available is not None:
        payload["total_available"] = got.total_available
    return payload


def build_server(client: OpenIdeaClient) -> Server:
    """Build an MCP Server bound to `client`. Caller owns lifecycle."""
    server: Server = Server("openidea-search")

    @server.list_tools()
    async def _list_tools() -> list[Tool]:
        tools: list[Tool] = []
        for name, rtype in SEARCH_PRESETS.items():
            tools.append(Tool(
                name=name,
                description=f"Search Open Idea for {_PRESET_BLURB[rtype]}." + _USAGE,
                inputSchema=_BASE_SCHEMA,
            ))
        tools.append(Tool(
            name="search_all",
            description=(
                "Search Open Idea across every resource type (papers, code, datasets,"
                " models, hardware, videos). Pass `types` to search several types at"
                " once; they run in parallel and merge by relevance." + _USAGE
            ),
            inputSchema=_ALL_SCHEMA,
        ))
        tools.append(Tool(
            name="list_sources",
            description=(
                "List the providers (sources) this Open Idea server can search, with"
                " the resource types each covers and whether your plan unlocks it,"
                " plus named packs of sources. Use the names in the search tools'"
                " `sources` argument."
            ),
            inputSchema=_EMPTY_SCHEMA,
        ))
        tools.append(Tool(
            name="get_resource",
            description="Fetch the canonical record for one id (e.g. 'openalex:W2741809807') or openidea:// URI. Use after search to inspect a paper/dataset/code record in full.",
            inputSchema=_RESOURCE_REF_SCHEMA,
        ))
        tools.append(Tool(
            name="format_citation",
            description="Fetch a record and format it as a citation (markdown, apa, bibtex) for papers and lab notes.",
            inputSchema=_CITATION_SCHEMA,
        ))
        tools.append(Tool(
            name="resolve_paper",
            description="Resolve a DOI, arXiv id, OpenAlex id, paper title, or openidea:// URI to the canonical paper record (direct fetch, then paper-search fallback).",
            inputSchema=_RESOLVE_SCHEMA,
        ))
        tools.append(Tool(
            name="graph_neighbours",
            description="Return the 1-hop graph neighbourhood for a seed paper (explicit meta links when present, else title/author search expansion).",
            inputSchema=_NEIGHBOURS_SCHEMA,
        ))
        tools.append(Tool(
            name="lab_handoff",
            description="Assemble a Lab project handoff bundle: resolve refs, format citations, and render markdown with a Muse model hint.",
            inputSchema=_HANDOFF_SCHEMA,
        ))
        return tools

    @server.call_tool()
    async def _call_tool(name: str, arguments: dict) -> list[TextContent]:
        arguments = arguments or {}
        if name == "list_sources":
            listing = await client.list_sources()
            if listing is None:
                return _text({"supported": False, "message": SOURCES_UNSUPPORTED})
            return _text({"supported": True, **listing.model_dump(mode="json", exclude_none=True)})

        if name == "get_resource":
            resource_id = strip_resource_ref(arguments.get("ref", ""))
            resource = await client.get_resource(resource_id)
            if resource is None:
                raise ValueError(f"No resource found for {resource_id!r}")
            return [
                TextContent(
                    type="text",
                    text=resource.model_dump_json(exclude_none=True),
                )
            ]

        if name == "format_citation":
            resource_id = strip_resource_ref(arguments.get("ref", ""))
            style = arguments.get("style", "markdown")
            resource = await client.get_resource(resource_id)
            if resource is None:
                raise ValueError(f"No resource found for {resource_id!r}")
            return [TextContent(type="text", text=format_citation(resource, style))]

        if name == "resolve_paper":
            raw = (arguments.get("ref", "") or "").strip()
            if not raw:
                raise ValueError("`ref` is required.")
            limit = clamp_limit(arguments.get("limit", 5), default=5)
            limit = max(1, min(20, limit))
            payload = await resolve_paper_ref(client, raw, limit=limit)
            return [TextContent(type="text", text=json.dumps(payload))]

        if name == "graph_neighbours":
            raw = (arguments.get("ref", "") or "").strip()
            if not raw:
                raise ValueError("`ref` is required.")
            limit = clamp_limit(arguments.get("limit", 10), default=10)
            limit = max(1, min(50, limit))
            try:
                depth = int(arguments.get("depth", 1))
            except (TypeError, ValueError):
                raise ValueError(f"`depth` must be 1 or 2; got {arguments.get('depth')!r}")
            payload = await neighbourhood_for(client, raw, limit=limit, depth=depth)
            return [TextContent(type="text", text=json.dumps(payload))]

        if name == "lab_handoff":
            topic = (arguments.get("topic", "") or "").strip()
            refs = arguments.get("refs", [])
            notes = arguments.get("notes", "") or ""
            style = arguments.get("style", "markdown")
            if not topic:
                raise ValueError("`topic` is required.")
            if not refs or not isinstance(refs, list):
                raise ValueError("`refs` must list at least one paper id or openidea:// URI.")
            payload = await lab_handoff_bundle(client, topic, refs, notes=notes, style=style)
            return [TextContent(type="text", text=json.dumps(payload))]

        if name not in SEARCH_PRESETS and name != "search_all":
            raise ValueError(f"Unknown tool: {name}")
        query = arguments.get("query", "")
        if not query:
            raise ValueError("`query` is required.")

        if name in SEARCH_PRESETS:
            types: list[ResourceType] | None = [SEARCH_PRESETS[name]]
        else:
            types = []
            for t in arguments.get("types") or []:
                try:
                    rtype = ResourceType(t)
                except ValueError:
                    continue
                if rtype not in types:
                    types.append(rtype)
        return _text(await run_search(client, query, types or None, arguments))

    @server.list_resources()
    async def _list_resources() -> list[MCPResource]:
        # Resources are addressable but not enumerable.
        return []

    @server.read_resource()
    async def _read_resource(uri: str) -> str:
        uri = str(uri)
        if not uri.startswith(URI_PREFIX):
            raise ValueError(f"URI must start with {URI_PREFIX!r}; got {uri!r}")
        resource_id = uri[len(URI_PREFIX):]
        resource = await client.get_resource(resource_id)
        if resource is None:
            raise ValueError(f"No resource found for {uri}")
        return resource.model_dump_json(exclude_none=True)

    return server
