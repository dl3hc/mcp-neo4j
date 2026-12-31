import asyncio
import json
import logging
from typing import Literal, Optional

from neo4j import AsyncGraphDatabase
from pydantic import Field
from starlette.middleware import Middleware as HttpMiddleware
from starlette.middleware.cors import CORSMiddleware
from starlette.middleware.trustedhost import TrustedHostMiddleware

from fastmcp.server import FastMCP
from fastmcp.server.middleware import Middleware
from fastmcp.exceptions import ToolError
from fastmcp.tools.tool import ToolResult
from mcp.types import TextContent
from neo4j.exceptions import Neo4jError
from mcp.types import ToolAnnotations

from . import guards
from .neo4j_memory import DEFAULT_SEARCH_OBSERVATIONS, Neo4jMemory, Entity, Relation, ObservationAddition, ObservationDeletion, KnowledgeGraph
from .changes import Neo4jChanges, register_change_tools
from .embeddings import SemanticIndex, load_embedder
from .locking import Neo4jLocking
from .similar import register_similar_tool
from .lock_tools import register_lock_tools
from .traversal import Neo4jTraversal, register_traversal_tools
from .usage_log import LogUsage, UsageLog
from .utils import format_namespace

# Set up logging
logger = logging.getLogger('mcp_neo4j_memory')
logger.setLevel(logging.INFO)


def _guard_error(e: guards.GuardViolation) -> ToolError:
    return ToolError(
        f"{len(e.blocked)} of {len(e.blocked) + len(e.applied)} item(s) blocked by a lock/version guard: {e.blocked}"
    )


class NoticeWrites(Middleware):
    """Tells the index of the embeddings after every write that there may be new texts."""
    WRITES = ("create_", "add_", "delete_", "supersede_", "apply_")

    def __init__(self, semantic: SemanticIndex):
        self.semantic = semantic

    async def on_call_tool(self, context, call_next):
        try:
            return await call_next(context)
        finally:
            if any(part in context.message.name for part in self.WRITES):
                self.semantic.changed()


class SearchFirstMCP(FastMCP):
    """Tells clients that load tools on demand (Claude Code) to have only the tools for searching and
    following edges at hand from the start.

    A client that does not know the mark ignores it. fastmcp 2.10 has no option for `_meta` of a tool yet.
    """
    AT_START = ("search_memories", "find_memories_by_name", "find_path", "get_neighbors")

    async def _mcp_list_tools(self, *args, **kwargs):
        tools = await super()._mcp_list_tools(*args, **kwargs)
        for tool in tools:
            tool.meta = {**(tool.meta or {}), "anthropic/alwaysLoad": tool.name.endswith(self.AT_START)}
        return tools


def create_mcp_server(memory: Neo4jMemory, namespace: str = "", usage_log: Optional[UsageLog] = None,
                      log_calls: bool = False) -> FastMCP:
    """Create an MCP server instance for memory management.

    log_calls: one line per call with its duration in the log of the server, also without a usage log.
    """

    namespace_prefix = format_namespace(namespace)
    mcp: FastMCP = SearchFirstMCP("mcp-neo4j-memory", stateless_http=True)
    locking = Neo4jLocking(memory.driver)
    traversal = Neo4jTraversal(memory.driver)
    history = getattr(memory, "history", True)
    # Without history, the tools look exactly as they did before it existed.
    without_history = None if history else ["include_superseded"]
    semantic = getattr(memory, "semantic", None)
    if isinstance(semantic, SemanticIndex):
        mcp.add_middleware(NoticeWrites(semantic))
    if usage_log is not None or log_calls:
        mcp.add_middleware(LogUsage(usage_log, namespace_prefix))

    @mcp.tool(
        name=namespace_prefix + "read_graph",
        exclude_args=without_history,
        annotations=ToolAnnotations(title="Read Graph",
                                          readOnlyHint=True,
                                          destructiveHint=False,
                                          idempotentHint=True,
                                          openWorldHint=True))
    async def read_graph(
        include_superseded: bool = Field(default=False, description="Also return superseded observations, and date and source of all observations"),
    ) -> ToolResult:
        """Read the entire knowledge graph with all entities and relationships.

        Returns the complete memory graph including all stored entities and their relationships.
        Use this to get a full overview of stored knowledge.

        Returns:
            KnowledgeGraph: Complete graph with all entities and relations

        Example response:
        {
            "entities": [
                {"name": "John Smith", "type": "person", "observations": ["Works at Neo4j"]},
                {"name": "Neo4j Inc", "type": "company", "observations": ["Graph database company"]}
            ],
            "relations": [
                {"source": "John Smith", "target": "Neo4j Inc", "relationType": "WORKS_AT"}
            ]
        }
        """
        logger.info("MCP tool: read_graph")
        try:
            result = await (memory.read_graph(include_superseded=True) if include_superseded else memory.read_graph())
            return ToolResult(content=[TextContent(type="text", text=result.model_dump_json())],
                          structured_content=result)
        except Neo4jError as e:
            logger.error(f"Neo4j error reading full knowledge graph: {e}")
            raise ToolError(f"Neo4j error reading full knowledge graph: {e}")
        except Exception as e:
            logger.error(f"Error reading full knowledge graph: {e}")
            raise ToolError(f"Error reading full knowledge graph: {e}")

    @mcp.tool(
        name=namespace_prefix + "create_entities",
        annotations=ToolAnnotations(title="Create Entities",
                                          readOnlyHint=False,
                                          destructiveHint=False,
                                          idempotentHint=True,
                                          openWorldHint=True))
    async def create_entities(
        entities: list[Entity] = Field(..., description="List of entities to create with name, type, and observations"),
        agent_id: Optional[str] = Field(default=None, description="Your agent id - stored as author of new observations, and required to override your own active lock on an existing entity"),
    ) -> ToolResult:
        """Create multiple new entities in the knowledge graph.

        Creates new memory entities with their associated observations. If an entity with the same name
        already exists, this operation will merge the observations with existing ones.


        Returns:
            list[Entity]: The created entities with their final state

        Example call:
        {
            "entities": [
                {
                    "name": "Alice Johnson",
                    "type": "person",
                    "observations": ["Software engineer", "Lives in Seattle", "Enjoys hiking"]
                },
                {
                    "name": "Microsoft",
                    "type": "company",
                    "observations": ["Technology company", "Headquartered in Redmond, WA"]
                }
            ]
        }
        """
        logger.info(f"MCP tool: create_entities ({len(entities)} entities)")
        try:
            entity_objects = [Entity.model_validate(entity) for entity in entities]
            result, warnings = await memory.create_entities(entity_objects, agent_id=agent_id)
            content = {"result": [e.model_dump() for e in result]}
            if warnings:
                content["warnings"] = warnings
            return ToolResult(content=[TextContent(type="text", text=json.dumps([e.model_dump() for e in result]))],
                          structured_content=content)
        except guards.GuardViolation as e:
            raise _guard_error(e)
        except Neo4jError as e:
            logger.error(f"Neo4j error creating entities: {e}")
            raise ToolError(f"Neo4j error creating entities: {e}")
        except Exception as e:
            logger.error(f"Error creating entities: {e}")
            raise ToolError(f"Error creating entities: {e}")

    @mcp.tool(
        name=namespace_prefix + "create_relations",
        annotations=ToolAnnotations(title="Create Relations",
                                          readOnlyHint=False,
                                          destructiveHint=False,
                                          idempotentHint=True,
                                          openWorldHint=True))
    async def create_relations(
        relations: list[Relation] = Field(..., description="List of relations to create between existing entities"),
        agent_id: Optional[str] = Field(default=None, description="Your agent id - required to override your own active lock on source/target entities"),
    ) -> ToolResult:
        """Create multiple new relationships between existing entities in the knowledge graph.

        Creates directed relationships between entities that already exist. Both source and target
        entities must already be present in the graph AND must already carry at least one
        observation - a target with none is rejected as a "dangling" stub (populate it first).
        Self-loops (source == target) are rejected. relationType is validated against the
        curated vocabulary in neo4j-schema.md; RELATED_TO or an off-vocabulary type is still
        created but flagged as typing debt in the response's `warnings`.

        Returns:
            list[Relation]: The created relationships

        Example call:
        {
            "relations": [
                {
                    "source": "Alice Johnson",
                    "target": "Microsoft",
                    "relationType": "WORKS_AT"
                },
                {
                    "source": "Alice Johnson",
                    "target": "Seattle",
                    "relationType": "LIVES_IN"
                }
            ]
        }
        """
        logger.info(f"MCP tool: create_relations ({len(relations)} relations)")
        try:
            relation_objects = [Relation.model_validate(relation) for relation in relations]
            result, warnings = await memory.create_relations(relation_objects, agent_id=agent_id)
            content = {"result": [r.model_dump() for r in result]}
            if warnings:
                content["warnings"] = warnings
            return ToolResult(content=[TextContent(type="text", text=json.dumps([r.model_dump() for r in result]))],
                          structured_content=content)
        except guards.GuardViolation as e:
            raise _guard_error(e)
        except Neo4jError as e:
            logger.error(f"Neo4j error creating relations: {e}")
            raise ToolError(f"Neo4j error creating relations: {e}")
        except Exception as e:
            logger.error(f"Error creating relations: {e}")
            raise ToolError(f"Error creating relations: {e}")

    @mcp.tool(
        name=namespace_prefix + "add_observations",
        annotations=ToolAnnotations(title="Add Observations",
                                          readOnlyHint=False,
                                          destructiveHint=False,
                                          idempotentHint=True,
                                          openWorldHint=True))
    async def add_observations(
        observations: list[ObservationAddition] = Field(..., description="List of observations to add to existing entities"),
        agent_id: Optional[str] = Field(default=None, description="Your agent id - stored as author of new observations, and required to override your own active lock on the target entity"),
    ) -> ToolResult:
        """Add new observations/facts to existing entities in the knowledge graph.

        Appends new observations to entities that already exist. The entity must be present
        in the graph before adding observations. Each observation should be a distinct fact.
        If the observations of an entity reach 6000 characters in total, the response's `warnings`
        carries a `sizeHint` to replace outdated ones and merge repetitions. Nothing is blocked.

        Returns:
            list[dict]: Details about the added observations including entity name and new facts

        Example call:
        {
            "observations": [
                {
                    "entityName": "Alice Johnson",
                    "observations": ["Promoted to Senior Engineer", "Completed AWS certification"]
                },
                {
                    "entityName": "Microsoft",
                    "observations": ["Launched new AI products", "Stock price increased 15%"]
                }
            ]
        }
        """
        logger.info(f"MCP tool: add_observations ({len(observations)} additions)")
        try:
            observation_objects = [ObservationAddition.model_validate(obs) for obs in observations]
            result, warnings = await memory.add_observations(observation_objects, agent_id=agent_id)
            content = {"result": result}
            if warnings:
                content["warnings"] = warnings
            return ToolResult(content=[TextContent(type="text", text=json.dumps(result))],
                          structured_content=content)
        except guards.GuardViolation as e:
            raise _guard_error(e)
        except Neo4jError as e:
            logger.error(f"Neo4j error adding observations: {e}")
            raise ToolError(f"Neo4j error adding observations: {e}")
        except Exception as e:
            logger.error(f"Error adding observations: {e}")
            raise ToolError(f"Error adding observations: {e}")

    @mcp.tool(
        name=namespace_prefix + "delete_entities",
        annotations=ToolAnnotations(title="Delete Entities",
                                          readOnlyHint=False,
                                          destructiveHint=True,
                                          idempotentHint=True,
                                          openWorldHint=True))
    async def delete_entities(
        entityNames: list[str] = Field(..., description="List of exact entity names to delete permanently"),
        agent_id: Optional[str] = Field(default=None, description="Your agent id - required to override your own active lock on the entity"),
    ) -> ToolResult:
        """Delete entities and all their associated relationships from the knowledge graph.

        Permanently removes entities from the graph along with all relationships they participate in.
        This is a destructive operation that cannot be undone. Entity names must match exactly.

        Returns:
            str: Success confirmation message

        Example call:
        {
            "entityNames": ["Old Company", "Outdated Person"]
        }

        Warning: This will delete the entities and ALL relationships they're involved in.
        """
        logger.info(f"MCP tool: delete_entities ({len(entityNames)} entities)")
        try:
            await memory.delete_entities(entityNames, agent_id=agent_id)
            return ToolResult(content=[TextContent(type="text", text="Entities deleted successfully")],
                              structured_content={"result": "Entities deleted successfully"})
        except guards.GuardViolation as e:
            raise _guard_error(e)
        except Neo4jError as e:
            logger.error(f"Neo4j error deleting entities: {e}")
            raise ToolError(f"Neo4j error deleting entities: {e}")
        except Exception as e:
            logger.error(f"Error deleting entities: {e}")
            raise ToolError(f"Error deleting entities: {e}")

    @mcp.tool(
        name=namespace_prefix + "delete_observations",
        annotations=ToolAnnotations(title="Delete Observations",
                                          readOnlyHint=False,
                                          destructiveHint=True,
                                          idempotentHint=True,
                                          openWorldHint=True))
    async def delete_observations(
        deletions: list[ObservationDeletion] = Field(..., description="List of specific observations to remove from entities"),
        agent_id: Optional[str] = Field(default=None, description="Your agent id - required to override your own active lock on the entity"),
    ) -> ToolResult:
        """Delete specific observations from existing entities in the knowledge graph.

        Removes specific observation texts from entities. The observation text must match exactly
        what is stored. The entity will remain but the specified observations will be deleted.

        Returns:
            str: Success confirmation message

        Example call:
        {
            "deletions": [
                {
                    "entityName": "Alice Johnson",
                    "observations": ["Old job title", "Outdated phone number"]
                },
                {
                    "entityName": "Microsoft",
                    "observations": ["Former CEO information"]
                }
            ]
        }

        Note: Observation text must match exactly (case-sensitive) to be deleted.
        """
        logger.info(f"MCP tool: delete_observations ({len(deletions)} deletions)")
        try:
            deletion_objects = [ObservationDeletion.model_validate(deletion) for deletion in deletions]
            await memory.delete_observations(deletion_objects, agent_id=agent_id)
            return ToolResult(content=[TextContent(type="text", text="Observations deleted successfully")],
                          structured_content={"result": "Observations deleted successfully"})
        except guards.GuardViolation as e:
            raise _guard_error(e)
        except Neo4jError as e:
            logger.error(f"Neo4j error deleting observations: {e}")
            raise ToolError(f"Neo4j error deleting observations: {e}")
        except Exception as e:
            logger.error(f"Error deleting observations: {e}")
            raise ToolError(f"Error deleting observations: {e}")

    @mcp.tool(
        name=namespace_prefix + "delete_relations",
        annotations=ToolAnnotations(title="Delete Relations",
                                          readOnlyHint=False,
                                          destructiveHint=True,
                                          idempotentHint=True,
                                          openWorldHint=True))
    async def delete_relations(
        relations: list[Relation] = Field(..., description="List of specific relationships to delete from the graph"),
        agent_id: Optional[str] = Field(default=None, description="Your agent id - required to override your own active lock on source/target entities"),
    ) -> ToolResult:
        """Delete specific relationships between entities in the knowledge graph.

        Removes relationships while keeping the entities themselves. The source, target, and
        relationship type must match exactly for deletion. This only affects the relationships,
        not the entities they connect.

        Returns:
            str: Success confirmation message

        Example call:
        {
            "relations": [
                {
                    "source": "Alice Johnson",
                    "target": "Old Company",
                    "relationType": "WORKS_AT"
                },
                {
                    "source": "John Smith",
                    "target": "Former City",
                    "relationType": "LIVES_IN"
                }
            ]
        }

        Note: All fields (source, target, relationType) must match exactly for deletion.
        """
        logger.info(f"MCP tool: delete_relations ({len(relations)} relations)")
        try:
            relation_objects = [Relation.model_validate(relation) for relation in relations]
            await memory.delete_relations(relation_objects, agent_id=agent_id)
            return ToolResult(content=[TextContent(type="text", text="Relations deleted successfully")],
                          structured_content={"result": "Relations deleted successfully"})
        except guards.GuardViolation as e:
            raise _guard_error(e)
        except Neo4jError as e:
            logger.error(f"Neo4j error deleting relations: {e}")
            raise ToolError(f"Neo4j error deleting relations: {e}")
        except Exception as e:
            logger.error(f"Error deleting relations: {e}")
            raise ToolError(f"Error deleting relations: {e}")

    @mcp.tool(
        name=namespace_prefix + "search_memories",
        annotations=ToolAnnotations(title="Search Memories",
                                          readOnlyHint=True,
                                          destructiveHint=False,
                                          idempotentHint=True,
                                          openWorldHint=True))
    async def search_memories(
        query: str = Field(..., description="What to look for: keywords or a whole question, in any language"),
        limit: int = Field(default=8, ge=1, le=50, description="Maximum number of best matches to return (1-50, default 8). Matches are returned best-first."),
        max_observation_chars: int = Field(default=300, ge=0, le=10000, description="Truncate each observation to this many characters (0-10000, default 300, 0 = no truncation). Use find_memories_by_name for the full, exact observation text."),
        max_observations: int = Field(default=DEFAULT_SEARCH_OBSERVATIONS, ge=0, le=100, description=f"Return only so many observations per match, those that fit the query best (0-100, default {DEFAULT_SEARCH_OBSERVATIONS}, 0 = all)"),
    ) -> ToolResult:
        """Search for entities in the knowledge graph by words and by meaning.

        Searches across entity names, types, and observations. Describe what you are looking for with
        specific keywords or a question; it need not use the words of the stored text. A single word, and
        search syntax ("exact phrase", -word, wor*, name:word), is only looked up literally. The best matches
        are returned even if none of them fits well, so check whether they answer the question.

        Returns the best matches first (at most `limit`), each with the `max_observations`
        observations that fit the query best, truncated to `max_observation_chars`.
        omittedObservations counts the ones left out. If they matter, load the entity with
        find_memories_by_name; it also has the full, exact text needed for delete_observations.

        Returns:
            KnowledgeGraph: Subgraph containing matching entities and their relationships

        Example call:
        {
            "query": "engineer software"
        }

        This finds entities about software engineers, also if they are described in other words.
        """
        logger.info(f"MCP tool: search_memories ('{query}')")
        try:
            result = await memory.search_memories(query, limit=limit, max_observation_chars=max_observation_chars,
                                                  max_observations=max_observations)
            return ToolResult(content=[TextContent(type="text", text=result.model_dump_json())],
                              structured_content=result)
        except Neo4jError as e:
            logger.error(f"Neo4j error searching memories: {e}")
            raise ToolError(f"Neo4j error searching memories: {e}")
        except Exception as e:
            logger.error(f"Error searching memories: {e}")
            raise ToolError(f"Error searching memories: {e}")

    @mcp.tool(
        name=namespace_prefix + "find_memories_by_name",
        exclude_args=without_history,
        annotations=ToolAnnotations(title="Find Memories by Name",
                                          readOnlyHint=True,
                                          destructiveHint=False,
                                          idempotentHint=True,
                                          openWorldHint=True))
    async def find_memories_by_name(
        names: list[str] = Field(..., description="List of exact entity names to retrieve"),
        include_superseded: bool = Field(default=False, description="Also return observations that have been replaced, under superseded"),
    ) -> ToolResult:
        """Find specific entities by their exact names.

        Retrieves entities that exactly match the provided names, along with all their
        relationships and connected entities. Use this when you know the exact entity names.
        observationInfo gives date, author and source of the observations (by index) for which they are
        known. An observation without an entry there is of unknown age.

        Returns:
            KnowledgeGraph: Subgraph containing the specified entities and their relationships

        Example call:
        {
            "names": ["Alice Johnson", "Microsoft", "Seattle"]
        }

        This retrieves the entities with exactly those names plus their connections.
        """
        logger.info(f"MCP tool: find_memories_by_name ({len(names)} names)")
        try:
            result = await (memory.find_memories_by_name(names, include_superseded=True) if include_superseded
                            else memory.find_memories_by_name(names))
            return ToolResult(content=[TextContent(type="text", text=result.model_dump_json())],
                              structured_content=result)
        except Neo4jError as e:
            logger.error(f"Neo4j error finding memories by name: {e}")
            raise ToolError(f"Neo4j error finding memories by name: {e}")
        except Exception as e:
            logger.error(f"Error finding memories by name: {e}")
            raise ToolError(f"Error finding memories by name: {e}")

    changes = Neo4jChanges(memory.driver, enforce_locks=getattr(memory, "enforce_locks", False), history=history)
    register_change_tools(mcp, changes, namespace_prefix)
    register_lock_tools(mcp, locking, namespace_prefix)
    register_traversal_tools(mcp, traversal, namespace_prefix)
    if isinstance(semantic, SemanticIndex):
        register_similar_tool(mcp, semantic, namespace_prefix)

    return mcp


async def main(
    neo4j_uri: str,
    neo4j_user: str,
    neo4j_password: str,
    neo4j_database: str,
    transport: Literal["stdio", "sse", "http"] = "stdio",
    namespace: str = "",
    host: str = "127.0.0.1",
    port: int = 8000,
    path: str = "/mcp/",
    allow_origins: list[str] = [],
    allowed_hosts: list[str] = [],
    enforce_locks: bool = False,
    observation_history: bool = True,
    embedding_device: str = "off",
    usage_log: str = "",
) -> None:
    logger.info(f"Starting Neo4j MCP Memory Server")
    logger.info(f"Connecting to Neo4j with DB URL: {neo4j_uri}")
    logger.info(f"Lock enforcement: {'ON' if enforce_locks else 'OFF (violations are logged only)'}")

    logger.info(f"Observation history: {'ON' if observation_history else 'OFF'}")

    # Connect to Neo4j
    neo4j_driver = AsyncGraphDatabase.driver(
        neo4j_uri,
        auth=(neo4j_user, neo4j_password),
        database=neo4j_database
    )

    # Verify connection
    try:
        await neo4j_driver.verify_connectivity()
        logger.info(f"Connected to Neo4j at {neo4j_uri}")
    except Exception as e:
        logger.error(f"Failed to connect to Neo4j: {e}")
        exit(1)

    # Initialize memory
    memory = Neo4jMemory(neo4j_driver, enforce_locks=enforce_locks, history=observation_history)
    logger.info(f"Embeddings: {embedding_device}")
    if embedding_device != "off":
        memory.semantic = SemanticIndex(neo4j_driver, lambda: load_embedder(embedding_device))
    logger.info("Neo4jMemory initialized")

    # Create fulltext index + the :Memory(name) uniqueness constraint and lock-expiry index
    await memory.create_fulltext_index()
    await memory.ensure_constraints()

    # Configure security middleware
    custom_middleware = [
        HttpMiddleware(
            CORSMiddleware,
            allow_origins=allow_origins,
            allow_methods=["GET", "POST"],
            allow_headers=["*"],
        ),
        HttpMiddleware(TrustedHostMiddleware,
                   allowed_hosts=allowed_hosts)
    ]

    # Create MCP server
    logger.info(f"Usage log: {usage_log or 'OFF'}")
    mcp = create_mcp_server(memory, namespace, UsageLog(usage_log) if usage_log else None,
                            log_calls=logger.isEnabledFor(logging.INFO))
    logger.info("MCP server created")

    # Loads the model and computes missing vectors while the server already answers
    background = asyncio.create_task(memory.semantic.run()) if memory.semantic else None

    # Run the server with the specified transport
    logger.info(f"Starting server with transport: {transport}")
    match transport:
        case "http":
            logger.info(f"HTTP server starting on {host}:{port}{path}")
            await mcp.run_http_async(host=host, port=port, path=path, middleware=custom_middleware)
        case "stdio":
            logger.info("STDIO server starting")
            await mcp.run_stdio_async()
        case "sse":
            logger.info(f"SSE server starting on {host}:{port}{path}")
            await mcp.run_http_async(host=host, port=port, path=path, middleware=custom_middleware, transport="sse")
        case _:
            raise ValueError(f"Unsupported transport: {transport}")
