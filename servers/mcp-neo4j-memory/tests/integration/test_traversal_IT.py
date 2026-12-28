"""Integration tests for traversal semantics (direction, type filter, distance, limits, avoid).

Needs a real Neo4j with APOC: either Docker (testcontainers) or NEO4J_TEST_URI, see conftest.py.
"""

import os

import pytest
import pytest_asyncio
from neo4j import AsyncGraphDatabase

from mcp_neo4j_memory import traversal as traversal_module
from mcp_neo4j_memory.traversal import Neo4jTraversal


@pytest_asyncio.fixture
async def driver():
    # No fallback URI on purpose: the cleanup below deletes every :Memory node.
    drv = AsyncGraphDatabase.driver(
        os.environ["NEO4J_URI"],
        auth=(os.environ.get("NEO4J_USERNAME", "neo4j"), os.environ.get("NEO4J_PASSWORD", "password")),
    )
    yield drv
    await drv.execute_query("MATCH (n) WHERE n:Memory OR n:MemoryObservation OR n:Foreign DETACH DELETE n")
    await drv.close()


@pytest_asyncio.fixture
async def traversal(driver) -> Neo4jTraversal:
    """Parent -HAS_PART-> Seed -HAS_PART-> Child -USES-> Dep, Seed -DEPENDS_ON-> Dep,
    Hub -PREFERS-> Parent, Hub -PREFERS-> Far, Dep -CAUSES-> Mid -CAUSES-> Far,
    plus a non-:Memory node attached to Seed.
    """
    await driver.execute_query("""
        CREATE (p:Memory {name:'Parent', type:'t', observations:['parent text']}),
               (s:Memory {name:'Seed', type:'t', observations:['seed text']}),
               (c:Memory {name:'Child', type:'t', observations:['child text that is long']}),
               (d:Memory {name:'Dep', type:'t', observations:['dep text']}),
               (h:Memory {name:'Hub', type:'t', observations:['hub text']}),
               (m:Memory {name:'Mid', type:'t', observations:['mid text']}),
               (f:Memory {name:'Far', type:'t', observations:['far text']}),
               (x:Foreign {name:'Foreign'}),
               (p)-[:HAS_PART]->(s), (s)-[:HAS_PART]->(c), (c)-[:USES]->(d),
               (s)-[:DEPENDS_ON]->(d), (h)-[:PREFERS]->(p), (h)-[:PREFERS]->(f),
               (d)-[:CAUSES]->(m), (m)-[:CAUSES]->(f), (s)-[:USES]->(x)
    """)
    return Neo4jTraversal(driver)


def names(row):
    return {n["name"] for n in row["nodes"]}


def edges(result):
    return {(r["source"], r["relationType"], r["target"]) for r in result["relations"]}


@pytest.mark.asyncio
async def test_direction_applies_to_every_edge_type(traversal):
    types = ["HAS_PART", "DEPENDS_ON"]
    out = (await traversal.get_neighbors(["Seed"], 1, types, "outgoing"))[0]
    inc = (await traversal.get_neighbors(["Seed"], 1, types, "incoming"))[0]
    assert names(out) == {"Child", "Dep"}
    assert names(inc) == {"Parent"}


@pytest.mark.asyncio
async def test_returned_relations_respect_type_filter(traversal):
    row = (await traversal.get_neighbors(["Seed"], 1, ["HAS_PART", "DEPENDS_ON"], "outgoing"))[0]
    assert edges(row) == {("Seed", "HAS_PART", "Child"), ("Seed", "DEPENDS_ON", "Dep")}


@pytest.mark.asyncio
async def test_neighbors_carry_distance_nearest_first(traversal):
    row = (await traversal.get_neighbors(["Seed"], 2))[0]
    distance = {n["name"]: n["distance"] for n in row["nodes"]}
    assert distance == {"Parent": 1, "Child": 1, "Dep": 1, "Hub": 2, "Mid": 2}
    assert [n["distance"] for n in row["nodes"]] == sorted(distance.values())


@pytest.mark.asyncio
async def test_non_memory_nodes_are_not_traversed(traversal):
    row = (await traversal.get_neighbors(["Seed"], 1))[0]
    assert "Foreign" not in names(row)


@pytest.mark.asyncio
async def test_node_limit_is_reported(traversal, monkeypatch):
    assert (await traversal.get_neighbors(["Seed"], 1))[0]["truncated"] is False
    monkeypatch.setattr(traversal_module, "NEIGHBOR_NODE_LIMIT", 3)
    row = (await traversal.get_neighbors(["Seed"], 1))[0]
    assert len(row["nodes"]) == 3 and row["truncated"] is False
    row = (await traversal.get_neighbors(["Seed"], 2))[0]
    assert row["truncated"] is True
    assert names(row) == {"Parent", "Child", "Dep"}  # nearest nodes are the ones kept


@pytest.mark.asyncio
async def test_observations_are_optional_and_truncated(traversal):
    row = (await traversal.get_neighbors(["Seed"], 1))[0]
    assert all("observations" not in n for n in row["nodes"])
    row = (await traversal.get_neighbors(["Seed"], 1, include_observations=True, max_observation_chars=5))[0]
    child = next(n for n in row["nodes"] if n["name"] == "Child")
    assert child["observations"] == ["child …[truncated]"]


@pytest.mark.asyncio
async def test_isolated_seed_is_found_without_neighbors(traversal, driver):
    await driver.execute_query("CREATE (:Memory {name:'Island', type:'t', observations:['x']})")
    row = (await traversal.get_neighbors(["Island"], 2))[0]
    assert row["found"] is True and row["nodes"] == [] and row["relations"] == []


@pytest.mark.asyncio
async def test_find_path_avoid_routes_around_hub(traversal):
    direct = await traversal.find_path("Parent", "Far")
    assert [n["name"] for n in direct["nodes"]] == ["Parent", "Hub", "Far"]
    around = await traversal.find_path("Parent", "Far", avoid=["Hub"])
    assert [n["name"] for n in around["nodes"]] == ["Parent", "Seed", "Dep", "Mid", "Far"]


@pytest.mark.asyncio
async def test_find_path_direction(traversal):
    down = await traversal.find_path("Parent", "Far", direction="outgoing")
    assert [r["relationType"] for r in down["relations"]] == ["HAS_PART", "DEPENDS_ON", "CAUSES", "CAUSES"]
    assert (await traversal.find_path("Far", "Parent", direction="outgoing"))["found"] is False
    assert (await traversal.find_path("Far", "Parent", direction="incoming"))["length"] == 4


@pytest.mark.asyncio
async def test_find_path_depth_limit_is_reported(traversal):
    result = await traversal.find_path("Parent", "Far", max_depth=3, avoid=["Hub"])
    assert result["found"] is False and result["maxDepth"] == 3
    assert result["deeperSearchPossible"] is True


@pytest.mark.asyncio
async def test_find_path_can_search_deeper_on_request(traversal, driver):
    """A chain of 25 hops: missed by default, found with a larger max_depth, 26 hops never."""
    await driver.execute_query("""
        UNWIND range(0, 26) AS i CREATE (:Memory {name: 'L' + toString(i), type: 't', observations: ['x']})
    """)
    await driver.execute_query("""
        UNWIND range(0, 25) AS i
        MATCH (a:Memory {name: 'L' + toString(i)}), (b:Memory {name: 'L' + toString(i + 1)})
        CREATE (a)-[:PRECEDES]->(b)
    """)
    default = await traversal.find_path("L0", "L25")
    assert (default["found"], default["maxDepth"], default["deeperSearchPossible"]) == (False, 10, True)
    deeper = await traversal.find_path("L0", "L25", max_depth=25)
    assert (deeper["found"], deeper["length"], deeper["deeperSearchPossible"]) == (True, 25, False)
    capped = await traversal.find_path("L0", "L26", max_depth=99)
    assert (capped["found"], capped["maxDepth"], capped["deeperSearchPossible"]) == (False, 25, False)


@pytest.mark.asyncio
async def test_find_path_missing_entity_does_not_suggest_deeper_search(traversal):
    result = await traversal.find_path("Seed", "Ghost")
    assert result["found"] is False and result["deeperSearchPossible"] is False


@pytest.mark.asyncio
async def test_find_path_same_entity_is_empty_path(traversal):
    result = await traversal.find_path("Seed", "Seed")
    assert result["found"] is True and result["length"] == 0 and result["relations"] == []
