"""Unit tests for the bounded search_memories tool and its helpers.

The Neo4j driver is mocked (same pattern as test_server.py), so no database is needed.
Covered: observation truncation, passing `limit` to the Cypher query as a parameter,
ranking order, relationship dedup/prioritization/capping, empty results, and the
Jaro-Winkler distance -> similarity fix in _find_fuzzy_duplicates.
"""

from unittest.mock import AsyncMock, Mock

import pytest

from mcp_neo4j_memory import neo4j_memory as nm
from mcp_neo4j_memory.neo4j_memory import Neo4jMemory


class FakeQueryResult:
    """Mimics the neo4j query result object Neo4jMemory reads records from."""

    def __init__(self, records):
        self.records = records


def make_memory(records):
    """Build a Neo4jMemory backed by a mocked driver that returns `records`."""
    driver = Mock()
    driver.execute_query = AsyncMock(return_value=FakeQueryResult(records))
    return Neo4jMemory(driver), driver


def sent_query(driver):
    """The Cypher query text of the last execute_query call."""
    return driver.execute_query.await_args.args[0]


def sent_params(driver):
    """The query parameters of the last execute_query call."""
    return driver.execute_query.await_args.args[1]


class TestTruncateObservation:
    """The pure truncation helper: shorter / exactly equal / longer / 0."""

    def test_shorter_text_unchanged(self):
        assert nm.truncate_observation("short", 10) == "short"

    def test_exactly_max_length_unchanged(self):
        text = "x" * 10
        assert nm.truncate_observation(text, 10) == text

    def test_longer_text_truncated_with_marker(self):
        assert nm.truncate_observation("x" * 20, 5) == "xxxxx …[truncated]"

    def test_zero_means_no_truncation(self):
        text = "x" * 1000
        assert nm.truncate_observation(text, 0) == text


class TestSearchMemoriesQuery:
    """search_memories against a mocked driver."""

    @pytest.mark.asyncio
    async def test_limit_passed_as_parameter_not_string_concatenated(self):
        memory, driver = make_memory([])
        await memory.search_memories("graph databases", limit=3)
        assert sent_params(driver)["limit"] == 3
        query_text = sent_query(driver)
        assert "$limit" in query_text
        assert "LIMIT 3" not in query_text

    @pytest.mark.asyncio
    async def test_default_limit_is_8(self):
        memory, driver = make_memory([])
        await memory.search_memories("graph databases")
        assert sent_params(driver)["limit"] == 8

    @pytest.mark.asyncio
    async def test_query_text_is_passed_as_parameter(self):
        memory, driver = make_memory([])
        await memory.search_memories("some query")
        assert sent_params(driver)["query"] == "some query"
        assert "some query" not in sent_query(driver)

    @pytest.mark.asyncio
    async def test_ranking_order_is_the_output_order(self):
        # The query ranks by score descending (ties by name); the mocked records arrive
        # already in rank order - the returned entities must keep that order.
        records = [{
            "nodes": [
                {"name": "best", "type": "t", "observations": []},
                {"name": "middle", "type": "t", "observations": []},
                {"name": "worst", "type": "t", "observations": []},
            ],
            "relations": [],
        }]
        memory, driver = make_memory(records)
        result = await memory.search_memories("x", limit=3)
        assert [entity.name for entity in result.entities] == ["best", "middle", "worst"]
        query_text = sent_query(driver)
        assert "ORDER BY score DESC" in query_text
        assert "entity.name ASC" in query_text

    @pytest.mark.asyncio
    async def test_observations_are_truncated_to_max_observation_chars(self):
        records = [{
            "nodes": [{"name": "a", "type": "t", "observations": ["x" * 100]}],
            "relations": [],
        }]
        memory, _ = make_memory(records)
        result = await memory.search_memories("x", max_observation_chars=10)
        assert result.entities[0].observations == ["x" * 10 + " …[truncated]"]

    @pytest.mark.asyncio
    async def test_default_max_observation_chars_is_300(self):
        records = [{
            "nodes": [{"name": "a", "type": "t", "observations": ["x" * 400]}],
            "relations": [],
        }]
        memory, _ = make_memory(records)
        result = await memory.search_memories("x")
        assert len(result.entities[0].observations[0]) == 300 + len(" …[truncated]")

    @pytest.mark.asyncio
    async def test_empty_result(self):
        memory, _ = make_memory([])
        result = await memory.search_memories("nothing matches this")
        assert result.entities == []
        assert result.relations == []


class TestSearchMemoriesRelations:
    """Relationship limiting: only edges touching a hit, no duplicates, at most 50,
    matches-to-matches first."""

    @pytest.mark.asyncio
    async def test_relations_to_non_hits_are_kept(self):
        records = [{
            "nodes": [{"name": "A", "type": "t", "observations": []}],
            "relations": [{"source": "A", "target": "Outsider", "relationType": "LINK"}],
        }]
        memory, _ = make_memory(records)
        result = await memory.search_memories("x")
        assert [(r.source, r.target, r.relationType) for r in result.relations] == [("A", "Outsider", "LINK")]

    @pytest.mark.asyncio
    async def test_duplicate_relations_are_removed(self):
        # The same directed edge matches the undirected query pattern from both of its
        # endpoints, so it arrives twice with identical startNode/endNode; an edge to a
        # non-hit can arrive twice as well - duplicates collapse to one each.
        records = [{
            "nodes": [
                {"name": "A", "type": "t", "observations": []},
                {"name": "B", "type": "t", "observations": []},
            ],
            "relations": [
                {"source": "A", "target": "B", "relationType": "KNOWS"},
                {"source": "A", "target": "B", "relationType": "KNOWS"},
                {"source": "A", "target": "X", "relationType": "LINK"},
                {"source": "A", "target": "X", "relationType": "LINK"},
            ],
        }]
        memory, _ = make_memory(records)
        result = await memory.search_memories("x")
        triples = [(r.source, r.target, r.relationType) for r in result.relations]
        assert triples == [("A", "B", "KNOWS"), ("A", "X", "LINK")]

    def test_relations_between_hits_come_first(self):
        relations = [
            {"source": "A", "target": "X", "relationType": "LINK"},
            {"source": "A", "target": "B", "relationType": "KNOWS"},
            {"source": "B", "target": "Y", "relationType": "LINK"},
            {"source": "A", "target": "B", "relationType": "WORKS_WITH"},
        ]
        ordered = nm.order_search_relations(relations, {"A", "B"})
        assert [(r.source, r.target, r.relationType) for r in ordered] == [
            ("A", "B", "KNOWS"),
            ("A", "B", "WORKS_WITH"),
            ("A", "X", "LINK"),
            ("B", "Y", "LINK"),
        ]

    def test_relations_are_capped_at_max(self):
        # 60 distinct match-to-match relations + 10 edges to non-hits: only the first 50
        # (all of them match-to-match, since they are prioritized) survive.
        relations = []
        for i in range(60):
            relations.append({"source": "A", "target": "B", "relationType": f"T{i:02d}"})
        for i in range(10):
            relations.append({"source": "A", "target": f"X{i}", "relationType": "LINK"})
        ordered = nm.order_search_relations(relations, {"A", "B"})
        assert len(ordered) == nm.MAX_SEARCH_RELATIONS == 50
        assert all(r.source in {"A", "B"} and r.target in {"A", "B"} for r in ordered)


class TestFuzzyDuplicateDistance:
    """_find_fuzzy_duplicates must convert the APOC distance into a similarity."""

    @pytest.mark.asyncio
    async def test_query_converts_distance_to_similarity(self):
        memory, driver = make_memory([])
        await memory._find_fuzzy_duplicates("Alice Jonson")
        query_text = sent_query(driver)
        # apoc.text.jaroWinklerDistance returns a DISTANCE; similarity = 1 - distance.
        assert "1 - apoc.text.jaroWinklerDistance" in query_text
        # The threshold comparison stays on the similarity, not on the raw distance.
        assert "similarity >= $threshold" in query_text