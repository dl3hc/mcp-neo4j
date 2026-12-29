import logging
from typing import Annotated, Any, Dict, List, Mapping, Optional, Set, Tuple

from neo4j import AsyncDriver, RoutingControl
from neo4j.exceptions import ClientError
from pydantic import BaseModel, Field, StringConstraints

from . import guards
from .history import ObservationInfo, OmitsUnset, SupersededObservation, describe, hashed, record_new, text_hash
from .embeddings import SemanticIndex
from .search_query import lucene_query, plain_query, search_terms, uses_syntax
from .search_ranking import WORD_HITS, best_first, fuse, words
from .usage_log import note, step

# Set up logging
logger = logging.getLogger('mcp_neo4j_memory')
logger.setLevel(logging.INFO)

# Types become labels, which cannot be passed as a query parameter: this pattern is the injection guard.
TypeName = Annotated[str, StringConstraints(min_length=1, pattern=r'^[A-Za-z_][A-Za-z0-9_]*$')]

# Who created a relation, stored as its properties. Only relations created by a program carry them.
ORIGIN_FIELDS = ("createdBy", "runId", "evidence")

# Models for our knowledge graph
class Entity(OmitsUnset):
    """Represents a memory entity in the knowledge graph.

    Example:
    {
        "name": "John Smith",
        "type": "person",
        "observations": ["Works at Neo4j", "Lives in San Francisco", "Expert in graph databases"]
    }
    """
    name: str = Field(
        description="Unique identifier/name for the entity. Should be descriptive and specific.",
        min_length=1,
        examples=["John Smith", "Neo4j Inc", "San Francisco"]
    )
    type: str = Field(
        description="Category or classification of the entity. Common types: 'person', 'company', 'location', 'concept', 'event'",
        min_length=1,
        examples=["person", "company", "location", "concept", "event"],
        pattern=r'^[A-Za-z_][A-Za-z0-9_]*$'
    )
    observations: List[str] = Field(
        description="List of facts, observations, or notes about this entity. Each observation should be a complete, standalone fact.",
        examples=[["Works at Neo4j", "Lives in San Francisco"], ["Headquartered in Sweden", "Graph database company"]]
    )
    expectedVersion: Optional[int] = Field(
        default=None,
        description="Optimistic-concurrency guard: if set, the write is rejected unless the entity's current _version matches. Read operations return the current value as version."
    )
    source: Optional[str] = Field(
        default=None,
        description="What the observations are based on, e.g. repo and commit, file or session. Stored with every observation that is new."
    )

class Relation(OmitsUnset):
    """Represents a relationship between two entities in the knowledge graph.

    Example:
    {
        "source": "John Smith",
        "target": "Neo4j Inc",
        "relationType": "WORKS_AT"
    }
    """
    omit_if_none = frozenset(ORIGIN_FIELDS)

    source: str = Field(
        description="Name of the source entity (must match an existing entity name exactly)",
        min_length=1,
        examples=["John Smith", "Neo4j Inc"]
    )
    target: str = Field(
        description="Name of the target entity (must match an existing entity name exactly)",
        min_length=1,
        examples=["Neo4j Inc", "San Francisco"]
    )
    relationType: str = Field(
        description="Type of relationship between source and target. Use descriptive, uppercase names with underscores.",
        min_length=1,
        examples=["WORKS_AT", "LIVES_IN", "MANAGES", "COLLABORATES_WITH", "LOCATED_IN"],
        pattern=r'^[A-Za-z_][A-Za-z0-9_]*$'
    )
    createdBy: Optional[str] = Field(
        default=None,
        description="Only for programs that create relations on their own: name of the program. Stored if the relation is new, an existing one stays as it is. When deleting, only a relation with the same value matches."
    )
    runId: Optional[str] = Field(default=None, description="Like createdBy: the run that created the relation")
    evidence: Optional[str] = Field(default=None, description="Like createdBy: the literal text the relation is based on")

    def origin(self) -> Dict[str, str]:
        """The origin fields that are set."""
        return stored_origin(self.__dict__)


def stored_origin(properties: Mapping[str, Any]) -> Dict[str, str]:
    """The origin of a relation from its properties. Anything else on it is not ours and left out."""
    return {k: properties[k] for k in ORIGIN_FIELDS if isinstance(properties.get(k), str)}


class StoredEntity(OmitsUnset):
    """An entity as read from the knowledge graph."""
    omit_if_none = frozenset({"observationInfo", "superseded", "omittedObservations"})

    name: str = Field(description="Unique name of the entity")
    type: str = Field(description="Category or classification of the entity")
    observations: List[str] = Field(description="Facts stored for this entity")
    version: int = Field(
        default=0,
        description="Current version, incremented by every write to the entity. Pass it as expectedVersion to detect changes made since this read."
    )
    observationInfo: Optional[List[ObservationInfo]] = Field(
        default=None, description="Date, author and source of the observations for which they are known")
    superseded: Optional[List[SupersededObservation]] = Field(
        default=None, description="Observations that have been replaced, only if asked for")
    omittedObservations: Optional[int] = Field(
        default=None, description="How many observations of this entity a search has left out")

class KnowledgeGraph(OmitsUnset):
    """Complete knowledge graph containing entities and their relationships."""
    omit_if_none = frozenset({"notice"})

    entities: List[StoredEntity] = Field(
        description="List of all entities in the knowledge graph",
        default=[]
    )
    relations: List[Relation] = Field(
        description="List of all relationships between entities",
        default=[]
    )
    notice: Optional[str] = Field(default=None, description="What the reader should know about this result")

class ObservationAddition(OmitsUnset):
    """Request to add new observations to an existing entity.

    Example:
    {
        "entityName": "John Smith",
        "observations": ["Recently promoted to Senior Engineer", "Speaks fluent German"]
    }
    """
    entityName: str = Field(
        description="Exact name of the existing entity to add observations to",
        min_length=1,
        examples=["John Smith", "Neo4j Inc"]
    )
    observations: List[str] = Field(
        description="New observations/facts to add to the entity. Each should be unique and informative.",
        min_length=1
    )
    expectedVersion: Optional[int] = Field(
        default=None,
        description="Optimistic-concurrency guard: if set, the write is rejected unless the entity's current _version matches."
    )
    source: Optional[str] = Field(
        default=None,
        description="What the observations are based on, e.g. repo and commit, file or session. Stored with every observation that is new."
    )

class ObservationDeletion(BaseModel):
    """Request to delete specific observations from an existing entity.

    Example:
    {
        "entityName": "John Smith",
        "observations": ["Old job title", "Outdated contact info"]
    }
    """
    entityName: str = Field(
        description="Exact name of the existing entity to remove observations from",
        min_length=1,
        examples=["John Smith", "Neo4j Inc"]
    )
    observations: List[str] = Field(
        description="Exact observation texts to delete from the entity (must match existing observations exactly)",
        min_length=1
    )
    expectedVersion: Optional[int] = Field(
        default=None,
        description="Optimistic-concurrency guard: if set, the write is rejected unless the entity's current _version matches."
    )

# Observations search_memories returns per hit unless told otherwise.
DEFAULT_SEARCH_OBSERVATIONS = 3

# Maximum number of relationships search_memories returns, no matter how many touch a hit.
MAX_SEARCH_RELATIONS = 50


def truncate_observation(text: str, max_chars: int) -> str:
    """Truncate a single observation to at most `max_chars` characters.

    Text longer than `max_chars` is cut to exactly that length and made to end with the
    " …[truncated]" marker. `max_chars <= 0` disables truncation (0 = full text).
    Pure function.
    """
    if max_chars <= 0 or len(text) <= max_chars:
        return text
    return text[:max_chars] + " …[truncated]"


def order_search_relations(relations: List[Dict[str, Any]], hit_names: Set[str]) -> List[Relation]:
    """Deduplicate, prioritize and cap the relationships returned by a search.

    `relations` are raw {source, target, relationType} maps from the search query; each one
    touches at least one search hit (the query guarantees that, including edges to
    non-hits so clients can keep exploring). Duplicates (same source/target/type) are
    removed, relationships between two hits come first, and at most MAX_SEARCH_RELATIONS
    are returned. Pure function.
    """
    seen: Set[Tuple[str, str, str]] = set()
    internal: List[Relation] = []
    external: List[Relation] = []
    for rel in relations:
        key = (rel["source"], rel["target"], rel["relationType"])
        if key in seen:
            continue
        seen.add(key)
        relation = Relation(source=key[0], target=key[1], relationType=key[2])
        if key[0] in hit_names and key[1] in hit_names:
            internal.append(relation)
        else:
            external.append(relation)
    return (internal + external)[:MAX_SEARCH_RELATIONS]


WORDS_ONLY = "Searched by words only, similar meanings are not available at the moment. If something is missing, try other words."

# $limit is passed as a query parameter, never string-concatenated.
HITS_BY_WORDS = """
            CALL db.index.fulltext.queryNodes('search', $query) yield node as entity, score
            WITH entity, score
            ORDER BY score DESC, entity.name ASC
            LIMIT $limit
"""
HITS_BY_NAME = """
            UNWIND range(0, size($names) - 1) AS position
            MATCH (entity:Memory { name: $names[position] })
            WITH entity, null AS score, position
            ORDER BY position
"""
RETURN_HITS = """
            WITH collect(entity) AS hits, collect(score) AS scores
            // No UNWIND over the relations: hits without any relation would vanish with it.
            RETURN [hit IN hits | {
                name: hit.name,
                type: hit.type,
                observations: hit.observations,
                version: coalesce(hit._version, 0)
            }] AS nodes,
            reduce(acc = [], hit IN hits | acc + [(hit)-[r]-() | {
                source: startNode(r).name,
                target: endNode(r).name,
                relationType: type(r)
            }]) AS relations, scores
"""


class Neo4jMemory:
    def __init__(self, neo4j_driver: AsyncDriver, enforce_locks: bool = False, history: bool = True,
                 semantic: Optional[SemanticIndex] = None):
        self.driver = neo4j_driver
        # Finds similar meanings, None: searches go by words only
        self.semantic = semantic
        # Whether date and source of observations are kept, see history.py
        self.history = history
        # Rollout flag (plan E): while False, guard violations are computed and reported
        # but never block the write - flip once lock behavior has been observed across
        # projects without surprises.
        self.enforce_locks = enforce_locks

    async def create_fulltext_index(self):
        """Create a fulltext search index for entities if it doesn't exist."""
        try:
            query = "CREATE FULLTEXT INDEX search IF NOT EXISTS FOR (m:Memory) ON EACH [m.name, m.type, m.observations];"
            await self.driver.execute_query(query, routing_control=RoutingControl.WRITE)
            logger.info("Created fulltext search index")
        except Exception as e:
            # Index might already exist, which is fine
            logger.debug(f"Fulltext index creation: {e}")

    async def ensure_constraints(self):
        """Create the :Memory(name) uniqueness constraint and the lock-expiry index.

        Without the uniqueness constraint, concurrent create_entities calls racing on the
        same new name can both pass MERGE's match-miss and create two nodes with the same
        name - the constraint makes that impossible at the storage layer instead of
        relying on application-level care.
        """
        try:
            await self.driver.execute_query(
                "CREATE CONSTRAINT memory_name_unique IF NOT EXISTS FOR (m:Memory) REQUIRE m.name IS UNIQUE",
                routing_control=RoutingControl.WRITE,
            )
            await self.driver.execute_query(
                "CREATE INDEX memory_lock_expiry IF NOT EXISTS FOR (m:Memory) ON (m._lock_expires_at)",
                routing_control=RoutingControl.WRITE,
            )
            await self.driver.execute_query(
                "CREATE CONSTRAINT memory_change_unique IF NOT EXISTS FOR (c:MemoryChange) REQUIRE c.id IS UNIQUE",
                routing_control=RoutingControl.WRITE,
            )
            await self.driver.execute_query(
                "CREATE CONSTRAINT memory_observation_unique IF NOT EXISTS FOR (c:MemoryObservation) REQUIRE (c.owner, c.textHash) IS UNIQUE",
                routing_control=RoutingControl.WRITE,
            )
            # The index of the constraint does not serve lookups by owner alone.
            await self.driver.execute_query(
                "CREATE INDEX memory_observation_owner IF NOT EXISTS FOR (c:MemoryObservation) ON (c.owner)",
                routing_control=RoutingControl.WRITE,
            )
            logger.info("Ensured :Memory(name) and :MemoryChange(id) uniqueness constraints and lock-expiry index")
        except Exception as e:
            logger.debug(f"Constraint/index creation: {e}")

    async def load_graph(self, filter_query: str = "*", include_superseded: bool = False):
        """Load the entire knowledge graph from Neo4j.

        With include_superseded, the entities also carry observationInfo and superseded.
        """
        logger.info("Loading knowledge graph from Neo4j")
        query = """
            CALL db.index.fulltext.queryNodes('search', $filter) yield node as entity, score
            OPTIONAL MATCH (entity)-[r]-(other)
            RETURN collect(distinct {
                name: entity.name,
                type: entity.type,
                observations: entity.observations,
                version: coalesce(entity._version, 0)
            }) as nodes,
            collect(distinct {
                source: startNode(r).name,
                target: endNode(r).name,
                relationType: type(r),
                properties: properties(r)
            }) as relations
        """

        result = await self.driver.execute_query(query, {"filter": filter_query}, routing_control=RoutingControl.READ)

        if not result.records:
            return KnowledgeGraph(entities=[], relations=[])

        record = result.records[0]
        nodes = record.get('nodes', list())
        rels = record.get('relations', list())

        companions: Dict[str, List[Dict[str, Any]]] = {}
        if include_superseded:
            history = await self.driver.execute_query(
                "MATCH (c:MemoryObservation) RETURN c.owner AS owner, collect(c {.*}) AS companions",
                routing_control=RoutingControl.READ)
            companions = {r["owner"]: r["companions"] for r in history.records}

        entities = [
            StoredEntity(
                name=node['name'],
                type=node['type'],
                observations=node.get('observations') or [],
                version=node.get('version') or 0,
                **(describe(companions.get(node['name'], []), node.get('observations') or [], True) if include_superseded else {}),
            )
            for node in nodes if node.get('name')
        ]

        relations = [
            Relation(
                source=rel['source'],
                target=rel['target'],
                relationType=rel['relationType'],
                **stored_origin(rel.get('properties') or {})
            )
            for rel in rels if rel.get('relationType')
        ]

        logger.debug(f"Loaded {len(entities)} entities and {len(relations)} relations")

        return KnowledgeGraph(entities=entities, relations=relations)

    async def _find_fuzzy_duplicates(self, name: str) -> List[Dict[str, Any]]:
        """Near-duplicate names for a just-created entity, via APOC Jaro-Winkler similarity.

        apoc.text.jaroWinklerDistance returns a DISTANCE (0.0 = identical, larger = less
        similar), not a similarity - the query converts it with `1 - distance` before the
        threshold comparison, so the threshold and the returned "similarity" values mean
        what their names say (higher = more similar).

        Read-only, best-effort: scans all :Memory nodes (fine at today's graph size; would
        need an ANN/embedding index instead of a full scan if the graph grows to the point
        this becomes a real cost - not needed yet).
        """
        query = """
        MATCH (other:Memory)
        WHERE other.name <> $name
        WITH other, 1 - apoc.text.jaroWinklerDistance(other.name, $name) AS similarity
        WHERE similarity >= $threshold
        RETURN other.name AS name, other.type AS type, similarity
        ORDER BY similarity DESC
        LIMIT 3
        """
        result = await self.driver.execute_query(
            query,
            {"name": name, "threshold": guards.DEDUP_SIMILARITY_THRESHOLD},
            routing_control=RoutingControl.READ,
        )
        return [
            {"name": r.get("name"), "type": r.get("type"), "similarity": r.get("similarity")}
            for r in result.records
        ]

    async def create_entities(self, entities: List[Entity], agent_id: Optional[str] = None) -> tuple[List[Entity], List[Dict[str, Any]]]:
        """Create multiple new entities in the knowledge graph.

        Raises GuardViolation if any entity is blocked by an active foreign lock or a
        version mismatch (enforce_locks=True) - applied entities are still committed
        (no cross-item transaction).
        """
        logger.info(f"Creating {len(entities)} entities")
        applied: List[Entity] = []
        blocked: List[Dict[str, Any]] = []
        warnings: List[Dict[str, Any]] = []

        for entity in entities:
            gate = guards.enforce_gate("gateOk")
            query = f"""
            WITH $entity as entity
            MERGE (e:Memory {{ name: entity.name }})
            ON CREATE SET e._version = 0, e._justCreated = true
            {guards.take_write_lock("e")}
            WITH e, entity, coalesce(e._justCreated, false) AS wasCreated
            REMOVE e._justCreated
            // Left over from an entity of the same name that a server without history has deleted.
            WITH e, entity, wasCreated
            OPTIONAL MATCH (left:MemoryObservation {{ owner: e.name }}) WHERE $history AND wasCreated
            WITH e, entity, wasCreated, collect(left) AS leftovers
            FOREACH (c IN leftovers | DELETE c)
            WITH e, entity, wasCreated,
                 {guards.lock_guard_clause("e")} AS unlocked,
                 ($expected_version IS NULL OR coalesce(e._version,0) = $expected_version) AS versionOk,
                 e._lock_owner AS ownerAtCheck,
                 e._lock_expires_at AS expiresAtCheck,
                 e._version AS versionAtCheck
            WITH e, entity, wasCreated, unlocked, versionOk, ownerAtCheck, expiresAtCheck, versionAtCheck,
                 (unlocked AND versionOk) AS gateOk,
                 [o IN entity.observations WHERE NOT o IN coalesce(e.observations, [])] AS newObs
            WITH e, entity, wasCreated, unlocked, versionOk, ownerAtCheck, expiresAtCheck, versionAtCheck,
                 gateOk, newObs,
                 reduce(sum = 0, o IN coalesce(e.observations, []) + newObs | sum + size(o)) AS characters,
                 [l IN labels(e) WHERE {gate} AND l = e.type AND NOT l IN ['Memory', entity.type]] AS oldLabels
            CALL apoc.create.removeLabels(e, oldLabels) YIELD node
            WITH e, entity, wasCreated, unlocked, versionOk, ownerAtCheck, expiresAtCheck, versionAtCheck,
                 gateOk, newObs, characters
            FOREACH (_ IN CASE WHEN {gate} THEN [1] ELSE [] END |
              SET e.observations = coalesce(e.observations, []) + newObs,
                  e._version = coalesce(e._version, 0) + 1,
                  e.type = entity.type
            )
            FOREACH (_ IN CASE WHEN {gate} THEN [1] ELSE [] END | SET e:`{entity.type}`)
            {record_new("e", gate, "$texts", "newObs", "$source")}
            FOREACH (_ IN CASE WHEN NOT ({gate}) AND wasCreated THEN [1] ELSE [] END | DETACH DELETE e)
            RETURN entity.name AS name,
                   ({gate}) AS wouldApply,
                   wasCreated AS wasCreated,
                   characters AS characters,
                   CASE WHEN NOT unlocked THEN ownerAtCheck END AS blockedByOwner,
                   CASE WHEN NOT unlocked THEN expiresAtCheck END AS blockedUntil,
                   CASE WHEN NOT versionOk THEN versionAtCheck END AS currentVersion
            """
            with step("write"):
                result = await self.driver.execute_query(
                    query,
                    {
                        "entity": entity.model_dump(exclude={"expectedVersion", "source"}),
                        "texts": hashed(entity.observations),
                        "source": entity.source,
                        "history": self.history,
                        "agent_id": agent_id,
                        "expected_version": entity.expectedVersion,
                        "enforce_locks": self.enforce_locks,
                    },
                    routing_control=RoutingControl.WRITE,
                )
            record = result.records[0]
            if record.get("wouldApply") or not self.enforce_locks:
                applied.append(entity)
                hint = guards.entity_type_warning(entity.type)
                if hint:
                    warnings.append({"entity": entity.name, "typeHint": hint})
                hint = guards.size_hint(record.get("characters") or 0)
                if hint:
                    warnings.append({"entity": entity.name, "sizeHint": hint})
                if record.get("wasCreated"):
                    with step("duplicates"):
                        dupes = await self._find_fuzzy_duplicates(entity.name)
                    hint = guards.dedup_hint(dupes)
                    if hint:
                        warnings.append({"entity": entity.name, "dedupHint": hint})
            else:
                blocked.append({
                    "name": entity.name,
                    "blockedByOwner": record.get("blockedByOwner"),
                    "blockedUntil": record.get("blockedUntil"),
                    "currentVersion": record.get("currentVersion"),
                })
            if not record.get("wouldApply"):
                logger.warning(f"create_entities: guard would have blocked '{entity.name}' (enforce_locks={self.enforce_locks})")

        if blocked:
            raise guards.GuardViolation(applied=applied, blocked=blocked, warnings=warnings)
        return applied, warnings

    async def create_relations(self, relations: List[Relation], agent_id: Optional[str] = None) -> tuple[List[Relation], List[Dict[str, Any]]]:
        """Create multiple new relations between entities."""
        logger.info(f"Creating {len(relations)} relations")
        applied: List[Relation] = []
        blocked: List[Dict[str, Any]] = []
        warnings: List[Dict[str, Any]] = []

        for relation in relations:
            if guards.is_self_loop(relation.source, relation.target):
                blocked.append({
                    "source": relation.source, "target": relation.target,
                    "relationType": relation.relationType, "reason": "self-loop rejected",
                })
                continue

            type_warning = guards.relation_type_warning(relation.relationType)
            if type_warning:
                warnings.append({"relation": relation.model_dump(), "warning": type_warning})

            gate = guards.enforce_gate(
                guards.lock_guard_clause("from"), guards.lock_guard_clause("to"),
            )
            query = f"""
            WITH $relation as relation
            MATCH (from:Memory),(to:Memory)
            WHERE from.name = relation.source
            AND  to.name = relation.target
            {guards.take_write_lock("from", "to")}
            WITH from, to, relation,
                 ({guards.lock_guard_clause("from")} AND {guards.lock_guard_clause("to")}) AS unlocked,
                 {guards.dangling_target_clause("to")} AS targetHasContent
            FOREACH (_ IN CASE WHEN targetHasContent AND {gate} THEN [1] ELSE [] END |
              MERGE (from)-[r:`{relation.relationType}`]->(to)
              ON CREATE SET r += $origin
            )
            RETURN unlocked, targetHasContent,
                   from._lock_owner AS fromOwner, from._lock_expires_at AS fromExpiresAt,
                   to._lock_owner AS toOwner, to._lock_expires_at AS toExpiresAt
            """
            result = await self.driver.execute_query(
                query,
                {"relation": relation.model_dump(), "origin": relation.origin(), "agent_id": agent_id,
                 "enforce_locks": self.enforce_locks},
                routing_control=RoutingControl.WRITE,
            )
            if not result.records:
                blocked.append({
                    "source": relation.source, "target": relation.target,
                    "relationType": relation.relationType, "reason": "source or target entity not found",
                })
                continue
            record = result.records[0]
            unlocked = record.get("unlocked")
            target_ok = record.get("targetHasContent")
            would_apply = bool(unlocked) and bool(target_ok)
            if not target_ok:
                blocked.append({
                    "source": relation.source, "target": relation.target,
                    "relationType": relation.relationType,
                    "reason": "dangling target (target has no observations) - populate the target first",
                })
                continue
            if would_apply or not self.enforce_locks:
                applied.append(relation)
            else:
                blocked.append({
                    "source": relation.source, "target": relation.target,
                    "relationType": relation.relationType, "reason": "locked",
                    "blockedByOwner": record.get("fromOwner") or record.get("toOwner"),
                    "blockedUntil": record.get("fromExpiresAt") or record.get("toExpiresAt"),
                })
            if not unlocked:
                logger.warning(
                    f"create_relations: guard would have blocked {relation.source}->{relation.target} "
                    f"(enforce_locks={self.enforce_locks})"
                )

        if blocked:
            raise guards.GuardViolation(applied=applied, blocked=blocked, warnings=warnings)
        return applied, warnings

    async def add_observations(self, observations: List[ObservationAddition], agent_id: Optional[str] = None) -> tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
        """Add new observations to existing entities."""
        logger.info(f"Adding observations to {len(observations)} entities")
        # Gate on the values computed once below: re-reading e._version here would reject the
        # second item for the same entity, although it is reported as applied.
        gate = guards.enforce_gate("unlocked", "versionOk")
        query = f"""
        UNWIND $observations as obs
        MATCH (e:Memory {{ name: obs.entityName }})
        {guards.take_write_lock("e")}
        WITH e, obs,
             {guards.lock_guard_clause("e")} AS unlocked,
             (obs.expectedVersion IS NULL OR coalesce(e._version,0) = obs.expectedVersion) AS versionOk,
             [o in obs.observations WHERE NOT o IN coalesce(e.observations,[])] as new
        FOREACH (_ IN CASE WHEN {gate} THEN [1] ELSE [] END |
          SET e.observations = coalesce(e.observations,[]) + new,
              e._version = coalesce(e._version,0) + 1
        )
        {record_new("e", gate, "obs.texts", "new", "obs.source")}
        RETURN e.name as name, (unlocked AND versionOk) as wouldApply, new,
               reduce(sum = 0, o IN coalesce(e.observations,[]) | sum + size(o)) as characters,
               CASE WHEN NOT unlocked THEN e._lock_owner END as blockedByOwner,
               CASE WHEN NOT unlocked THEN e._lock_expires_at END as blockedUntil,
               CASE WHEN NOT versionOk THEN e._version END as currentVersion
        """
        result = await self.driver.execute_query(
            query,
            {
                "observations": [{**obs.model_dump(), "source": obs.source, "texts": hashed(obs.observations)}
                                 for obs in sorted(observations, key=lambda o: o.entityName)],
                "agent_id": agent_id,
                "history": self.history,
                "enforce_locks": self.enforce_locks,
            },
            routing_control=RoutingControl.WRITE,
        )

        applied: List[Dict[str, Any]] = []
        blocked: List[Dict[str, Any]] = []
        warnings: List[Dict[str, Any]] = []
        for record in result.records:
            would_apply = record.get("wouldApply")
            if would_apply or not self.enforce_locks:
                applied.append({"entityName": record.get("name"), "addedObservations": record.get("new")})
                hint = guards.size_hint(record.get("characters") or 0)
                if hint:
                    warnings.append({"entity": record.get("name"), "sizeHint": hint})
            else:
                blocked.append({
                    "entityName": record.get("name"),
                    "blockedByOwner": record.get("blockedByOwner"),
                    "blockedUntil": record.get("blockedUntil"),
                    "currentVersion": record.get("currentVersion"),
                })
            if not would_apply:
                logger.warning(f"add_observations: guard would have blocked '{record.get('name')}' (enforce_locks={self.enforce_locks})")

        if blocked:
            raise guards.GuardViolation(applied=applied, blocked=blocked, warnings=warnings)
        return applied, warnings

    async def delete_entities(self, entity_names: List[str], agent_id: Optional[str] = None) -> None:
        """Delete multiple entities and their associated relations."""
        logger.info(f"Deleting {len(entity_names)} entities")
        gate = guards.enforce_gate(guards.lock_guard_clause("e"))
        query = f"""
        UNWIND $entities as name
        MATCH (e:Memory {{ name: name }})
        {guards.take_write_lock("e")}
        WITH e, name, {guards.lock_guard_clause("e")} AS unlocked
        OPTIONAL MATCH (c:MemoryObservation {{ owner: name }}) WHERE $history
        WITH e, name, unlocked, collect(c) AS companions
        FOREACH (c IN CASE WHEN {gate} THEN companions ELSE [] END | DELETE c)
        FOREACH (_ IN CASE WHEN {gate} THEN [1] ELSE [] END | DETACH DELETE e)
        RETURN name, (unlocked OR NOT $enforce_locks) as wouldApply, unlocked
        """
        result = await self.driver.execute_query(
            query,
            {"entities": sorted(entity_names), "agent_id": agent_id, "enforce_locks": self.enforce_locks,
             "history": self.history},
            routing_control=RoutingControl.WRITE,
        )

        blocked = [
            {"name": r.get("name")}
            for r in result.records
            if not r.get("wouldApply")
        ]
        for r in result.records:
            if not r.get("unlocked"):
                logger.warning(f"delete_entities: guard would have blocked '{r.get('name')}' (enforce_locks={self.enforce_locks})")
        if blocked:
            raise guards.GuardViolation(applied=[], blocked=blocked)
        logger.info(f"Successfully deleted {len(entity_names)} entities")

    async def delete_observations(self, deletions: List[ObservationDeletion], agent_id: Optional[str] = None) -> None:
        """Delete specific observations from entities."""
        logger.info(f"Deleting observations from {len(deletions)} entities")
        gate = guards.enforce_gate("unlocked", "versionOk")
        query = f"""
        UNWIND $deletions as d
        MATCH (e:Memory {{ name: d.entityName }})
        {guards.take_write_lock("e")}
        WITH e, d,
             {guards.lock_guard_clause("e")} AS unlocked,
             (d.expectedVersion IS NULL OR coalesce(e._version,0) = d.expectedVersion) AS versionOk,
             [t IN d.texts WHERE t.text IN coalesce(e.observations,[]) | t.hash] AS removed
        FOREACH (_ IN CASE WHEN {gate} THEN [1] ELSE [] END |
          SET e.observations = [o in coalesce(e.observations,[]) WHERE NOT o in d.observations],
              e._version = coalesce(e._version,0) + 1
        )
        WITH e, unlocked, versionOk, removed
        OPTIONAL MATCH (c:MemoryObservation {{ owner: e.name }})
        WHERE $history AND {gate} AND c.textHash IN removed
        WITH e, unlocked, versionOk, collect(c) AS companions
        FOREACH (c IN companions | DELETE c)
        RETURN e.name as name, (unlocked AND versionOk) as wouldApply, unlocked, versionOk
        """
        result = await self.driver.execute_query(
            query,
            {
                "deletions": [{**deletion.model_dump(), "texts": hashed(deletion.observations)}
                              for deletion in sorted(deletions, key=lambda d: d.entityName)],
                "agent_id": agent_id,
                "history": self.history,
                "enforce_locks": self.enforce_locks,
            },
            routing_control=RoutingControl.WRITE,
        )

        blocked = [
            {"entityName": r.get("name")}
            for r in result.records
            if not r.get("wouldApply")
        ]
        for r in result.records:
            if not (r.get("unlocked") and r.get("versionOk")):
                logger.warning(f"delete_observations: guard would have blocked '{r.get('name')}' (enforce_locks={self.enforce_locks})")
        if blocked:
            raise guards.GuardViolation(applied=[], blocked=blocked)
        logger.info(f"Successfully deleted observations from {len(deletions)} entities")

    async def delete_relations(self, relations: List[Relation], agent_id: Optional[str] = None) -> None:
        """Delete multiple relations from the graph."""
        logger.info(f"Deleting {len(relations)} relations")
        blocked: List[Dict[str, Any]] = []
        gate = guards.enforce_gate(guards.lock_guard_clause("source"), guards.lock_guard_clause("target"))
        for relation in relations:
            query = f"""
            WITH $relation as relation
            MATCH (source:Memory)-[r:`{relation.relationType}`]->(target:Memory)
            WHERE source.name = relation.source
            AND target.name = relation.target
            AND all(key IN keys($origin) WHERE properties(r)[key] = $origin[key])
            {guards.take_write_lock("source", "target")}
            WITH source, target, r,
                 ({guards.lock_guard_clause("source")} AND {guards.lock_guard_clause("target")}) AS unlocked
            FOREACH (_ IN CASE WHEN {gate} THEN [1] ELSE [] END | DELETE r)
            RETURN unlocked
            """
            result = await self.driver.execute_query(
                query,
                {"relation": relation.model_dump(), "origin": relation.origin(), "agent_id": agent_id,
                 "enforce_locks": self.enforce_locks},
                routing_control=RoutingControl.WRITE,
            )
            if result.records and not result.records[0].get("unlocked") and self.enforce_locks:
                blocked.append({"source": relation.source, "target": relation.target, "relationType": relation.relationType})
            elif result.records and not result.records[0].get("unlocked"):
                logger.warning(
                    f"delete_relations: guard would have blocked {relation.source}->{relation.target} "
                    f"(enforce_locks={self.enforce_locks})"
                )
        if blocked:
            raise guards.GuardViolation(applied=[], blocked=blocked)
        logger.info(f"Successfully deleted {len(relations)} relations")

    async def read_graph(self, include_superseded: bool = False) -> KnowledgeGraph:
        """Read the entire knowledge graph."""
        return await self.load_graph(include_superseded=include_superseded)

    async def search_memories(self, query: str, limit: int = 8, max_observation_chars: int = 300,
                              max_observations: int = DEFAULT_SEARCH_OBSERVATIONS) -> KnowledgeGraph:
        """Search for memories by words and, if embeddings are available, by meaning.

        Returns only the `limit` best matches (the output order is the ranking: by words
        the fulltext score, ties broken by name, otherwise both rankings merged, see fuse). Of each match, only the `max_observations`
        observations that fit the query best are returned (best first, 0 = all) and
        `omittedObservations` counts the others, each truncated to
        `max_observation_chars` characters (0 = no truncation). Relationships touching a
        match are included (at most MAX_SEARCH_RELATIONS, matches-to-matches first), also
        to non-matches so clients can keep exploring. Use find_memories_by_name for the
        full, exact observation texts (needed as input to delete_observations).
        """
        logger.info(f"Searching for memories with query: '{query}' (limit={limit}, max_observation_chars={max_observation_chars})")
        similar = notice = None
        ranking: Optional[List[str]] = None
        # A single word is mostly a name or an identifier: it is looked up, similar texts only help if it is not found.
        # Whoever uses search syntax gets exactly what it says.
        single = len(query.split()) == 1
        if self.semantic is not None and self.semantic.installed and not uses_syntax(query):
            with step("words"):
                words_hits = await self._names_by_words(query, max(limit, WORD_HITS))
            if not (single and words_hits):
                similar = await self.semantic.similar(query)
                if similar is None:
                    notice = WORDS_ONLY
                else:
                    by_vector = sorted(similar, key=lambda name: (-max(similar[name].values()), name))
                    ranking = fuse(by_vector, words_hits, max(limit, WORD_HITS))
                    exact = [name for name in words_hits if words(name) == words(query)]
                    ranking = list(dict.fromkeys(exact + ranking))[:limit]

        if ranking is None:
            with step("words and load"):
                result = await self._fulltext(HITS_BY_WORDS + RETURN_HITS, query, limit)
        else:
            with step("load"):
                result = await self.driver.execute_query(HITS_BY_NAME + RETURN_HITS, {"names": ranking},
                                                         routing_control=RoutingControl.READ)

        if notice:
            note(wordsOnly=True)
        if not result.records:
            return KnowledgeGraph(entities=[], relations=[], notice=notice)

        nodes = result.records[0].get('nodes', list()) or list()
        relations = result.records[0].get('relations', list()) or list()

        nodes = [node for node in nodes if node.get('name')]
        entities = []
        for node, order in zip(nodes, best_first([node.get('observations') or [] for node in nodes], search_terms(query))):
            scores = (similar or {}).get(node['name'])
            if scores:
                hashes = [text_hash(text) for text in node['observations']]
                known = [i for i in range(len(hashes)) if hashes[i] in scores]
                order = fuse(sorted(known, key=lambda i: -scores[hashes[i]]), order, len(order))
            shown = order[:max_observations] if max_observations > 0 else order
            entities.append(StoredEntity(
                name=node['name'],
                type=node['type'],
                observations=[truncate_observation(node['observations'][i], max_observation_chars) for i in shown],
                version=node.get('version') or 0,
                omittedObservations=len(order) - len(shown) or None,
            ))

        if ranking is None:
            note(scoreBy="words", scores=result.records[0].get("scores") or [])
        else:
            note(scoreBy="meaning",
                 scores=[max(similar.get(entity.name, {}).values(), default=None) for entity in entities])

        hit_names = {entity.name for entity in entities}
        ordered_relations = order_search_relations(relations, hit_names)

        logger.debug(f"Search returned {len(entities)} entities and {len(ordered_relations)} relations")
        return KnowledgeGraph(entities=entities, relations=ordered_relations, notice=notice)

    async def _fulltext(self, cypher: str, query: str, limit: int):
        """Run a query on the fulltext index, as plain text if Lucene rejects the syntax."""
        async def search(text: str):
            return await self.driver.execute_query(
                cypher, {"query": text, "limit": limit}, routing_control=RoutingControl.READ)

        try:
            return await search(lucene_query(query))
        except ClientError as e:
            # Neo4j reports syntax errors with the same code as other errors, so any of them is tried again.
            logger.info(f"Searching again as plain text, the query was rejected: {e}")
            return await search(plain_query(query))

    async def _names_by_words(self, query: str, limit: int) -> List[str]:
        result = await self._fulltext(HITS_BY_WORDS + "RETURN entity.name AS name", query, limit)
        return [record["name"] for record in result.records if record["name"]]

    async def find_memories_by_name(self, names: List[str], include_superseded: bool = False) -> KnowledgeGraph:
        """Find specific memories by their names. This does not use fulltext search."""
        logger.info(f"Finding {len(names)} memories by name")
        query = """
        MATCH (e:Memory)
        WHERE e.name IN $names
        OPTIONAL MATCH (c:MemoryObservation { owner: e.name }) WHERE $history
        RETURN  e.name as name,
                e.type as type,
                e.observations as observations,
                coalesce(e._version, 0) as version,
                collect(c {.*}) as companions
        """
        result_nodes = await self.driver.execute_query(
            query, {"names": names, "history": self.history}, routing_control=RoutingControl.READ)
        entities: list[StoredEntity] = list()
        for record in result_nodes.records:
            entities.append(StoredEntity(
                name=record['name'],
                type=record['type'],
                observations=record.get('observations') or [],
                version=record.get('version') or 0,
                **describe(record.get('companions') or [], record.get('observations') or [], include_superseded),
            ))

        # Get relations for found entities
        relations: list[Relation] = list()
        if entities:
            query = """
            MATCH (source:Memory)-[r]->(target:Memory)
            WHERE source.name IN $names OR target.name IN $names
            RETURN  source.name as source,
                    target.name as target,
                    type(r) as relationType,
                    properties(r) as properties
            """
            result_relations = await self.driver.execute_query(query, {"names": names}, routing_control=RoutingControl.READ)
            for record in result_relations.records:
                relations.append(Relation(
                    source=record["source"],
                    target=record["target"],
                    relationType=record["relationType"],
                    **stored_origin(record.get("properties") or {})
                ))

        logger.info(f"Found {len(entities)} entities and {len(relations)} relations")
        return KnowledgeGraph(entities=entities, relations=relations)
