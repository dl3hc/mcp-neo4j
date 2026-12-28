"""Unit tests for the companion data of observations: dates, sources and superseded texts. No database needed."""

import pytest
from pydantic import ValidationError

from mcp_neo4j_memory.changes import ChangeRejected, ChangeSet, StoredState, check_changes, plan_companions
from mcp_neo4j_memory.history import Origin, Superseded, from_iso, read_companions, text_hash, to_iso
from mcp_neo4j_memory.neo4j_memory import Entity, ObservationAddition, StoredEntity

NOW = 1000
OLD = Origin(10, "ann", "repo@1")
GONE = Superseded(Origin(5, "bob", None), 50, ["a1"], "outdated")
STORED = {
    "A": StoredState(["a1", "a2"], 3, None, {"a1": OLD}, {"a0": GONE}),
    "B": StoredState(["b1", "shared"], 7, None, {"b1": Origin(20, "bob", None), "shared": Origin(30, "bob", None)}, {"b0": GONE}),
    "C": StoredState(["shared"], 0),
}
VERSIONS = {"A": 3, "B": 7, "C": 0}


def obs(name, *texts, **extra):
    return {"entityName": name, "observations": list(texts), **extra}


def sup(name, old, new, **extra):
    return {"entityName": name, "oldObservations": old, "newObservations": new, **extra}


def entry(text, **extra):
    return {"text": text, "createdAt": to_iso(5), "agent": "bob", "source": None,
            "supersededAt": to_iso(50), "supersededBy": ["a1"], "reason": "outdated", **extra}


def plan(stored=STORED, **change):
    change = ChangeSet(**{"expected_versions": VERSIONS, **change})
    final = check_changes(change, stored, set())
    return final, plan_companions(change, stored, final, NOW, "me")


# writing

def test_new_observation_gets_date_agent_and_source():
    final, rows = plan(add_observations=[obs("A", "a1", "new", source="doc")])
    assert final == {"A": ["a1", "a2", "new"]}
    assert rows == {("A", "new"): Origin(NOW, "me", "doc")}        # a1 was there before and keeps its data


def test_superseding_keeps_the_origin_of_the_old_text():
    final, rows = plan(supersede_observations=[sup("A", ["a1", "a2"], ["new"], reason="merged", source="doc")])
    assert final == {"A": ["new"]}
    assert rows == {("A", "a1"): Superseded(OLD, NOW, ["new"], "merged"),
                    ("A", "a2"): Superseded(Origin(), NOW, ["new"], "merged"),
                    ("A", "new"): Origin(NOW, "me", "doc")}


def test_superseded_by_an_existing_observation():
    final, rows = plan(supersede_observations=[sup("A", ["a2"], ["a1"])])
    assert final == {"A": ["a1"]}
    assert rows == {("A", "a2"): Superseded(Origin(), NOW, ["a1"], None)}


def test_taking_back_a_supersession_restores_the_origin():
    final, rows = plan(add_observations=[obs("A", "a0", source="ignored")], delete_observations=[obs("A", "a1")])
    assert final == {"A": ["a2", "a0"]}
    assert rows == {("A", "a0"): GONE.origin, ("A", "a1"): None}


def test_moved_observation_keeps_its_origin():
    new = {"name": "N", "type": "t", "observations": ["b1"]}
    _, rows = plan(create_entities=[new], delete_observations=[obs("B", "b1")])
    assert rows == {("N", "b1"): Origin(20, "bob", None), ("B", "b1"): None}


def test_moved_observation_of_unknown_age_does_not_become_new():
    _, rows = plan(add_observations=[obs("B", "a2")], delete_observations=[obs("A", "a2")])
    assert rows[("B", "a2")] is None


def test_oldest_known_date_wins_if_several_entities_lose_the_text():
    _, rows = plan(add_observations=[obs("A", "shared")], delete_observations=[obs("B", "shared"), obs("C", "shared")])
    assert rows[("A", "shared")] == Origin(30, "bob", None)


def test_copied_observation_is_new():
    _, rows = plan(add_observations=[obs("A", "b1")])
    assert rows == {("A", "b1"): Origin(NOW, "me", None)}


def test_restore_info_comes_first():
    info = {"text": "b1", "createdAt": to_iso(1), "agent": "x", "source": "y"}
    _, rows = plan(add_observations=[obs("A", "b1", "unknown")], delete_observations=[obs("B", "b1")],
                   restore_info=[{"entityName": "A", "observations": [info, {"text": "unknown"}]}])
    assert rows[("A", "b1")] == Origin(1, "x", "y") and rows[("A", "unknown")] is None


# deleting an entity with superseded texts

def test_deleted_entity_hands_over_its_superseded_texts():
    final, rows = plan(delete_entities=["B"], move_superseded={"B": "A"})
    assert final == {"A": ["a1", "a2"]}         # its version increases
    assert rows == {("A", "b0"): GONE}


def test_deleted_entity_may_lose_its_superseded_texts_if_they_are_named():
    assert plan(delete_entities=["B"], purge_superseded=[obs("B", "b0")]) == ({}, {})
    assert plan(delete_entities=["B"], purge_superseded=[obs("B", "b0")], move_superseded={"B": "A"})[1] == {}


def test_moved_text_that_the_target_already_has():
    def moved(target):
        return plan({**STORED, "A": target}, delete_entities=["B"], move_superseded={"B": "A"})[1]
    assert moved(StoredState(["b0"], 3)) == {}
    newer, older = GONE._replace(supersededAt=60), GONE._replace(supersededAt=40)
    assert moved(StoredState(["x"], 3, None, {}, {"b0": newer})) == {}
    assert moved(StoredState(["x"], 3, None, {}, {"b0": older})) == {("A", "b0"): GONE}


def test_entity_recreated_with_superseded_texts():
    new = {"name": "N", "type": "t", "observations": ["n"]}
    _, rows = plan(create_entities=[new], restore_superseded=[{"entityName": "N", "superseded": [entry("n0")]}])
    assert rows == {("N", "n"): Origin(NOW, "me", None), ("N", "n0"): GONE}


def test_purge():
    assert plan(purge_superseded=[obs("A", "a0")]) == ({"A": ["a1", "a2"]}, {("A", "a0"): None})


# combinations the Dream Engine uses

def test_current_observation_becomes_superseded_again():
    final, rows = plan(delete_observations=[obs("A", "a1")], restore_superseded=[{"entityName": "A", "superseded": [entry("a1", supersededBy=["a2"])]}])
    assert final == {"A": ["a2"]}
    assert rows == {("A", "a1"): GONE._replace(supersededBy=["a2"])}


def test_superseded_entry_is_replaced_by_an_older_one():
    _, rows = plan(purge_superseded=[obs("A", "a0")],
                   restore_superseded=[{"entityName": "A", "superseded": [entry("a0", supersededAt=to_iso(40))]}])
    assert rows == {("A", "a0"): GONE._replace(supersededAt=40)}


def test_rewording_with_the_date_of_the_old_text():
    info = {"text": "new", "createdAt": to_iso(10), "agent": "ann", "source": "repo@1"}
    _, rows = plan(supersede_observations=[sup("A", ["a1"], ["new"])], restore_info=[{"entityName": "A", "observations": [info]}])
    assert rows == {("A", "a1"): Superseded(OLD, NOW, ["new"], None), ("A", "new"): OLD}


def test_target_of_a_move_is_changed_as_well_with_several_items_per_entity():
    stored = {**STORED, "B": STORED["B"]._replace(superseded={"b0": GONE, "a0": GONE._replace(supersededAt=40), "a1": GONE})}
    final, rows = plan(
        stored, delete_entities=["B"], move_superseded={"B": "A"}, purge_superseded=[obs("A", "a0")],
        add_observations=[obs("A", "x", source="1"), obs("A", "b0", source="2")],
        supersede_observations=[sup("A", ["a1"], ["y"], source="3"), sup("A", ["a2"], ["z"], source="4")])
    assert final == {"A": ["x", "b0", "y", "z"]}
    assert rows == {
        ("A", "a0"): GONE._replace(supersededAt=40),                # purged at A, but B still brings its own
        ("A", "a1"): Superseded(OLD, NOW, ["y"], None), ("A", "a2"): Superseded(Origin(), NOW, ["z"], None),
        ("A", "x"): Origin(NOW, "me", "1"), ("A", "b0"): Origin(NOW, "me", "2"),
        ("A", "y"): Origin(NOW, "me", "3"), ("A", "z"): Origin(NOW, "me", "4")}


@pytest.mark.parametrize("reason, change", [
    ("observation not found", dict(supersede_observations=[sup("A", ["x"], ["new"])])),
    ("observation not found", dict(create_entities=[{"name": "N", "type": "t", "observations": ["n"]}],
                                   supersede_observations=[sup("N", ["n"], ["new"])])),
    ("observation is added and superseded", dict(supersede_observations=[sup("A", ["a1"], ["a1"])])),
    ("observation is added and superseded", dict(supersede_observations=[sup("A", ["a1"], ["a2"]), sup("A", ["a2"], ["x"])])),
    ("observation is removed twice", dict(supersede_observations=[sup("A", ["a1"], ["x"]), sup("A", ["a1"], ["y"])])),
    ("observation is removed twice", dict(supersede_observations=[sup("A", ["a1"], ["x"])], delete_observations=[obs("A", "a1")])),
    ("observation is added and deleted", dict(supersede_observations=[sup("A", ["a1"], ["a2"])], delete_observations=[obs("A", "a2")])),
    ("is changed and deleted", dict(supersede_observations=[sup("B", ["b1"], ["x"])], delete_entities=["B"], move_superseded={"B": "A"})),
    ("expectedVersion is not used here", dict(supersede_observations=[sup("A", ["a1"], ["x"], expectedVersion=3)])),
    ("expected version is missing", dict(expected_versions={}, purge_superseded=[obs("A", "a0")])),
    ("expected version is missing", dict(expected_versions={"B": 7}, delete_entities=["B"], move_superseded={"B": "A"})),
    ("superseded observation not found", dict(purge_superseded=[obs("A", "a1")])),
    ("observation is added and purged", dict(purge_superseded=[obs("A", "a0")], add_observations=[obs("A", "a0")])),
    ("still has a superseded observation", dict(delete_entities=["B"])),
    ("superseded observations are moved, but", dict(move_superseded={"B": "A"})),
    ("is changed and deleted", dict(delete_entities=["A", "B"], move_superseded={"B": "A", "A": "C"})),
    ("not found", dict(delete_entities=["B"], move_superseded={"B": "X"})),
    ("is a current observation", dict(restore_superseded=[{"entityName": "A", "superseded": [entry("a1")]}])),
    ("is already superseded", dict(restore_superseded=[{"entityName": "A", "superseded": [entry("a0")]}])),
    ("is already superseded", dict(restore_superseded=[{"entityName": "A", "superseded": [entry("z"), entry("z")]}])),
    ("is already superseded", dict(purge_superseded=[obs("A", "a0")],
                                   restore_superseded=[{"entityName": "A", "superseded": [entry("a0"), entry("a0")]}])),
    ("is already superseded", dict(supersede_observations=[sup("A", ["a1"], ["x"])],
                                   restore_superseded=[{"entityName": "A", "superseded": [entry("a1")]}])),
    ("restore_info is only for", dict(restore_info=[{"entityName": "A", "observations": [{"text": "a1"}]}])),
    ("restore_info is only for", dict(restore_info=[{"entityName": "A", "observations": [{"text": "x"}]}])),
])
def test_rejected(reason, change):
    with pytest.raises(ChangeRejected) as e:
        plan(**change)
    assert any(p["reason"].startswith(reason) for p in e.value.problems), e.value.problems


def test_fingerprint_of_changes_without_history_is_the_same_as_before():
    """Otherwise repeating a change across the update would be rejected as a different one."""
    change = ChangeSet(expected_versions={"A": 3}, add_observations=[obs("A", "x")],
                       create_entities=[{"name": "N", "type": "t", "observations": ["n"]}])
    assert change.fingerprint() == "d410c785ce767be4cc4d6f890126ccb1ae3a73f076200909939cb06b471c9220"
    assert ChangeSet(purge_superseded=[obs("A", "x")]).fingerprint() != ChangeSet().fingerprint()


# reading

def row(of, **extra):
    return {"owner": "A", "textHash": text_hash(of), **extra}


def test_companions_are_read_tolerantly():
    """An older server version may have written in between: the list of observations decides what is current."""
    marked = {"supersededAt": 50, "supersededBy": ["x"], "text": "back"}
    origins, superseded = read_companions([
        row("a", createdAt=1, agent="x"), row("back", createdAt=2, **marked), row("deleted since", createdAt=3),
        row("old", createdAt=4, supersededAt=60, supersededBy=["a"], reason="r", text="old")], ["a", "back", "legacy"])
    assert origins == {"a": Origin(1, "x", None), "back": Origin(2, None, None)}
    assert superseded == {"old": Superseded(Origin(4, None, None), 60, ["a"], "r")}


def test_iso_times_are_exact():
    assert to_iso(1767003300123) == "2025-12-29T10:15:00.123Z"
    for ms in (0, 999, 1767003300001, 1767003300999):
        assert from_iso(to_iso(ms)) == ms
    assert from_iso("2025-12-29T11:15:00.123+01:00") == 1767003300123


@pytest.mark.parametrize("time", ["yesterday", "2025-12-29T10:15:00", ""])
def test_unclear_times_are_rejected(time):
    with pytest.raises(ValidationError):
        ChangeSet(restore_superseded=[{"entityName": "A", "superseded": [entry("x", supersededAt=time)]}])


def test_responses_without_history_look_the_same_as_before():
    assert StoredEntity(name="A", type="t", observations=[]).model_dump() == {"name": "A", "type": "t", "observations": [], "version": 0}
    assert "source" not in Entity(name="A", type="t", observations=[]).model_dump_json()
    assert "source" not in ObservationAddition(entityName="A", observations=["x"]).model_dump()
    assert Entity(name="A", type="t", observations=[], source="s").model_dump()["source"] == "s"
