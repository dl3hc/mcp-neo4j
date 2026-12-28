"""Log of the searches and lookups, to measure whether agents find what they need. Off unless a file is given.

One JSON line per call: what was asked for and the names of what was found. Never the text of an observation, so errors
are logged by their type and code only: their messages may quote anything. usage_report.py evaluates the file.
"""

import json
import logging
import os
import queue
import shutil
import threading
import time
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from fastmcp.exceptions import ToolError
from fastmcp.server.dependencies import get_http_headers
from fastmcp.server.middleware import Middleware

logger = logging.getLogger("mcp_neo4j_memory")

KEEP_DAYS = 90
PRUNE_EVERY = 24 * 60 * 60      # seconds
MAX_WAITING = 1000              # entries not written yet, further ones are dropped
MAX_NAMES = 50                  # per list, hitCount has the full number
MAX_CHARS = 500                 # per text

# Tool -> the inputs to log. Anything else a client sends is left out.
LOGGED = {
    "search_memories": ("query", "limit", "max_observations", "max_observation_chars"),
    "find_memories_by_name": ("names", "include_superseded"),
    "get_neighbors": ("names", "depth", "edge_types", "direction", "include_observations"),
    "find_path": ("from_entity", "to_entity", "max_depth", "edge_types", "direction", "avoid"),
    "find_similar": ("names", "level", "limit", "min_score"),
}

_details: ContextVar[Optional[Dict[str, Any]]] = ContextVar("usage_details", default=None)


def note(**details: Any) -> None:
    """Add something to the entry of the running call that its result does not tell. Without a log, nothing happens."""
    current = _details.get()
    if current is not None:
        current.update(details)


def timestamp(at: datetime) -> str:
    """All of the same form, so that they can be compared as text."""
    return at.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _short(value: Any) -> Any:
    """Inputs are logged before anything has checked them, so they can be of any type and size."""
    if isinstance(value, str):
        return value[:MAX_CHARS]
    if isinstance(value, (list, tuple)):
        return [item[:MAX_CHARS] for item in value[:MAX_NAMES] if isinstance(item, str)]
    return value if value is None or isinstance(value, (bool, int, float)) else type(value).__name__


def _found(tool: str, result: Dict[str, Any]) -> Tuple[List[str], List[str]]:
    """Names of what a call found, in the order of the answer, and of what it was asked for but does not exist."""
    if tool == "get_neighbors":
        seeds = result["result"]
        return [n["name"] for s in seeds for n in s["nodes"]], [s["seed"] for s in seeds if not s["found"]]
    if tool == "find_path":
        return [n["name"] for n in result["result"]["nodes"]], []
    if tool == "find_similar":
        return [hit["name"] for r in result["results"] for hit in r["similar"]], result["missing"]
    return [e["name"] for e in result["entities"]], []


def _error(e: BaseException) -> str:
    cause = (e.__cause__ or e.__context__ or e) if isinstance(e, ToolError) else e
    code = getattr(cause, "code", None)     # of Neo4j, e.g. Neo.ClientError.Statement.SyntaxError
    is_code = isinstance(code, str) and code.startswith("Neo.")
    return f"{type(cause).__name__} {code}" if is_code else type(cause).__name__


def _client(context: Any) -> Optional[str]:
    """Which program calls. Over stateless HTTP every request stands alone, there is only its User-Agent."""
    try:
        info = context.fastmcp_context.session.client_params.clientInfo
        return f"{info.name}/{info.version}"[:MAX_CHARS]
    except (AttributeError, ValueError):
        return (get_http_headers().get("user-agent") or "")[:MAX_CHARS] or None


class UsageLog:
    """Appends entries to the file in a thread of its own, so that no call ever waits for the disk."""

    def __init__(self, path: str):
        self.path = Path(path).expanduser()
        self._waiting: "queue.Queue[Dict[str, Any]]" = queue.Queue(MAX_WAITING)
        self._failing = False
        threading.Thread(target=self._run, name="usage-log", daemon=True).start()

    def add(self, entry: Dict[str, Any]) -> None:
        try:
            self._waiting.put_nowait(entry)
        except queue.Full:
            pass

    def flush(self) -> None:
        """Wait until everything is written, for tests."""
        self._waiting.join()

    def _run(self) -> None:
        next_prune = time.monotonic()
        while True:
            if time.monotonic() >= next_prune:
                self._try(self.prune)
                next_prune = time.monotonic() + PRUNE_EVERY
            try:
                entry = self._waiting.get(timeout=max(0.0, next_prune - time.monotonic()))
            except queue.Empty:
                continue
            self._try(self._write, entry)
            self._waiting.task_done()

    def _try(self, action, *args) -> None:
        try:
            action(*args)
            self._failing = False
        except Exception as e:
            if not self._failing:       # once, not for every call
                logger.warning(f"Usage log {self.path} not written: {type(e).__name__} {getattr(e, 'strerror', None) or ''}")
            self._failing = True

    def _write(self, entry: Dict[str, Any]) -> None:
        line = json.dumps(entry, ensure_ascii=False).encode("utf-8", "replace") + b"\n"
        # Opened anew every time, the file may have been moved or replaced. Searches are private: only for the owner.
        with open(self.path, "ab", opener=lambda path, flags: os.open(path, flags, 0o600)) as file:
            file.write(line)

    def prune(self) -> None:
        """Delete entries older than KEEP_DAYS.

        A line without a time, e.g. one written halfway, goes with the entry before it. Lines before the first entry
        stay: if the setting names a file of something else by mistake, its content survives.
        """
        cutoff = timestamp(datetime.now(timezone.utc) - timedelta(days=KEEP_DAYS))
        path = self.path.resolve()
        if not path.exists():
            return
        temporary = path.with_name(f"{path.name}.{os.getpid()}.tmp")
        keep, dropped = True, 0
        try:
            with open(path, "rb") as old, open(temporary, "wb", opener=lambda p, flags: os.open(p, flags, 0o600)) as new:
                for line in old:
                    time_ = _time_of(line)
                    if time_ is not None:
                        keep = time_ >= cutoff
                    if keep:
                        new.write(line)
                    else:
                        dropped += 1
            if dropped:
                shutil.copymode(path, temporary)
                os.replace(temporary, path)
                logger.info(f"Usage log: {dropped} entries older than {KEEP_DAYS} days deleted")
        finally:
            temporary.unlink(missing_ok=True)


def _time_of(line: bytes) -> Optional[str]:
    try:
        entry = json.loads(line)
        return entry["time"] if isinstance(entry["time"], str) and "tool" in entry else None
    except (ValueError, KeyError, TypeError):
        return None


class LogUsage(Middleware):
    """Hands every call of a search or lookup tool to the log. Whatever goes wrong here, the call does not notice."""

    def __init__(self, log: UsageLog, namespace_prefix: str = ""):
        self.log = log
        self.tools = {namespace_prefix + tool: tool for tool in LOGGED}

    async def on_call_tool(self, context, call_next):
        tool = self.tools.get(context.message.name)
        if tool is None:
            return await call_next(context)
        details: Dict[str, Any] = {}
        token = _details.set(details)
        started, result, error = time.perf_counter(), None, None
        try:
            result = await call_next(context)
            return result
        except BaseException as e:      # also a call the client has cancelled
            error = e
            raise
        finally:
            seconds = time.perf_counter() - started
            _details.reset(token)
            try:
                self.log.add(self._entry(tool, context, seconds, details, result, error))
            except Exception as e:
                logger.warning(f"Call of {tool} not logged: {type(e).__name__}")

    @staticmethod
    def _entry(tool: str, context: Any, seconds: float, details: Dict[str, Any], result: Any,
               error: Optional[BaseException]) -> Dict[str, Any]:
        arguments = context.message.arguments or {}
        entry: Dict[str, Any] = {
            "time": timestamp(datetime.now(timezone.utc) - timedelta(seconds=seconds)),
            "client": _client(context),
            "tool": tool,
            "args": {key: _short(arguments[key]) for key in LOGGED[tool] if key in arguments},
            "ms": round(seconds * 1000),
        }
        if error is not None:
            entry["error"] = _error(error)
            return entry
        found, missing = _found(tool, result.structured_content)
        if tool == "find_memories_by_name":
            missing = [name for name in arguments["names"] if name not in found]
        elif tool == "find_path":
            path = result.structured_content["result"]
            missing = [arguments[key] for key, exists in (("from_entity", "fromFound"), ("to_entity", "toFound"))
                       if not path[exists]]
        found = list(dict.fromkeys(found))
        entry.update(hitCount=len(found), hits=_short(found))
        if missing:
            entry["missing"] = _short(missing)
        entry.update(details)
        if "scores" in entry:
            entry["scores"] = [score if score is None else round(score, 3) for score in entry["scores"]]
        return entry
