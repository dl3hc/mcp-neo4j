"""Summary of the usage log: python -m mcp_neo4j_memory.usage_report FILE

The server cannot tell sessions apart (over stateless HTTP every request stands alone). Calls of the same client therefore
belong together until it pauses for longer than --gap. Agents that work at the same time with the same program are mixed.
"""

import argparse
import json
import sys
from datetime import datetime
from statistics import median
from typing import Any, Dict, Iterable, Iterator, List

from .usage_log import LOOKUPS

ASKS_FOR_NAMES = ("names", "from_entity", "to_entity")


def read(lines: Iterable[str]) -> Iterator[Dict[str, Any]]:
    for line in lines:
        try:
            entry = json.loads(line)
            entry["at"] = datetime.fromisoformat(entry["time"].replace("Z", "+00:00"))
            entry["tool"], entry["args"]
        except (ValueError, KeyError, TypeError, AttributeError):
            continue        # e.g. written halfway
        yield entry


def client_of(entry: Dict[str, Any]) -> str:
    """Without the version, so that an update does not split a client."""
    return (entry.get("client") or "unknown").split("/")[0]


def groups(entries: Iterable[Dict[str, Any]], gap_minutes: float) -> Dict[str, List[List[Dict[str, Any]]]]:
    """Per client its calls, separated where it paused."""
    result: Dict[str, List[List[Dict[str, Any]]]] = {}
    for entry in sorted(entries, key=lambda e: e["at"]):
        of_client = result.setdefault(client_of(entry), [])
        if not of_client or (entry["at"] - of_client[-1][-1]["at"]).total_seconds() > gap_minutes * 60:
            of_client.append([])
        of_client[-1].append(entry)
    return result


def judge(group: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """What became of every search of a group.

    error, nothing: no answer, no hit. opened: one of its hits was asked for by name afterwards. again: the next call was
    another search, for the same or something new. left: neither, the answer was enough or was no help.
    """
    searches: List[Dict[str, Any]] = []
    for position, entry in enumerate(group):
        if entry["tool"] == "search_memories":
            following = group[position + 1:position + 2]
            outcome = ("error" if "error" in entry else "nothing" if not entry.get("hits") else
                       "again" if following and following[0]["tool"] == "search_memories" else "left")
            searches.append({"entry": entry, "outcome": outcome, "opened": []})
            continue
        for key in ASKS_FOR_NAMES:
            asked = entry["args"].get(key) or []
            for name in [asked] if isinstance(asked, str) else asked:
                # The latest search that showed it
                source = next((s for s in reversed(searches) if name in s["entry"].get("hits", [])), None)
                if source:
                    source["outcome"] = "opened"
                    if name not in source["opened"]:
                        source["opened"].append(name)
    return searches


def report(entries: Iterable[Dict[str, Any]], gap_minutes: float = 10, show: int = 0) -> str:
    out: List[str] = []
    entries = list(entries)
    # Only lookups tell what became of a search. A write in between neither answers nor repeats it.
    lookups = groups((entry for entry in entries if entry["tool"] in LOOKUPS), gap_minutes)
    by_client: Dict[str, List[Dict[str, Any]]] = {}
    for entry in sorted(entries, key=lambda e: e["at"]):
        by_client.setdefault(client_of(entry), []).append(entry)
    for client, calls in sorted(by_client.items()):
        parts = lookups.get(client, [])
        searches = [search for group in parts for search in judge(group)]
        out += [f"{client}: {len(calls)} calls, lookups in {len(parts)} groups, "
                f"{calls[0]['time'][:10]} to {calls[-1]['time'][:10]}"]
        for tool in sorted({entry["tool"] for entry in calls}):
            of_tool = [entry for entry in calls if entry["tool"] == tool]
            times = [entry.get("ms", 0) for entry in of_tool]
            out.append(f"  {tool}: {len(of_tool)}, {sum('error' in e for e in of_tool)} errors, "
                       + (f"{sum('missing' in e for e in of_tool)} asked for unknown names, " if tool in LOOKUPS else "") +
                       f"median {median(times):.0f} ms, max {max(times)} ms")
            steps: Dict[str, List[float]] = {}
            for entry in of_tool:
                for name, ms in (entry.get("steps") or {}).items():
                    steps.setdefault(name, []).append(ms)
            if steps:
                out.append("    median of the steps: " + ", ".join(f"{name} {median(ms):.0f} ms" for name, ms in steps.items()))
        if searches:
            counts = {o: sum(s["outcome"] == o for s in searches) for o in ("opened", "left", "again", "nothing", "error")}
            ranks = [s["entry"]["hits"].index(name) + 1 for s in searches for name in s["opened"][:1]]
            out.append("  searches: " + ", ".join(f"{n} {o} ({n / len(searches):.0%})" for o, n in counts.items()))
            if ranks:
                out.append(f"  first opened hit: on average at place {sum(ranks) / len(ranks):.1f}")
            words_only = sum(bool(s["entry"].get("wordsOnly")) for s in searches)
            if words_only:
                out.append(f"  by words only because the embeddings were not available: {words_only}")
        for search in searches[-show:] if show else []:
            query = json.dumps(search["entry"]["args"].get("query"), ensure_ascii=False)
            opened = f" -> {', '.join(search['opened'])}" if search["opened"] else ""
            out.append(f"    {search['entry']['time'][:16]} {search['outcome']:<7} {query}{opened}")
    return "\n".join(out) or "No entries"


def main() -> None:
    parser = argparse.ArgumentParser(description="Summary of the log written with NEO4J_MEMORY_USAGE_LOG")
    parser.add_argument("file")
    parser.add_argument("--gap", type=float, default=10, help="minutes without a call that separate two groups (default 10)")
    parser.add_argument("--searches", type=int, default=0, metavar="N", help="also list the last N searches of every client")
    args = parser.parse_args()
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    with open(args.file, encoding="utf-8", errors="replace", newline="\n") as file:
        print(report(read(file), args.gap, args.searches))


if __name__ == "__main__":
    main()
