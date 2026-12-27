"""Unit tests for pure-Python logic in traversal.py (no Neo4j required).

DB-backed behavior (actual get_neighbors/find_path/get_map results against a real graph)
is covered by tests/integration/test_traversal_IT.py and test_locking_IT.py against a real Neo4j testcontainer.
"""

import pytest

from mcp_neo4j_memory.traversal import (
    MAX_NEIGHBOR_DEPTH,
    MAX_PATH_DEPTH,
    Neo4jTraversal,
    _validate_relation_types,
    clamp_depth,
)


class TestClampDepth:
    def test_none_defaults(self):
        assert clamp_depth(None, MAX_NEIGHBOR_DEPTH, 2) == 2

    def test_within_range_unchanged(self):
        assert clamp_depth(3, MAX_NEIGHBOR_DEPTH, 2) == 3

    def test_above_maximum_clamped_down(self):
        assert clamp_depth(999, MAX_NEIGHBOR_DEPTH, 2) == MAX_NEIGHBOR_DEPTH

    def test_below_one_clamped_up(self):
        assert clamp_depth(0, MAX_NEIGHBOR_DEPTH, 2) == 1

    def test_path_depth_uses_its_own_cap(self):
        assert clamp_depth(999, MAX_PATH_DEPTH, 5) == MAX_PATH_DEPTH


class TestSafeRelationTypes:
    def test_valid_identifiers_pass_through(self):
        assert _validate_relation_types(["HAS_PART", "DEPENDS_ON"]) == ["HAS_PART", "DEPENDS_ON"]

    def test_none_returns_empty(self):
        assert _validate_relation_types(None) == []

    def test_empty_list_returns_empty(self):
        assert _validate_relation_types([]) == []

    def test_injection_attempt_is_rejected(self):
        # Relationship types can't be parameterized in Cypher and are embedded as literal
        # text - this is the one place that must defend against a caller trying to smuggle
        # a pattern/clause break out of the intended `[:TYPE1|TYPE2*..N]` shape.
        with pytest.raises(ValueError, match="edge_types"):
            _validate_relation_types(["HAS_PART", "X`]->(n) DETACH DELETE n //"])

    def test_invalid_type_is_rejected_not_dropped(self):
        # Dropping it would silently widen the search to all edge types.
        with pytest.raises(ValueError, match="has space"):
            _validate_relation_types(["has space"])


class TestRelationshipFilter:
    def test_any_direction_no_types(self):
        assert Neo4jTraversal._relationship_filter(None, "any") == ""

    def test_any_direction_with_types(self):
        assert Neo4jTraversal._relationship_filter(["HAS_PART", "DEPENDS_ON"], "any") == "HAS_PART|DEPENDS_ON"

    def test_outgoing_no_types(self):
        assert Neo4jTraversal._relationship_filter(None, "outgoing") == ">"

    def test_outgoing_with_types(self):
        assert Neo4jTraversal._relationship_filter(["HAS_PART"], "outgoing") == "HAS_PART>"

    def test_incoming_no_types(self):
        assert Neo4jTraversal._relationship_filter(None, "incoming") == "<"

    def test_incoming_with_types(self):
        assert Neo4jTraversal._relationship_filter(["HAS_PART"], "incoming") == "<HAS_PART"

    def test_direction_marker_is_set_on_every_type(self):
        # APOC reads "A|B>" as "A in any direction, B outgoing".
        assert Neo4jTraversal._relationship_filter(["A", "B"], "outgoing") == "A>|B>"
        assert Neo4jTraversal._relationship_filter(["A", "B"], "incoming") == "<A|<B"

    def test_unknown_direction_is_rejected(self):
        with pytest.raises(ValueError, match="direction"):
            Neo4jTraversal._relationship_filter(None, "sideways")
