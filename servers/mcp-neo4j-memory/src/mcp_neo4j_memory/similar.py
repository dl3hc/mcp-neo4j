"""Which entities, or which of their observations, are similar to those of others. Reads the vectors of the search by
meaning, nothing is computed by the model and nothing is written."""

import asyncio
import json
import logging
from typing import Any, Dict, List, Literal, Tuple

from neo4j import RoutingControl
from neo4j.exceptions import Neo4jError
from pydantic import Field

from fastmcp.exceptions import ToolError
from fastmcp.server import FastMCP
from fastmcp.tools.tool import ToolResult
from mcp.types import TextContent, ToolAnnotations

from .embeddings import SemanticIndex
from .neo4j_memory import truncate_observation
from .usage_log import step

logger = logging.getLogger("mcp_neo4j_memory")

Level = Literal["entities", "observations"]
Key = Tuple[str, str]       # name of the entity, text of the observation

DEFAULT_MIN_SCORE = 0.3


def compare(vectors: Dict[Key, List[float]], names: List[str], level: Level, limit: int,
            min_score: float) -> Dict[str, List[Dict[str, Any]]]:
    """Per name its most similar entities, or pairs of observations with other entities, the best first.

    All texts of a memory resemble each other to some degree. Without what they have in common (their mean), unrelated
    ones are around 0. An entity is the mean of its observations.
    """
    import numpy as np

    def unit(x):
        return x / np.maximum(np.linalg.norm(x, axis=1, keepdims=True), 1e-9)

    result: Dict[str, List[Dict[str, Any]]] = {name: [] for name in names}
    keys = sorted(vectors)
    if not keys:
        return result
    matrix = np.array([vectors[key] for key in keys], dtype=np.float32)
    matrix = unit(matrix - matrix.mean(axis=0))
    owners = sorted({owner for owner, _ in keys})
    position = {owner: i for i, owner in enumerate(owners)}
    owner_of = np.array([position[owner] for owner, _ in keys])
    rows_of: Dict[str, List[int]] = {}
    for row, (owner, _) in enumerate(keys):
        rows_of.setdefault(owner, []).append(row)
    if level == "entities":
        matrix = unit(np.stack([matrix[rows_of[owner]].mean(axis=0) for owner in owners]))
        owner_of, rows_of = np.arange(len(owners)), {owner: [i] for owner, i in position.items()}

    for name in result:
        if name not in rows_of:
            continue
        mine = rows_of[name]
        scores = matrix[mine] @ matrix.T
        scores[:, owner_of == position[name]] = -np.inf
        flat = scores.ravel()
        for i in np.argsort(-flat, kind="stable")[:limit]:
            if flat[i] < min_score:
                break
            row, other = divmod(int(i), scores.shape[1])
            hit: Dict[str, Any] = {"name": owners[owner_of[other]], "score": round(float(flat[i]), 3)}
            if level == "observations":
                hit = {"observation": keys[mine[row]][1], "name": hit["name"], "similarObservation": keys[other][1],
                       "score": hit["score"]}
            result[name].append(hit)
    return result


async def find(semantic: SemanticIndex, names: List[str], level: Level, limit: int, min_score: float,
               max_observation_chars: int) -> Dict[str, Any]:
    with step("load vectors"):
        vectors = await semantic.current_vectors()
    with step("compare"):
        found = await asyncio.to_thread(compare, vectors, names, level, limit, min_score)
    with step("relations"):
        related = await semantic.driver.execute_query(
            "MATCH (a:Memory)--(b:Memory) WHERE a.name IN $names RETURN DISTINCT a.name AS a, b.name AS b",
            {"names": names}, routing_control=RoutingControl.READ)
    connected = {(r["a"], r["b"]) for r in related.records}
    for name, hits in found.items():
        for hit in hits:
            hit["connected"] = (name, hit["name"]) in connected
            for key in ("observation", "similarObservation"):
                if key in hit:
                    hit[key] = truncate_observation(hit[key], max_observation_chars)
    known = {owner for owner, _ in vectors}
    return {"results": [{"name": name, "similar": hits} for name, hits in found.items() if name in known],
            "missing": [name for name in found if name not in known]}


def register_similar_tool(mcp: FastMCP, semantic: SemanticIndex, namespace_prefix: str) -> None:
    """Register find_similar on the given FastMCP server. Only for servers with embeddings."""

    @mcp.tool(
        name=namespace_prefix + "find_similar",
        annotations=ToolAnnotations(title="Find Similar", readOnlyHint=True,
                                    destructiveHint=False, idempotentHint=True, openWorldHint=True))
    async def find_similar(
        names: list[str] = Field(..., description="Exact entity names to find similar ones for"),
        level: Level = Field(default="entities", description="'entities' compares whole entities, 'observations' single texts with those of other entities"),
        limit: int = Field(default=5, ge=1, le=50, description="Maximum number of hits per name"),
        min_score: float = Field(default=DEFAULT_MIN_SCORE, ge=-1, le=1, description="Leave out hits below this similarity"),
        max_observation_chars: int = Field(default=300, ge=0, le=10000, description="Truncate each observation to this many characters (0 = full text)"),
    ) -> ToolResult:
        """Entities that are about something similar to the given ones, by meaning, whatever their words or language.

        Use it to find candidates for a missing relation, a duplicate, or (level 'observations') a text that repeats
        or contradicts another. Unrelated entities score around 0, the same topic from about 0.4, and two entities
        about the same thing mostly above 0.65. A high score is only a hint: read both before you relate or merge them.
        connected tells whether the two already have a direct relation. missing lists names that do not exist or have
        no vectors yet (they follow a few seconds after a write).
        """
        logger.info(f"MCP tool: find_similar ({len(names)} names, {level})")
        try:
            result = await find(semantic, names, level, limit, min_score, max_observation_chars)
        except Neo4jError as e:
            logger.error(f"Neo4j error in find_similar: {e}")
            raise ToolError(f"Neo4j error in find_similar: {e}")
        except Exception as e:
            logger.error(f"Error in find_similar: {e}")
            raise ToolError(f"Error in find_similar: {e}")
        return ToolResult(content=[TextContent(type="text", text=json.dumps(result, ensure_ascii=False))],
                          structured_content=result)
