"""Which observations of a hit search_memories shows."""

from unittest.mock import AsyncMock, Mock

import pytest

from mcp_neo4j_memory.neo4j_memory import Neo4jMemory
from mcp_neo4j_memory.search_query import search_terms
from mcp_neo4j_memory.search_ranking import best_first

NODE = ["The overview of the radio", "A timeout of the TCP socket", "Colours of the display", "TCP reconnect after a timeout",
        "Another remark about the display"]


def order(query, *texts):
    return best_first([list(texts)], search_terms(query))[0]


@pytest.mark.parametrize("query, terms", [
    ("TCP Timeout", ["tcp", "timeout"]), ("src/net.py: error", ["src", "net", "py", "error"]),
    ("radio -display NOT colour !red +blue", ["radio", "blue"]), ("name:john AND type:person", ["john", "person"]),
    ('radio -"red display" OR tcp', ["radio", "tcp"]), ("jon* jo?n timeout~2 best^3", ["jon", "jo", "n", "timeout", "best"]),
    ("tcp TCP", ["tcp"]), ("Größe der Übergabe", ["grösse", "der", "übergabe"]), ("Not found and or", ["not", "found", "and", "or"]),
    ("feature-branch - server", ["feature", "branch", "server"]), ("/jon.*/", ["jon"]), ("", []), ("***", []),
])
def test_search_terms(query, terms):
    assert search_terms(query) == terms


def test_the_best_observation_comes_first():
    assert order("tcp reconnect timeout", *NODE)[:2] == [3, 1]


def test_without_a_match_the_order_stays():
    assert order("hamlib", *NODE) == order("", *NODE) == [0, 1, 2, 3, 4]


def test_a_rare_word_counts_more_than_a_frequent_one():
    assert order("the squelch", "the the the one", "the two", "squelch", "the three")[0] == 2


def test_rare_is_measured_over_all_hits():
    first, _ = best_first([["a radio", "a modem"], ["radio one", "radio two", "radio three"]], ["radio", "modem"])
    assert first == [1, 0]


@pytest.mark.parametrize("query, text", [
    ("tests", "Integrationstests need Docker"), ("reconnect", "the reconnect_tcp() machinery"), ("fixes", "The fix is done"),
    ("timeouts", "one timeout"), ("STRASSE", "Die Straße"),
])
def test_parts_and_forms_of_a_word_match(query, text):
    assert order(query, "something else", text)[0] == 1


def test_a_whole_word_beats_a_part_of_one():
    assert order("scan", "scanner detection", "the scan stops")[0] == 1


def test_a_short_word_does_not_match_inside_others():
    assert order("rx", "matrxi of values", "nothing", "rx path") == [2, 0, 1]


async def search(observations, **arguments):
    driver = Mock()
    driver.execute_query = AsyncMock(return_value=Mock(records=[
        {"nodes": [{"name": "Radio", "type": "concept", "observations": observations}], "relations": []}]))
    return (await Neo4jMemory(driver).search_memories("tcp reconnect", **arguments)).entities[0]


@pytest.mark.asyncio
async def test_only_the_best_are_returned_and_the_rest_is_counted():
    hit = await search(NODE, max_observations=2)
    assert hit.observations == [NODE[3], NODE[1]] and hit.omittedObservations == 3


@pytest.mark.asyncio
async def test_nothing_omitted_is_not_mentioned():
    for arguments in ({"max_observations": 5}, {"max_observations": 0}):
        hit = await search(NODE, **arguments)
        assert sorted(hit.observations) == sorted(NODE) and "omittedObservations" not in hit.model_dump_json()
    assert (await search(None)).observations == []
