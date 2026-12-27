"""apply_changes: several writes to the graph as one unit, all or nothing.

The other write tools commit item by item. Merging two entities takes several of them, and a crash in between
leaves half a merge behind. Here everything runs in one Neo4j transaction:

  1. claim the change id, so that a repeated call is recognised
  2. take the write lock of every entity involved, then read their state
  3. check the whole change against that state (check_changes, no database needed)
  4. write, or reject everything with the complete list of reasons

Unlike in the other tools, locks and versions are always enforced and nothing is skipped silently.
"""

import hashlib
import json
import logging
from typing import Any, Dict, List, NamedTuple, Optional, Set, Tuple

from neo4j import AsyncDriver, AsyncManagedTransaction
from neo4j.exceptions import Neo4jError
from pydantic import BaseModel, Field

from fastmcp.server import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.tools.tool import ToolResult
from mcp.types import TextContent, ToolAnnotations

from . import guards
from .neo4j_memory import Entity, ObservationAddition, ObservationDeletion, Relation

logger = logging.getLogger('mcp_neo4j_memory')
logger.setLevel(logging.INFO)

# How long a repeated call with the same change id is recognised.
KEEP_CHANGE_IDS_DAYS = 30

Edge = Tuple[str, str, str]     # source, relation type, target


class ChangeRejected(Exception):
    """The change does not fit the current graph. Nothing was written."""

    def __init__(self, problems: List[Dict[str, Any]]):
        self.problems = problems
        super().__init__(f"nothing was changed: {json.dumps(problems, ensure_ascii=False)}")


class ChangeSet(BaseModel):
    expected_versions: Dict[str, int] = Field(default_factory=dict)
    create_entities: List[Entity] = Field(default_factory=list)
    add_observations: List[ObservationAddition] = Field(default_factory=list)
    create_relations: List[Relation] = Field(default_factory=list)
    delete_relations: List[Relation] = Field(default_factory=list)
    delete_observations: List[ObservationDeletion] = Field(default_factory=list)
    delete_entities: List[str] = Field(default_factory=list)

    def entity_names(self) -> List[str]:
        """Every entity involved, sorted: all callers lock in the same order."""
        names = {*self.expected_versions, *self.delete_entities}
        names |= {e.name for e in self.create_entities}
        names |= {o.entityName for o in [*self.add_observations, *self.delete_observations]}
        names |= {n for r in [*self.create_relations, *self.delete_relations] for n in (r.source, r.target)}
        return sorted(names)

    def fingerprint(self) -> str:
        return hashlib.sha256(json.dumps(self.model_dump(), sort_keys=True).encode()).hexdigest()


class StoredState(NamedTuple):
    observations: List[str]
    version: int
    locked_by: Optional[str] = None     # another agent with a lock that has not expired


def _edge(r: Relation) -> Edge:
    return r.source, r.relationType, r.target


def check_changes(change: ChangeSet, stored: Dict[str, StoredState], edges: Set[Edge]) -> Dict[str, List[str]]:
    """Check a change against the current graph.

    `stored` holds the entities involved that exist. `edges` holds at least every edge of the entities to delete
    and every edge that starts at the source of a relation to delete.

    Returns the final observations of every entity that is created or whose observations are written.
    Raises ChangeRejected with all problems, not only the first.
    """
    problems: List[Dict[str, Any]] = []

    def problem(reason: str, **where: Any) -> None:
        if {**where, "reason": reason} not in problems:
            problems.append({**where, "reason": reason})

    created = [e.name for e in change.create_entities]
    deleted = set(change.delete_entities)
    changed = {o.entityName for o in [*change.add_observations, *change.delete_observations]}
    if not (created or deleted or changed or change.create_relations or change.delete_relations):
        problem("the change is empty")

    for item in [*change.create_entities, *change.add_observations, *change.delete_observations]:
        if item.expectedVersion is not None:
            problem("expectedVersion is not used here, use expected_versions",
                    entity=getattr(item, "name", None) or item.entityName)

    # entities
    for name in created:
        if name in stored:
            problem("already exists", entity=name)
        if created.count(name) > 1:
            problem("created twice", entity=name)
    for name in change.entity_names():
        state = stored.get(name)
        if state is None:
            if name not in created or name in deleted or name in change.expected_versions:
                problem("not found", entity=name)
            continue
        if state.locked_by is not None:
            problem("locked", entity=name, lockedBy=state.locked_by)
        expected = change.expected_versions.get(name)
        if expected is None:
            if name in changed | deleted:
                problem("expected version is missing", entity=name)
        elif expected != state.version:
            problem("changed since it was read", entity=name, expectedVersion=expected, currentVersion=state.version)
    for name in sorted(changed & deleted):
        problem("is changed and deleted at the same time", entity=name)

    # observations
    final: Dict[str, List[str]] = {name: list(stored[name].observations) if name in stored else [] for name in changed}
    for e in change.create_entities:
        final[e.name] = list(dict.fromkeys(e.observations))
    added = {(a.entityName, text) for a in change.add_observations for text in a.observations}
    for d in change.delete_observations:
        for text in d.observations:
            if (d.entityName, text) in added:
                problem("observation is added and deleted at the same time", entity=d.entityName, observation=text)
            elif d.entityName in stored and text not in stored[d.entityName].observations:
                problem("observation not found", entity=d.entityName, observation=text)
        final[d.entityName] = [o for o in final[d.entityName] if o not in d.observations]
    for a in change.add_observations:
        for text in a.observations:
            if text not in final[a.entityName]:
                final[a.entityName].append(text)

    # relations
    gone = {_edge(r) for r in change.delete_relations}
    for r in change.delete_relations:
        if _edge(r) not in edges:
            problem("relation not found", relation=list(_edge(r)))
    for r in change.create_relations:
        relation = list(_edge(r))
        if guards.is_self_loop(r.source, r.target):
            problem("self-loop", relation=relation)
        if _edge(r) in gone:
            problem("relation is created and deleted at the same time", relation=relation)
        if deleted & {r.source, r.target}:
            problem("relation of a deleted entity", relation=relation)
        observations = final[r.target] if r.target in final else stored[r.target].observations if r.target in stored else None
        if observations == []:
            problem("dangling target (target has no observations)", relation=relation)
    # Relations do not change the version of an entity. Without this check, a relation that another agent has
    # added since the read would vanish together with the entity.
    for source, kind, target in sorted(edges - gone):
        for name in sorted(deleted & {source, target}):
            problem("still has a relation that is not in delete_relations", entity=name, relation=[source, kind, target])

    if problems:
        raise ChangeRejected(problems)
    return final


class Neo4jChanges:
    def __init__(self, neo4j_driver: AsyncDriver):
        self.driver = neo4j_driver

    async def apply_changes(self, change_id: str, agent_id: str, change: ChangeSet) -> Dict[str, Any]:
        async with self.driver.session() as session:
            # Repeats the whole function on deadlocks and lost connections; the change id makes that safe.
            return await session.execute_write(self._apply, change_id, agent_id, change)

    async def _apply(self, tx: AsyncManagedTransaction, change_id: str, agent_id: str, change: ChangeSet) -> Dict[str, Any]:
        fingerprint = change.fingerprint()
        # The uniqueness constraint makes a second call with this id wait here for the end of the first.
        record = await (await tx.run(
            """
            MERGE (c:MemoryChange {id: $id})
            ON CREATE SET c.appliedAt = timestamp(), c.agent = $agent_id, c.fingerprint = $fingerprint
            RETURN c.fingerprint AS fingerprint, c.result AS result
            """, id=change_id, agent_id=agent_id, fingerprint=fingerprint)).single(strict=True)
        if record["fingerprint"] != fingerprint:
            raise ChangeRejected([{"changeId": change_id, "reason": "id was already used for a different change"}])
        if record["result"] is not None:
            return {**json.loads(record["result"]), "alreadyApplied": True}

        stored, edges = await self._lock_and_read(tx, agent_id, change)
        final = check_changes(change, stored, edges)
        await self._write(tx, change, final)

        result = {
            "changeId": change_id,
            "alreadyApplied": False,
            "versions": {name: stored[name].version + 1 if name in stored else 1 for name in sorted(final)},
            "deleted": sorted(set(change.delete_entities)),
        }
        await (await tx.run("MATCH (c:MemoryChange {id: $id}) SET c.result = $result",
                            id=change_id, result=json.dumps(result, ensure_ascii=False))).consume()
        await (await tx.run("MATCH (c:MemoryChange) WHERE c.appliedAt < timestamp() - $keep DELETE c",
                            keep=KEEP_CHANGE_IDS_DAYS * 24 * 3600 * 1000)).consume()
        return result

    @staticmethod
    async def _lock_and_read(tx: AsyncManagedTransaction, agent_id: str,
                             change: ChangeSet) -> Tuple[Dict[str, StoredState], Set[Edge]]:
        names = change.entity_names()
        await (await tx.run(
            f"UNWIND $names AS name MATCH (e:Memory {{name: name}}) {guards.take_write_lock('e')}", names=names)).consume()
        # A separate query, so that everything is read after the last lock was taken.
        nodes = await tx.run(
            f"""
            MATCH (e:Memory) WHERE e.name IN $names
            RETURN e.name AS name, coalesce(e.observations, []) AS observations, coalesce(e._version, 0) AS version,
                   CASE WHEN NOT {guards.lock_guard_clause('e')} THEN e._lock_owner END AS lockedBy
            """, names=names, agent_id=agent_id)
        stored = {r["name"]: StoredState(r["observations"], r["version"], r["lockedBy"]) async for r in nodes}
        # The other end may be a node that is not part of the memory; it has to be reported as well.
        relations = await tx.run(
            """
            MATCH (e:Memory)-[r]-() WHERE e.name IN $names
            WITH DISTINCT r, startNode(r) AS s, endNode(r) AS t
            RETURN coalesce(s.name, elementId(s)) AS source, type(r) AS kind, coalesce(t.name, elementId(t)) AS target
            """, names=sorted({*change.delete_entities, *(r.source for r in change.delete_relations)}))
        return stored, {(r["source"], r["kind"], r["target"]) async for r in relations}

    @staticmethod
    async def _write(tx: AsyncManagedTransaction, change: ChangeSet, final: Dict[str, List[str]]) -> None:
        async def run(query: str, **parameters: Any) -> None:
            await (await tx.run(query, **parameters)).consume()

        # Types become labels and relation types. Both are restricted to [A-Za-z0-9_] by the models.
        for e in change.create_entities:
            await run(f"CREATE (e:Memory:`{e.type}` {{name: $name, type: $type}})", name=e.name, type=e.type)
        await run(
            """
            UNWIND $rows AS row MATCH (e:Memory {name: row.name})
            SET e.observations = row.observations, e._version = coalesce(e._version, 0) + 1
            """, rows=[{"name": name, "observations": observations} for name, observations in sorted(final.items())])
        for kind in sorted({r.relationType for r in change.create_relations}):
            await run(
                f"""
                UNWIND $rows AS row MATCH (s:Memory {{name: row.source}}), (t:Memory {{name: row.target}})
                MERGE (s)-[:`{kind}`]->(t)
                """, rows=[r.model_dump() for r in change.create_relations if r.relationType == kind])
        for kind in sorted({r.relationType for r in change.delete_relations}):
            await run(
                f"""
                UNWIND $rows AS row MATCH (:Memory {{name: row.source}})-[r:`{kind}`]->(:Memory {{name: row.target}})
                DELETE r
                """, rows=[r.model_dump() for r in change.delete_relations if r.relationType == kind])
        # Not DETACH DELETE: Neo4j then refuses, too, if a relation is left.
        await run("MATCH (e:Memory) WHERE e.name IN $names DELETE e", names=change.delete_entities)


def register_change_tools(mcp: FastMCP, changes: Neo4jChanges, namespace_prefix: str) -> None:
    """Register apply_changes on the given FastMCP server."""

    @mcp.tool(
        name=namespace_prefix + "apply_changes",
        annotations=ToolAnnotations(title="Apply Changes", readOnlyHint=False,
                                     destructiveHint=True, idempotentHint=True, openWorldHint=True))
    async def apply_changes(
        change_id: str = Field(..., min_length=1, description="Unique id you choose for this change. Repeating a call with the same id and content does not apply it twice"),
        agent_id: str = Field(..., min_length=1, description="Your own identifier. Entities locked by another agent reject the change"),
        expected_versions: dict[str, int] = Field(default_factory=dict, description="Entity name -> version from the read this change is based on. Required for every entity whose observations change or that is deleted, optional for others"),
        create_entities: list[Entity] = Field(default_factory=list, description="New entities. Unlike in the create_entities tool, they must not exist yet"),
        add_observations: list[ObservationAddition] = Field(default_factory=list, description="Observations to add"),
        create_relations: list[Relation] = Field(default_factory=list, description="Relations to create, also to entities created in this change"),
        delete_relations: list[Relation] = Field(default_factory=list, description="Relations to delete, they must exist"),
        delete_observations: list[ObservationDeletion] = Field(default_factory=list, description="Exact observation texts to delete, they must exist"),
        delete_entities: list[str] = Field(default_factory=list, description="Entities to delete. All of their relations must be listed in delete_relations"),
    ) -> ToolResult:
        """Apply several changes to the knowledge graph as one unit: either all of them or none.

        Use this for edits that belong together, such as merging two entities or splitting one. Locks and
        versions are always enforced here. If anything does not fit the current graph, nothing is written and
        the error lists every reason; read the entities again before the next attempt.

        Example call, merging "neo4j-db" into "Neo4j":
        {
            "change_id": "merge-neo4j-1",
            "agent_id": "agent-a",
            "expected_versions": {"Neo4j": 4, "neo4j-db": 2},
            "add_observations": [{"entityName": "Neo4j", "observations": ["Written in Java"]}],
            "create_relations": [{"source": "App", "relationType": "USES", "target": "Neo4j"}],
            "delete_relations": [{"source": "App", "relationType": "USES", "target": "neo4j-db"}],
            "delete_entities": ["neo4j-db"]
        }

        Returns:
            dict: changeId, alreadyApplied, versions (new version per written entity), deleted
        """
        logger.info(f"MCP tool: apply_changes ({change_id}, agent={agent_id})")
        try:
            result = await changes.apply_changes(change_id, agent_id, ChangeSet(
                expected_versions=expected_versions, create_entities=create_entities, add_observations=add_observations,
                create_relations=create_relations, delete_relations=delete_relations,
                delete_observations=delete_observations, delete_entities=delete_entities))
            return ToolResult(content=[TextContent(type="text", text=json.dumps(result, ensure_ascii=False))],
                              structured_content=result)
        except ChangeRejected as e:
            logger.warning(f"apply_changes: {change_id} rejected, {len(e.problems)} problem(s)")
            raise ToolError(str(e))
        except Neo4jError as e:
            logger.error(f"Neo4j error in apply_changes: {e}")
            raise ToolError(f"Neo4j error in apply_changes, nothing was changed: {e}")
        except Exception as e:
            # Not "nothing was changed": the connection may have been lost during the commit.
            logger.error(f"Error in apply_changes: {e}")
            raise ToolError(f"Error in apply_changes, repeat the call with the same change_id: {e}")
