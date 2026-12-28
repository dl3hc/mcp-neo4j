"""Integration tests for search_memories: special characters against the real query parser of Neo4j.

Needs a real Neo4j with APOC: either Docker (testcontainers) or NEO4J_TEST_URI, see conftest.py.
"""

import os

import pytest
import pytest_asyncio
from neo4j import AsyncGraphDatabase

from mcp_neo4j_memory.neo4j_memory import Entity, Neo4jMemory

pytestmark = pytest.mark.asyncio

TEXTS = {
    "net": "src/net.py: error in line 42", "tcp": "timeout (TCP) and retries", "app": "see include/App/ale.h",
    "lqa": "LQA means link quality", "win": r"clone in E:\repos\mcp", "server": "server hint", "john": "Jonathan",
}


@pytest_asyncio.fixture
async def memory():
    # No fallback URI on purpose: the cleanup below deletes every :Memory node.
    driver = AsyncGraphDatabase.driver(
        os.environ["NEO4J_URI"],
        auth=(os.environ.get("NEO4J_USERNAME", "neo4j"), os.environ.get("NEO4J_PASSWORD", "password")))
    memory = Neo4jMemory(driver)
    await memory.create_fulltext_index()
    await driver.execute_query("CALL db.awaitIndexes()")
    await memory.create_entities([Entity(name=n, type="concept", observations=[t]) for n, t in TEXTS.items()])
    yield memory
    await driver.execute_query("MATCH (n:Memory|MemoryObservation) DETACH DELETE n")
    await driver.close()


@pytest.mark.parametrize("query, best", [
    ("src/net.py: error", "net"), ("timeout (TCP", "tcp"), ("AND", "tcp"),       # these used to fail
    ("include/App/ale.h", "app"), ("What is LQA?", "lqa"), ('"LQA means link quality?"', "lqa"),
    ("net.py:42", "net"), (r"E:\repos", "win"), (r'"E:\repos\mcp"', "win"), ("hint - server", "server"),
    ("--enforce server", "server"), ("~/repos", "win"), ("Note: server", "server"), ("server OR", "server"),
    ("name:john", "john"), ("jona*", "john"), ("jo?athan", "john"), ("/jon.*/", "john"), ("jonathon~", "john"),
    ("observations:hint AND type:concept", "server"),
])
async def test_best_match(memory, query, best):
    assert (await memory.search_memories(query)).entities[0].name == best


async def test_exclusion_still_works(memory):
    assert (await memory.search_memories("server -hint")).entities == []


async def test_only_the_fitting_observations_are_returned(memory):
    texts = [f"remark {i} about the display" for i in range(20)] + ["the squelch opens too late"]
    await memory.create_entities([Entity(name="radio", type="concept", observations=texts)])
    hit = (await memory.search_memories("squelch display")).entities[0]
    assert (hit.name, hit.observations[0], len(hit.observations), hit.omittedObservations) == ("radio", texts[-1], 3, 18)
    everything = (await memory.search_memories("squelch", max_observations=0)).entities[0]
    assert sorted(everything.observations) == sorted(texts) and everything.omittedObservations is None
