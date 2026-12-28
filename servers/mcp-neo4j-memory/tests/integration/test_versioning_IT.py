"""Integration tests for the version check (expectedVersion) and locks under real concurrency.

Needs a real Neo4j with APOC: either Docker (testcontainers) or NEO4J_TEST_URI, see conftest.py.
"""

import asyncio
import os

import pytest
import pytest_asyncio
from neo4j import AsyncGraphDatabase

from mcp_neo4j_memory.guards import GuardViolation
from mcp_neo4j_memory.locking import Neo4jLocking
from mcp_neo4j_memory.neo4j_memory import (
    Entity,
    Neo4jMemory,
    ObservationAddition,
    ObservationDeletion,
    Relation,
)

WRITERS = 6
ROUNDS = 15


@pytest_asyncio.fixture
async def driver():
    # No fallback URI on purpose: the cleanup below deletes every :Memory node.
    drv = AsyncGraphDatabase.driver(
        os.environ["NEO4J_URI"],
        auth=(os.environ.get("NEO4J_USERNAME", "neo4j"), os.environ.get("NEO4J_PASSWORD", "password")),
    )
    # Open the connections up front, otherwise the first writer is done before the others start.
    await asyncio.gather(*(drv.execute_query("RETURN 1") for _ in range(WRITERS)))
    yield drv
    await drv.execute_query("MATCH (n:Memory|MemoryObservation) DETACH DELETE n")
    await drv.close()


@pytest_asyncio.fixture
async def memory(driver) -> Neo4jMemory:
    mem = Neo4jMemory(driver, enforce_locks=True)
    await mem.create_fulltext_index()
    await mem.ensure_constraints()
    return mem


async def reset(driver, observations=()):
    await driver.execute_query(
        "MERGE (n:Memory {name: 'Hot'}) SET n.type = 'thing', n.observations = $obs, n._version = 5",
        {"obs": list(observations)},
    )


async def state(driver):
    result = await driver.execute_query("MATCH (n:Memory {name: 'Hot'}) RETURN n.observations AS obs, n._version AS v")
    return result.records[0]["obs"], result.records[0]["v"]


async def succeeded(call) -> bool:
    try:
        await call
        return True
    except GuardViolation:
        return False


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["add_observations", "delete_observations", "create_entities"])
async def test_same_expected_version_has_exactly_one_winner(memory, driver, tool):
    def write(i):
        if tool == "add_observations":
            return memory.add_observations([ObservationAddition(entityName="Hot", observations=[f"new{i}"], expectedVersion=5)])
        if tool == "delete_observations":
            return memory.delete_observations([ObservationDeletion(entityName="Hot", observations=[f"o{i}"], expectedVersion=5)])
        return memory.create_entities([Entity(name="Hot", type="thing", observations=[f"new{i}"], expectedVersion=5)])

    before = [f"o{i}" for i in range(WRITERS)]
    for _ in range(ROUNDS):
        await reset(driver, before)
        wins = await asyncio.gather(*(succeeded(write(i)) for i in range(WRITERS)))
        observations, version = await state(driver)
        assert wins.count(True) == 1
        assert version == 6
        assert len(observations) == WRITERS + (-1 if tool == "delete_observations" else 1)


@pytest.mark.asyncio
async def test_unconditional_writes_all_land(memory, driver):
    for _ in range(ROUNDS):
        await reset(driver)
        await asyncio.gather(*(
            memory.add_observations([ObservationAddition(entityName="Hot", observations=[f"o{i}"])]) for i in range(WRITERS)
        ))
        observations, version = await state(driver)
        assert sorted(observations) == [f"o{i}" for i in range(WRITERS)]
        assert version == 5 + WRITERS


@pytest.mark.asyncio
async def test_write_never_slips_past_a_lock_taken_concurrently(memory, driver):
    """Whoever comes first: a write reported as successful happened before the lock was granted."""
    locking = Neo4jLocking(driver)
    for _ in range(ROUNDS * 2):
        await reset(driver)
        await driver.execute_query("MATCH (n:Memory {name: 'Hot'}) REMOVE n._lock_owner, n._lock_expires_at")
        lock, wrote = await asyncio.gather(
            locking.acquire_lock(["Hot"], "owner"),
            succeeded(memory.add_observations([ObservationAddition(entityName="Hot", observations=["x"])], agent_id="other")),
        )
        assert lock[0]["acquired"] is True
        assert lock[0]["version"] == (6 if wrote else 5)


@pytest.mark.asyncio
async def test_same_entity_twice_in_one_call_applies_both(memory, driver):
    await reset(driver, ["a", "b"])
    await memory.add_observations([
        ObservationAddition(entityName="Hot", observations=["c"], expectedVersion=5),
        ObservationAddition(entityName="Hot", observations=["d"], expectedVersion=5),
    ])
    observations, version = await state(driver)
    assert observations == ["a", "b", "c", "d"]
    await memory.delete_observations([
        ObservationDeletion(entityName="Hot", observations=["a"], expectedVersion=version),
        ObservationDeletion(entityName="Hot", observations=["b"], expectedVersion=version),
    ])
    assert (await state(driver))[0] == ["c", "d"]


@pytest.mark.asyncio
async def test_crossing_relations_and_deletes_do_not_deadlock(memory, driver):
    pair = [Entity(name=n, type="thing", observations=["x"]) for n in ("P", "Q")]
    there = Relation(source="P", target="Q", relationType="USES")
    back = Relation(source="Q", target="P", relationType="USES")
    for _ in range(ROUNDS):
        await memory.create_entities(pair)
        await asyncio.gather(*(memory.create_relations([r]) for r in (there, back) * 3))
        count = await driver.execute_query("MATCH (:Memory)-[r:USES]->(:Memory) RETURN count(r) AS c")
        assert count.records[0]["c"] == 2
        await asyncio.gather(*(memory.delete_relations([r]) for r in (there, back) * 3))
        await asyncio.gather(memory.delete_entities(["P", "Q"]), memory.delete_entities(["Q", "P"]))
        left = await driver.execute_query("MATCH (n:Memory) WHERE n.name IN ['P', 'Q'] RETURN count(n) AS c")
        assert left.records[0]["c"] == 0


@pytest.mark.asyncio
async def test_reads_return_the_version_to_expect(memory, driver):
    await memory.create_entities([Entity(name="Hot", type="thing", observations=["a"])])
    await memory.add_observations([ObservationAddition(entityName="Hot", observations=["b"])])
    await driver.execute_query("CREATE (:Memory {name: 'Legacy', type: 'thing', observations: ['x']})")
    for graph in (
        await memory.read_graph(),
        await memory.find_memories_by_name(["Hot", "Legacy"]),
        await memory.search_memories("thing"),
    ):
        versions = {e.name: e.version for e in graph.entities}
        assert versions == {"Hot": 2, "Legacy": 0}
    for name, version in versions.items():
        await memory.add_observations([ObservationAddition(entityName=name, observations=["c"], expectedVersion=version)])
