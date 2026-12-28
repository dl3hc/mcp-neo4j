"""Integration tests: origin of relations (createdBy, runId, evidence), changing the type of an entity, type hints.

Needs a real Neo4j with APOC: either Docker (testcontainers) or NEO4J_TEST_URI, see conftest.py.
"""

import json
import os

import pytest
import pytest_asyncio
from fastmcp import Client
from fastmcp.exceptions import ToolError
from neo4j import AsyncGraphDatabase

from mcp_neo4j_memory.changes import ChangeRejected, ChangeSet, Neo4jChanges
from mcp_neo4j_memory.neo4j_memory import Entity, Neo4jMemory, Relation
from mcp_neo4j_memory.server import create_mcp_server
from mcp_neo4j_memory.traversal import Neo4jTraversal

pytestmark = pytest.mark.asyncio

ORIGIN = {"createdBy": "engine", "runId": "run-1", "evidence": "App runs on Lib"}


def rel(source, kind, target, **origin):
    return {"source": source, "relationType": kind, "target": target, **origin}


@pytest_asyncio.fixture
async def memory():
    driver = AsyncGraphDatabase.driver(
        os.environ["NEO4J_URI"], auth=(os.environ["NEO4J_USERNAME"], os.environ["NEO4J_PASSWORD"]))
    clear = "MATCH (n:Memory|MemoryChange|MemoryObservation) DETACH DELETE n"
    await driver.execute_query(clear)
    mem = Neo4jMemory(driver)
    await mem.create_fulltext_index()
    await mem.ensure_constraints()
    await mem.create_entities([Entity(name=n, type="concept", observations=[n.lower()]) for n in ("App", "Lib", "Dup", "Keep")])
    yield mem
    await driver.execute_query(clear)
    await driver.close()


async def apply(memory, change_id, **change):
    return await Neo4jChanges(memory.driver).apply_changes(change_id, "agent", ChangeSet(**change))


async def relations(memory):
    graph = await memory.read_graph()
    return sorted((r.model_dump() for r in graph.relations), key=str)


async def labels(memory, name):
    result = await memory.driver.execute_query("MATCH (e:Memory {name: $n}) RETURN labels(e) AS l, e.type AS t", n=name)
    return set(result.records[0]["l"]), result.records[0]["t"]


async def test_origin_is_stored_and_read(memory):
    await memory.create_relations([Relation(**rel("App", "USES", "Lib", **ORIGIN)), Relation(**rel("App", "USES", "Dup"))])
    expected = sorted([rel("App", "USES", "Lib", **ORIGIN), rel("App", "USES", "Dup")], key=str)
    assert await relations(memory) == expected
    found = await memory.find_memories_by_name(["App"])
    assert sorted((r.model_dump() for r in found.relations), key=str) == expected
    # Without null values for relations that have no origin, and searches stay small.
    assert "null" not in json.dumps([r.model_dump() for r in found.relations])
    assert "evidence" not in (await memory.search_memories("app")).model_dump_json()

    traversal = Neo4jTraversal(memory.driver)
    [short] = await traversal.get_neighbors(["Lib"], depth=1)
    assert short["relations"] == [rel("App", "USES", "Lib", createdBy="engine", runId="run-1")]
    [full] = await traversal.get_neighbors(["Lib"], depth=1, include_observations=True)
    assert full["relations"] == [rel("App", "USES", "Lib", **ORIGIN)]


async def test_existing_relation_stays_as_it_is(memory):
    await memory.create_relations([Relation(**rel("App", "USES", "Lib"))])
    await memory.create_relations([Relation(**rel("App", "USES", "Lib", **ORIGIN))])
    result = await apply(memory, "c1", create_relations=[rel("App", "USES", "Lib", **ORIGIN), rel("App", "USES", "Dup", **ORIGIN)])
    assert result["existingRelations"] == [["App", "USES", "Lib"]]
    assert await relations(memory) == sorted([rel("App", "USES", "Lib"), rel("App", "USES", "Dup", **ORIGIN)], key=str)


async def test_undo_a_run(memory):
    others = [rel("App", "USES", "Keep"), rel("Keep", "USES", "Lib", **{**ORIGIN, "runId": "run-2"})]
    await apply(memory, "c1", create_relations=[rel("App", "USES", "Lib", **ORIGIN), rel("Dup", "USES", "Lib", **ORIGIN), *others])
    run = [r for r in await relations(memory) if r.get("runId") == "run-1"]
    assert len(run) == 2
    await apply(memory, "c2", delete_relations=run)
    assert await relations(memory) == sorted(others, key=str)


async def test_only_the_relation_with_this_origin_is_deleted(memory):
    await memory.create_relations([Relation(**rel("App", "USES", "Lib")), Relation(**rel("App", "USES", "Dup", **ORIGIN))])
    before = await relations(memory)
    for target, run in (("Lib", "run-1"), ("Dup", "run-2")):
        with pytest.raises(ChangeRejected, match="another origin"):
            await apply(memory, f"c-{target}", delete_relations=[rel("App", "USES", target, runId=run)],
                        create_relations=[rel("Keep", "USES", "Lib")])
        await memory.delete_relations([Relation(**rel("App", "USES", target, runId=run))])
    assert await relations(memory) == before
    await memory.delete_relations([Relation(**rel("App", "USES", "Dup", runId="run-1"))])
    # Without origin, as before: it does not matter who created it.
    await memory.delete_relations([Relation(**rel("App", "USES", "Lib"))])
    assert await relations(memory) == []


@pytest.mark.parametrize("given, expected", [({}, ORIGIN), ({"createdBy": "other"}, {"createdBy": "other"})])
async def test_merging_keeps_the_origin(memory, given, expected):
    await memory.create_relations([Relation(**rel("App", "USES", "Dup", **ORIGIN)), Relation(**rel("Dup", "DEPENDS_ON", "Lib"))])
    await apply(memory, "c1", expected_versions={"Dup": 1}, delete_entities=["Dup"],
                delete_relations=[rel("App", "USES", "Dup"), rel("Dup", "DEPENDS_ON", "Lib")],
                create_relations=[rel("App", "USES", "Keep", **given), rel("Keep", "DEPENDS_ON", "Lib")],
                move_superseded={})
    assert await relations(memory) == sorted([rel("App", "USES", "Keep", **expected), rel("Keep", "DEPENDS_ON", "Lib")], key=str)


async def test_corrected_relation_does_not_inherit_the_origin(memory):
    """Both ends still exist: this is a new statement by the caller, undoing the run must not delete it."""
    await memory.create_relations([Relation(**rel("App", "USES", "Dup", **ORIGIN))])
    await apply(memory, "c1", delete_relations=[rel("App", "USES", "Dup")], create_relations=[rel("App", "USES", "Lib")])
    assert await relations(memory) == [rel("App", "USES", "Lib")]


async def test_change_type(memory):
    await memory.create_entities([Entity(name="Old", type="OBJECT", observations=["old"])])
    await memory.driver.execute_query("MATCH (e:Memory {name: 'Old'}) SET e:Foreign")
    with pytest.raises(ChangeRejected, match="expected version is missing"):
        await apply(memory, "c1", change_types={"Old": "concept"})
    result = await apply(memory, "c2", expected_versions={"Old": 1}, change_types={"Old": "concept"})
    assert result["versions"] == {"Old": 2} and "warnings" not in result
    assert await labels(memory, "Old") == ({"Memory", "concept", "Foreign"}, "concept")
    [old] = (await memory.find_memories_by_name(["Old"])).entities
    assert old.observations == ["old"] and old.observationInfo[0].createdAt
    with pytest.raises(ChangeRejected, match="already has this type"):
        await apply(memory, "c3", expected_versions={"Old": 2}, change_types={"Old": "concept"})


async def test_the_memory_label_always_stays(memory):
    await memory.create_entities([Entity(name="M", type="Memory", observations=["m"])])
    await apply(memory, "c1", expected_versions={"M": 1}, change_types={"M": "concept"})
    assert await labels(memory, "M") == ({"Memory", "concept"}, "concept")
    await memory.create_entities([Entity(name="M", type="Memory", observations=[])])
    await memory.create_entities([Entity(name="M", type="person", observations=[])])
    assert (await labels(memory, "M"))[0] >= {"Memory", "person"}


async def test_create_entities_replaces_the_label(memory):
    _, warnings = await memory.create_entities([Entity(name="App", type="OBJECT", observations=["more"])])
    assert await labels(memory, "App") == ({"Memory", "OBJECT"}, "OBJECT")
    assert [w["entity"] for w in warnings if "typeHint" in w] == ["App"]
    _, warnings = await memory.create_entities([Entity(name="App", type="concept", observations=[])])
    assert await labels(memory, "App") == ({"Memory", "concept"}, "concept")
    assert not [w for w in warnings if "typeHint" in w]


async def test_blocked_write_keeps_the_label(memory):
    memory.enforce_locks = True
    with pytest.raises(Exception):
        await memory.create_entities([Entity(name="App", type="OBJECT", observations=["x"], expectedVersion=9)])
    assert await labels(memory, "App") == ({"Memory", "concept"}, "concept")


async def test_tool(memory):
    async with Client(create_mcp_server(memory)) as client:
        [tool] = [t for t in await client.list_tools() if t.name == "apply_changes"]
        schema = json.dumps(tool.inputSchema)
        assert all(field in schema for field in ("createdBy", "runId", "evidence", "change_types"))
        call = {"change_id": "c1", "agent_id": "a", "expected_versions": {"App": 1}}
        with pytest.raises(ToolError):
            await client.call_tool("apply_changes", {**call, "change_types": {"App": "x`) DETACH DELETE (e"}})
        result = await client.call_tool("apply_changes", {
            **call, "change_types": {"App": "EVENT"}, "create_relations": [rel("App", "RELATED_TO", "Lib")]})
        warnings = result.structured_content["warnings"]
        assert {w.get("entity") for w in warnings} == {"App", None} and len(warnings) == 2
