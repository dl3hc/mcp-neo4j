"""Integration tests for the usage log: real scores, results and errors, and what the server knows about a client over HTTP.

Needs a real Neo4j with APOC: either Docker (testcontainers) or NEO4J_TEST_URI, see conftest.py.
"""

import asyncio
import json
import os
import uuid

import aiohttp
import pytest
import pytest_asyncio
from fastmcp.client import Client
from fastmcp.exceptions import ToolError
from neo4j import AsyncGraphDatabase

from mcp_neo4j_memory.embeddings import SemanticIndex
from mcp_neo4j_memory.neo4j_memory import Entity, Neo4jMemory, Relation
from mcp_neo4j_memory.server import create_mcp_server
from mcp_neo4j_memory.usage_log import UsageLog

pytestmark = pytest.mark.asyncio

TOPICS = ["car", "rain", "bread"]
SECRET = "Zzyzx"


class TopicEmbedder:
    name = "topics"

    def encode(self, texts):
        return [[0.1 + (topic in text.lower()) for topic in TOPICS] for text in texts]


@pytest_asyncio.fixture
async def memory():
    # No fallback URI on purpose: the cleanup below deletes every :Memory node.
    driver = AsyncGraphDatabase.driver(
        os.environ["NEO4J_URI"],
        auth=(os.environ.get("NEO4J_USERNAME", "neo4j"), os.environ.get("NEO4J_PASSWORD", "password")))
    clean = "MATCH (n) WHERE n:Memory OR n:MemoryEmbedding OR n:MemoryObservation DETACH DELETE n"
    await driver.execute_query(clean)
    model = TopicEmbedder()
    memory = Neo4jMemory(driver, semantic=SemanticIndex(driver, lambda: model))
    memory.semantic._embedder = model
    await memory.create_fulltext_index()
    await driver.execute_query("CALL db.awaitIndexes()")
    await memory.create_entities([
        Entity(name="Garage", type="concept", observations=[f"{SECRET} the car needs new tyres"]),
        Entity(name="Climate", type="concept", observations=[f"{SECRET} rain on Monday"]),
        Entity(name="Bakery", type="concept", observations=[f"{SECRET} sells bread"]),
    ])
    await memory.create_relations([Relation(source="Garage", target="Climate", relationType="DEPENDS_ON")])
    await memory.semantic.sync()
    memory.semantic.ready = True
    await driver.execute_query("CALL db.index.fulltext.awaitEventuallyConsistentIndexRefresh()")
    yield memory
    await driver.execute_query(clean)
    await driver.close()


async def test_every_tool(memory, tmp_path):
    log = UsageLog(str(tmp_path / "usage.jsonl"))
    async with Client(create_mcp_server(memory, usage_log=log)) as client:
        await client.call_tool("search_memories", {"query": "car repairs in town"})
        await client.call_tool("search_memories", {"query": "tyres"})
        await client.call_tool("find_memories_by_name", {"names": ["Garage", "Nobody"]})
        await client.call_tool("get_neighbors", {"names": ["Garage", "Nobody"], "include_observations": True})
        await client.call_tool("find_path", {"from_entity": "Garage", "to_entity": "Climate"})
        await client.call_tool("find_path", {"from_entity": "Garage", "to_entity": "Nobody"})
        await client.call_tool("find_similar", {"names": ["Garage", "Nobody"], "level": "observations", "min_score": -1})
        with pytest.raises(ToolError):
            await client.call_tool("find_path", {"from_entity": "Garage", "to_entity": "Climate", "edge_types": ["A B"]})
        await client.call_tool("read_graph", {})
    log.flush()
    text = log.path.read_text(encoding="utf-8")
    assert SECRET not in text
    meaning, word, lookup, neighbors, path, no_path, similar, failed, graph = [json.loads(line) for line in text.splitlines()]

    assert meaning["hits"][0] == "Garage" and meaning["scoreBy"] == "meaning" and len(meaning["scores"]) == 3
    assert meaning["scores"][0] == max(meaning["scores"]) <= 1
    assert word["hits"] == ["Garage"] and word["scoreBy"] == "words" and word["scores"][0] > 0
    assert lookup["hits"] == ["Garage"] and lookup["missing"] == ["Nobody"]
    assert neighbors["hits"] == ["Climate"] and neighbors["missing"] == ["Nobody"]
    assert path["hits"] == ["Garage", "Climate"] and "missing" not in path
    assert no_path["hits"] == [] and no_path["missing"] == ["Nobody"]
    assert sorted(similar["hits"]) == ["Bakery", "Climate"] and similar["missing"] == ["Nobody"]
    assert graph["tool"] == "read_graph" and graph["hitCount"] == 3 and "hits" not in graph
    assert set(meaning["steps"]) == {"words", "embed", "compare", "load"} and set(similar["steps"]) == {
        "load vectors", "compare", "relations"}
    assert failed["error"] == "ValueError" and "hits" not in failed


async def test_writes(memory, tmp_path):
    log = UsageLog(str(tmp_path / "usage.jsonl"))
    text = f"{SECRET} opens at eight"
    change_id = str(uuid.uuid4())       # the server remembers it, also for the next run
    async with Client(create_mcp_server(memory, usage_log=log)) as client:
        await client.call_tool("create_entities", {"entities": [{"name": "Shop", "type": "concept", "observations": [text]}]})
        await client.call_tool("supersede_observations", {"supersessions": [
            {"entityName": "Shop", "oldObservations": [text], "newObservations": [text + " thirty"]}]})
        await client.call_tool("apply_changes", {
            "change_id": change_id, "agent_id": "me", "expected_versions": {"Shop": 2},
            "delete_observations": [{"entityName": "Shop", "observations": [text + " thirty"]}],
            "create_relations": [{"source": "Shop", "target": "Bakery", "relationType": "PART_OF"}]})
        await client.call_tool("acquire_lock", {"entity_names": ["Shop"], "agent_id": "me"})
        await client.call_tool("acquire_lock", {"entity_names": ["Shop", "Bakery"], "agent_id": "you"})
    log.flush()
    content = log.path.read_text(encoding="utf-8")
    assert SECRET not in content
    create, supersede, apply, lock, refused = [json.loads(line) for line in content.splitlines()]
    assert create["changes"] == {"create_entities": 1} and set(create["steps"]) == {"write", "duplicates"}
    assert supersede["changes"] == {"supersede_observations": 1} and set(supersede["steps"]) == {"wait for locks", "write"}
    assert apply["changes"] == {"create_relations": 1, "delete_observations": 1} and apply["args"]["change_id"] == change_id
    assert apply["entities"] == ["Shop", "Bakery"] and set(apply["steps"]) == {"wait for locks", "write"}
    assert "refused" not in lock and refused["refused"] == ["Shop"]


async def test_search_by_words_only_is_marked(memory, tmp_path):
    memory.semantic.ready = False
    log = UsageLog(str(tmp_path / "usage.jsonl"))
    async with Client(create_mcp_server(memory, usage_log=log)) as client:
        await client.call_tool("search_memories", {"query": "sells tyres"})
        await client.call_tool("search_memories", {"query": "nothing fits"})
    log.flush()
    some, none = [json.loads(line) for line in log.path.read_text(encoding="utf-8").splitlines()]
    assert some["wordsOnly"] and some["scoreBy"] == "words" and len(some["scores"]) == len(some["hits"]) == 2
    assert none["wordsOnly"] and none["hits"] == [] and not none.get("scores")


@pytest.fixture
def log_file(tmp_path, monkeypatch):
    """The servers of conftest.py inherit the environment. Has to come before them in the arguments of a test."""
    file = tmp_path / "usage.jsonl"
    monkeypatch.setenv("NEO4J_MEMORY_USAGE_LOG", str(file))
    return file


async def test_over_http(log_file, http_server):
    """There is no session: the server issues no id and forgets who has introduced itself. Only the User-Agent is left."""
    async def post(session, method, params):
        async with session.post(
                "http://127.0.0.1:8001/mcp/", json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
                headers={"Accept": "application/json, text/event-stream"}) as response:
            assert response.status == 200
            return response.headers

    for agent in ("claude-code/2.1", "dream-engine/1.0"):
        async with aiohttp.ClientSession(headers={"User-Agent": agent}) as session:
            answer = await post(session, "initialize", {"protocolVersion": "2025-03-26", "capabilities": {},
                                                        "clientInfo": {"name": "introduced", "version": "1"}})
            assert "mcp-session-id" not in answer
            await post(session, "tools/call", {"name": "find_memories_by_name", "arguments": {"names": ["Nobody"]}})
    for _ in range(100):
        lines = log_file.read_text(encoding="utf-8").splitlines() if log_file.exists() else []
        if len(lines) == 2:
            break
        await asyncio.sleep(0.05)
    assert [json.loads(line)["client"] for line in lines] == ["claude-code/2.1", "dream-engine/1.0"]
