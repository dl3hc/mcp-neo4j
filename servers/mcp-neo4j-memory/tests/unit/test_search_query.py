"""Unit tests for search_query: which characters of a search are syntax and which are plain text."""

from unittest.mock import AsyncMock, Mock

import pytest
from neo4j.exceptions import ClientError, ServiceUnavailable

from mcp_neo4j_memory.neo4j_memory import Neo4jMemory
from mcp_neo4j_memory.search_query import lucene_query, plain_query


@pytest.mark.parametrize("query", [
    "engineer software", "jon*", "jo?athan", "*nathan", "jonathon~", "jonathon~0.8 net^2", '"server hint"', "C++",
    "+server -hint", "!server", "(net OR tcp) AND NOT app", "name:net", "name: net", "+type:concept", "(name:net)",
    'observations:"server hint"', "[a TO z]", "/jon.*/", "name:/jon.*/", r"datei.py\:42", r"C\+\+", "well-known",
])
def test_valid_syntax_is_left_alone(query):
    assert lucene_query(query) == query


@pytest.mark.parametrize("query, expected", [
    ("src/net.py: error", r"src\/net.py\: error"),
    ("include/App/ale.h", r"include\/App\/ale.h"),
    ("/App/", r"\/App\/"),
    ("/App/ und /x*/", r"\/App\/ und /x*/"),
    ("LQA?", r"LQA\?"),
    ("Was ist LQA??", r"Was ist LQA\?\?"),
    ("(was ist LQA?)", r"(was ist LQA\?)"),
    ("datei.py:42", r"datei.py\:42"),
    ("Name:net", r"Name\:net"),
    ("filename:net", r"filename\:net"),
    ("http://host:8000/mcp/", r"http\:\/\/host\:8000\/mcp\/"),
    ("E:\\repos\\users", r"E\:\\repos\\users"),
    ("ends with \\", "ends with \\\\"),
    ("server - hint", r"server \- hint"),
    ("Achtung! server", r"Achtung\! server"),
])
def test_characters_that_are_no_syntax_are_escaped(query, expected):
    assert lucene_query(query) == expected


@pytest.mark.parametrize("query, expected", [
    ("timeout (TCP", r"timeout \(TCP"),
    ("AND", "and"),
    ("server OR", "server or"),
    ("ANDROID NOTE", "ANDROID NOTE"),
    ('a && "b', r'a \&\& \"b'),
    ("name:[x", r"name\:\[x"),
])
def test_plain_query_has_no_syntax_left(query, expected):
    assert plain_query(query) == expected


def memory_answering(*outcomes):
    driver = Mock()
    driver.execute_query = AsyncMock(side_effect=outcomes)
    return Neo4jMemory(driver), driver


@pytest.mark.asyncio
async def test_rejected_syntax_is_searched_again_as_plain_text():
    memory, driver = memory_answering(ClientError("ParseException"), Mock(records=[]))
    await memory.search_memories("timeout (TCP", limit=3)
    assert [c.args[1] for c in driver.execute_query.await_args_list] == [
        {"query": "timeout (TCP", "limit": 3}, {"query": r"timeout \(TCP", "limit": 3}]


@pytest.mark.asyncio
async def test_second_failure_and_other_errors_are_reported():
    memory, driver = memory_answering(ClientError("no such index"), ClientError("no such index"))
    with pytest.raises(ClientError):
        await memory.search_memories("x")
    memory, driver = memory_answering(ServiceUnavailable("gone"))
    with pytest.raises(ServiceUnavailable):
        await memory.search_memories("x")
    assert driver.execute_query.await_count == 1
