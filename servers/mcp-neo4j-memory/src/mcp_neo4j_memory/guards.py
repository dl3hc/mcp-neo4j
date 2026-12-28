import logging
from typing import Any, Dict, List, Optional

logger = logging.getLogger('mcp_neo4j_memory')
logger.setLevel(logging.INFO)

# Canonical relation vocabulary, mirrored from .claude/rules/neo4j-schema.md. This is a
# soft-typing-debt signal, not a hard allowlist - the schema doc explicitly invites new
# specific types ("add here before using"), so an off-vocabulary type is flagged in the
# response, never rejected outright. Keep this in sync with neo4j-schema.md by hand.
KNOWN_RELATION_TYPES = frozenset({
    "HAS_PART", "PART_OF", "DEPENDS_ON", "CAUSES", "PRECEDES", "OWNS", "USES",
    "CONNECTS_TO", "WORKS_ON", "LEADS", "PREFERS", "LOCATED_IN",
})

# Entity types in use, mirrored from neo4j-schema.md. Like the relation vocabulary only a signal, any other type is
# still accepted.
KNOWN_ENTITY_TYPES = frozenset({"project", "concept", "person", "preference"})

# From this size on, tidying up an entity is worth it. The Dream Engine consolidates from the same size: in smaller
# entities there is little to gain. The number of observations says little, many short ones are no problem.
LARGE_ENTITY_CHARS = 6000

# Jaro-Winkler similarity bar for the fuzzy-duplicate warning on newly created entities.
# Matches the char-similarity bar used for offline merging
# (char-similarity >= 0.90, same entity_type) - same number, live write-time warning instead
# of an offline consolidation pass.
DEDUP_SIMILARITY_THRESHOLD = 0.90


class GuardViolation(Exception):
    """Raised when one or more items in a write batch were blocked by a guard.

    Carries both the items that *did* succeed (already committed - there is no
    cross-item transaction, consistent with the pre-existing "no bulk atomicity" MCP
    contract) and the ones that were blocked, so the caller can report both instead of
    silently swallowing the partial failure.
    """

    def __init__(self, applied: List[Any], blocked: List[Dict[str, Any]], warnings: Optional[List[Dict[str, Any]]] = None):
        self.applied = applied
        self.blocked = blocked
        self.warnings = warnings or []
        super().__init__(f"{len(blocked)} item(s) blocked: {blocked}")


def is_self_loop(source: str, target: str) -> bool:
    return source == target


def relation_type_warning(relation_type: str) -> Optional[str]:
    """Typing-debt warning for RELATED_TO or any type outside the curated vocabulary. None if clean."""
    if relation_type == "RELATED_TO":
        return "RELATED_TO is a last-resort type - pick a specific type from neo4j-schema.md if one fits"
    if relation_type not in KNOWN_RELATION_TYPES:
        return (
            f"'{relation_type}' is not in the curated vocabulary (neo4j-schema.md) - "
            "add it there if it is a genuinely new relation shape"
        )
    return None


def entity_type_warning(entity_type: str) -> Optional[str]:
    """Warning for an entity type outside the usual ones, also if only the spelling differs. None if clean."""
    if entity_type in KNOWN_ENTITY_TYPES:
        return None
    if entity_type.lower() in KNOWN_ENTITY_TYPES:
        return f"entity type '{entity_type}' is usually written '{entity_type.lower()}'"
    return (
        f"'{entity_type}' is not one of the usual entity types ({', '.join(sorted(KNOWN_ENTITY_TYPES))}) - "
        "use the closest one, or add it to neo4j-schema.md if none fits"
    )


def size_hint(characters: int) -> Optional[str]:
    """Soft nudge (never a hard block) to tidy up an entity whose observations have become long."""
    if characters < LARGE_ENTITY_CHARS:
        return None
    return (
        f"the observations of this entity have {characters} characters - replace outdated ones and merge repetitions "
        "with supersede_observations. Split the entity only if it covers topics that are looked up independently."
    )


def dedup_hint(matches: List[Dict[str, Any]]) -> Optional[str]:
    """Soft nudge when a newly created entity's name is suspiciously close to an existing one.

    Never a hard block - two genuinely distinct concepts can have similar names, and only the
    calling model has the context to know whether this is the same thing under a slightly
    different name or a real, separate entity.
    """
    if not matches:
        return None
    best = matches[0]
    return (
        f"name is {best['similarity']:.2f} similar to existing entity '{best['name']}' "
        f"(type={best['type']}) - if this is the same concept, use add_observations on the "
        "existing entity instead of creating a near-duplicate"
    )


def take_write_lock(first: str, second: Optional[str] = None) -> str:
    """Cypher clause that takes Neo4j's own write lock on one or two nodes.

    Neo4j reads without locking. A guard that is checked before the first write therefore
    sees a state that a concurrent transaction may be changing, and several callers pass the
    same check. Embed this before the WITH that evaluates lock or version conditions.

    Two nodes are locked in name order, so that opposite edges (A->B and B->A) written at the
    same time wait for each other instead of deadlocking. For the same reason, callers sort
    batches by entity name.
    """
    nodes = f"[{first}]" if second is None else (
        f"CASE WHEN {first}.name < {second}.name THEN [{first}, {second}] ELSE [{second}, {first}] END"
    )
    return f"FOREACH (n IN {nodes} | SET n._lock_probe = true REMOVE n._lock_probe)"


def lock_guard_clause(var: str) -> str:
    """Cypher boolean expression: True if `var` is unlocked or locked by the requesting agent.

    Embed into a WITH clause; the query must supply $agent_id as a parameter.
    """
    return (
        f"({var}._lock_owner IS NULL OR {var}._lock_expires_at < timestamp() "
        f"OR {var}._lock_owner = $agent_id)"
    )


def dangling_target_clause(var: str) -> str:
    """Cypher boolean expression: True if `var` carries at least one observation.

    Enforces the pre-existing neo4j-schema.md rule "never link to an entity with no
    observations and no summary - populate the target first." Always enforced, regardless
    of the lock-enforcement rollout flag - this is a data-integrity rule, not a
    concurrency-safety one.
    """
    return f"(size(coalesce({var}.observations, [])) > 0)"


def enforce_gate(*conditions: str, enforce_param: str = "$enforce_locks") -> str:
    """Combine lock/version guard conditions with the enforcement rollout flag.

    While NEO4J_MEMORY_ENFORCE_LOCKS is false (default), the write always proceeds - the
    underlying `conditions` are still computed and returned so the caller can log what
    *would* have been blocked once hard enforcement is switched on.
    """
    joined = " AND ".join(f"({c})" for c in conditions) if conditions else "true"
    return f"({enforce_param} = false OR ({joined}))"
