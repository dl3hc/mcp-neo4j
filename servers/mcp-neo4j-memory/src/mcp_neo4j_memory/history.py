"""Date and source of every observation, and the texts it has replaced.

The observations of an entity stay a plain list of texts on the :Memory node, and that list decides what is
current. What is known about a text lies next to it in a :MemoryObservation node without relations, found by the
name of the entity and the hash of the text. Search, traversal and older clients therefore never see it, and
deleting all of these nodes loses no current text.

A companion node may be missing (written before this existed: age unknown) or left over (an older server has
deleted the observation). Reading tolerates both, see read_companions.
"""

import hashlib
from datetime import datetime, timedelta, timezone
from typing import Annotated, Any, ClassVar, Dict, Iterable, List, NamedTuple, Optional, Tuple, Union

from pydantic import AfterValidator, BaseModel, Field, model_serializer

EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


class Origin(NamedTuple):
    """Who wrote an observation, when and based on what. All None: unknown."""
    createdAt: Optional[int] = None     # milliseconds since 1970, like timestamp() in Neo4j
    agent: Optional[str] = None
    source: Optional[str] = None


class Superseded(NamedTuple):
    origin: Origin
    supersededAt: int
    supersededBy: List[str]
    reason: Optional[str]


UNKNOWN = Origin()

# (entity, text) -> what its companion node has to hold, None: no companion node
Companions = Dict[Tuple[str, str], Union[Origin, Superseded, None]]


def text_hash(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def hashed(texts: Iterable[str]) -> List[Dict[str, str]]:
    """The texts with their hashes as query parameter, for the Cypher clauses below."""
    return [{"text": t, "hash": text_hash(t)} for t in dict.fromkeys(texts)]


def to_iso(ms: Optional[int]) -> Optional[str]:
    if ms is None:
        return None
    return (EPOCH + timedelta(milliseconds=ms)).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def from_iso(text: str) -> int:
    time = datetime.fromisoformat(text.replace("Z", "+00:00"))
    if time.tzinfo is None:
        raise ValueError("time without time zone, expected e.g. 2026-12-28T10:15:00.123Z")
    return (time - EPOCH) // timedelta(milliseconds=1)


def _check_iso(text: str) -> str:
    from_iso(text)
    return text


IsoTime = Annotated[str, AfterValidator(_check_iso)]


# Models of the tools

class OmitsUnset(BaseModel):
    """Leaves out optional fields that are not set, so that responses look as they did before the field existed."""
    omit_if_none: ClassVar[frozenset] = frozenset({"source"})

    @model_serializer(mode="wrap")
    def _omit(self, handler):
        return {k: v for k, v in handler(self).items() if v is not None or k not in self.omit_if_none}


class ObservationInfo(BaseModel):
    """What is known about one current observation."""
    index: int = Field(description="Position in observations, starting at 0")
    createdAt: Optional[str] = Field(default=None, description="When it was written (ISO 8601, UTC)")
    agent: Optional[str] = Field(default=None, description="Who wrote it")
    source: Optional[str] = Field(default=None, description="What it is based on")


class ObservationOrigin(BaseModel):
    """Date and source of an observation, to be set when undoing a deletion."""
    text: str = Field(description="Exact observation text")
    createdAt: Optional[IsoTime] = Field(default=None, description="As returned by a read, null if unknown")
    agent: Optional[str] = None
    source: Optional[str] = None

    def origin(self) -> Origin:
        return Origin(None if self.createdAt is None else from_iso(self.createdAt), self.agent, self.source)


class SupersededObservation(ObservationOrigin):
    """An observation that is no longer current, with the texts that have replaced it."""
    supersededAt: IsoTime = Field(description="When it was replaced (ISO 8601, UTC)")
    supersededBy: List[str] = Field(description="Exact texts of the observations that replaced it")
    reason: Optional[str] = None

    def superseded(self) -> Superseded:
        return Superseded(self.origin(), from_iso(self.supersededAt), self.supersededBy, self.reason)


class ObservationSupersession(OmitsUnset):
    """Request to replace observations of an entity by newer ones."""
    entityName: str = Field(description="Exact name of the existing entity", min_length=1)
    oldObservations: List[str] = Field(description="Exact texts that are no longer current", min_length=1)
    newObservations: List[str] = Field(
        description="Texts that replace all of the old ones. They may already exist on the entity", min_length=1)
    reason: Optional[str] = Field(default=None, description="Why the old texts are no longer current")
    source: Optional[str] = Field(default=None, description="What the new texts are based on, e.g. repo and commit, file or session")
    expectedVersion: Optional[int] = Field(
        default=None,
        description="Optimistic-concurrency guard: if set, the write is rejected unless the entity's current _version matches.")


class ObservationPurge(BaseModel):
    entityName: str = Field(description="Exact name of the entity", min_length=1)
    observations: List[str] = Field(description="Exact superseded texts to delete permanently", min_length=1)


class SupersededRestore(BaseModel):
    entityName: str = Field(description="Exact name of the entity", min_length=1)
    superseded: List[SupersededObservation] = Field(description="Complete entries as returned by a read", min_length=1)


class OriginRestore(BaseModel):
    entityName: str = Field(description="Exact name of the entity", min_length=1)
    observations: List[ObservationOrigin] = Field(description="Date and source of observations added in this change", min_length=1)


# Companion nodes

def read_companions(rows: Iterable[Dict[str, Any]],
                    observations: List[str]) -> Tuple[Dict[str, Origin], Dict[str, Superseded]]:
    """Sort the companion nodes of one entity into origins of current texts and superseded texts.

    A text in `observations` is current even if it is marked as superseded, and what belongs to no text is ignored.
    """
    current = {text_hash(o): o for o in observations}
    origins: Dict[str, Origin] = {}
    superseded: Dict[str, Superseded] = {}
    for row in rows:
        origin = Origin(row.get("createdAt"), row.get("agent"), row.get("source"))
        if row["textHash"] in current:
            origins[current[row["textHash"]]] = origin
        elif row.get("supersededAt") is not None:
            superseded[row["text"]] = Superseded(origin, row["supersededAt"], list(row.get("supersededBy") or []), row.get("reason"))
    return origins, superseded


def describe(rows: Iterable[Dict[str, Any]], observations: List[str],
             include_superseded: bool) -> Dict[str, Any]:
    """The fields observationInfo and superseded of a response, without those that do not apply."""
    origins, superseded = read_companions(rows, observations)
    fields: Dict[str, Any] = {}
    info = [ObservationInfo(index=i, createdAt=to_iso(origins[o].createdAt), agent=origins[o].agent, source=origins[o].source)
            for i, o in enumerate(observations) if origins.get(o, UNKNOWN) != UNKNOWN]
    if info:
        fields["observationInfo"] = info
    if include_superseded:
        fields["superseded"] = [
            SupersededObservation(text=text, createdAt=to_iso(s.origin.createdAt), agent=s.origin.agent, source=s.origin.source,
                                  supersededAt=to_iso(s.supersededAt), supersededBy=s.supersededBy, reason=s.reason)
            for text, s in sorted(superseded.items(), key=lambda item: (item[1].supersededAt, item[0]))]
    return fields


def companion_row(owner: str, text: str, data: Union[Origin, Superseded]) -> Dict[str, Any]:
    """All properties of a companion node."""
    row: Dict[str, Any] = {"owner": owner, "textHash": text_hash(text)}
    if isinstance(data, Superseded):
        return {**row, **data.origin._asdict(), "text": text, "supersededAt": data.supersededAt,
                "supersededBy": data.supersededBy, "reason": data.reason}
    return {**row, **data._asdict()}


def record_new(entity: str, gate: str, texts: str, new: str, source: str) -> str:
    """Cypher clause that writes the companion nodes of the observations `new` that are being added to `entity`.

    `texts` is a list made by hashed() that contains them. The query must supply $history and $agent_id. A text
    that was superseded on this entity becomes current again and keeps its original date and source.
    """
    return f"""
        FOREACH (t IN CASE WHEN $history AND {gate} THEN [t IN {texts} WHERE t.text IN {new}] ELSE [] END |
          MERGE (c:MemoryObservation {{ owner: {entity}.name, textHash: t.hash }})
          SET c.createdAt = CASE WHEN c.supersededAt IS NULL THEN timestamp() ELSE c.createdAt END,
              c.agent = CASE WHEN c.supersededAt IS NULL THEN $agent_id ELSE c.agent END,
              c.source = CASE WHEN c.supersededAt IS NULL THEN {source} ELSE c.source END
          REMOVE c.supersededAt, c.supersededBy, c.reason, c.text
        )"""
