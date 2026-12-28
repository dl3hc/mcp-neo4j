"""Unit tests for check_changes: which changes fit a given graph. No database needed."""

import pytest

from mcp_neo4j_memory import guards
from mcp_neo4j_memory.changes import ChangeRejected, ChangeSet, StoredState, check_changes

STORED = {
    "A": StoredState(["a1", "a2"], 3),
    "B": StoredState(["b1"], 7),
    "C": StoredState(["c1"], 0),
    "Empty": StoredState([], 1),
}
EDGES = {("C", "USES", "B")}


def rel(source, target, kind="USES"):
    return {"source": source, "relationType": kind, "target": target}


def obs(name, *texts, **extra):
    return {"entityName": name, "observations": list(texts), **extra}


def check(stored=STORED, edges=EDGES, **change):
    return check_changes(ChangeSet(**change), stored, dict.fromkeys(edges, {}))


MERGE = dict(
    expected_versions={"A": 3, "B": 7}, add_observations=[obs("A", "b1")], create_relations=[rel("C", "A")],
    delete_relations=[rel("C", "B")], delete_entities=["B"],
)


def test_merge_is_accepted():
    assert check(**MERGE) == {"A": ["a1", "a2", "b1"]}


def test_replacing_and_repeating_observations():
    assert check(expected_versions={"A": 3}, add_observations=[obs("A", "a2", "new", "new")],
                 delete_observations=[obs("A", "a1")]) == {"A": ["a2", "new"]}


def test_relation_to_an_entity_created_in_the_same_change():
    new = {"name": "New", "type": "concept", "observations": ["n1"]}
    assert check(create_entities=[new], create_relations=[rel("A", "New")]) == {"New": ["n1"]}


@pytest.mark.parametrize("reason, change", [
    ("the change is empty", {}),
    ("the change is empty", dict(expected_versions={"A": 3})),
    ("already exists", dict(create_entities=[{"name": "A", "type": "t", "observations": ["x"]}])),
    ("created twice", dict(create_entities=[{"name": "N", "type": "t", "observations": ["x"]}] * 2)),
    ("not found", dict(expected_versions={"X": 1}, delete_entities=["X"])),
    ("not found", dict(create_relations=[rel("A", "X")])),
    ("not found", dict(create_relations=[rel("X", "A")])),
    ("not found", dict(create_entities=[{"name": "N", "type": "t", "observations": ["x"]}], delete_entities=["N"])),
    ("expected version is missing", dict(add_observations=[obs("A", "x")])),
    ("expected version is missing", dict(delete_entities=["A"])),
    ("changed since it was read", dict(expected_versions={"A": 2}, add_observations=[obs("A", "x")])),
    ("changed since it was read", dict(expected_versions={"C": 5}, create_relations=[rel("A", "C")])),
    ("expectedVersion is not used here", dict(expected_versions={"A": 3}, add_observations=[obs("A", "x", expectedVersion=3)])),
    ("is changed and deleted", dict(expected_versions={"A": 3}, add_observations=[obs("A", "x")], delete_entities=["A"])),
    ("observation not found", dict(expected_versions={"A": 3}, delete_observations=[obs("A", "x")])),
    ("observation is added and deleted", dict(expected_versions={"A": 3}, add_observations=[obs("A", "a1")], delete_observations=[obs("A", "a1")])),
    ("relation not found", dict(delete_relations=[rel("B", "C")])),
    ("relation not found", dict(delete_relations=[rel("C", "B", "OWNS")])),
    ("self-loop", dict(create_relations=[rel("A", "A")])),
    ("relation is created and deleted", dict(create_relations=[rel("C", "B")], delete_relations=[rel("C", "B")])),
    ("relation of a deleted entity", dict(expected_versions={"A": 3}, create_relations=[rel("A", "C")], delete_entities=["A"])),
    ("dangling target", dict(create_relations=[rel("A", "Empty")])),
    ("dangling target", dict(expected_versions={"A": 3}, delete_observations=[obs("A", "a1", "a2")], create_relations=[rel("C", "A")])),
    ("still has a relation", dict(expected_versions={"B": 7}, delete_entities=["B"])),
])
def test_rejected(reason, change):
    with pytest.raises(ChangeRejected) as e:
        check(**change)
    assert any(p["reason"].startswith(reason) for p in e.value.problems), e.value.problems


def test_foreign_lock_rejects_even_the_other_end_of_a_relation():
    with pytest.raises(ChangeRejected) as e:
        check(stored={**STORED, "C": StoredState(["c1"], 0, "other")}, create_relations=[rel("A", "C")])
    assert e.value.problems == [{"entity": "C", "lockedBy": "other", "reason": "locked"}]


def test_all_problems_are_reported_at_once():
    with pytest.raises(ChangeRejected) as e:
        check(expected_versions={"A": 1, "B": 1}, add_observations=[obs("A", "x")], delete_entities=["B"])
    assert len(e.value.problems) == 3       # both versions and the relation of B


def test_dangling_entity_may_be_filled_in_the_same_change():
    check(expected_versions={"Empty": 1}, add_observations=[obs("Empty", "x")], create_relations=[rel("A", "Empty")])


def test_fingerprint_is_the_same_as_before_the_new_fields():
    """A change that was applied before an update of the server is still recognised afterwards."""
    relation = {"source": "a", "target": "b", "relationType": "USES"}
    dumped = ChangeSet(create_relations=[relation]).model_dump()
    assert dumped["create_relations"] == [relation]
    assert ChangeSet(create_relations=[relation]).fingerprint() != ChangeSet(
        create_relations=[{**relation, "runId": "r"}]).fingerprint()


@pytest.mark.parametrize("entity_type, hint", [
    ("concept", None), ("Project", "usually written 'project'"), ("EVENT", "not one of the usual")])
def test_entity_type_warning(entity_type, hint):
    warning = guards.entity_type_warning(entity_type)
    assert warning is None if hint is None else hint in warning
