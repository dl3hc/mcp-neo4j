"""The usage log: what an entry contains, that no observation gets into it, and that it never gets in the way."""

import json
import logging
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fastmcp.client import Client
from fastmcp.exceptions import ToolError
from neo4j.exceptions import ClientError

from mcp_neo4j_memory import usage_log
from mcp_neo4j_memory.embeddings import SemanticIndex
from mcp_neo4j_memory.guards import GuardViolation
from mcp_neo4j_memory.neo4j_memory import KnowledgeGraph, Neo4jMemory, Relation, StoredEntity
from mcp_neo4j_memory.server import create_mcp_server
from mcp_neo4j_memory.usage_log import KEEP_DAYS, UsageLog, note, step, timestamp
from mcp_neo4j_memory.usage_report import read, report
from mcp_neo4j_memory.utils import process_config, setup_logging

SECRET = "the secret observation"
GRAPH = KnowledgeGraph(
    entities=[StoredEntity(name=name, type="concept", observations=[SECRET], version=1) for name in ("Car", "Garage")],
    relations=[Relation(source="Car", target="Garage", relationType="USES")])


def entries(log):
    log.flush()
    return [json.loads(line) for line in log.path.read_text(encoding="utf-8").splitlines()]


@pytest.fixture
def log(tmp_path):
    return UsageLog(str(tmp_path / "usage.jsonl"))


@pytest.fixture
def memory():
    memory = Mock(spec=Neo4jMemory)
    memory.driver, memory.semantic, memory.history, memory.enforce_locks = Mock(), None, True, False
    memory.search_memories = AsyncMock(return_value=GRAPH)
    memory.find_memories_by_name = AsyncMock(return_value=GRAPH)
    memory.read_graph = AsyncMock(return_value=GRAPH)
    return memory


@pytest.mark.asyncio
class TestEntries:
    async def test_search(self, memory, log):
        async def search(*args, **kwargs):
            note(scoreBy="meaning", scores=[0.81234, None])
            return GRAPH
        memory.search_memories = search
        async with Client(create_mcp_server(memory, usage_log=log)) as client:
            await client.call_tool("search_memories", {"query": "Prüfung \u2028 Auto", "limit": 3})
        (entry,) = entries_by_newline(log)
        assert entry.pop("time")[-1] == "Z" and entry.pop("ms") >= 0 and entry.pop("client").startswith("mcp/")
        assert entry == {"tool": "search_memories", "args": {"query": "Prüfung \u2028 Auto", "limit": 3}, "hitCount": 2,
                         "hits": ["Car", "Garage"], "scoreBy": "meaning", "scores": [0.812, None]}

    async def test_lookup_names_what_is_missing(self, memory, log):
        async with Client(create_mcp_server(memory, usage_log=log)) as client:
            await client.call_tool("find_memories_by_name", {"names": ["Car", "Boat"]})
        (entry,) = entries(log)
        assert entry["hits"] == ["Car", "Garage"] and entry["missing"] == ["Boat"]

    async def test_every_tool_is_known(self, memory, log):
        memory.semantic = Mock(spec=SemanticIndex)
        async with Client(create_mcp_server(memory, usage_log=log)) as client:
            assert {tool.name for tool in await client.list_tools()} == set(usage_log.LOGGED)

    async def test_with_namespace(self, memory, log):
        async with Client(create_mcp_server(memory, "ns", usage_log=log)) as client:
            await client.call_tool("ns-read_graph", {})
            await client.call_tool("ns-search_memories", {"query": "x"})
        graph, search = entries(log)
        assert graph["tool"] == "read_graph" and graph["hitCount"] == 2 and "hits" not in graph
        assert search["tool"] == "search_memories"

    async def test_steps_are_added_up_also_if_the_call_fails(self, memory, log):
        async def search(*args, **kwargs):
            for name in ("words", "load", "words"):
                with step(name):
                    time.sleep(0.02)
            with step("compare"):
                raise RuntimeError(SECRET)
        memory.search_memories = search
        async with Client(create_mcp_server(memory, usage_log=log)) as client:
            with pytest.raises(ToolError):
                await client.call_tool("search_memories", {"query": "x"})
        (entry,) = entries(log)
        assert list(entry["steps"]) == ["words", "load", "compare"] and entry["error"] == "RuntimeError"
        assert entry["steps"]["words"] >= 35 > entry["steps"]["compare"] and entry["ms"] >= entry["steps"]["words"]

    async def test_write_is_logged_without_its_texts(self, memory, log):
        memory.add_observations = AsyncMock(return_value=([{"entityName": "Car", "addedObservations": [SECRET]}], []))
        async with Client(create_mcp_server(memory, usage_log=log)) as client:
            await client.call_tool("add_observations", {"agent_id": "me", "observations": [
                {"entityName": "Car", "observations": [SECRET, SECRET + "2"], "source": SECRET}]})
            memory.add_observations.side_effect = GuardViolation(applied=[], blocked=[{"entityName": "Car"}])
            with pytest.raises(ToolError):
                await client.call_tool("add_observations", {"observations": [{"entityName": "Car", "observations": [SECRET]}]})
        written, blocked = entries(log)
        assert SECRET not in log.path.read_text(encoding="utf-8")
        assert written["args"] == {"agent_id": "me"} and "error" not in written
        assert written["changes"] == {"add_observations": 2} and written["entities"] == ["Car"]
        assert blocked["error"] == "GuardViolation" and blocked["changes"] == {"add_observations": 1}

    async def test_line_in_the_log_of_the_server(self, memory, caplog):
        async def search(*args, **kwargs):
            with step("words"):
                return GRAPH
        memory.search_memories = search
        with caplog.at_level(logging.INFO, "mcp_neo4j_memory"):
            async with Client(create_mcp_server(memory, log_calls=True)) as client:
                await client.call_tool("search_memories", {"query": "x"})
        (line,) = [r.message for r in caplog.records if r.message.startswith("search_memories:")]
        assert re.fullmatch(r"search_memories: \d+ ms \(words \d+\), 2 hits", line)

    async def test_no_observation_in_results_errors_or_unexpected_inputs(self, memory, log):
        error = ClientError(SECRET)
        error.code = "Neo.ClientError.Statement.SyntaxError"
        async with Client(create_mcp_server(memory, usage_log=log)) as client:
            await client.call_tool("search_memories", {"query": "x"})
            await client.call_tool("find_memories_by_name", {"names": ["Car"], "include_superseded": True})
            for failure in (error, RuntimeError(SECRET)):
                memory.search_memories = AsyncMock(side_effect=failure)
                with pytest.raises(ToolError):
                    await client.call_tool("search_memories", {"query": "x"})
            for wrong in ({"names": {"observations": [SECRET]}}, {"names": ["Car"], "observations": [SECRET]},
                          {"names": [{"text": SECRET}]}):
                with pytest.raises(ToolError):
                    await client.call_tool("find_memories_by_name", wrong)
        log.flush()
        assert SECRET not in log.path.read_text(encoding="utf-8")
        # The MCP library rejects inputs of a wrong type before any middleware: these two calls are not logged.
        assert [e.get("error") for e in entries(log)] == [
            None, None, "ClientError Neo.ClientError.Statement.SyntaxError", "RuntimeError", "ValidationError"]

    async def test_long_inputs_and_many_hits_are_cut(self, memory, log):
        memory.search_memories.return_value = KnowledgeGraph(
            entities=[StoredEntity(name=f"n{i}", type="concept", observations=[], version=0) for i in range(80)])
        async with Client(create_mcp_server(memory, usage_log=log)) as client:
            await client.call_tool("search_memories", {"query": "x" * 9000})
        (entry,) = entries(log)
        assert len(entry["args"]["query"]) == usage_log.MAX_CHARS
        assert len(entry["hits"]) == usage_log.MAX_NAMES and entry["hitCount"] == 80

    async def test_without_log_there_is_no_middleware(self, memory):
        before = threading.active_count()
        assert not create_mcp_server(memory).middleware and threading.active_count() == before


def entries_by_newline(log):
    """str.splitlines would also split at U+2028."""
    log.flush()
    return [json.loads(line) for line in log.path.read_bytes().split(b"\n") if line]


@pytest.mark.parametrize("tool, result, hits, missing", [
    ("get_neighbors", {"result": [
        {"seed": "A", "found": True, "nodes": [{"name": "B", "observations": [SECRET]}, {"name": "C"}]},
        {"seed": "X", "found": False, "nodes": []}, {"seed": "C", "found": True, "nodes": [{"name": "B"}]}]}, ["B", "C"], ["X"]),
    ("find_path", {"result": {"fromFound": True, "toFound": False, "nodes": []}}, [], ["Z"]),
    ("find_path", {"result": {"fromFound": True, "toFound": True, "nodes": [{"name": "A"}, {"name": "Z"}]}}, ["A", "Z"], None),
    ("find_similar", {"results": [{"name": "A", "similar": [
        {"name": "B", "observation": SECRET, "similarObservation": SECRET, "score": 1}, {"name": "B"}]}], "missing": ["X"]}, ["B"], ["X"]),
])
@pytest.mark.asyncio
async def test_results_of_the_other_tools(log, tool, result, hits, missing):
    arguments = {"names": ["A", "X"], "from_entity": "A", "to_entity": "Z"}
    context = SimpleNamespace(message=SimpleNamespace(name=tool, arguments=arguments), fastmcp_context=None)
    await usage_log.LogUsage(log).on_call_tool(context, AsyncMock(return_value=SimpleNamespace(structured_content=result)))
    (entry,) = entries(log)
    assert entry["hits"] == hits and entry.get("missing") == missing and SECRET not in json.dumps(entry)


@pytest.mark.parametrize("tool, arguments, numbers, names", [
    ("create_entities", {"entities": [{"name": "A", "observations": [SECRET, SECRET]}, {"name": "B"}]}, {"create_entities": 2}, ["A", "B"]),
    ("create_relations", {"relations": [{"source": "A", "target": "B", "relationType": "USES", "evidence": SECRET}]}, {"create_relations": 1}, ["A", "B"]),
    ("delete_entities", {"entityNames": ["A"]}, {"delete_entities": 1}, ["A"]),
    ("supersede_observations", {"supersessions": [{"entityName": "A", "oldObservations": [SECRET, "y"], "newObservations": [SECRET]}]},
     {"supersede_observations": 2}, ["A"]),
    ("apply_changes", {"add_observations": [{"entityName": "A", "observations": [SECRET]}], "delete_entities": ["B"],
                       "move_superseded": {"B": "C"}, "change_types": {"D": "person"}, "create_relations": [],
                       "restore_info": [{"entityName": "A", "observations": [{"text": SECRET}]}]},
     {"add_observations": 1, "delete_entities": 1, "move_superseded": 1, "change_types": 1}, ["A", "B", "C", "D"]),
    ("add_observations", {"observations": [None, 3, {"entityName": {"x": SECRET}, "observations": SECRET}]}, {"add_observations": 0}, []),
    ("add_observations", {"observations": SECRET}, {}, []),
    ("add_observations", {}, {}, []),
])
def test_changes(tool, arguments, numbers, names):
    assert usage_log._changes(tool, arguments) == (numbers, names)


@pytest.mark.asyncio
class TestNeverInTheWay:
    @pytest.mark.parametrize("path", ["missing/folder/usage.jsonl", "."])
    async def test_file_cannot_be_written(self, memory, tmp_path, caplog, path):
        log = UsageLog(str(tmp_path / path))
        async with Client(create_mcp_server(memory, usage_log=log)) as client:
            for _ in range(5):
                assert (await client.call_tool("search_memories", {"query": "x"})).data
            log.flush()
        assert sum("not written" in r.message for r in caplog.records) == 1     # not for every call

    async def test_disk_hangs(self, memory, log, monkeypatch):
        monkeypatch.setattr(usage_log, "MAX_WAITING", 1)
        release = threading.Event()
        log = UsageLog(str(log.path))
        log._write = lambda entry: release.wait(10)
        started = time.perf_counter()
        async with Client(create_mcp_server(memory, usage_log=log)) as client:
            for _ in range(20):
                await client.call_tool("search_memories", {"query": "x"})
        assert time.perf_counter() - started < 5
        release.set()

    async def test_entry_cannot_be_built(self, memory, log, monkeypatch):
        monkeypatch.setattr(usage_log, "_found", Mock(side_effect=KeyError(SECRET)))
        async with Client(create_mcp_server(memory, usage_log=log)) as client:
            assert (await client.call_tool("search_memories", {"query": "x"})).data

    async def test_text_that_is_no_valid_unicode(self, log):
        log.add({"time": timestamp(datetime.now(timezone.utc)), "tool": "x", "args": {"query": "\ud800"}})
        assert len(entries(log)) == 1

    async def test_note_without_log(self):
        note(scores=[1])


class TestPrune:
    def line(self, days):
        return json.dumps({"time": timestamp(datetime.now(timezone.utc) - timedelta(days=days)), "tool": "t", "d": days})

    def prune(self, tmp_path, *lines):
        file = tmp_path / "usage.jsonl"
        file.write_text("\n".join(lines) + "\n", encoding="utf-8")
        log = UsageLog(str(file))       # prunes when it starts
        log.add({"last": True})
        log.flush()
        assert [p.name for p in tmp_path.iterdir()] == ["usage.jsonl"]      # no temporary file left
        return file.read_text(encoding="utf-8").splitlines()[:-1]

    def test_old_entries_are_deleted(self, tmp_path):
        old, new = self.line(KEEP_DAYS + 1), self.line(KEEP_DAYS - 1)
        assert self.prune(tmp_path, old, '{"time": "20', new, '{"time": "20') == [new, '{"time": "20']

    def test_other_files_are_left_alone(self, tmp_path):
        content = ["NEO4J_PASSWORD=x", "", '{"time": "2001-01-01", "text": "of something else"}', "[1]"]
        assert self.prune(tmp_path, *content) == content

    def test_daily_even_without_calls(self, tmp_path, monkeypatch):
        monkeypatch.setattr(usage_log, "PRUNE_EVERY", 0.01)
        log = UsageLog(str(tmp_path / "usage.jsonl"))
        log.path.write_text(self.line(KEEP_DAYS + 1) + "\n", encoding="utf-8")
        for _ in range(300):
            if not log.path.read_text(encoding="utf-8"):
                return
            time.sleep(0.01)
        pytest.fail("the old entry is still there")


@pytest.mark.parametrize("value, expected", [(None, ""), ("", ""), (" /var/log/usage.jsonl ", "/var/log/usage.jsonl")])
def test_setting(monkeypatch, value, expected):
    monkeypatch.delenv("NEO4J_MEMORY_USAGE_LOG", raising=False)
    if value is not None:
        monkeypatch.setenv("NEO4J_MEMORY_USAGE_LOG", value)
    fields = ("db_url username password database namespace transport server_host server_port server_path "
              "allow_origins allowed_hosts enforce_locks").split()
    assert process_config(SimpleNamespace(**dict.fromkeys(fields)))["usage_log"] == expected


@pytest.mark.parametrize("value, level, warnings", [
    (None, logging.WARNING, 0), ("", logging.WARNING, 0), (" Debug ", logging.DEBUG, 0), ("info", logging.INFO, 0),
    ("loud", logging.WARNING, 1)])
def test_log_level(monkeypatch, capsys, value, level, warnings):
    logger = logging.getLogger("mcp_neo4j_memory")
    for name, before in (("handlers", []), ("propagate", True), ("level", logger.level)):
        monkeypatch.setattr(logger, name, before)
    monkeypatch.delenv("NEO4J_MEMORY_LOG_LEVEL", raising=False)
    if value is not None:
        monkeypatch.setenv("NEO4J_MEMORY_LOG_LEVEL", value)
    try:
        setup_logging()
        setup_logging()
        assert logger.level == level and len(logger.handlers) == 1
        assert capsys.readouterr().err.count("expected one of") == warnings * 2
    finally:
        logger.setLevel(logging.INFO)       # also clears the cache of isEnabledFor


class TestReport:
    def entry(self, minute, tool="search_memories", client="claude-code/1", **more):
        args = more.pop("args", {"query": f"q{minute}"})
        return json.dumps({"time": f"2026-12-28T10:{minute:02}:00.000Z", "client": client, "tool": tool, "args": args,
                           "ms": 10, **more})

    def test_what_became_of_the_searches(self):
        lines = [
            self.entry(0, hits=["A", "B"]), self.entry(1, "find_memories_by_name", args={"names": ["B"]}),
            self.entry(2, hits=["C"]), self.entry(3, hits=[]), self.entry(4, error="X"), self.entry(5, hits=["D"]),
            self.entry(40, "find_path", args={"from_entity": "D", "to_entity": "E"}),    # after the gap
            "broken", self.entry(6, "find_similar", client="dream-engine/1.0", args={"names": ["D"]}, hits=["A"])]
        text = report(read(lines), show=10)
        assert "claude-code: 7 calls, lookups in 2 groups" in text and "dream-engine: 1 calls, lookups in 1 groups" in text
        assert "1 opened (20%), 1 left (20%), 1 again (20%), 1 nothing (20%), 1 error (20%)" in text
        assert "on average at place 2.0" in text and 'opened  "q0" -> B' in text

    def test_writes_do_not_change_what_became_of_the_searches(self):
        lines = [self.entry(0, hits=["A"]), self.entry(1, "add_observations", args={}), self.entry(2, hits=["B"]),
                 self.entry(30, "add_observations", args={}), self.entry(31, "create_entities", client="other", args={})]
        text = report(read(lines))
        assert "claude-code: 4 calls, lookups in 1 groups" in text and "1 left (50%), 1 again (50%)" in text
        assert "add_observations: 2, 0 errors, median" in text and "other: 1 calls, lookups in 0 groups" in text

    def test_steps(self):
        lines = [self.entry(m, hits=[], steps={"words": ms, "embed": 30}) for m, ms in enumerate((4, 6, 90))]
        assert "    median of the steps: words 6 ms, embed 30 ms" in report(read(lines))

    def test_empty(self):
        assert report(read([])) == "No entries"
