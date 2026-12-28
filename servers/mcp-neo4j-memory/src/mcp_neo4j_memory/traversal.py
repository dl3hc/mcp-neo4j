import json
import logging
import re
from typing import Any, Dict, List, Literal, Optional

from neo4j import AsyncDriver, RoutingControl
from neo4j.exceptions import Neo4jError
from pydantic import Field

from fastmcp.server import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.tools.tool import ToolResult
from mcp.types import TextContent, ToolAnnotations

from .neo4j_memory import stored_origin, truncate_observation

logger = logging.getLogger('mcp_neo4j_memory')
logger.setLevel(logging.INFO)

MAX_NEIGHBOR_DEPTH = 4
DEFAULT_NEIGHBOR_DEPTH = 2
MAX_PATH_DEPTH = 25
DEFAULT_PATH_DEPTH = 10
NEIGHBOR_NODE_LIMIT = 200
DEFAULT_OBSERVATION_CHARS = 300

Direction = Literal["any", "outgoing", "incoming"]

_SAFE_IDENTIFIER = re.compile(r'^[A-Za-z_][A-Za-z0-9_]*$')


def clamp_depth(depth: Optional[int], maximum: int, default: int) -> int:
    if depth is None:
        depth = default
    return max(1, min(int(depth), maximum))


def _validate_relation_types(edge_types: Optional[List[str]]) -> List[str]:
    """Reject anything that is not an identifier as Relation.relationType enforces it.

    edge_types comes straight from tool input, and relationship types cannot be
    parameterized in a Cypher pattern, so this is the injection guard. It raises instead
    of dropping bad entries: a dropped filter silently widens the search to all types.
    """
    invalid = [t for t in edge_types or [] if not _SAFE_IDENTIFIER.fullmatch(t)]
    if invalid:
        raise ValueError(f"invalid edge_types {invalid}: use names like HAS_PART")
    return list(edge_types or [])


def _validate_direction(direction: str) -> str:
    if direction not in ("any", "outgoing", "incoming"):
        raise ValueError(f"invalid direction '{direction}': use 'any', 'outgoing' or 'incoming'")
    return direction


class Neo4jTraversal:
    """Read-only multi-hop traversal on top of the :Memory graph.

    Complements read_graph (full text dump) and find_memories_by_name (1-hop) with
    server-side BFS / shortest-path, so the model reasons over a right-sized subgraph
    instead of simulating traversal itself across many sequential 1-hop calls.
    """

    def __init__(self, neo4j_driver: AsyncDriver):
        self.driver = neo4j_driver

    @staticmethod
    def _relationship_filter(edge_types: Optional[List[str]], direction: str) -> str:
        """Build an APOC relationshipFilter value - passed as a query parameter, never embedded."""
        _validate_direction(direction)
        # APOC binds < and > to a single type: "A|B>" would leave A undirected.
        prefix = "<" if direction == "incoming" else ""
        suffix = ">" if direction == "outgoing" else ""
        return "|".join(f"{prefix}{t}{suffix}" for t in edge_types or [""])

    async def get_neighbors(
        self,
        names: List[str],
        depth: int = DEFAULT_NEIGHBOR_DEPTH,
        edge_types: Optional[List[str]] = None,
        direction: str = "any",
        include_observations: bool = False,
        max_observation_chars: int = DEFAULT_OBSERVATION_CHARS,
    ) -> List[Dict[str, Any]]:
        """Depth-bounded neighborhood per seed name, via a breadth-first apoc.path.spanningTree.

        Returns one entry per seed: {seed, found, truncated, nodes, relations}. Each node
        carries its hop distance from the seed, nearest first. Relations are all edges
        between the returned nodes (seed included) that match edge_types. depth is clamped
        to MAX_NEIGHBOR_DEPTH; truncated tells that NEIGHBOR_NODE_LIMIT cut off nodes.
        """
        depth = clamp_depth(depth, MAX_NEIGHBOR_DEPTH, DEFAULT_NEIGHBOR_DEPTH)
        safe_types = _validate_relation_types(edge_types)
        # spanningTree also yields the seed itself, and one extra row reveals truncation.
        query = """
        UNWIND $names AS name
        MATCH (start:Memory {name: name})
        CALL apoc.path.spanningTree(start, {
            relationshipFilter: $relFilter,
            labelFilter: '+Memory',
            minLevel: 0,
            maxLevel: $depth,
            limit: $limit + 2
        })
        YIELD path
        WITH name, last(nodes(path)) AS node, length(path) AS distance
        ORDER BY distance, node.name
        WITH name, collect({node: node, distance: distance}) AS reached
        WITH name, reached[0..$limit + 1] AS kept, size(reached) > $limit + 1 AS truncated
        WITH name, kept, truncated, [k IN kept | k.node] AS members
        RETURN name AS seed, truncated,
               [k IN kept WHERE k.distance > 0 | {
                   name: k.node.name, type: k.node.type, distance: k.distance,
                   observations: CASE WHEN $includeObs THEN coalesce(k.node.observations, []) END
               }] AS nodes,
               reduce(acc = [], a IN members | acc + [
                   (a)-[r]->(b:Memory) WHERE b IN members AND (size($types) = 0 OR type(r) IN $types) |
                   {source: a.name, target: b.name, relationType: type(r), properties: properties(r)}
               ]) AS relations
        """
        result = await self.driver.execute_query(
            query,
            {
                "names": list(dict.fromkeys(names)),
                "relFilter": self._relationship_filter(safe_types, direction),
                "types": safe_types,
                "depth": depth,
                "limit": NEIGHBOR_NODE_LIMIT,
                "includeObs": include_observations,
            },
            routing_control=RoutingControl.READ,
        )
        by_seed = {record["seed"]: record for record in result.records}
        rows = []
        for name in dict.fromkeys(names):
            record = by_seed.get(name)
            if record is None:
                rows.append({"seed": name, "found": False, "truncated": False, "nodes": [], "relations": []})
                continue
            relations = []
            for relation in record["relations"]:
                origin = stored_origin(relation.pop("properties", None) or {})
                if not include_observations:
                    origin.pop("evidence", None)
                relations.append({**relation, **origin})
            nodes = []
            for node in record["nodes"]:
                observations = node.pop("observations")
                if include_observations:
                    node["observations"] = [truncate_observation(o, max_observation_chars) for o in observations]
                nodes.append(node)
            rows.append({
                "seed": name, "found": True, "truncated": record["truncated"],
                "nodes": nodes, "relations": relations,
            })
        return rows

    async def find_path(
        self,
        from_name: str,
        to_name: str,
        max_depth: int = DEFAULT_PATH_DEPTH,
        edge_types: Optional[List[str]] = None,
        direction: str = "any",
        avoid: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        """Shortest path between two named entities, as an ordered, typed edge list.

        Existence of both endpoints is checked separately first: shortestPath() with a
        null endpoint is not a reliably-defined no-op across Neo4j versions, so this never
        risks invoking it on a missing node - a plain MATCH only runs once both are
        confirmed present.

        avoid names entities the path must not pass through. The endpoints themselves are
        exempt. maxDepth is echoed so "not found" reads as "not within N hops", and
        deeperSearchPossible tells whether a retry with a larger max_depth is allowed.
        """
        safe_types = _validate_relation_types(edge_types)
        _validate_direction(direction)
        max_depth = clamp_depth(max_depth, MAX_PATH_DEPTH, DEFAULT_PATH_DEPTH)

        existence = await self.driver.execute_query(
            "MATCH (n:Memory) WHERE n.name IN $names RETURN collect(n.name) AS found",
            {"names": [from_name, to_name]},
            routing_control=RoutingControl.READ,
        )
        found_names = set(existence.records[0].get("found") or []) if existence.records else set()
        from_found = from_name in found_names
        to_found = to_name in found_names
        outcome: Dict[str, Any] = {
            "found": False, "fromFound": from_found, "toFound": to_found,
            "maxDepth": max_depth, "deeperSearchPossible": False,
            "nodes": [], "relations": [], "length": None,
        }
        if not (from_found and to_found):
            return outcome

        if from_name == to_name:
            # shortestPath() raises when both endpoints are the same node.
            query = """
            MATCH (n:Memory {name: $from})
            RETURN [{name: n.name, type: n.type}] AS nodes, [] AS relations, 0 AS length
            """
        else:
            type_pattern = (":" + "|".join(safe_types)) if safe_types else ""
            left = "<-" if direction == "incoming" else "-"
            right = "->" if direction == "outgoing" else "-"
            query = f"""
            MATCH (a:Memory {{name: $from}}), (b:Memory {{name: $to}})
            MATCH p = shortestPath((a){left}[{type_pattern}*..{max_depth}]{right}(b))
            WHERE all(n IN nodes(p) WHERE n:Memory AND NOT n.name IN $avoid)
            RETURN [n IN nodes(p) | {{name: n.name, type: n.type}}] AS nodes,
                   [r IN relationships(p) | {{source: startNode(r).name, target: endNode(r).name, relationType: type(r)}}] AS relations,
                   length(p) AS length
            """
        result = await self.driver.execute_query(
            query,
            {
                "from": from_name, "to": to_name,
                "avoid": [n for n in avoid or [] if n not in (from_name, to_name)],
            },
            routing_control=RoutingControl.READ,
        )
        if result.records:
            record = result.records[0]
            outcome.update(found=True, nodes=record["nodes"], relations=record["relations"], length=record["length"])
        else:
            outcome["deeperSearchPossible"] = max_depth < MAX_PATH_DEPTH
        return outcome

    async def get_map(self) -> Dict[str, Any]:
        """Whole-graph orientation: names + types + edges only, no observation text.

        Cheaper than read_graph for planning/orientation; read_graph itself stays
        unchanged since existing clients depend on its full payload.
        """
        query = """
        MATCH (n:Memory)
        OPTIONAL MATCH (n)-[r]->(m:Memory)
        RETURN collect(DISTINCT {name: n.name, type: n.type}) AS nodes,
               collect(DISTINCT CASE WHEN r IS NOT NULL
                   THEN {source: startNode(r).name, target: endNode(r).name, relationType: type(r)}
               END) AS relations
        """
        result = await self.driver.execute_query(query, routing_control=RoutingControl.READ)
        if not result.records:
            return {"nodes": [], "relations": []}
        record = result.records[0]
        relations = [r for r in (record.get("relations") or []) if r is not None]
        return {"nodes": record.get("nodes") or [], "relations": relations}


def register_traversal_tools(mcp: FastMCP, traversal: Neo4jTraversal, namespace_prefix: str) -> None:
    """Register get_neighbors / find_path / get_map on the given FastMCP server."""

    @mcp.tool(
        name=namespace_prefix + "get_neighbors",
        annotations=ToolAnnotations(title="Get Neighbors", readOnlyHint=True,
                                     destructiveHint=False, idempotentHint=True, openWorldHint=True))
    async def get_neighbors(
        names: list[str] = Field(..., description="Seed entity names to expand the neighborhood from"),
        depth: int = Field(default=2, ge=1, description=f"Hops to traverse from each seed (server-capped at {MAX_NEIGHBOR_DEPTH})"),
        edge_types: Optional[list[str]] = Field(default=None, description="Restrict traversal to these relation types; omit for all types"),
        direction: Direction = Field(default="any", description="Follow edges in 'any' direction, only 'outgoing' or only 'incoming', as seen from the seed"),
        include_observations: bool = Field(default=False, description="Include observation text per node (default: structure only)"),
        max_observation_chars: int = Field(default=DEFAULT_OBSERVATION_CHARS, ge=0, le=10000, description="Truncate each observation to this many characters (0 = full text)"),
    ) -> ToolResult:
        """Depth-bounded neighborhood around one or more seed entities.

        Use this instead of chaining find_memories_by_name calls when you need more than
        1 hop of context. Returns, per seed, the reachable nodes with their hop distance
        (nearest first) and the typed edges connecting them - structure only unless
        include_observations is set. Start with structure, then read the relevant nodes
        with find_memories_by_name. truncated=true means more nodes exist: narrow with
        edge_types, direction or a smaller depth.
        """
        logger.info(f"MCP tool: get_neighbors ({len(names)} seeds, depth={depth})")
        try:
            result = await traversal.get_neighbors(names, depth, edge_types, direction, include_observations, max_observation_chars)
            return ToolResult(content=[TextContent(type="text", text=json.dumps(result, ensure_ascii=False))], structured_content={"result": result})
        except Neo4jError as e:
            logger.error(f"Neo4j error in get_neighbors: {e}")
            raise ToolError(f"Neo4j error in get_neighbors: {e}")
        except Exception as e:
            logger.error(f"Error in get_neighbors: {e}")
            raise ToolError(f"Error in get_neighbors: {e}")

    @mcp.tool(
        name=namespace_prefix + "find_path",
        annotations=ToolAnnotations(title="Find Path", readOnlyHint=True,
                                     destructiveHint=False, idempotentHint=True, openWorldHint=True))
    async def find_path(
        from_entity: str = Field(..., description="Exact name of the starting entity"),
        to_entity: str = Field(..., description="Exact name of the target entity"),
        max_depth: int = Field(default=DEFAULT_PATH_DEPTH, ge=1, description=f"Maximum hops to search (server-capped at {MAX_PATH_DEPTH}). Raise it only if the default finds nothing"),
        edge_types: Optional[list[str]] = Field(default=None, description="Restrict the path to these relation types; omit for all types"),
        direction: Direction = Field(default="any", description="Follow edges in 'any' direction, only 'outgoing' or only 'incoming', as seen from from_entity"),
        avoid: Optional[list[str]] = Field(default=None, description="Entity names the path must not pass through, e.g. a hub such as the user's own person node"),
    ) -> ToolResult:
        """Shortest path between two named entities, as an ordered, typed edge list.

        Answers "how is A connected to C" directly, instead of requiring the model to
        manually chain 1-hop lookups and infer the connection from prose. A path through a
        hub ("A belongs to X, B belongs to X") rarely explains anything: call again with
        avoid=[X] to get the substantive connection. found=false only means that there is
        no path within maxDepth hops under the given filters. If deeperSearchPossible is
        true, a longer path may exist: call again with a larger max_depth if it matters.
        Very long paths rarely explain much.
        """
        logger.info(f"MCP tool: find_path ({from_entity} -> {to_entity})")
        try:
            result = await traversal.find_path(from_entity, to_entity, max_depth, edge_types, direction, avoid)
            return ToolResult(content=[TextContent(type="text", text=json.dumps(result, ensure_ascii=False))], structured_content={"result": result})
        except Neo4jError as e:
            logger.error(f"Neo4j error in find_path: {e}")
            raise ToolError(f"Neo4j error in find_path: {e}")
        except Exception as e:
            logger.error(f"Error in find_path: {e}")
            raise ToolError(f"Error in find_path: {e}")

    @mcp.tool(
        name=namespace_prefix + "get_map",
        annotations=ToolAnnotations(title="Get Map", readOnlyHint=True,
                                     destructiveHint=False, idempotentHint=True, openWorldHint=True))
    async def get_map() -> ToolResult:
        """Whole-graph orientation: every entity's name and type, plus every typed edge.

        No observation text - cheaper than read_graph when the goal is to orient (which
        entities exist, how are they connected) before deciding what to read in detail.
        """
        logger.info("MCP tool: get_map")
        try:
            result = await traversal.get_map()
            return ToolResult(content=[TextContent(type="text", text=json.dumps(result, ensure_ascii=False))], structured_content={"result": result})
        except Neo4jError as e:
            logger.error(f"Neo4j error in get_map: {e}")
            raise ToolError(f"Neo4j error in get_map: {e}")
        except Exception as e:
            logger.error(f"Error in get_map: {e}")
            raise ToolError(f"Error in get_map: {e}")
