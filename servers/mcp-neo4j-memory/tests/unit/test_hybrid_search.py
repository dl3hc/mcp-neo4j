"""Search by meaning: merging the rankings, when it applies, and that it never gets in the way."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest

from mcp_neo4j_memory import embeddings
from mcp_neo4j_memory.embeddings import SemanticIndex, load_embedder
from mcp_neo4j_memory.neo4j_memory import KnowledgeGraph
from mcp_neo4j_memory.search_query import uses_syntax
from mcp_neo4j_memory.search_ranking import fuse
from mcp_neo4j_memory.server import NoticeWrites
from mcp_neo4j_memory.utils import process_config


class TestFuse:
    def test_what_both_find_comes_first(self):
        assert fuse(["a", "b", "c"], ["c", "x"])[0] == "c"

    def test_vectors_count_more_than_words(self):
        assert fuse(["a"], ["b"]) == ["a", "b"]

    def test_late_word_hits_do_not_count(self):
        assert fuse(["a"], ["x", "late"], word_hits=1) == ["a", "x"]

    def test_a_clear_first_place_stays_in_front(self):
        # Words such as "how" and "the" are in many texts, so mediocre hits often appear in both rankings.
        by_vector = ["right"] + [f"v{i}" for i in range(2, 30)]
        assert "right" in fuse(by_vector, ["v16", "v17", "v18", "v19"])[:1]

    def test_one_side_may_be_empty(self):
        assert fuse([], ["a", "b"]) == ["a", "b"]
        assert fuse(["a", "b"], []) == ["a", "b"]


@pytest.mark.parametrize("text", [
    '"exact phrase"', "+must word", "neo4j -docker", "!word", "name:Neo4j", "a AND b", "NOT x", "wor* more", "jo?n doe",
    "roam~ x", "word^2 x", "/jon.*/"])
def test_syntax_is_recognized(text):
    assert uses_syntax(text)


@pytest.mark.parametrize("text", [
    "Why does it fail?", "mcp-neo4j memory", "src/net.py: error", "timeout (TCP)", "a - b", "include/App/x.h", "wie/warum",
    "Was macht das? Und wann?", "and or not", "C++ build", "What about name spaces"])
def test_plain_text_is_not_syntax(text):
    assert not uses_syntax(text)


class FakeEmbedder:
    name = "fake"

    def encode(self, texts):
        return [[1.0, 0.0] for _ in texts]


def index(load=FakeEmbedder, records=()):
    driver = Mock()
    driver.execute_query = AsyncMock(return_value=SimpleNamespace(records=list(records)))
    return SemanticIndex(driver, load)


async def running(semantic, until):
    task = asyncio.create_task(semantic.run())
    try:
        for _ in range(500):
            if until():
                break
            await asyncio.sleep(0.01)
    finally:
        task.cancel()


@pytest.mark.asyncio
class TestFailures:
    async def test_not_ready_means_not_available(self):
        assert await index().similar("x") is None

    async def test_failing_or_slow_model_does_not_break_the_search(self, monkeypatch):
        semantic = index()
        semantic.ready = True
        semantic._similar = AsyncMock(side_effect=RuntimeError("out of memory"))
        assert await semantic.similar("x") is None
        monkeypatch.setattr(embeddings, "SEARCH_TIMEOUT", 0.01)
        semantic._similar = lambda query: asyncio.sleep(5)
        assert await semantic.similar("x") is None

    async def test_loading_is_tried_again(self, monkeypatch):
        monkeypatch.setattr(embeddings, "RECHECK", 0.01)
        attempts = []

        def load():
            attempts.append(1)
            if len(attempts) < 3:
                raise OSError("no network")
            return FakeEmbedder()

        semantic = index(load)
        await running(semantic, lambda: semantic.ready)
        assert len(attempts) == 3

    async def test_missing_packages_switch_it_off(self):
        def load():
            raise ImportError("onnxruntime")
        semantic = index(load)
        await asyncio.wait_for(semantic.run(), 5)
        assert not semantic.installed and not semantic.ready


class TestDevice:
    def test_gpu_falls_back_to_cpu(self):
        with patch.object(embeddings, "OnnxEmbedder", side_effect=[RuntimeError("no CUDA"), "on cpu"]) as made:
            assert load_embedder("gpu") == "on cpu"
        assert [c.args[0] for c in made.call_args_list] == ["gpu", "cpu"]

    def test_cpu_never_touches_the_gpu(self):
        with patch.object(embeddings, "OnnxEmbedder") as made:
            load_embedder("cpu")
        made.assert_called_once_with("cpu")

    @pytest.mark.parametrize("value, expected", [(None, "cpu"), ("", "cpu"), ("GPU", "gpu"), ("off", "off"), ("tpu", "cpu")])
    def test_setting(self, monkeypatch, value, expected):
        monkeypatch.delenv("NEO4J_MEMORY_EMBEDDING_DEVICE", raising=False)
        if value is not None:
            monkeypatch.setenv("NEO4J_MEMORY_EMBEDDING_DEVICE", value)
        fields = ("db_url username password database namespace transport server_host server_port server_path "
                  "allow_origins allowed_hosts enforce_locks").split()
        assert process_config(SimpleNamespace(**dict.fromkeys(fields)))["embedding_device"] == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("tool, wakes", [
    ("add_observations", True), ("ns-apply_changes", True), ("delete_entities", True), ("supersede_observations", True),
    ("search_memories", False), ("read_graph", False), ("acquire_lock", False)])
async def test_writes_wake_the_index(tool, wakes):
    semantic = index()
    await NoticeWrites(semantic).on_call_tool(SimpleNamespace(message=SimpleNamespace(name=tool)), AsyncMock())
    assert semantic._changed.is_set() == wakes


def test_notice_only_appears_if_there_is_one():
    assert "notice" not in KnowledgeGraph().model_dump()
    assert KnowledgeGraph(notice="x").model_dump()["notice"] == "x"
