"""Integration tests for apply_changes: one transaction, real concurrency.

Needs a real Neo4j with APOC: either Docker (testcontainers) or NEO4J_TEST_URI, see conftest.py.
"""

import asyncio
import json
import os

import pytest
import pytest_asyncio
from fastmcp import Client
from fastmcp.exceptions import ToolError
from neo4j import AsyncGraphDatabase

from mcp_neo4j_memory.changes import ChangeRejected, ChangeSet, Neo4jChanges
from mcp_neo4j_memory.locking import Neo4jLocking
from mcp_neo4j_memory.neo4j_memory import Entity, Neo4jMemory, ObservationAddition, Relation
from mcp_neo4j_memory.server import create_mcp_server

pytestmark = pytest.mark.asyncio
WRITERS = 6
ROUNDS = 10


@pytest_asyncio.fixture
async def driver():
    # No fallback URI on purpose: the cleanup below deletes every :Memory node.
    drv = AsyncGraphDatabase.driver(
        os.environ["NEO4J_URI"],
        auth=(os.environ.get("NEO4J_USERNAME", "neo4j"), os.environ.get("NEO4J_PASSWORD", "password")),
    )
    await asyncio.gather(*(drv.execute_query("RETURN 1") for _ in range(WRITERS)))
    yield drv
    await clear(drv)
    await drv.close()


async def clear(driver):
    await driver.execute_query("MATCH (n:Memory|MemoryChange|MemoryObservation) DETACH DELETE n")


@pytest_asyncio.fixture
async def memory(driver) -> Neo4jMemory:
    # Enforcement is off on purpose: apply_changes has to check locks and versions regardless.
    mem = Neo4jMemory(driver, enforce_locks=False)
    await mem.create_fulltext_index()
    await mem.ensure_constraints()
    await seed(mem)
    return mem


async def seed(memory):
    await clear(memory.driver)
    await memory.create_entities([Entity(name=n, type="concept", observations=[n.lower()]) for n in ("Keep", "Dup", "App", "Lib")])
    await memory.create_relations([Relation(source="App", relationType="USES", target="Dup"),
                                   Relation(source="Dup", relationType="DEPENDS_ON", target="Lib")])


async def graph(driver):
    nodes = await driver.execute_query("MATCH (n:Memory) RETURN n.name AS n, n.observations AS o, n._version AS v")
    edges = await driver.execute_query("MATCH (a)-[r]->(b) RETURN a.name AS s, type(r) AS t, b.name AS d")
    return ({r["n"]: (r["o"], r["v"]) for r in nodes.records}, sorted((r["s"], r["t"], r["d"]) for r in edges.records))


MERGE = dict(
    expected_versions={"Keep": 1, "Dup": 1},
    add_observations=[{"entityName": "Keep", "observations": ["dup"]}],
    create_relations=[{"source": "App", "relationType": "USES", "target": "Keep"},
                      {"source": "Keep", "relationType": "DEPENDS_ON", "target": "Lib"}],
    delete_relations=[{"source": "App", "relationType": "USES", "target": "Dup"},
                      {"source": "Dup", "relationType": "DEPENDS_ON", "target": "Lib"}],
    delete_entities=["Dup"],
)
MERGED = ({"Keep": (["keep", "dup"], 2), "App": (["app"], 1), "Lib": (["lib"], 1)},
          [("App", "USES", "Keep"), ("Keep", "DEPENDS_ON", "Lib")])


def apply(driver, change_id="c1", agent_id="me", **change):
    return Neo4jChanges(driver).apply_changes(change_id, agent_id, ChangeSet(**(change or MERGE)))


async def test_merge_through_the_mcp_tool(memory, driver):
    async with Client(create_mcp_server(memory)) as client:
        result = await client.call_tool("apply_changes", {"change_id": "c1", "agent_id": "me", **MERGE})
        assert result.structured_content == {"changeId": "c1", "alreadyApplied": False, "versions": {"Keep": 2}, "deleted": ["Dup"]}
        assert await graph(driver) == MERGED

        with pytest.raises(ToolError, match="nothing was changed") as e:
            await client.call_tool("apply_changes", {"change_id": "c2", "agent_id": "me", **MERGE})
        problems = json.loads(str(e.value).split("nothing was changed: ", 1)[1])
        assert {"entity": "Dup", "reason": "not found"} in problems
        # the bookkeeping is not part of the memory
        assert len((await client.call_tool("read_graph", {})).structured_content["entities"]) == 3
    assert await graph(driver) == MERGED


async def test_created_entity_equals_one_from_create_entities(memory, driver):
    await memory.create_entities([Entity(name="Old way", type="person", observations=["x"])])
    await apply(driver, create_entities=[{"name": "New way", "type": "person", "observations": ["x"]}])
    result = await driver.execute_query(
        "MATCH (n:person) RETURN labels(n) AS l, apoc.map.removeKey(properties(n), 'name') AS p")
    old, new = result.records
    assert sorted(old["l"]) == sorted(new["l"]) and old["p"] == new["p"]


async def test_repeated_change_is_applied_once(memory, driver):
    first = await apply(driver)
    assert await apply(driver) == {**first, "alreadyApplied": True}
    assert await graph(driver) == MERGED
    with pytest.raises(ChangeRejected, match="different change"):
        await apply(driver, expected_versions={"Keep": 2}, add_observations=[{"entityName": "Keep", "observations": ["x"]}])
    assert await graph(driver) == MERGED


async def test_rejected_change_can_be_repeated_with_the_same_id(memory, driver):
    await Neo4jLocking(driver).acquire_lock(["Lib"], "other")
    before = await graph(driver)
    with pytest.raises(ChangeRejected, match='"lockedBy": "other"'):
        await apply(driver)
    assert await graph(driver) == before
    await Neo4jLocking(driver).release_lock(["Lib"], "other")
    await apply(driver)
    assert await graph(driver) == MERGED


async def test_own_lock_does_not_block(memory, driver):
    await Neo4jLocking(driver).acquire_lock(["Keep", "Dup"], "me")
    await apply(driver)
    assert await graph(driver) == MERGED


@pytest.mark.parametrize("step", range(1, 14))
async def test_failure_at_any_step_leaves_nothing_behind(memory, driver, step, monkeypatch):
    before = await graph(driver)
    original = Neo4jChanges._apply

    async def failing(self, tx, *args):
        run, count = tx.run, 0

        async def counted(*a, **k):
            nonlocal count
            count += 1
            if count > step:
                raise ConnectionError("lost")
            return await run(*a, **k)
        monkeypatch.setattr(tx, "run", counted)
        return await original(self, tx, *args)
    monkeypatch.setattr(Neo4jChanges, "_apply", failing)
    with pytest.raises(ConnectionError):
        await apply(driver)
    assert await graph(driver) == before
    monkeypatch.setattr(Neo4jChanges, "_apply", original)
    assert (await apply(driver))["alreadyApplied"] is False


async def test_relation_added_after_the_read_is_not_lost(memory, driver):
    await memory.create_relations([Relation(source="Lib", relationType="USES", target="Dup")])
    before = await graph(driver)
    with pytest.raises(ChangeRejected, match="still has a relation"):
        await apply(driver)
    assert await graph(driver) == before


async def test_same_version_has_exactly_one_winner(memory, driver):
    for _ in range(ROUNDS):
        await seed(memory)
        results = await asyncio.gather(*(apply(
            driver, change_id=f"w{i}", expected_versions={"Keep": 1},
            add_observations=[{"entityName": "Keep", "observations": [f"w{i}"]}]) for i in range(WRITERS)), return_exceptions=True)
        assert sum(isinstance(r, dict) for r in results) == 1
        assert all(isinstance(r, (dict, ChangeRejected)) for r in results), results
        assert (await graph(driver))[0]["Keep"][1] == 2


async def test_same_id_at_the_same_time_is_applied_once(memory, driver):
    for _ in range(ROUNDS):
        await seed(memory)
        results = await asyncio.gather(*(apply(driver) for _ in range(WRITERS)))
        assert sorted(r["alreadyApplied"] for r in results) == [False] + [True] * (WRITERS - 1)
        assert await graph(driver) == MERGED


async def test_other_write_tools_at_the_same_time_lose_nothing(memory, driver):
    """Whoever comes first: the write of the other tool is either still there or was not accepted."""
    outcomes = set()
    for i in range(3 * ROUNDS):
        await seed(memory)

        async def later(call, delay):
            await asyncio.sleep(delay)
            return await call
        change, _, edge = await asyncio.gather(
            apply(driver), later(memory.add_observations([ObservationAddition(entityName="Keep", observations=["other"])]), i % 6 * 0.01),
            later(memory.create_relations([Relation(source="Lib", relationType="USES", target="Dup")]), i % 5 * 0.01),
            return_exceptions=True)
        nodes, edges = await graph(driver)
        applied = isinstance(change, dict)
        assert applied or isinstance(change, ChangeRejected), change
        assert "other" in nodes["Keep"][0]
        assert ("Dup" not in nodes) == applied
        assert (("Lib", "USES", "Dup") in edges) == (not isinstance(edge, Exception)), edge
        outcomes.add(applied)
    assert outcomes == {True, False}, "the test did not produce both orders"
