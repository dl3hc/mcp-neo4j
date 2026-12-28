"""Integration tests for date, source and superseded texts of observations.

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
from mcp_neo4j_memory.history import ObservationSupersession, from_iso, text_hash
from mcp_neo4j_memory.locking import Neo4jLocking
from mcp_neo4j_memory.neo4j_memory import Entity, Neo4jMemory, ObservationAddition, ObservationDeletion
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
    await clear(drv)
    yield drv
    await clear(drv)
    await drv.close()


async def clear(driver):
    await driver.execute_query("MATCH (n:Memory|MemoryChange|MemoryObservation) DETACH DELETE n")


@pytest_asyncio.fixture
async def memory(driver) -> Neo4jMemory:
    mem = Neo4jMemory(driver)
    await mem.create_fulltext_index()
    await mem.ensure_constraints()
    await mem.create_entities([Entity(name="A", type="concept", observations=["a1", "a2"], source="doc")], agent_id="ann")
    return mem


def apply(driver, change_id="c1", agent_id="me", **change):
    return Neo4jChanges(driver).apply_changes(change_id, agent_id, ChangeSet(**change))


def supersede(driver, name, old, new, agent_id=None, enforce_locks=False, **extra):
    return Neo4jChanges(driver, enforce_locks).supersede_observations(
        [ObservationSupersession(entityName=name, oldObservations=old, newObservations=new, **extra)], agent_id)


async def read(memory, name="A"):
    """observations, {text: (createdAt, agent, source)}, {text: superseded entry}, version"""
    e = (await memory.find_memories_by_name([name], include_superseded=True)).entities[0]
    info = {e.observations[i.index]: (i.createdAt, i.agent, i.source) for i in e.observationInfo or []}
    return e.observations, info, {s.text: s.model_dump() for s in e.superseded}, e.version


async def companions(driver):
    rows = await driver.execute_query("MATCH (c:MemoryObservation) RETURN c {.*} AS c")
    return {(r["c"]["owner"], r["c"]["textHash"]): r["c"] for r in rows.records}


async def make_legacy(driver):
    await driver.execute_query("MATCH (c:MemoryObservation) DELETE c")


async def test_date_agent_and_source(memory, driver):
    before = from_iso((await read(memory))[1]["a1"][0])
    await asyncio.sleep(0.01)
    await memory.add_observations([ObservationAddition(entityName="A", observations=["a1", "a3"], source="chat")], agent_id="bob")
    await memory.create_entities([Entity(name="A", type="concept", observations=["a2", "a4"])])
    _, info, _, _ = await read(memory)
    assert [info[t][1:] for t in ("a1", "a2", "a3", "a4")] == [("ann", "doc"), ("ann", "doc"), ("bob", "chat"), (None, None)]
    assert from_iso(info["a1"][0]) == before < from_iso(info["a3"][0])
    assert (await driver.execute_query("RETURN timestamp() AS t")).records[0]["t"] - before < 60_000


async def test_same_entity_twice_in_one_call(memory):
    await memory.add_observations([ObservationAddition(entityName="A", observations=["x"], source="1"),
                                   ObservationAddition(entityName="A", observations=["y"], source="2")])
    _, info, _, _ = await read(memory)
    assert info["x"][2] == "1" and info["y"][2] == "2"


async def test_blocked_writes_leave_no_companions(driver, memory):
    before = await companions(driver)
    strict = Neo4jMemory(driver, enforce_locks=True)
    for call in (strict.add_observations([ObservationAddition(entityName="A", observations=["x"], expectedVersion=9)]),
                 strict.delete_observations([ObservationDeletion(entityName="A", observations=["a1"], expectedVersion=9)]),
                 strict.create_entities([Entity(name="N", type="t", observations=["x"], expectedVersion=9)])):
        with pytest.raises(Exception, match="blocked"):
            await call
    await Neo4jLocking(driver).acquire_lock(["A"], "other")
    with pytest.raises(Exception, match="blocked"):
        await strict.delete_entities(["A"], agent_id="me")
    assert await companions(driver) == before


async def test_supersede_and_take_back(memory, driver):
    original = await read(memory)
    result = await supersede(driver, "A", ["a1"], ["new"], agent_id="bob", reason="changed", source="chat")
    assert result == [{"entityName": "A", "version": 2, "supersededObservations": ["a1"], "addedObservations": ["new"]}]
    observations, info, superseded, _ = await read(memory)
    assert observations == ["a2", "new"] and info["new"][1:] == ("bob", "chat")
    assert superseded["a1"] == {"text": "a1", "createdAt": original[1]["a1"][0], "agent": "ann", "source": "doc",
                                "supersededAt": info["new"][0], "supersededBy": ["new"], "reason": "changed"}

    await memory.delete_observations([ObservationDeletion(entityName="A", observations=["new"])])
    await memory.add_observations([ObservationAddition(entityName="A", observations=["a1"])], agent_id="someone")
    observations, info, superseded, _ = await read(memory)
    assert (sorted(observations), info, superseded) == (["a1", "a2"], original[1], {})
    assert len(await companions(driver)) == 2


async def test_superseded_text_is_only_visible_on_request(memory, driver):
    await supersede(driver, "A", ["a1"], ["new"])
    await memory.create_entities([Entity(name="B", type="concept", observations=["b"])])
    async with Client(create_mcp_server(memory)) as client:
        async def call(tool, **arguments):
            result = await client.call_tool(tool, arguments)
            assert json.loads(result.content[0].text) == result.structured_content
            return result.structured_content
        await driver.execute_query("CALL db.index.fulltext.awaitEventuallyConsistentIndexRefresh()")
        assert (await call("search_memories", query="a1"))["entities"] == []
        plain = {"name": "A", "type": "concept", "observations": ["a2", "new"], "version": 2}
        assert plain in (await call("read_graph"))["entities"]
        assert {**plain, "observations": ["new", "a2"]} in (await call("search_memories", query="new"))["entities"]
        found = (await call("find_memories_by_name", names=["A"]))["entities"][0]
        assert set(found) == {*plain, "observationInfo"}
        assert [i["index"] for i in found["observationInfo"]] == [0, 1]

        found = (await call("find_memories_by_name", names=["A"], include_superseded=True))["entities"][0]
        assert [s["text"] for s in found["superseded"]] == ["a1"]
        graph = {e["name"]: e for e in (await call("read_graph", include_superseded=True))["entities"]}
        assert graph["A"] == found and graph["B"]["superseded"] == []
        # neither the map nor the traversal knows the companion nodes
        graph_map = (await client.call_tool("get_map", {})).structured_content["result"]
        assert sorted(n["name"] for n in graph_map["nodes"]) == ["A", "B"]


async def test_supersede_is_all_or_nothing(memory, driver):
    before = await read(memory), await companions(driver)
    with pytest.raises(ChangeRejected, match="observation not found"):
        await Neo4jChanges(driver).supersede_observations([
            ObservationSupersession(entityName="A", oldObservations=["a1"], newObservations=["n1"]),
            ObservationSupersession(entityName="A", oldObservations=["typo"], newObservations=["n2"])])
    with pytest.raises(ChangeRejected, match="not found"):
        await supersede(driver, "Nobody", ["a1"], ["n1"])
    assert (await read(memory), await companions(driver)) == before


async def test_supersede_enforces_locks_and_versions_like_the_other_tools(memory, driver):
    with pytest.raises(ChangeRejected, match="changed since it was read"):
        await supersede(driver, "A", ["a1"], ["n"], enforce_locks=True, expectedVersion=0)
    await supersede(driver, "A", ["a1"], ["n1"], enforce_locks=True, expectedVersion=1)
    await Neo4jLocking(driver).acquire_lock(["A"], "other")
    for agent_id in ("me", None):
        with pytest.raises(ChangeRejected, match='"lockedBy": "other"'):
            await supersede(driver, "A", ["n1"], ["n2"], agent_id=agent_id, enforce_locks=True)
    await supersede(driver, "A", ["n1"], ["n2"], agent_id="other", enforce_locks=True)
    await supersede(driver, "A", ["n2"], ["n3"], agent_id="me", expectedVersion=0)      # only logged
    assert (await read(memory))[0] == ["a2", "n3"]


async def test_deleting_cleans_up(memory, driver):
    await supersede(driver, "A", ["a1"], ["new"])
    await memory.delete_observations([ObservationDeletion(entityName="A", observations=["a2", "a1"])])
    assert {k[1] for k in await companions(driver)} == {text_hash("a1"), text_hash("new")}      # a1 is not current
    await memory.delete_entities(["A"])
    assert await companions(driver) == {}


async def test_merge_and_undo_through_the_mcp_tool(memory, driver):
    """What the Dream Engine does: merge two entities, then take it back without losing anything."""
    await memory.create_entities([Entity(name="B", type="concept", observations=["a2", "b1", "b2"], source="b")], agent_id="bob")
    await supersede(driver, "B", ["b1"], ["b3"])
    old_a, old_b = await read(memory, "A"), await read(memory, "B")
    async with Client(create_mcp_server(memory)) as client:
        merge = {"change_id": "m", "agent_id": "dream", "expected_versions": {"A": 1, "B": 2},
                 "add_observations": [{"entityName": "A", "observations": ["b2", "b3"]}], "delete_entities": ["B"]}
        with pytest.raises(ToolError, match="still has a superseded observation"):
            await client.call_tool("apply_changes", merge)
        await client.call_tool("apply_changes", {**merge, "move_superseded": {"B": "A"}})
        observations, info, superseded, _ = await read(memory)
        assert observations == ["a1", "a2", "b2", "b3"]
        assert info == {**old_b[1], **old_a[1]}         # moved with their dates, a2 keeps the one of A
        assert superseded == old_b[2]
        assert {owner for owner, _ in await companions(driver)} == {"A"}

        info_b = [{"text": t, "createdAt": i[0], "agent": i[1], "source": i[2]} for t, i in old_b[1].items()]
        await client.call_tool("apply_changes", {
            "change_id": "u", "agent_id": "dream", "expected_versions": {"A": 2},
            "create_entities": [{"name": "B", "type": "concept", "observations": old_b[0]}],
            "delete_observations": [{"entityName": "A", "observations": ["b2", "b3"]}],
            "purge_superseded": [{"entityName": "A", "observations": ["b1"]}],
            "restore_superseded": [{"entityName": "B", "superseded": list(old_b[2].values())}],
            "restore_info": [{"entityName": "B", "observations": info_b}]})
    assert (await read(memory, "A"))[:3] == old_a[:3]
    assert (await read(memory, "B"))[:3] == old_b[:3]


async def test_undo_a_merge_of_two_entities_with_the_same_superseded_text(memory, driver):
    await memory.create_entities([Entity(name="B", type="concept", observations=["a1", "b"])], agent_id="bob")
    await supersede(driver, "A", ["a1"], ["new"], reason="older")
    await asyncio.sleep(0.01)
    await supersede(driver, "B", ["a1"], ["b"], reason="newer")
    old_a, old_b = await read(memory, "A"), await read(memory, "B")
    await apply(driver, "m", expected_versions={"A": 2, "B": 2}, delete_entities=["B"], move_superseded={"B": "A"})
    assert (await read(memory))[2] == old_b[2]      # the younger entry wins

    await apply(driver, "u", expected_versions={"A": 3},
                create_entities=[{"name": "B", "type": "concept", "observations": ["b"]}],
                purge_superseded=[{"entityName": "A", "observations": ["a1"]}],
                restore_superseded=[{"entityName": n, "superseded": list(old[2].values())} for n, old in (("A", old_a), ("B", old_b))],
                restore_info=[{"entityName": "B", "observations": [
                    {"text": t, "createdAt": i[0], "agent": i[1], "source": i[2]} for t, i in old_b[1].items()]}])
    assert (await read(memory, "A"))[:3] == old_a[:3]
    assert (await read(memory, "B"))[:3] == old_b[:3]


async def test_split_moves_observations_of_known_and_unknown_age(memory, driver):
    await make_legacy(driver)
    await memory.add_observations([ObservationAddition(entityName="A", observations=["a3"])], agent_id="ann")
    before = await read(memory)
    await apply(driver, expected_versions={"A": 2},
                create_entities=[{"name": "A::x", "type": "concept", "observations": ["a1", "a3"]}],
                delete_observations=[{"entityName": "A", "observations": ["a1", "a3"]}],
                create_relations=[{"source": "A", "relationType": "HAS_PART", "target": "A::x"}])
    assert (await read(memory, "A::x"))[1] == before[1]     # only a3, a1 stays of unknown age
    assert (await read(memory))[:3] == (["a2"], {}, {})


async def test_legacy_observations_can_be_superseded_and_purged(memory, driver):
    await make_legacy(driver)
    assert (await memory.find_memories_by_name(["A"])).entities[0].model_dump() == {
        "name": "A", "type": "concept", "observations": ["a1", "a2"], "version": 1}
    await supersede(driver, "A", ["a1"], ["new"])
    superseded = (await read(memory))[2]["a1"]
    assert (superseded["createdAt"], superseded["agent"]) == (None, None)
    await apply(driver, expected_versions={"A": 2}, purge_superseded=[{"entityName": "A", "observations": ["a1"]}])
    observations, _, superseded, version = await read(memory)
    assert (observations, superseded, version) == (["a2", "new"], {}, 3)


async def test_writes_of_an_older_server_do_no_harm(memory, driver):
    """An older server changes observations and entities without knowing the companion nodes."""
    old = Neo4jMemory(driver, history=False)
    await supersede(driver, "A", ["a1"], ["new"])
    await old.add_observations([ObservationAddition(entityName="A", observations=["a1", "legacy"])])
    await old.delete_observations([ObservationDeletion(entityName="A", observations=["a2"])])
    observations, info, superseded, _ = await read(memory)
    assert observations == ["new", "a1", "legacy"] and set(info) == {"new", "a1"} and superseded == {}
    first = (await companions(driver))["A", text_hash("a2")]["createdAt"]
    await asyncio.sleep(0.01)
    await memory.add_observations([ObservationAddition(entityName="A", observations=["a2"])])
    assert from_iso((await read(memory))[1]["a2"][0]) > first           # written anew, not taken back

    for i, create in enumerate((lambda e: memory.create_entities([Entity(**e)]), lambda e: apply(driver, create_entities=[e]))):
        await supersede(driver, "A", ["new"], [f"newer{i}"])
        await old.delete_entities(["A"])
        await create({"name": "A", "type": "concept", "observations": ["new"]})
        assert (await read(memory))[2] == {}
        assert len(await companions(driver)) == 1


async def test_switched_off_everything_is_as_before(memory, driver):
    await make_legacy(driver)
    off = Neo4jMemory(driver, history=False)
    async with Client(create_mcp_server(off)) as client:
        tools = {t.name: t.inputSchema["properties"] for t in await client.list_tools()}
        assert "supersede_observations" not in tools
        assert not {"supersede_observations", "move_superseded", "restore_info"} & set(tools["apply_changes"])
        assert set(tools["find_memories_by_name"]) == {"names"} and tools["read_graph"] == {}
        await client.call_tool("add_observations", {"observations": [{"entityName": "A", "observations": ["x"], "source": "s"}]})
        await client.call_tool("apply_changes", {
            "change_id": "c", "agent_id": "me", "expected_versions": {"A": 2},
            "add_observations": [{"entityName": "A", "observations": ["y"]}]})
        found = (await client.call_tool("find_memories_by_name", {"names": ["A"]})).structured_content["entities"]
    assert found == [{"name": "A", "type": "concept", "observations": ["a1", "a2", "x", "y"], "version": 3}]
    assert await companions(driver) == {}


async def test_concurrent_writes_lose_no_companions(memory, driver):
    """Every current text has its companion and every replaced text is still there, whoever comes first."""
    for round_ in range(ROUNDS):
        await clear(driver)
        await memory.create_entities([Entity(name=n, type="concept", observations=["base", f"move{n}"]) for n in ("A", "B")], agent_id="x")

        async def move():
            for attempt in range(50):
                version = {n: (await read(memory, n))[3] for n in ("A", "B")}
                try:
                    return await apply(driver, change_id=f"m{round_}-{attempt}", expected_versions=version,
                                       add_observations=[{"entityName": "B", "observations": ["moveA"]}],
                                       delete_observations=[{"entityName": "A", "observations": ["moveA"]}])
                except ChangeRejected:
                    await asyncio.sleep(0.005)
            raise AssertionError("never applied")

        results = await asyncio.gather(
            move(), *(memory.add_observations([ObservationAddition(entityName=n, observations=[f"w{i}"], source=str(i))
                                               for n in ("B", "A")], agent_id=f"w{i}") for i in range(WRITERS)),
            *(supersede(driver, "A", ["base"], [f"s{i}"]) for i in range(2)),
            memory.create_entities([Entity(name="B", type="concept", observations=["created"])], agent_id="c"),
            return_exceptions=True)
        failed = [r for r in results if isinstance(r, Exception)]
        assert len(failed) == 1 and isinstance(failed[0], ChangeRejected), failed       # the second supersession

        total = 0
        for name in ("A", "B"):
            observations, info, superseded, _ = await read(memory, name)
            assert set(info) == set(observations)
            assert all(info[f"w{i}"][1:] == (f"w{i}", str(i)) for i in range(WRITERS))
            assert set(superseded) == ({"base"} if name == "A" else set())
            total += len(observations) + len(superseded)
        assert (await read(memory, "B"))[1]["moveA"][1] == "x"
        assert len(await companions(driver)) == total


@pytest.mark.parametrize("step", range(1, 12))
async def test_failure_at_any_step_leaves_nothing_behind(memory, driver, step, monkeypatch):
    before = await read(memory), await companions(driver)
    original = Neo4jChanges._supersede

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
    monkeypatch.setattr(Neo4jChanges, "_supersede", failing)
    if step < 9:
        with pytest.raises(ConnectionError):
            await supersede(driver, "A", ["a1"], ["new"])
        assert (await read(memory), await companions(driver)) == before
    else:
        await supersede(driver, "A", ["a1"], ["new"])       # that is all of them
        assert (await read(memory))[0] == ["a2", "new"]
