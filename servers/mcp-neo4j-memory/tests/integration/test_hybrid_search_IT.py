"""Integration tests for the search by meaning, with a tiny model that knows three topics.

Needs a real Neo4j with APOC: either Docker (testcontainers) or NEO4J_TEST_URI, see conftest.py.
"""

import os

import pytest
import pytest_asyncio
from neo4j import AsyncGraphDatabase

from mcp_neo4j_memory.embeddings import SemanticIndex
from mcp_neo4j_memory.neo4j_memory import WORDS_ONLY, Entity, Neo4jMemory, ObservationDeletion

pytestmark = pytest.mark.asyncio

TOPICS = [("car", "auto", "vehicle"), ("rain", "regen", "weather"), ("bread", "brot", "bakery")]


class TopicEmbedder:
    def __init__(self, name="topics"):
        self.name, self.encoded = name, []

    def encode(self, texts):
        self.encoded += texts
        return [[0.1 + sum(w in text.lower() for w in topic) for topic in TOPICS] for text in texts]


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
        Entity(name="Garage", type="concept", observations=["The vehicle needs new tyres", "Opens at eight"]),
        Entity(name="Climate", type="concept", observations=["Expect rain on Monday"]),
        Entity(name="Bakery Miller", type="concept", observations=["Sells bread", "Closed on Monday"]),
    ])
    yield memory
    await driver.execute_query(clean)
    await driver.close()


async def fill(memory):
    result = await memory.semantic.sync()
    memory.semantic.ready = True
    await memory.driver.execute_query("CALL db.index.fulltext.awaitEventuallyConsistentIndexRefresh()")
    return result


async def names(memory, query, **kwargs):
    return [e.name for e in (await memory.search_memories(query, **kwargs)).entities]


async def test_finds_other_words_and_shows_the_fitting_text_first(memory):
    await fill(memory)
    result = await memory.search_memories("mein Auto reparieren", max_observations=1)
    assert result.entities[0].name == "Garage"
    assert result.entities[0].observations == ["The vehicle needs new tyres"]
    assert result.entities[0].omittedObservations == 1
    assert result.notice is None


async def test_exact_name_comes_first(memory):
    await fill(memory)
    await memory.create_entities([Entity(name="Bread", type="concept", observations=["bread bakery brot"])])
    await fill(memory)
    assert (await names(memory, "bakery miller"))[0] == "Bakery Miller"


async def test_single_word_is_looked_up_and_only_then_compared(memory):
    await fill(memory)
    assert await names(memory, "tyres") == ["Garage"]
    assert (await names(memory, "Regen"))[0] == "Climate"


async def test_syntax_is_taken_literally(memory):
    await fill(memory)
    assert await names(memory, "Monday -rain") == ["Bakery Miller"]
    assert await names(memory, '"no such phrase"') == []


async def test_limit_and_relations(memory):
    await fill(memory)
    from mcp_neo4j_memory.neo4j_memory import Relation
    await memory.create_relations([Relation(source="Garage", target="Climate", relationType="DEPENDS_ON")])
    result = await memory.search_memories("mein Auto reparieren", limit=1)
    assert [e.name for e in result.entities] == ["Garage"]
    assert [(r.source, r.target) for r in result.relations] == [("Garage", "Climate")]


async def test_without_vectors_words_still_work_and_say_so(memory):
    result = await memory.search_memories("rain Monday")
    assert result.entities[0].name == "Climate"
    assert result.notice == WORDS_ONLY
    memory.semantic.installed = False
    assert (await memory.search_memories("rain Monday")).notice is None


async def test_new_text_is_found_by_words_before_it_has_a_vector(memory):
    await fill(memory)
    await memory.create_entities([Entity(name="New", type="concept", observations=["quantum flux capacitor"])])
    await memory.driver.execute_query("CALL db.index.fulltext.awaitEventuallyConsistentIndexRefresh()")
    assert "New" in await names(memory, "flux capacitor")


async def test_sync_computes_only_what_is_new_and_cleans_up(memory):
    model = memory.semantic._embedder
    assert await fill(memory) == (5, 0)
    assert await memory.semantic.sync() == (0, 0)
    await memory.delete_observations([ObservationDeletion(entityName="Garage", observations=["Opens at eight"])])
    await memory.delete_entities(["Climate"])
    await memory.create_entities([Entity(name="Garage", type="concept", observations=["Has a car wash"])])
    model.encoded.clear()
    assert "Climate" not in await names(memory, "will there be regen")      # not cleaned up yet
    model.encoded.clear()
    assert await memory.semantic.sync() == (1, 2)
    assert model.encoded == ["Has a car wash"]


async def test_another_model_never_mixes(memory):
    await fill(memory)
    memory.semantic._embedder = TopicEmbedder("other")
    assert await memory.semantic._similar("car") == {}
    assert await memory.semantic.sync() == (5, 5)


async def test_vectors_are_invisible_and_leave_versions_alone(memory):
    before = {e.name: e.version for e in (await memory.read_graph()).entities}
    await fill(memory)
    graph = await memory.read_graph()
    assert {e.name: e.version for e in graph.entities} == before
    assert graph.relations == []


async def test_find_similar_reads_the_stored_vectors(memory):
    from mcp_neo4j_memory.neo4j_memory import Relation
    from mcp_neo4j_memory.similar import find
    with pytest.raises(RuntimeError, match="not available yet"):
        await find(memory.semantic, ["Garage"], "entities", 5, -1, 0)
    await memory.create_entities([Entity(name="Workshop", type="concept", observations=["repairs every car", "auto parts"])])
    await memory.create_relations([Relation(source="Workshop", target="Garage", relationType="PART_OF")])
    await fill(memory)
    memory.semantic._embedder.encoded.clear()
    answer = await find(memory.semantic, ["Garage", "Nobody"], "observations", 50, -1, 0)
    assert answer["missing"] == ["Nobody"]
    hit = next(h for h in answer["results"][0]["similar"] if h["observation"] == "The vehicle needs new tyres")
    assert (hit["name"], hit["connected"]) == ("Workshop", True)
    # A deleted text no longer counts, even though its vector is still there
    await memory.delete_observations([ObservationDeletion(entityName="Workshop", observations=["repairs every car", "auto parts"])])
    assert "Workshop" not in [h["name"] for h in (await find(memory.semantic, ["Garage"], "entities", 9, -1, 0))["results"][0]["similar"]]
    assert memory.semantic._embedder.encoded == []      # the model is not needed
