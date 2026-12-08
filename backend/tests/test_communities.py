"""Community creation with graphdatascience 2.x, and the /post_processing call arguments."""
import json

import pandas as pd

import src.communities as com


class FakeGraphOps:
    def __init__(self, exists):
        self._exists, self.dropped = exists, []

    def exists(self, name):
        return self._exists

    def list(self):  # 2.x returns a list; the old code indexed it like a DataFrame
        return []

    def drop(self, name):
        self.dropped.append(name)

    def get(self, name):
        return f"graph:{name}"


class FakeLeiden:
    def __init__(self):
        self.kwargs = None

    def write(self, G, write_property, **kwargs):  # 2.x signature: snake_case only
        self.kwargs = {"G": G, "write_property": write_property, **kwargs}


class FakeGDS:
    def __init__(self, exists=False):
        self.graph, self.leiden = FakeGraphOps(exists), FakeLeiden()

    def run_cypher(self, query, params=None):
        return pd.DataFrame([{"graph_name": "communities", "nodes": 37, "rels": 80}])


def test_projection_drops_existing_and_returns_graph():
    gds = FakeGDS(exists=True)
    assert com.create_community_graph_projection(gds) == "graph:communities"
    assert gds.graph.dropped == ["communities"]
    assert com.create_community_graph_projection(FakeGDS(exists=False)) == "graph:communities"


def test_leiden_write_uses_snake_case_options():
    gds = FakeGDS()
    assert com.write_communities(gds, "graph:communities") is True
    assert gds.leiden.kwargs == {
        "G": "graph:communities", "write_property": "communities", "include_intermediate_communities": True,
        "relationship_weight_property": "weight", "max_levels": com.MAX_COMMUNITY_LEVELS,
        "min_community_size": com.MIN_COMMUNITY_SIZE,
    }


def test_post_processing_passes_embedding_settings_by_name(client, creds, fake_graph, monkeypatch, score_module):
    seen = {}
    monkeypatch.setattr(score_module, "create_communities", lambda *a, **k: seen.update(args=a, kwargs=k))

    class _DA:
        def __init__(self, graph): pass
        def update_node_relationship_count(self, name): return {}

    monkeypatch.setattr(score_module, "graphDBdataAccess", _DA)
    client.post("/post_processing", data={**creds, "tasks": json.dumps(["enable_communities"]),
                                          "embedding_provider": "openai", "embedding_model": "text-embedding-3-small"})
    # Before: positional call put the embedding provider into the `model` parameter.
    assert seen["kwargs"] == {"email": None, "embedding_provider": "openai", "embedding_model": "text-embedding-3-small"}
    assert len(seen["args"]) == 4  # uri, user, password, database
