"""Embeddings of all observations, so that a search also finds what is written in other words or another language.

The model runs inside the server, texts and searches never leave the machine. Each vector lies in a :MemoryEmbedding
node without relations, found by the name of the entity and the hash of the text. Search by words, traversal and other
clients never see it, and deleting all of these nodes loses nothing: they are computed again.

Nothing here may prevent reading or writing. Vectors are computed after a write, in the background, and as long as
model or vectors are missing, searches go by words only.
"""

import asyncio
import logging
import os
import time
from typing import Any, Callable, Dict, List, Optional, Protocol, Tuple

from neo4j import AsyncDriver, RoutingControl

from .history import text_hash
from .usage_log import step

logger = logging.getLogger("mcp_neo4j_memory")

DEVICES = ("cpu", "gpu", "off")

REPO = "ibm-granite/granite-embedding-311m-multilingual-r2"
REVISION = "44399559930365213510b1ee2eb15ded83374f0e"
# The quantized model is as good in searches and much faster on the CPU, but its operators do not run on the GPU.
MODEL_FILES = {"cpu": "onnx/model_quint8_avx2.onnx", "gpu": "onnx/model.onnx"}

MAX_TOKENS = 512            # longer observations are compared by their beginning
BATCH = 8
WRITE_BATCH = 64
THREADS = 4

SEARCH_TIMEOUT = 3.0        # seconds, then the search goes by words only
SETTLE = 2.0                # seconds to wait after a write, so that several writes are handled together
RECHECK = 600.0             # seconds, for writes that did not pass through this server and for failed attempts


class Embedder(Protocol):
    name: str               # vectors are only comparable if they come from the same model

    def encode(self, texts: List[str]) -> List[List[float]]: ...


class OnnxEmbedder:
    """Needs the packages of the extra "cpu" or "gpu". Creating it downloads the model on first use."""

    def __init__(self, device: str):
        import numpy
        import onnxruntime
        from huggingface_hub import hf_hub_download
        from tokenizers import Tokenizer

        self._np = numpy
        self._tokenizer = Tokenizer.from_file(hf_hub_download(REPO, "tokenizer.json", revision=REVISION))
        self._tokenizer.enable_truncation(MAX_TOKENS)
        self._tokenizer.no_padding()
        options = onnxruntime.SessionOptions()
        options.intra_op_num_threads = min(THREADS, os.cpu_count() or 1)
        options.log_severity_level = 3
        providers: List[Any] = ["CPUExecutionProvider"]
        if device == "gpu":
            if hasattr(onnxruntime, "preload_dlls"):
                onnxruntime.preload_dlls()
            # Take only the memory that is needed: the GPU is usually shared with a language model.
            providers.insert(0, ("CUDAExecutionProvider", {"arena_extend_strategy": "kSameAsRequested"}))
        self._session = onnxruntime.InferenceSession(
            hf_hub_download(REPO, MODEL_FILES[device], revision=REVISION), options, providers=providers)
        if device == "gpu" and "CUDAExecutionProvider" not in self._session.get_providers():
            raise RuntimeError("CUDA is not available")
        self.name = f"{REPO}@{REVISION[:8]}/{MODEL_FILES[device]}"

    def encode(self, texts: List[str]) -> List[List[float]]:
        np = self._np
        ids = [self._tokenizer.encode(text).ids for text in texts]
        shape = (len(ids), max(map(len, ids)))
        tokens, mask = np.zeros(shape, dtype=np.int64), np.zeros(shape, dtype=np.int64)
        for row, line in enumerate(ids):
            tokens[row, :len(line)] = line
            mask[row, :len(line)] = 1
        vectors = self._session.run(None, {"input_ids": tokens, "attention_mask": mask})[0][:, 0]
        return (vectors / np.linalg.norm(vectors, axis=1, keepdims=True)).tolist()


def load_embedder(device: str) -> Embedder:
    if device == "gpu":
        try:
            return OnnxEmbedder("gpu")
        except ImportError:
            raise
        except Exception as e:
            logger.warning(f"The embedding model does not run on the GPU, using the CPU instead: {e}")
    return OnnxEmbedder("cpu")


class SemanticIndex:
    """Keeps the vectors in step with the observations and compares searches with them."""

    def __init__(self, driver: AsyncDriver, load: Callable[[], Embedder]):
        self.driver = driver
        self._load = load
        self._embedder: Optional[Embedder] = None
        self._changed = asyncio.Event()
        self.ready = False          # every observation had a vector at least once
        self.installed = True

    def changed(self) -> None:
        """Something was written."""
        self._changed.set()

    async def run(self) -> None:
        """Runs as long as the server does."""
        while True:
            self._changed.clear()
            try:
                if self._embedder is None:
                    self._embedder = await asyncio.to_thread(self._load)
                    logger.info(f"Embedding model loaded: {self._embedder.name}")
                await self.sync()
                self.ready = True
            except ImportError as e:
                self.installed = False
                logger.warning(f"Searching by words only, the packages for embeddings are not installed ({e}). "
                               "Start the server with run.sh, or install the extra cpu or gpu.")
                return
            except Exception as e:
                logger.error(f"Embeddings could not be updated, trying again later: {e}")
            try:
                await asyncio.wait_for(self._changed.wait(), RECHECK)
                await asyncio.sleep(SETTLE)
            except asyncio.TimeoutError:
                pass

    async def sync(self) -> Tuple[int, int]:
        """Compute what is missing, delete what belongs to no observation or another model. Returns both numbers."""
        started = time.perf_counter()
        model = self._embedder
        await self.driver.execute_query(
            "CREATE CONSTRAINT memory_embedding_unique IF NOT EXISTS FOR (v:MemoryEmbedding) REQUIRE (v.owner, v.textHash) IS UNIQUE",
            routing_control=RoutingControl.WRITE)
        current = await self.driver.execute_query(
            "MATCH (m:Memory) RETURN m.name AS name, m.observations AS observations", routing_control=RoutingControl.READ)
        stored = await self.driver.execute_query(
            "MATCH (v:MemoryEmbedding) RETURN v.owner AS owner, v.textHash AS hash, v.model AS model",
            routing_control=RoutingControl.READ)
        wanted = {(r["name"], text_hash(text)): text for r in current.records if r["name"]
                  for text in r["observations"] or [] if text.strip()}
        have = {(r["owner"], r["hash"]) for r in stored.records if r["model"] == model.name}
        stale = [{"owner": r["owner"], "hash": r["hash"]} for r in stored.records
                 if r["model"] != model.name or (r["owner"], r["hash"]) not in wanted]
        if stale:
            await self.driver.execute_query(
                "UNWIND $rows AS row MATCH (v:MemoryEmbedding { owner: row.owner, textHash: row.hash }) DELETE v",
                {"rows": stale}, routing_control=RoutingControl.WRITE)

        # Texts of similar length together: the short ones of a batch are padded to the longest.
        missing = sorted((key for key in wanted if key not in have), key=lambda key: len(wanted[key]))
        if len(missing) > WRITE_BATCH:
            logger.info(f"Computing embeddings of {len(missing)} observations")
        for start in range(0, len(missing), WRITE_BATCH):
            rows = []
            for i in range(start, min(start + WRITE_BATCH, len(missing)), BATCH):
                keys = missing[i:min(i + BATCH, start + WRITE_BATCH)]
                vectors = await asyncio.to_thread(model.encode, [wanted[key] for key in keys])
                rows += [{"owner": owner, "hash": hash_, "vector": vector} for (owner, hash_), vector in zip(keys, vectors)]
            await self.driver.execute_query(
                "UNWIND $rows AS row MERGE (v:MemoryEmbedding { owner: row.owner, textHash: row.hash }) "
                "SET v.model = $model, v.vector = row.vector",
                {"rows": rows, "model": model.name}, routing_control=RoutingControl.WRITE)
        if missing or stale:
            logger.info(f"Embeddings: {len(missing)} computed, {len(stale)} deleted in {time.perf_counter() - started:.1f} s")
        return len(missing), len(stale)

    async def similar(self, query: str) -> Optional[Dict[str, Dict[str, float]]]:
        """Per entity how similar its observations are to the search, by the hash of the text. None: not available.

        Every vector is compared, without a vector index: exact, and fast enough for some ten thousand observations.
        """
        if not self.ready:
            return None
        try:
            return await asyncio.wait_for(self._similar(query), SEARCH_TIMEOUT)
        except Exception as e:
            logger.warning(f"Searching by words only: {type(e).__name__} {e}")
            return None

    async def _similar(self, query: str) -> Dict[str, Dict[str, float]]:
        with step("embed"):
            vector = (await asyncio.to_thread(self._embedder.encode, [query]))[0]
        with step("compare"):
            result = await self.driver.execute_query(
                """
                MATCH (v:MemoryEmbedding { model: $model })
                WHERE EXISTS { (:Memory { name: v.owner }) }
                RETURN v.owner AS owner, v.textHash AS hash, vector.similarity.cosine(v.vector, $vector) AS score
                """,
                {"model": self._embedder.name, "vector": vector}, routing_control=RoutingControl.READ)
        scores: Dict[str, Dict[str, float]] = {}
        for owner, hash_, score in result.records:
            scores.setdefault(owner, {})[hash_] = score
        return scores

    async def current_vectors(self) -> Dict[Tuple[str, str], List[float]]:
        """The vectors of all current observations, by the name of the entity and the text."""
        if not self.ready:
            raise RuntimeError("The embeddings are not available" + (
                " yet, try again in a moment" if self.installed else ": their packages are not installed, see run.sh"))
        current = await self.driver.execute_query(
            "MATCH (m:Memory) RETURN m.name AS name, m.observations AS observations", routing_control=RoutingControl.READ)
        stored = await self.driver.execute_query(
            "MATCH (v:MemoryEmbedding { model: $model }) RETURN v.owner AS owner, v.textHash AS hash, v.vector AS vector",
            {"model": self._embedder.name}, routing_control=RoutingControl.READ)
        # Vectors of deleted observations stay until the next sync, so start from the current texts.
        by_hash = {(r["owner"], r["hash"]): r["vector"] for r in stored.records}
        found = {(r["name"], text): by_hash.get((r["name"], text_hash(text)))
                 for r in current.records for text in r["observations"] or []}
        return {key: vector for key, vector in found.items() if vector is not None}
