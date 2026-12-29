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
from typing import Any, Callable, Dict, List, NamedTuple, Optional, Set, Tuple, Union

from neo4j import AsyncDriver, AsyncManagedTransaction
from neo4j.exceptions import Neo4jError
from pydantic import BaseModel, Field

from fastmcp.server import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.tools.tool import ToolResult
from mcp.types import TextContent, ToolAnnotations

from . import guards
from .history import (UNKNOWN, Companions, ObservationPurge, ObservationSupersession, Origin, OriginRestore, Superseded,
                      SupersededRestore, companion_row, read_companions, text_hash)
from .neo4j_memory import Entity, ObservationAddition, ObservationDeletion, Relation, TypeName, stored_origin
from .usage_log import step

logger = logging.getLogger('mcp_neo4j_memory')
logger.setLevel(logging.INFO)

# How long a repeated call with the same change id is recognised.
KEEP_CHANGE_IDS_DAYS = 30

# Fields of apply_changes that belong to the history of observations, see history.py
HISTORY_FIELDS = ("supersede_observations", "purge_superseded", "restore_superseded", "move_superseded", "restore_info")

# Fields that did not exist from the start, see ChangeSet.fingerprint
LATER_FIELDS = (*HISTORY_FIELDS, "change_types")

Edge = Tuple[str, str, str]     # source, relation type, target
Edges = Dict[Edge, Dict[str, str]]      # -> its origin, see Relation.origin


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
    supersede_observations: List[ObservationSupersession] = Field(default_factory=list)
    purge_superseded: List[ObservationPurge] = Field(default_factory=list)
    restore_superseded: List[SupersededRestore] = Field(default_factory=list)
    move_superseded: Dict[str, str] = Field(default_factory=dict)
    restore_info: List[OriginRestore] = Field(default_factory=list)
    change_types: Dict[str, TypeName] = Field(default_factory=dict)

    def changed_entities(self) -> Set[str]:
        """Entities whose type, observations or superseded texts are written, apart from deleting the entity."""
        items = [*self.add_observations, *self.delete_observations, *self.supersede_observations,
                 *self.restore_superseded, *self.restore_info]
        purged = {p.entityName for p in self.purge_superseded} - set(self.delete_entities)
        return {i.entityName for i in items} | purged | set(self.move_superseded.values()) | set(self.change_types)

    def entity_names(self) -> List[str]:
        """Every entity involved, sorted: all callers lock in the same order."""
        names = {*self.expected_versions, *self.delete_entities, *self.changed_entities(), *self.move_superseded}
        names |= {e.name for e in self.create_entities}
        names |= {n for r in [*self.create_relations, *self.delete_relations] for n in (r.source, r.target)}
        return sorted(names)

    def fingerprint(self) -> str:
        # Unused later fields are left out, so that changes applied before they existed are still recognised.
        content = {k: v for k, v in self.model_dump().items() if v or k not in LATER_FIELDS}
        return hashlib.sha256(json.dumps(content, sort_keys=True).encode()).hexdigest()


class StoredState(NamedTuple):
    observations: List[str]
    version: int
    locked_by: Optional[str] = None     # another agent with a lock that has not expired
    origins: Dict[str, Origin] = {}             # per current observation, if known
    superseded: Dict[str, Superseded] = {}      # per superseded text
    type: Optional[str] = None


def _edge(r: Relation) -> Edge:
    return r.source, r.relationType, r.target


def check_changes(change: ChangeSet, stored: Dict[str, StoredState], edges: Edges) -> Dict[str, List[str]]:
    """Check a change against the current graph.

    `stored` holds the entities involved that exist. `edges` holds at least every edge of the entities to delete
    and every edge that starts at the source of a relation to create or delete.

    Returns the final observations of every entity that is created or changed.
    Raises ChangeRejected with all problems, not only the first.
    """
    problems: List[Dict[str, Any]] = []

    def problem(reason: str, **where: Any) -> None:
        if {**where, "reason": reason} not in problems:
            problems.append({**where, "reason": reason})

    created = [e.name for e in change.create_entities]
    deleted = set(change.delete_entities)
    changed = change.changed_entities()
    if not (created or deleted or changed or change.create_relations or change.delete_relations):
        problem("the change is empty")

    for item in [*change.create_entities, *change.add_observations, *change.delete_observations, *change.supersede_observations]:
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

    for name, new_type in sorted(change.change_types.items()):
        if name in created:
            problem("is created and changes its type at the same time", entity=name)
        elif name in stored and stored[name].type == new_type:
            problem("already has this type", entity=name, type=new_type)

    # observations
    final: Dict[str, List[str]] = {name: list(stored[name].observations) if name in stored else [] for name in changed}
    for e in change.create_entities:
        final[e.name] = list(dict.fromkeys(e.observations))
    added = {(a.entityName, text) for a in change.add_observations for text in a.observations}
    added |= {(s.entityName, text) for s in change.supersede_observations for text in s.newObservations}
    removed = {(d.entityName, text) for d in change.delete_observations for text in d.observations}
    for d in change.delete_observations:
        for text in d.observations:
            if (d.entityName, text) in added:
                problem("observation is added and deleted at the same time", entity=d.entityName, observation=text)
            elif d.entityName in stored and text not in stored[d.entityName].observations:
                problem("observation not found", entity=d.entityName, observation=text)
        final[d.entityName] = [o for o in final[d.entityName] if o not in d.observations]
    for s in change.supersede_observations:
        for text in dict.fromkeys(s.oldObservations):
            if (s.entityName, text) in added:
                problem("observation is added and superseded at the same time", entity=s.entityName, observation=text)
            elif s.entityName not in stored or text not in stored[s.entityName].observations:
                problem("observation not found", entity=s.entityName, observation=text)
            elif (s.entityName, text) in removed:
                problem("observation is removed twice", entity=s.entityName, observation=text)
            removed.add((s.entityName, text))
        final[s.entityName] = [o for o in final[s.entityName] if o not in s.oldObservations]
    for name, texts in [*((a.entityName, a.observations) for a in change.add_observations),
                        *((s.entityName, s.newObservations) for s in change.supersede_observations)]:
        for text in texts:
            if text not in final[name]:
                final[name].append(text)
    _check_history(change, stored, final, added, problem)

    # relations
    gone = {_edge(r) for r in change.delete_relations}
    for r in change.delete_relations:
        if _edge(r) not in edges:
            problem("relation not found", relation=list(_edge(r)))
        elif not r.origin().items() <= edges[_edge(r)].items():
            problem("relation has another origin", relation=list(_edge(r)), currentOrigin=edges[_edge(r)])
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
    for source, kind, target in sorted(edges.keys() - gone):
        for name in sorted(deleted & {source, target}):
            problem("still has a relation that is not in delete_relations", entity=name, relation=[source, kind, target])

    if problems:
        raise ChangeRejected(problems)
    return final


def plan_origins(change: ChangeSet, edges: Edges) -> List[Dict[str, str]]:
    """The origin of every relation to create, in order.

    A relation that loses one end because that entity is deleted, and is created again with another entity in its
    place, has moved: it takes its origin along. If it takes the place of several and one of them has no origin, it
    gets none, because then it is not the work of a program alone.
    """
    deleted = set(change.delete_entities)
    origins = []
    for r in change.create_relations:
        replaced = [edges[_edge(old)] for old in change.delete_relations if old.relationType == r.relationType and (
            (old.source == r.source and old.target in deleted) or (old.target == r.target and old.source in deleted))]
        origins.append(r.origin() or (replaced[0] if replaced and all(replaced) else {}))
    return origins


def change_warnings(change: ChangeSet) -> List[Dict[str, Any]]:
    """The hints about types that the single tools give, too."""
    types = {**{e.name: e.type for e in change.create_entities}, **change.change_types}
    hints = [{"entity": name, "typeHint": guards.entity_type_warning(t)} for name, t in types.items()]
    hints += [{"relation": list(_edge(r)), "warning": guards.relation_type_warning(r.relationType)} for r in change.create_relations]
    return [h for h in hints if (h.get("typeHint") or h.get("warning"))]


def _check_history(change: ChangeSet, stored: Dict[str, StoredState], final: Dict[str, List[str]],
                   added: Set[Tuple[str, str]], problem: Callable[..., None]) -> None:
    """The part of check_changes about superseded texts and restored origins."""
    superseded = {(name, text) for name, state in stored.items() for text in state.superseded}
    purged = {(p.entityName, text) for p in change.purge_superseded for text in p.observations}
    for name, text in sorted(purged):
        if (name, text) not in superseded:
            problem("superseded observation not found", entity=name, observation=text)
        elif (name, text) in added:
            problem("observation is added and purged at the same time", entity=name, observation=text)

    superseded -= purged        # may be replaced by a restored entry
    superseded |= {(s.entityName, text) for s in change.supersede_observations for text in s.oldObservations}
    for r in change.restore_superseded:
        for entry in r.superseded:
            if entry.text in final[r.entityName]:
                problem("is a current observation", entity=r.entityName, observation=entry.text)
            if (r.entityName, entry.text) in superseded:
                problem("is already superseded", entity=r.entityName, observation=entry.text)
            superseded.add((r.entityName, entry.text))
    for r in change.restore_info:
        for entry in r.observations:
            if entry.text not in final[r.entityName] or (r.entityName in stored and entry.text in stored[r.entityName].observations):
                problem("restore_info is only for observations added in this change", entity=r.entityName, observation=entry.text)

    deleted = set(change.delete_entities)
    for name in change.move_superseded:
        if name not in deleted:
            problem("superseded observations are moved, but the entity is not deleted", entity=name)
    for name in sorted(deleted - set(change.move_superseded)):
        for text in stored[name].superseded if name in stored else ():
            if (name, text) not in purged:
                problem("still has a superseded observation that is not in move_superseded or purge_superseded",
                        entity=name, observation=text)


def plan_companions(change: ChangeSet, stored: Dict[str, StoredState], final: Dict[str, List[str]],
                    now: int, agent_id: Optional[str]) -> Companions:
    """What has to be written about the observations of a change that check_changes has accepted.

    The companion nodes of created and deleted entities are cleared before, so nothing is listed for deleted ones.
    """
    plan: Companions = {}
    deleted = set(change.delete_entities)
    purged = {(p.entityName, text) for p in change.purge_superseded for text in p.observations}
    plan.update({key: None for key in purged if key[0] not in deleted})

    # A text that one entity loses and another one gets has moved: it takes its origin along.
    lost: Dict[str, List[Origin]] = {}
    for name, state in stored.items():
        remaining = () if name in deleted else final.get(name, state.observations)
        for text in state.observations:
            if text not in remaining:
                lost.setdefault(text, []).append(state.origins.get(text, UNKNOWN))
                if name not in deleted:
                    plan[name, text] = None

    sources: Dict[Tuple[str, str], Optional[str]] = {}
    for name, texts, source in [*((e.name, e.observations, e.source) for e in change.create_entities),
                                *((a.entityName, a.observations, a.source) for a in change.add_observations),
                                *((s.entityName, s.newObservations, s.source) for s in change.supersede_observations)]:
        for text in texts:
            sources[name, text] = sources.get((name, text)) or source
    restored = {(r.entityName, o.text): o.origin() for r in change.restore_info for o in r.observations}
    for name, observations in final.items():
        state = stored.get(name) or StoredState([], 0)
        for text in observations:
            if text in state.observations:
                continue
            if (name, text) in restored:
                origin = restored[name, text]
            elif text in state.superseded:
                origin = state.superseded[text].origin
            elif text in lost:
                origin = min(lost[text], key=lambda o: (o.createdAt is None, o.createdAt or 0, o == UNKNOWN))
            else:
                origin = Origin(now, agent_id, sources.get((name, text)))
            plan[name, text] = None if origin == UNKNOWN else origin

    for s in change.supersede_observations:
        for text in s.oldObservations:
            origin = stored[s.entityName].origins.get(text, UNKNOWN)
            plan[s.entityName, text] = Superseded(origin, now, list(dict.fromkeys(s.newObservations)), s.reason)
    for r in change.restore_superseded:
        for entry in r.superseded:
            plan[r.entityName, entry.text] = entry.superseded()
    for name, target in sorted(change.move_superseded.items()):
        for text, moved in stored[name].superseded.items():
            if (name, text) in purged or text in final[target]:
                continue
            there: Union[Origin, Superseded, None] = plan.get((target, text))
            if (target, text) not in plan and target in stored:
                there = stored[target].superseded.get(text)
            if not isinstance(there, Superseded) or there.supersededAt < moved.supersededAt:
                plan[target, text] = moved
    return plan


class Neo4jChanges:
    def __init__(self, neo4j_driver: AsyncDriver, enforce_locks: bool = False, history: bool = True):
        self.driver = neo4j_driver
        self.enforce_locks = enforce_locks      # only for supersede_observations, apply_changes always enforces
        self.history = history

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

        stored, edges, now = await self._lock_and_read(tx, agent_id, change)
        final = check_changes(change, stored, edges)
        with step("write"):
            await self._write(tx, change, final, plan_companions(change, stored, final, now, agent_id), plan_origins(change, edges))

        result = {
            "changeId": change_id,
            "alreadyApplied": False,
            "versions": {name: stored[name].version + 1 if name in stored else 1 for name in sorted(final)},
            "deleted": sorted(set(change.delete_entities)),
        }
        # They stay as they are, also without the origin given in the change.
        if existing := sorted({_edge(r) for r in change.create_relations} & edges.keys()):
            result["existingRelations"] = [list(edge) for edge in existing]
        if warnings := change_warnings(change):
            result["warnings"] = warnings
        await (await tx.run("MATCH (c:MemoryChange {id: $id}) SET c.result = $result",
                            id=change_id, result=json.dumps(result, ensure_ascii=False))).consume()
        await (await tx.run("MATCH (c:MemoryChange) WHERE c.appliedAt < timestamp() - $keep DELETE c",
                            keep=KEEP_CHANGE_IDS_DAYS * 24 * 3600 * 1000)).consume()
        return result

    async def supersede_observations(self, supersessions: List[ObservationSupersession],
                                     agent_id: Optional[str] = None) -> List[Dict[str, Any]]:
        """Replace observations, all or nothing. Locks and versions are only enforced with enforce_locks."""
        async with self.driver.session() as session:
            return await session.execute_write(self._supersede, supersessions, agent_id)

    async def _supersede(self, tx: AsyncManagedTransaction, supersessions: List[ObservationSupersession],
                         agent_id: Optional[str]) -> List[Dict[str, Any]]:
        change = ChangeSet(supersede_observations=[s.model_copy(update={"expectedVersion": None}) for s in supersessions])
        stored, edges, now = await self._lock_and_read(tx, agent_id, change)
        change.expected_versions = {name: state.version for name, state in stored.items()}
        outdated = {s.entityName: s.expectedVersion for s in supersessions if s.entityName in stored
                    and s.expectedVersion not in (None, stored[s.entityName].version)}
        locked = sorted(name for name, state in stored.items() if state.locked_by is not None)
        if self.enforce_locks:
            change.expected_versions.update(outdated)
        elif outdated or locked:
            logger.warning(f"supersede_observations: guard would have blocked {sorted({*outdated, *locked})} (enforce_locks=False)")
            stored = {name: state._replace(locked_by=None) for name, state in stored.items()}
        final = check_changes(change, stored, edges)
        with step("write"):
            await self._write(tx, change, final, plan_companions(change, stored, final, now, agent_id), [])
        return [{"entityName": name, "version": stored[name].version + 1,
                 "supersededObservations": [o for o in stored[name].observations if o not in final[name]],
                 "addedObservations": [o for o in final[name] if o not in stored[name].observations]} for name in sorted(final)]

    async def _lock_and_read(self, tx: AsyncManagedTransaction, agent_id: Optional[str],
                             change: ChangeSet) -> Tuple[Dict[str, StoredState], Edges, int]:
        names = change.entity_names()
        with step("wait for locks"):
            await (await tx.run(
                f"UNWIND $names AS name MATCH (e:Memory {{name: name}}) {guards.take_write_lock('e')}", names=names)).consume()
        # A separate query, so that everything is read after the last lock was taken.
        nodes = await tx.run(
            f"""
            MATCH (e:Memory) WHERE e.name IN $names
            RETURN e.name AS name, coalesce(e.observations, []) AS observations, coalesce(e._version, 0) AS version, e.type AS type,
                   CASE WHEN NOT coalesce({guards.lock_guard_clause('e')}, false) THEN e._lock_owner END AS lockedBy
            """, names=names, agent_id=agent_id)
        stored = {r["name"]: StoredState(r["observations"], r["version"], r["lockedBy"], type=r["type"]) async for r in nodes}
        # The time of the database, taken while holding the locks: dates follow the order of the writes.
        history = await (await tx.run(
            """
            OPTIONAL MATCH (c:MemoryObservation) WHERE $history AND c.owner IN $names
            RETURN timestamp() AS now, collect(c {.*}) AS companions
            """, names=names, history=self.history)).single(strict=True)
        companions: Dict[str, List[Dict[str, Any]]] = {}
        for c in history["companions"]:
            companions.setdefault(c["owner"], []).append(c)
        for name, state in stored.items():
            origins, superseded = read_companions(companions.get(name, []), state.observations)
            stored[name] = state._replace(origins=origins, superseded=superseded)
        # The other end may be a node that is not part of the memory; it has to be reported as well.
        relations = await tx.run(
            """
            MATCH (e:Memory)-[r]-() WHERE e.name IN $names
            WITH DISTINCT r, startNode(r) AS s, endNode(r) AS t
            RETURN coalesce(s.name, elementId(s)) AS source, type(r) AS kind, coalesce(t.name, elementId(t)) AS target,
                   properties(r) AS properties
            """, names=sorted({*change.delete_entities, *(r.source for r in [*change.create_relations, *change.delete_relations])}))
        return stored, {(r["source"], r["kind"], r["target"]): stored_origin(r["properties"]) async for r in relations}, history["now"]

    async def _write(self, tx: AsyncManagedTransaction, change: ChangeSet, final: Dict[str, List[str]],
                     companions: Companions, origins: List[Dict[str, str]]) -> None:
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
        if change.change_types:
            await run(
                """
                UNWIND $rows AS row MATCH (e:Memory {name: row.name})
                WITH e, row, [l IN labels(e) WHERE l = e.type AND l <> 'Memory'] AS oldLabels
                SET e.type = row.type
                WITH e, row, oldLabels
                CALL apoc.create.removeLabels(e, oldLabels) YIELD node
                WITH e, row
                CALL apoc.create.addLabels(e, [row.type]) YIELD node
                RETURN count(node)
                """, rows=[{"name": name, "type": new_type} for name, new_type in sorted(change.change_types.items())])
        for kind in sorted({r.relationType for r in change.create_relations}):
            await run(
                f"""
                UNWIND $rows AS row MATCH (s:Memory {{name: row.source}}), (t:Memory {{name: row.target}})
                MERGE (s)-[r:`{kind}`]->(t) ON CREATE SET r += row.origin
                """, rows=[{"source": r.source, "target": r.target, "origin": origin}
                           for r, origin in zip(change.create_relations, origins) if r.relationType == kind])
        for kind in sorted({r.relationType for r in change.delete_relations}):
            await run(
                f"""
                UNWIND $rows AS row MATCH (:Memory {{name: row.source}})-[r:`{kind}`]->(:Memory {{name: row.target}})
                DELETE r
                """, rows=[r.model_dump() for r in change.delete_relations if r.relationType == kind])
        # Not DETACH DELETE: Neo4j then refuses, too, if a relation is left.
        await run("MATCH (e:Memory) WHERE e.name IN $names DELETE e", names=change.delete_entities)
        if not self.history:
            return
        # Created entities, too: a server without history may have left something under that name.
        await run("MATCH (c:MemoryObservation) WHERE c.owner IN $names DELETE c",
                  names=[*change.delete_entities, *(e.name for e in change.create_entities)])
        await run("UNWIND $rows AS row MATCH (c:MemoryObservation {owner: row.owner, textHash: row.textHash}) DELETE c",
                  rows=[{"owner": name, "textHash": text_hash(text)} for (name, text), data in companions.items() if data is None])
        await run("UNWIND $rows AS row MERGE (c:MemoryObservation {owner: row.owner, textHash: row.textHash}) SET c = row",
                  rows=[companion_row(name, text, data) for (name, text), data in companions.items() if data is not None])


def register_change_tools(mcp: FastMCP, changes: Neo4jChanges, namespace_prefix: str) -> None:
    """Register apply_changes and supersede_observations on the given FastMCP server."""

    @mcp.tool(
        name=namespace_prefix + "apply_changes",
        exclude_args=None if changes.history else list(HISTORY_FIELDS),
        annotations=ToolAnnotations(title="Apply Changes", readOnlyHint=False,
                                     destructiveHint=True, idempotentHint=True, openWorldHint=True))
    async def apply_changes(
        change_id: str = Field(..., min_length=1, description="Unique id you choose for this change. Repeating a call with the same id and content does not apply it twice"),
        agent_id: str = Field(..., min_length=1, description="Your own identifier. Entities locked by another agent reject the change"),
        expected_versions: dict[str, int] = Field(default_factory=dict, description="Entity name -> version from the read this change is based on. Required for every entity whose observations or type change or that is deleted, optional for others"),
        create_entities: list[Entity] = Field(default_factory=list, description="New entities. Unlike in the create_entities tool, they must not exist yet"),
        add_observations: list[ObservationAddition] = Field(default_factory=list, description="Observations to add"),
        create_relations: list[Relation] = Field(default_factory=list, description="Relations to create, also to entities created in this change"),
        delete_relations: list[Relation] = Field(default_factory=list, description="Relations to delete, they must exist"),
        delete_observations: list[ObservationDeletion] = Field(default_factory=list, description="Exact observation texts to delete, they must exist"),
        delete_entities: list[str] = Field(default_factory=list, description="Entities to delete. All of their relations must be listed in delete_relations"),
        supersede_observations: list[ObservationSupersession] = Field(default_factory=list, description="Observations to replace by newer ones. The old texts remain readable with include_superseded"),
        purge_superseded: list[ObservationPurge] = Field(default_factory=list, description="Superseded texts to delete permanently, also those that may vanish with a deleted entity"),
        restore_superseded: list[SupersededRestore] = Field(default_factory=list, description="Only to undo a deletion: complete superseded entries, as returned by a read"),
        move_superseded: dict[str, str] = Field(default_factory=dict, description="Deleted entity -> entity that takes over its superseded texts"),
        restore_info: list[OriginRestore] = Field(default_factory=list, description="Only to undo a deletion: date, agent and source of observations added in this change"),
        change_types: dict[str, TypeName] = Field(default_factory=dict, description="Entity name -> its new type"),
    ) -> ToolResult:
        """Apply several changes to the knowledge graph as one unit: either all of them or none.

        Use this for edits that belong together, such as merging two entities or splitting one. Locks and
        versions are always enforced here. If anything does not fit the current graph, nothing is written and
        the error lists every reason; read the entities again before the next attempt.
        An observation that is deleted from one entity and added to another with the same text keeps its
        date and source, and so does a relation (createdBy, runId, evidence) whose deleted end is replaced.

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
            dict: changeId, alreadyApplied, versions (new version per written entity), deleted,
                existingRelations (only if there are any: relations to create that existed, they stay unchanged),
                warnings (only if there are any, about unusual types)
        """
        logger.info(f"MCP tool: apply_changes ({change_id}, agent={agent_id})")
        try:
            result = await changes.apply_changes(change_id, agent_id, ChangeSet(
                expected_versions=expected_versions, create_entities=create_entities, add_observations=add_observations,
                create_relations=create_relations, delete_relations=delete_relations,
                delete_observations=delete_observations, delete_entities=delete_entities,
                supersede_observations=supersede_observations, purge_superseded=purge_superseded,
                restore_superseded=restore_superseded, move_superseded=move_superseded, restore_info=restore_info,
                change_types=change_types))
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

    if not changes.history:
        return

    @mcp.tool(
        name=namespace_prefix + "supersede_observations",
        annotations=ToolAnnotations(title="Supersede Observations", readOnlyHint=False,
                                     destructiveHint=False, idempotentHint=False, openWorldHint=True))
    async def supersede_observations(
        supersessions: list[ObservationSupersession] = Field(..., min_length=1, description="Which observations are replaced by which"),
        agent_id: Optional[str] = Field(default=None, description="Your agent id, stored as author and required to override your own active lock"),
    ) -> ToolResult:
        """Replace observations that are no longer current by new ones.

        Use this instead of deleting and adding when a fact has changed. Search and reads then only return the
        new text. The old one stays available through find_memories_by_name with include_superseded, together
        with its date, what replaced it and why. If an entity or an old text is not found, nothing is changed.

        Returns:
            list[dict]: Per entity its new version, the superseded and the added observations

        Example call:
        {
            "supersessions": [
                {
                    "entityName": "Alice Johnson",
                    "oldObservations": ["Lives in Seattle"],
                    "newObservations": ["Lives in Portland"],
                    "reason": "moved",
                    "source": "chat 2026-12-28"
                }
            ]
        }
        """
        logger.info(f"MCP tool: supersede_observations ({len(supersessions)} supersessions)")
        try:
            result = await changes.supersede_observations(supersessions, agent_id)
            return ToolResult(content=[TextContent(type="text", text=json.dumps(result, ensure_ascii=False))],
                              structured_content={"result": result})
        except ChangeRejected as e:
            raise ToolError(str(e))
        except Neo4jError as e:
            logger.error(f"Neo4j error superseding observations: {e}")
            raise ToolError(f"Neo4j error superseding observations, nothing was changed: {e}")
        except Exception as e:
            logger.error(f"Error superseding observations: {e}")
            raise ToolError(f"Error superseding observations: {e}")
