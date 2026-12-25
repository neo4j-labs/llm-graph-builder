"""Typed schemas (src/schema_store): model, storage, import/export, generators, dry run, API wiring."""
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from neo4j_graphrag.components.schema import GraphSchema

from src.extraction.extractor import storable
from src.schema_store import convert, generate, store
from src.schema_store.model import (for_extraction, parse_graph_schema, required_properties, schema_to_dict, validate_name)
from src.shared.llm_graph_builder_exception import LLMGraphBuilderException

SCHEMA = {
    "node_types": [
        {"label": "Person", "description": "A human being", "properties": [
            {"name": "name", "type": "STRING"},
            {"name": "birth_date", "type": "DATE", "required": True},
            {"name": "email", "type": "STRING"}]},
        {"label": "Company", "properties": [{"name": "name", "type": "STRING"},
                                            {"name": "founded_year", "type": "INTEGER"}]},
    ],
    "relationship_types": [{"label": "WORKS_AT"}],
    "patterns": [{"source": "Person", "relationship": "WORKS_AT", "target": "Company"}],
    "constraints": [{"type": "KEY", "node_type": "Person", "property_names": ["email"]}],
    "additional_node_types": False,
    "additional_relationship_types": False,
    "additional_patterns": False,
}


def schema(**changes) -> GraphSchema:
    return parse_graph_schema({**SCHEMA, **changes})


# --- model ----------------------------------------------------------------------------------

def test_parse_valid_schema_keeps_types_and_moves_required_to_existence_constraints():
    s = schema()
    person = s.node_type_from_label("Person")
    assert {p.name: p.type for p in person.properties}["birth_date"] == "DATE"
    # neo4j-graphrag 1.23: PropertyType.required -> EXISTENCE constraint; KEY also implies required
    assert required_properties(s, "Person") == {"birth_date", "email"}
    assert sorted(c.type for c in s.constraints) == ["EXISTENCE", "KEY"]


def test_schema_to_dict_is_canonical_and_round_trips():
    data = schema_to_dict(schema())
    assert all("required" not in p for nt in data["node_types"] for p in nt["properties"])
    assert all("property_name" not in c for c in data["constraints"])
    assert schema_to_dict(parse_graph_schema(data)) == data


@pytest.mark.parametrize("bad, message", [
    ({"node_types": []}, "at least one node type"),
    ({"node_types": [{"label": "Document"}]}, "reserved"),
    ({"node_types": [{"label": "__Entity__"}]}, "reserved"),
    ({"node_types": [{"label": "Bad Label"}]}, "Invalid node type"),
    ({"node_types": [{"label": "A"}], "relationship_types": [{"label": "HAS_ENTITY"}]}, "reserved"),
    ({"node_types": [{"label": "A"}],
      "constraints": [{"type": "EXISTENCE", "node_type": "Missing", "property_names": ["x"]}]}, "Invalid schema"),
    ("[1, 2]", "expected an object"),
])
def test_parse_rejects_invalid_schemas(bad, message):
    with pytest.raises(LLMGraphBuilderException, match=message):
        parse_graph_schema(bad)


def test_types_named_only_in_patterns_are_added():
    s = parse_graph_schema({"node_types": [{"label": "Product"}],
                            "patterns": [["Product", "STORED_AT", "Warehouse"]]})
    assert [nt.label for nt in s.node_types] == ["Product", "Warehouse"]
    assert [rt.label for rt in s.relationship_types] == ["STORED_AT"]


def test_parse_accepts_json_string():
    assert parse_graph_schema(json.dumps(SCHEMA)).node_type_from_label("Company") is not None


@pytest.mark.parametrize("name", ["Finance v2", "legal_contracts", "a.b-c"])
def test_valid_names(name):
    assert validate_name(f"  {name} ") == name


@pytest.mark.parametrize("name", ["", "   ", "x" * 81, "bad/name", "<script>"])
def test_invalid_names(name):
    with pytest.raises(LLMGraphBuilderException):
        validate_name(name)


def test_for_extraction_turns_key_into_existence_so_it_is_no_merge_key():
    from src.extraction.schema import key_property_for
    original = schema()
    assert key_property_for(original, "Person") == "email"  # a KEY would change the entity identity
    s = for_extraction(original)
    assert key_property_for(s, "Person") == "name"
    assert required_properties(s, "Person") == {"birth_date", "email"}  # still required in the prompt
    assert len(s.node_types) == 2 and len(s.patterns) == 1


def test_for_extraction_without_keys_returns_the_schema_unchanged():
    s = schema(constraints=[])
    assert for_extraction(s) is s


# --- store (fake graph that emulates the four queries) ---------------------------------------

class SchemaGraph:
    def __init__(self):
        self.nodes: list[dict] = []

    def query(self, query, params=None):
        params = params or {}
        if "CREATE (s:" in query:
            version = max([n["version"] for n in self.nodes if n["name"] == params["name"]], default=0) + 1
            self.nodes.append({**{k: params[k] for k in ("name", "description", "source", "created_by",
                                                         "created_at", "schema_json")}, "version": version})
            return [{"version": version}]
        if "DETACH DELETE" in query:
            keep = [n for n in self.nodes if not (n["name"] == params["name"]
                                                  and params["version"] in (None, n["version"]))]
            deleted, self.nodes = len(self.nodes) - len(keep), keep
            return [{"deleted": deleted}]
        if "collect(s) AS versions" in query:
            names = sorted({n["name"] for n in self.nodes})
            out = []
            for name in names:
                versions = sorted((n for n in self.nodes if n["name"] == name), key=lambda n: -n["version"])
                out.append({"schema": versions[0], "versions": [v["version"] for v in versions]})
            return out
        matches = [n for n in self.nodes if n["name"] == params["name"]
                   and params["version"] in (None, n["version"])]
        return [{"schema": max(matches, key=lambda n: n["version"])}] if matches else []


def test_save_adds_versions_and_get_returns_latest_or_requested():
    g = SchemaGraph()
    first = store.save_schema(g, "Finance", SCHEMA, description="v1", created_by="a@b.c")
    second = store.save_schema(g, "Finance", {**SCHEMA, "constraints": []}, source="edit")
    assert (first.version, second.version) == (1, 2)
    assert store.get_schema(g, "Finance").version == 2
    assert len(store.get_schema(g, "Finance", 1).graph_schema.constraints) == 2
    assert [c.type for c in store.get_schema(g, "Finance").graph_schema.constraints] == ["EXISTENCE"]
    listed = store.list_schemas(g)
    assert listed[0]["name"] == "Finance" and listed[0]["versions"] == [2, 1] and listed[0]["node_types"] == 2


def test_save_validates_before_writing():
    g = SchemaGraph()
    with pytest.raises(LLMGraphBuilderException):
        store.save_schema(g, "Bad", {"node_types": [{"label": "Chunk"}]})
    assert g.nodes == []


def test_unknown_source_is_stored_as_manual():
    assert store.save_schema(SchemaGraph(), "S", SCHEMA, source="hacker").source == "manual"


def test_get_missing_schema_raises():
    with pytest.raises(LLMGraphBuilderException, match="not found"):
        store.get_schema(SchemaGraph(), "Nope", 3)


def test_delete_one_version_or_all():
    g = SchemaGraph()
    for _ in range(3):
        store.save_schema(g, "S", SCHEMA)
    assert store.delete_schema(g, "S", 2) == 1
    assert store.list_schemas(g)[0]["versions"] == [3, 1]
    assert store.delete_schema(g, "S") == 2 and store.list_schemas(g) == []


def test_list_skips_corrupt_nodes():
    g = SchemaGraph()
    store.save_schema(g, "Good", SCHEMA)
    g.nodes.append({"name": "Broken", "version": 1, "schema_json": "{not json", "source": "manual",
                    "description": None, "created_by": None, "created_at": "x"})
    assert [s["name"] for s in store.list_schemas(g)] == ["Good"]


# --- JSON / YAML ----------------------------------------------------------------------------------

@pytest.mark.parametrize("fmt, file_name", [("json", "s.json"), ("yaml", "s.yaml")])
def test_export_import_round_trip(fmt, file_name):
    text = convert.export_schema(schema(), fmt)
    imported, source, warnings = convert.import_schema(text, file_name)
    assert source == fmt and warnings == []
    assert schema_to_dict(imported) == schema_to_dict(schema())


def test_import_rejects_unknown_extension_and_bad_content():
    with pytest.raises(LLMGraphBuilderException, match="Unsupported"):
        convert.import_schema("{}", "schema.txt")
    with pytest.raises(LLMGraphBuilderException, match="Invalid JSON"):
        convert.import_schema("{nope", "s.json")
    with pytest.raises(LLMGraphBuilderException, match="empty"):
        convert.import_schema("  ", "s.yaml")


def test_import_rejects_oversized_files(monkeypatch):
    monkeypatch.setattr(convert, "MAX_IMPORT_BYTES", 10)
    with pytest.raises(LLMGraphBuilderException, match="larger than"):
        convert.import_schema("x" * 11, "s.json")


def test_yaml_import_does_not_construct_python_objects():
    with pytest.raises(LLMGraphBuilderException, match="Invalid YAML"):
        convert.import_schema("!!python/object/apply:os.system ['echo hi']", "s.yaml")


# --- OWL / RDF ------------------------------------------------------------------------------------

ONTOLOGY_TTL = """
@prefix : <http://example.org/onto#> .
@prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
@prefix xsd: <http://www.w3.org/2001/XMLSchema#> .

<http://example.org/onto> a owl:Ontology ; owl:imports <http://example.org/other> .
:Agent a owl:Class ; rdfs:comment "Something that acts"@en .
:Person a owl:Class ; rdfs:subClassOf :Agent ; rdfs:label "Person"@en .
:Organization a owl:Class ; rdfs:subClassOf :Agent .
:Project a owl:Class .
:name a owl:DatatypeProperty ; rdfs:domain :Agent ; rdfs:range xsd:string .
:birthDate a owl:DatatypeProperty ; rdfs:domain :Person ; rdfs:range xsd:date ; rdfs:comment "Date of birth" .
:headcount a owl:DatatypeProperty ; rdfs:domain :Organization ; rdfs:range xsd:nonNegativeInteger .
:orphanProp a owl:DatatypeProperty ; rdfs:range xsd:string .
:worksFor a owl:ObjectProperty ; rdfs:domain :Person ; rdfs:range :Organization .
:fundedBy a owl:ObjectProperty ; rdfs:domain :Project ;
    rdfs:range [ a owl:Class ; owl:unionOf ( :Person :Organization ) ] .
:Person rdfs:subClassOf [ a owl:Restriction ; owl:onProperty :worksFor ; owl:maxCardinality 3 ] .
"""


def test_owl_turtle_maps_classes_properties_inheritance_and_patterns():
    s, source, warnings = convert.import_schema(ONTOLOGY_TTL, "onto.ttl")
    assert source == "owl"
    assert sorted(nt.label for nt in s.node_types) == ["Agent", "Organization", "Person", "Project"]
    person = {p.name: p for p in s.node_type_from_label("Person").properties}
    assert person["birthDate"].type == "DATE" and person["birthDate"].description == "Date of birth"
    assert person["name"].type == "STRING"  # inherited from Agent
    assert {p.name: p.type for p in s.node_type_from_label("Organization").properties}["headcount"] == "INTEGER"
    assert s.node_type_from_label("Agent").description == "Something that acts"
    patterns = {(p.source, p.relationship, p.target) for p in s.patterns}
    assert patterns == {("Person", "WORKS_FOR", "Organization"), ("Project", "FUNDED_BY", "Person"),
                        ("Project", "FUNDED_BY", "Organization")}
    assert s.additional_node_types is False and s.additional_patterns is True
    joined = " ".join(warnings)
    assert "orphanProp" in joined and "owl:Restriction" in joined and "owl:imports" in joined


def test_owl_rdfxml_is_parsed():
    xml = """<?xml version="1.0"?>
<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#"
         xmlns:rdfs="http://www.w3.org/2000/01/rdf-schema#" xmlns:owl="http://www.w3.org/2002/07/owl#">
  <owl:Class rdf:about="http://example.org/Invoice"/>
  <owl:DatatypeProperty rdf:about="http://example.org/total">
    <rdfs:domain rdf:resource="http://example.org/Invoice"/>
    <rdfs:range rdf:resource="http://www.w3.org/2001/XMLSchema#decimal"/>
  </owl:DatatypeProperty>
</rdf:RDF>"""
    s, _, _ = convert.import_schema(xml, "invoice.owl")
    assert {p.name: p.type for p in s.node_type_from_label("Invoice").properties} == {"total": "FLOAT"}


def test_owl_xml_with_entities_is_refused():
    xxe = """<?xml version="1.0"?><!DOCTYPE r [<!ENTITY x SYSTEM "file:///etc/passwd">]>
<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">&x;</rdf:RDF>"""
    with pytest.raises(LLMGraphBuilderException, match="DOCTYPE"):
        convert.import_schema(xxe, "evil.rdf")


def test_jsonld_with_remote_context_is_refused():
    doc = json.dumps({"@context": "https://example.org/context.jsonld", "@id": "x"})
    with pytest.raises(LLMGraphBuilderException, match="remote @context"):
        convert.import_schema(doc, "onto.jsonld")
    with pytest.raises(LLMGraphBuilderException, match="remote @context"):
        convert.import_schema(doc, "onto.json")  # JSON-LD saved as .json is detected too


def test_jsonld_with_inline_context_is_parsed():
    doc = json.dumps({
        "@context": {"owl": "http://www.w3.org/2002/07/owl#", "rdf": "http://www.w3.org/1999/02/22-rdf-syntax-ns#"},
        "@graph": [{"@id": "http://example.org/Patient", "@type": "owl:Class"}],
    })
    s, source, _ = convert.import_schema(doc, "onto.jsonld")
    assert source == "owl" and [nt.label for nt in s.node_types] == ["Patient"]


def test_owl_without_classes_or_with_reserved_labels():
    with pytest.raises(LLMGraphBuilderException, match="No classes"):
        convert.import_schema("@prefix : <http://e.org/> . :a :b :c .", "x.ttl")
    ttl = ("@prefix owl: <http://www.w3.org/2002/07/owl#> . @prefix : <http://e.org/> .\n"
           ":Document a owl:Class . :Invoice a owl:Class .")
    s, _, warnings = convert.import_schema(ttl, "x.ttl")
    assert [nt.label for nt in s.node_types] == ["Invoice"] and "reserved" in " ".join(warnings)


def test_owl_parse_error_is_reported():
    with pytest.raises(LLMGraphBuilderException, match="Could not parse"):
        convert.import_schema("this is not turtle <<<", "x.ttl")


# --- generators (LLM mocked) ----------------------------------------------------------------

def _fake_extractor(monkeypatch, result: dict, tokens: int = 42, seen: dict | None = None):
    async def fake(model, text, template=None):
        if seen is not None:
            seen["text"], seen["template"] = text, template
        return GraphSchema.model_validate(result), tokens
    monkeypatch.setattr(generate, "_run_text_extractor", fake)


def test_drop_reserved_removes_app_labels_and_properties():
    raw = GraphSchema.model_validate({
        "node_types": [{"label": "Person", "properties": [{"name": "id", "type": "STRING"},
                                                          {"name": "embedding", "type": "LIST"},
                                                          {"name": "age", "type": "INTEGER"}]},
                       {"label": "Chunk"}, {"label": "Document"}],  # "__X__" labels: refused by GraphSchema itself
        "relationship_types": [{"label": "HAS_ENTITY"}, {"label": "KNOWS"}],
        "patterns": [{"source": "Chunk", "relationship": "HAS_ENTITY", "target": "Person"},
                     {"source": "Person", "relationship": "KNOWS", "target": "Person"}],
    })
    s = generate.drop_reserved(raw)
    assert [nt.label for nt in s.node_types] == ["Person"]
    assert [p.name for p in s.node_types[0].properties] == ["age"]
    assert [rt.label for rt in s.relationship_types] == ["KNOWS"] and len(s.patterns) == 1


async def test_schema_from_text_truncates_and_cleans(monkeypatch):
    seen = {}
    _fake_extractor(monkeypatch, {"node_types": [{"label": "Person"}, {"label": "Chunk"}]}, seen=seen)
    s, tokens = await generate.schema_from_text("m", "x" * (generate.MAX_TEXT_CHARS + 500))
    assert len(seen["text"]) == generate.MAX_TEXT_CHARS
    assert [nt.label for nt in s.node_types] == ["Person"] and tokens == 42


async def test_schema_from_empty_text_is_refused():
    with pytest.raises(LLMGraphBuilderException, match="No text"):
        await generate.schema_from_text("m", "   ")


class _DocGraph:
    """Fake graph answering the sampling query: name -> (known, source, chunk texts)."""
    def __init__(self, docs):
        self.docs, self.params = docs, None

    def query(self, q, params):
        self.params = params
        return [{"name": n, "known": n in self.docs, "source": self.docs.get(n, (None, None))[0],
                 "texts": self.docs.get(n, (None, []))[1]} for n in params["names"]]


def test_sample_text_from_files_uses_chunks_and_reports_skipped():
    g = _DocGraph({"a.pdf": ("local file", ["one", "two"]), "page": ("Web Page", [])})
    text, skipped = generate.sample_text_from_files(g, "neo4j://x", ["a.pdf", "a.pdf", "page", "gone.pdf"])
    assert text == "one\n\ntwo"
    assert g.params == {"names": ["a.pdf", "page", "gone.pdf"], "per_file": generate.SAMPLE_CHUNKS // 3}
    assert [s.split(":")[0] for s in skipped] == ["page", "gone.pdf"] and "process it first" in skipped[0]
    with pytest.raises(LLMGraphBuilderException, match="Select at least one"):
        generate.sample_text_from_files(g, "neo4j://x", [])
    with pytest.raises(LLMGraphBuilderException, match="Select up to"):
        generate.sample_text_from_files(g, "neo4j://x", [f"f{i}" for i in range(generate.MAX_FILES + 1)])
    with pytest.raises(LLMGraphBuilderException, match="None of the selected files"):
        generate.sample_text_from_files(g, "neo4j://x", ["page"])


def test_unprocessed_local_upload_is_read_from_the_uploaded_file(tmp_path, monkeypatch):
    monkeypatch.setattr(generate, "MERGED_DIR", tmp_path)
    monkeypatch.delenv("GCS_FILE_CACHE", raising=False)
    (tmp_path / "notes.txt").write_text("Alice works at Acme in Berlin.")
    g = _DocGraph({"notes.txt": ("local file", []), "missing.txt": ("local file", [])})
    text, skipped = generate.sample_text_from_files(g, "neo4j://x", ["notes.txt", "missing.txt"])
    assert "Alice works at Acme" in text
    assert skipped == ["missing.txt: the uploaded file could not be read"]
    with pytest.raises(LLMGraphBuilderException, match="Invalid file name"):
        generate._local_upload_pages("neo4j://x", "../secret.txt")


def test_spread_takes_start_middle_and_end_within_budget():
    texts = [f"c{i}" for i in range(100)]
    picked = generate._spread(texts, 4, 1000).split("\n\n")
    assert picked == ["c0", "c25", "c50", "c75"]
    assert len(generate._spread(["x" * 50], 4, 10)) == 10


@pytest.mark.parametrize("text, source, labels", [
    ("Person-WORKS_AT->Company\nCompany-located_in->City", "manual", ["Person", "Company", "City"]),
    ("(Person)-[:KNOWS]->(Person), Person-LIVES_IN->City", "manual", ["Person", "City"]),
    ('```json\n{"node_types": [{"label": "Person"}]}\n```', "json", ["Person"]),
    ('{"triplet": ["Crime-OCCURRED_AT->Location"]}', "manual", ["Crime", "Location"]),
    ("node_types:\n  - label: Person\n", "yaml", ["Person"]),
])
def test_pasted_schema_is_read_as_is(text, source, labels):
    s, src, _ = convert.read_pasted_schema(text)
    assert src == source and [nt.label for nt in s.node_types] == labels


def test_pasted_owl_turtle_is_read_as_is():
    s, src, _ = convert.read_pasted_schema(ONTOLOGY_TTL)
    assert src == "owl" and "Person" in {nt.label for nt in s.node_types}


@pytest.mark.parametrize("text", ["Alice works at Acme, founded in 1999.", '[{"name": "Alice"}]',
                                  "Contracts between companies: parties, dates, amounts"])
def test_plain_text_and_data_are_not_read_as_a_schema(text):
    assert convert.read_pasted_schema(text) is None


def test_pasted_schema_that_is_invalid_is_reported_not_guessed():
    with pytest.raises(LLMGraphBuilderException):
        convert.read_pasted_schema('{"node_types": [{"label": "Chunk"}]}')


async def test_schema_from_input_uses_the_model_only_for_plain_text(monkeypatch):
    seen = {}
    _fake_extractor(monkeypatch, {"node_types": [{"label": "Person"}]}, seen=seen)
    s, tokens, source, _ = await generate.schema_from_input("m", "Person-WORKS_AT->Company")
    assert (tokens, source, "text" in seen) == (0, "manual", False)
    s, tokens, source, _ = await generate.schema_from_input("m", "Alice works at Acme")
    assert (tokens, source, seen["text"]) == (42, "text", "Alice works at Acme")


# --- dry run ---------------------------------------------------------------------------------------

# --- extraction wiring --------------------------------------------------------------------------

class RecordingGraph:
    def __init__(self):
        self.queries = []

    def query(self, q, params=None):
        self.queries.append((q, params))
        return []


def _params(**kw):
    base = dict(schema_name=None, schema_version=None, allowedNodes="A", allowedRelationship="",
                model="openai_gpt_6_luna", file_name="f.pdf")
    return SimpleNamespace(**{**base, **kw})


def test_resolve_with_graphrag_and_no_saved_schema_passes_the_legacy_fields_through(monkeypatch):
    from src.main import resolve_extraction_schema
    monkeypatch.setenv("EXTRACTION_ENGINE", "graphrag")
    assert resolve_extraction_schema(RecordingGraph(), _params()) == ("A", "", None)


def test_resolve_saved_schema_with_graphrag(monkeypatch):
    import src.main as main
    monkeypatch.setenv("EXTRACTION_ENGINE", "graphrag")
    saved = SimpleNamespace(name="Finance", version=3, graph_schema=schema())
    monkeypatch.setattr(main, "get_saved_schema", lambda graph, name, version: saved)
    g = RecordingGraph()
    nodes, rels, typed = main.resolve_extraction_schema(g, _params(schema_name="Finance"))
    assert (nodes, rels) == (None, None) and len(typed.node_types) == 2
    assert {c.type for c in typed.constraints} == {"EXISTENCE"}
    query, params = g.queries[0]
    assert "SET d.schemaName" in query and params == {"file_name": "f.pdf", "name": "Finance", "version": 3}


@pytest.mark.parametrize("fields", [{}, {"schema_name": "Finance"}])
def test_langchain_engine_extracts_without_any_schema(monkeypatch, fields):
    import src.main as main
    monkeypatch.setenv("EXTRACTION_ENGINE", "langchain")
    monkeypatch.setattr(main, "get_saved_schema", lambda *a: pytest.fail("schema must not be loaded"))
    g = RecordingGraph()
    assert main.resolve_extraction_schema(g, _params(**fields)) == ("", "", None)
    assert g.queries == []


# --- property guard -------------------------------------------------------------------------------

@pytest.mark.parametrize("value, expected", [
    ("x", "x"), (3, 3), (2.5, 2.5), (True, True),
    (["a", "b"], ["a", "b"]), ([1, 2.5], [1, 2.5]), (["a", None], ["a"]),
    ({"city": "Paris"}, '{"city": "Paris"}'),
    ([{"a": 1}], '[{"a": 1}]'),
    (["a", 1], '["a", 1]'),
    ([True, 1], "[true, 1]"),
])
def test_storable_keeps_neo4j_types_and_serialises_the_rest(value, expected):
    assert storable(value) == expected


# --- API ------------------------------------------------------------------------------------------

@pytest.fixture
def api(monkeypatch):
    import src.schema_store.api as api_mod
    graph = SchemaGraph()
    monkeypatch.setattr(api_mod, "create_graph_database_connection", lambda credentials: graph)
    return SimpleNamespace(module=api_mod, graph=graph)


def test_api_save_list_get_delete(client, creds, api):
    r = client.post("/schemas/save", data={**creds, "name": "Finance", "graph_schema": json.dumps(SCHEMA)}).json()
    assert r["status"] == "Success" and r["data"]["version"] == 1
    listed = client.post("/schemas/list", data=creds).json()["data"]
    assert listed[0]["name"] == "Finance"
    got = client.post("/schemas/get", data={**creds, "name": "Finance", "version": "1"}).json()["data"]
    assert got["schema"]["patterns"][0]["relationship"] == "WORKS_AT"
    assert client.post("/schemas/delete", data={**creds, "name": "Finance"}).json()["data"] == {"deleted": 1}


def test_api_save_invalid_schema_returns_failed_with_reason(client, creds, api):
    r = client.post("/schemas/save", data={**creds, "name": "X",
                                           "graph_schema": json.dumps({"node_types": [{"label": "Chunk"}]})}).json()
    assert r["status"] == "Failed" and "reserved" in r["error"]


def test_api_get_with_empty_version_means_latest(client, creds, api):
    store.save_schema(api.graph, "S", SCHEMA)
    store.save_schema(api.graph, "S", SCHEMA)
    assert client.post("/schemas/get", data={**creds, "name": "S", "version": ""}).json()["data"]["version"] == 2


def test_api_import_owl_file(client, creds, api):
    r = client.post("/schemas/import", data=creds,
                    files={"file": ("onto.ttl", ONTOLOGY_TTL.encode(), "text/turtle")}).json()
    assert r["status"] == "Success" and r["data"]["source"] == "owl"
    assert {nt["label"] for nt in r["data"]["schema"]["node_types"]} == {"Agent", "Person", "Organization", "Project"}
    assert r["data"]["warnings"]


def test_api_export_yaml(client, creds, api):
    r = client.post("/schemas/export", data={**creds, "graph_schema": json.dumps(SCHEMA), "format": "yaml",
                                             "name": "My Schema"}).json()
    assert r["data"]["file_name"] == "My_Schema.yaml" and "node_types:" in r["data"]["content"]


def test_api_generate_from_files_and_text(client, creds, api, monkeypatch):
    calls = {}

    async def from_files(model, graph, uri, names):
        calls["files"] = names
        return schema(), 10, ["b.pdf: process it first"]

    async def from_text(model, text):
        calls["text"] = text
        return schema(), 5

    monkeypatch.setattr(api.module.generate, "schema_from_files", from_files)
    monkeypatch.setattr(api.module.generate, "schema_from_text", from_text)
    r = client.post("/schemas/generate", data={**creds, "model": "m", "file_names": '["a.pdf"]'}).json()
    assert r["data"]["source"] == "files" and calls["files"] == ["a.pdf"] and r["data"]["token_usage"] == 10
    assert r["data"]["read_as"] == "model" and r["data"]["warnings"] == ["b.pdf: process it first"]
    r = client.post("/schemas/generate", data={**creds, "model": "m", "text": "Alice works at Acme"}).json()
    assert r["data"]["source"] == "text" and calls["text"] == "Alice works at Acme" and r["data"]["read_as"] == "model"
    r = client.post("/schemas/generate", data={**creds, "model": "m", "text": "Person-WORKS_AT->Company"}).json()
    assert r["data"]["read_as"] == "schema" and r["data"]["token_usage"] == 0
    bad = client.post("/schemas/generate", data={**creds, "model": "m", "file_names": "a.pdf"}).json()
    assert bad["status"] == "Failed" and "JSON list" in bad["error"]


def test_connect_reports_the_extraction_engine(client, creds, fake_graph, monkeypatch, score_module):
    monkeypatch.setenv("EXTRACTION_ENGINE", "graphrag")
    monkeypatch.setattr(score_module, "connection_check_and_get_vector_dimensions",
                        lambda *a: {"db_vector_dimension": 384, "message": "Connection Successful"})
    assert client.post("/connect", data=creds).json()["data"]["extraction_engine"] == "graphrag"


def test_database_property_types_are_mapped_to_graph_schema_names():
    from src.schema_store.generate import _schema_type
    assert [_schema_type(t) for t in ("DATE_TIME", "LOCAL_DATE_TIME", "TIME", "date", "STRING", "WEIRD")] == [
        "ZONED_DATETIME", "LOCAL_DATETIME", "ZONED_TIME", "DATE", "STRING", "STRING"]


_TEMPLATES = Path(__file__).resolve().parents[2] / "frontend" / "src" / "assets" / "schemaTemplates.json"


@pytest.mark.skipif(not _TEMPLATES.exists(), reason="frontend templates not present (backend-only checkout)")
def test_frontend_schema_templates_are_valid_schemas():
    templates = json.loads(_TEMPLATES.read_text())
    assert len({t["id"] for t in templates}) == len(templates) >= 10
    for t in templates:
        s = parse_graph_schema(t["schema"])
        assert t["name"] and s.node_types and s.patterns
