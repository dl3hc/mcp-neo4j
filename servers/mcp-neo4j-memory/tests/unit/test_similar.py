"""find_similar: how vectors are compared, and when the tool exists."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fastmcp.client import Client

np = pytest.importorskip("numpy")

from mcp_neo4j_memory.embeddings import SemanticIndex
from mcp_neo4j_memory.history import text_hash
from mcp_neo4j_memory.neo4j_memory import Neo4jMemory
from mcp_neo4j_memory.server import create_mcp_server
from mcp_neo4j_memory.similar import compare

# Every vector shares the last component, as all texts of a memory resemble each other.
VECTORS = {
    ("Car", "tyres"): [1, 0, 0, 5], ("Car", "engine"): [.9, .1, 0, 5], ("Garage", "repairs"): [.8, 0, .1, 5],
    ("Rain", "monday"): [0, 1, 0, 5], ("Bread", "rye"): [0, 0, 1, 5], ("Bread", "oven"): [0, .1, .9, 5],
}


def names(hits):
    return [h["name"] for h in hits]


class TestCompare:
    def test_best_first_without_the_entity_itself(self):
        found = compare(VECTORS, ["Car"], "entities", 10, -1)["Car"]
        assert names(found)[0] == "Garage" and sorted(names(found)) == ["Bread", "Garage", "Rain"]
        assert [h["score"] for h in found] == sorted((h["score"] for h in found), reverse=True)

    def test_what_all_have_in_common_does_not_count(self):
        scores = {h["name"]: h["score"] for h in compare(VECTORS, ["Car"], "entities", 10, -1)["Car"]}
        assert scores["Garage"] > .8 and scores["Rain"] < .3 and scores["Bread"] < .3

    def test_limit_and_min_score(self):
        assert len(compare(VECTORS, ["Car"], "entities", 1, -1)["Car"]) == 1
        assert names(compare(VECTORS, ["Car"], "entities", 10, .5)["Car"]) == ["Garage"]
        assert len(compare(VECTORS, ["Car"], "observations", 50, -1)["Car"]) == 2 * 4

    def test_observations_name_both_texts(self):
        hit = compare(VECTORS, ["Garage"], "observations", 1, -1)["Garage"][0]
        assert hit["observation"] == "repairs" and hit["name"] == "Car" and hit["similarObservation"] in ("tyres", "engine")

    def test_both_directions_agree(self):
        a = {h["name"]: h["score"] for h in compare(VECTORS, ["Car"], "entities", 10, -1)["Car"]}["Bread"]
        b = {h["name"]: h["score"] for h in compare(VECTORS, ["Bread"], "entities", 10, -1)["Bread"]}["Car"]
        assert a == b

    @pytest.mark.parametrize("level", ["entities", "observations"])
    def test_little_or_nothing_to_compare(self, level):
        assert compare({}, ["Car"], level, 5, -1) == {"Car": []}
        assert compare(VECTORS, ["Nobody"], level, 5, -1) == {"Nobody": []}
        assert compare({("Car", "tyres"): [1, 0]}, ["Car"], level, 5, -1) == {"Car": []}


def server(semantic):
    memory = Mock(spec=Neo4jMemory)
    memory.driver, memory.semantic, memory.history, memory.enforce_locks = Mock(), semantic, True, False
    return create_mcp_server(memory)


@pytest.mark.asyncio
class TestTool:
    async def test_only_exists_with_embeddings(self):
        async with Client(server(None)) as client:
            assert "find_similar" not in [t.name for t in await client.list_tools()]
        async with Client(server(SemanticIndex(Mock(), Mock()))) as client:
            tool = next(t for t in await client.list_tools() if t.name == "find_similar")
            assert tool.annotations.readOnlyHint

    async def test_says_so_while_vectors_are_missing(self):
        async with Client(server(SemanticIndex(Mock(), Mock()))) as client:
            with pytest.raises(Exception, match="not available yet"):
                await client.call_tool("find_similar", {"names": ["Car"]})

    async def test_answer(self):
        def records(*rows):
            return SimpleNamespace(records=list(rows))
        observations = {}
        for owner, text in VECTORS:
            observations.setdefault(owner, []).append(text)
        observations["New"] = ["no vector yet"]
        semantic = SemanticIndex(Mock(), Mock())
        semantic.ready, semantic._embedder = True, SimpleNamespace(name="fake")
        semantic.driver.execute_query = AsyncMock(side_effect=[
            records(*[{"name": n, "observations": o} for n, o in observations.items()]),
            records(*[{"owner": o, "hash": text_hash(t), "vector": v} for (o, t), v in VECTORS.items()],
                    {"owner": "Rain", "hash": text_hash("deleted"), "vector": [1, 0, 0, 5]}),
            records({"a": "Car", "b": "Garage"})])
        async with Client(server(semantic)) as client:
            result = await client.call_tool("find_similar", {
                "names": ["Car", "New", "Nobody"], "level": "observations", "limit": 2, "max_observation_chars": 3})
        answer = json.loads(result.content[0].text)
        assert answer["missing"] == ["New", "Nobody"]
        assert [r["name"] for r in answer["results"]] == ["Car"]
        hit = answer["results"][0]["similar"][0]
        assert hit["name"] == "Garage" and hit["connected"] is True and hit["similarObservation"] == "rep …[truncated]"
        assert result.structured_content == answer
