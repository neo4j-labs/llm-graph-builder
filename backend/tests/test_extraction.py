"""neo4j-graphrag extraction engine (src/extraction/)."""
import asyncio
import json

import pytest
from langchain_core.documents import Document
from neo4j_graphrag.components.schema import GraphSchema
from neo4j_graphrag.components.types import Neo4jGraph, Neo4jNode, Neo4jRelationship
from neo4j_graphrag.llm.types import LLMResponse, LLMUsage

from src import extraction
from src.extraction import extractor as ex
from src.extraction import llm_factory
from src.extraction.llm_factory import GraphragLLM
from src.extraction.schema import (ensure_name_and_description, key_property_for, parse_allowed,
                                   schema_from_allowed)
from src.extraction.writer import build_rows
from src.shared.llm_graph_builder_exception import LLMGraphBuilderException


# --- engine flag ----------------------------------------------------------------------

def test_engine_default_is_langchain(monkeypatch):
    monkeypatch.delenv("EXTRACTION_ENGINE", raising=False)
    assert extraction.extraction_engine("openai_gpt_6_luna") == "langchain"


def test_engine_graphrag_but_diffbot_stays_langchain(monkeypatch):
    monkeypatch.setenv("EXTRACTION_ENGINE", "GraphRAG")
    assert extraction.extraction_engine("openai_gpt_6_luna") == "graphrag"
    assert extraction.extraction_engine("diffbot") == "langchain"


def test_engine_rejects_unknown(monkeypatch):
    monkeypatch.setenv("EXTRACTION_ENGINE", "magic")
    with pytest.raises(ValueError, match="EXTRACTION_ENGINE"):
        extraction.extraction_engine("openai_gpt_6_luna")


# --- LLM factory ------------------------------------------------------------------------

@pytest.fixture(autouse=True)
def _clear_llm_cache():
    llm_factory.get_graphrag_llm.cache_clear()
    yield
    llm_factory.get_graphrag_llm.cache_clear()


@pytest.mark.parametrize("model,env,cls,structured,provider", [
    ("openai_gpt_6_luna", "gpt-6-luna,sk-test", "OpenAILLM", True, "openai"),
    ("anthropic_claude_5_5_sonnet", "claude-sonnet-5-5,sk-ant-test", "AnthropicLLM", True, "anthropic"),
    ("fireworks_gpt_oss", "accounts/fireworks/models/gpt-oss-120b,fw-test", "OpenAILLM", False, "fireworks"),
    ("groq_llama3_1_8b", "llama-3.1-8b-instant,https://api.groq.com/openai/v1,gsk-test", "OpenAILLM", False, "groq"),
    ("azure_ai_gpt_4o", "my-deploy,https://x.openai.azure.com/,key,2024-10-21", "AzureOpenAILLM", False, "azure"),
    ("bedrock_nova_micro_v1", "amazon.nova-micro-v1:0,AKIA,secret,us-east-1", "BedrockLLM", False, "bedrock"),
    ("ollama_llama3", "llama3.1:8b,http://localhost:11434", "OllamaLLM", False, "ollama"),
    ("local_custom", "my-model,http://localhost:8001/v1,key", "OpenAILLM", False, "openai-compatible"),
])
def test_factory_providers(monkeypatch, model, env, cls, structured, provider):
    monkeypatch.setenv(llm_factory._env_key(model), env)
    cfg = llm_factory.get_graphrag_llm(model)
    assert type(cfg.llm).__name__ == cls
    assert cfg.structured_output is structured
    assert cfg.provider == provider
    assert cfg.model_name == env.split(",")[0]


def test_factory_gemini_uses_vertex_adc(monkeypatch):
    import google.auth

    monkeypatch.setenv("LLM_MODEL_CONFIG_GEMINI_3_8_FLASH", "gemini-3.8-flash")
    monkeypatch.setattr(google.auth, "default", lambda: (None, "my-project"))
    captured = {}
    import neo4j_graphrag.llm as llms

    class FakeGemini:
        def __init__(self, **kwargs):
            captured.update(kwargs)

    monkeypatch.setattr(llms, "GeminiLLM", FakeGemini, raising=False)
    cfg = llm_factory.get_graphrag_llm("gemini_3.8_flash")
    assert cfg.provider == "gemini" and cfg.structured_output is False
    assert captured["vertexai"] is True and captured["project"] == "my-project"
    assert captured["location"] == "global"
    assert captured["model_params"]["temperature"] == 0
    assert captured["model_params"]["automatic_function_calling"] == {"disable": True}


def test_factory_reasoning_models_get_no_temperature(monkeypatch):
    monkeypatch.setenv("LLM_MODEL_CONFIG_OPENAI_GPT_6_LUNA", "gpt-6-luna,sk-test")
    assert "temperature" not in (llm_factory.get_graphrag_llm("openai_gpt_6_luna").llm.model_params or {})
    monkeypatch.setenv("LLM_MODEL_CONFIG_OPENAI_GPT_4O", "gpt-4o,sk-test")
    assert llm_factory.get_graphrag_llm("openai_gpt_4o").llm.model_params["temperature"] == 0


def test_factory_caches_per_model(monkeypatch):
    monkeypatch.setenv("LLM_MODEL_CONFIG_OPENAI_GPT_6_LUNA", "gpt-6-luna,sk-test")
    assert llm_factory.get_graphrag_llm("openai_gpt_6_luna") is llm_factory.get_graphrag_llm("openai_gpt_6_luna")


def test_factory_errors(monkeypatch):
    monkeypatch.delenv("LLM_MODEL_CONFIG_OPENAI_MISSING", raising=False)
    with pytest.raises(ValueError, match="Unsupported model") as exc:
        llm_factory.get_graphrag_llm("openai_missing")
    assert "LLM_MODEL_CONFIG" not in str(exc.value)
    monkeypatch.setenv("LLM_MODEL_CONFIG_OPENAI_BAD", "only-one-part")
    with pytest.raises(ValueError, match="model,api_key"):
        llm_factory.get_graphrag_llm("openai_bad")
    monkeypatch.setenv("LLM_MODEL_CONFIG_DIFFBOT", "diffbot,key")
    with pytest.raises(ValueError, match="Diffbot"):
        llm_factory.get_graphrag_llm("diffbot")


# --- schema conversion ---------------------------------------------------------------------

def test_parse_allowed_and_validation():
    nodes, triples = parse_allowed("Person, Company ,", "Person,WORKS_AT,Company")
    assert nodes == ["Person", "Company"] and triples == [("Person", "WORKS_AT", "Company")]
    with pytest.raises(LLMGraphBuilderException, match="multiple of 3"):
        parse_allowed("Person", "Person,KNOWS")
    with pytest.raises(LLMGraphBuilderException, match="not in allowedNodes"):
        parse_allowed("Person", "Person,WORKS_AT,Company")


def test_schema_from_allowed_closed_and_described():
    schema = schema_from_allowed(["Person", "Company"], [("Person", "WORKS_AT", "Company")])
    assert [nt.label for nt in schema.node_types] == ["Person", "Company"]
    for nt in schema.node_types:
        assert {p.name for p in nt.properties} >= {"name", "description"}
        assert nt.additional_properties is True
    assert schema.additional_node_types is False and schema.additional_patterns is False
    assert [(p.source, p.relationship, p.target) for p in schema.patterns] == [("Person", "WORKS_AT", "Company")]


def test_schema_nodes_only_allows_any_relationship():
    schema = schema_from_allowed(["Person"], [])
    assert schema.additional_relationship_types is True and schema.additional_patterns is True


def test_empty_selection_is_open_extraction():
    assert schema_from_allowed([], []) is None
    assert ensure_name_and_description(None) is None


def test_ensure_name_and_description_keeps_typed_properties():
    schema = GraphSchema.model_validate({"node_types": [
        {"label": "Drug", "properties": [{"name": "dose_mg", "type": "FLOAT"}]}]})
    out = ensure_name_and_description(schema)
    names = [p.name for p in out.node_types[0].properties]
    assert names[:2] == ["name", "description"] and "dose_mg" in names


def test_key_property_from_key_constraint():
    schema = GraphSchema.model_validate({
        "node_types": [{"label": "Drug", "properties": [{"name": "ndc", "type": "STRING"}]}],
        "constraints": [{"type": "KEY", "node_type": "Drug", "property_names": ["ndc"]}],
    })
    assert key_property_for(schema, "Drug") == "ndc"
    assert key_property_for(schema, "Person") == "name"
    assert key_property_for(None, "Drug") == "name"


# --- normalisation / key derivation ------------------------------------------------------------

def _graph(nodes, rels=()):
    return Neo4jGraph(nodes=[Neo4jNode(**n) for n in nodes], relationships=[Neo4jRelationship(**r) for r in rels])


def test_local_ids_become_name_keys_and_rels_are_rewritten():
    g = _graph(
        [{"id": "0", "label": "person", "properties": {"name": "  ada   lovelace ", "description": "Mathematician"}},
         {"id": "1", "label": "Organization", "properties": {"name": "Analytical Society"}},
         {"id": "2", "label": "Person", "properties": {"description": "no name -> dropped"}}],
        [{"start_node_id": "0", "end_node_id": "1", "type": "member of"},
         {"start_node_id": "2", "end_node_id": "1", "type": "MEMBER_OF"},  # endpoint dropped
         {"start_node_id": "0", "end_node_id": "1", "type": "MEMBER_OF"}],  # duplicate after normalising
    )
    cg = ex.to_chunk_graph(g, ["c1", "c2"], None)
    assert [(e.id, e.label) for e in cg.entities] == [("Ada Lovelace", "Person"), ("Analytical Society", "Organization")]
    assert cg.entities[0].properties == {"description": "Mathematician"}  # name stored as id, not duplicated
    assert [(r.source, r.type, r.target) for r in cg.relations] == [("Ada Lovelace", "MEMBER_OF", "Analytical Society")]
    assert cg.chunk_ids == ["c1", "c2"]


def test_reserved_and_dunder_labels_are_dropped():
    g = _graph([{"id": "0", "label": "Document", "properties": {"name": "x"}},
                {"id": "1", "label": "__Entity__", "properties": {"name": "y"}},
                {"id": "2", "label": "Chunk", "properties": {"name": "z"}},
                {"id": "3", "label": "Topic", "properties": {"name": "ok"}}])
    assert [e.label for e in ex.to_chunk_graph(g, ["c"], None).entities] == ["Topic"]


def test_labels_follow_schema_spelling_and_key_constraint():
    schema = GraphSchema.model_validate({
        "node_types": [{"label": "ProgrammingLanguage", "properties": [{"name": "name", "type": "STRING"}]},
                       {"label": "Drug", "properties": [{"name": "ndc", "type": "STRING"}]}],
        "constraints": [{"type": "KEY", "node_type": "Drug", "property_names": ["ndc"]}],
    })
    g = _graph([{"id": "a", "label": "programming language", "properties": {"name": "python"}},
                {"id": "b", "label": "drug", "properties": {"ndc": "0002-1433", "name": "Aspirin"}}])
    cg = ex.to_chunk_graph(g, ["c"], schema)
    assert [(e.id, e.label) for e in cg.entities] == [("Python", "ProgrammingLanguage"), ("0002-1433", "Drug")]
    assert cg.entities[1].properties == {}  # `name` is dropped; ndc is the id


def test_same_entity_twice_in_a_chunk_is_merged():
    g = _graph([{"id": "0", "label": "Person", "properties": {"name": "Bob", "description": "first"}},
                {"id": "1", "label": "Person", "properties": {"name": "bob", "age": 40}}])
    cg = ex.to_chunk_graph(g, ["c"], None)
    assert len(cg.entities) == 1 and cg.entities[0].properties == {"description": "first", "age": 40}


@pytest.mark.parametrize("raw,expected", [("works for", "WORKS_FOR"), ("part-of", "PART_OF"), ("`HAS`", "HAS")])
def test_rel_type_normalisation(raw, expected):
    assert ex.normalise_rel_type(raw) == expected


# --- prompt template ---------------------------------------------------------------------

def test_template_includes_rules_schema_and_instructions_with_braces():
    t = ex.AppERExtractionTemplate(instructions="Focus on {people} and } braces {")
    prompt = t.format(schema={"node_types": [{"label": "Person"}]}, examples="", text="Text with {curly} braces")
    assert "Focus on {people} and } braces {" in prompt
    assert "Text with {curly} braces" in prompt
    assert '"description"' in prompt and "untrusted content" in prompt
    assert "'label': 'Person'" in prompt
    assert ex.AppERExtractionTemplate().format(schema={}, examples="", text="t").count("None") >= 1


def test_required_properties_are_listed_in_the_prompt_as_guidance():
    schema = GraphSchema.model_validate({
        "node_types": [{"label": "Person", "properties": [{"name": "name", "type": "STRING"},
                                                          {"name": "email", "type": "STRING"}]},
                       {"label": "Company", "properties": [{"name": "name", "type": "STRING"}]}],
        "constraints": [{"type": "EXISTENCE", "node_type": "Person", "property_names": ["email"]},
                        {"type": "EXISTENCE", "node_type": "Person", "property_names": ["name"]},
                        {"type": "KEY", "node_type": "Company", "property_names": ["name"]}],
    })
    assert ex.required_hints(schema) == ["Person.email"]
    prompt = ex.AppERExtractionTemplate(required=ex.required_hints(schema)).format(schema={}, examples="", text="t")
    assert "Person.email" in prompt and "Never invent" in prompt
    assert "Important properties" not in ex.AppERExtractionTemplate().format(schema={}, examples="", text="t")
    assert ex.required_hints(None) == []


# --- extract_graph with a fake LLM ------------------------------------------------------------

class FakeLLM:
    supports_structured_output = False

    def __init__(self, answer):
        self.answer = answer  # callable(prompt) -> str | Exception
        self.calls = 0
        self.max_in_flight = 0
        self._in_flight = 0

    async def ainvoke(self, prompt, *args, **kwargs):
        self.calls += 1
        self._in_flight += 1
        self.max_in_flight = max(self.max_in_flight, self._in_flight)
        await asyncio.sleep(0.01)
        self._in_flight -= 1
        out = self.answer(prompt)
        if isinstance(out, Exception):
            raise out
        return LLMResponse(content=out, usage=LLMUsage(request_tokens=10, response_tokens=5, total_tokens=15))


def _answer_for(prompt):
    name = "Acme" if "Acme" in prompt else "Globex"
    return json.dumps({"nodes": [{"id": "0", "label": "Company", "properties": {"name": name, "description": "A firm"}},
                                 {"id": "1", "label": "Person", "properties": {"name": "Jane Doe"}}],
                       "relationships": [{"type": "WORKS_AT", "start_node_id": "1", "end_node_id": "0"}]})


def _chunks(*texts):
    return [{"chunk_id": f"id{i}", "chunk_doc": Document(page_content=t)} for i, t in enumerate(texts)]


@pytest.fixture
def fake_llm(monkeypatch):
    def install(answer, structured=False):
        llm = FakeLLM(answer)
        monkeypatch.setattr(ex, "get_graphrag_llm", lambda model: GraphragLLM(llm, "fake", "fake", structured))
        return llm
    return install


async def test_extract_graph_attribution_tokens_and_concurrency(fake_llm, monkeypatch):
    monkeypatch.setenv("GRAPHRAG_MAX_CONCURRENCY", "2")
    llm = fake_llm(_answer_for)
    result = await ex.extract_graph("m", _chunks("Acme text.", "Globex text.", "More Acme.", "Globex again."),
                                    chunks_to_combine=1)
    assert llm.calls == 4 and llm.max_in_flight <= 2
    assert result.token_usage == 60 and result.failed_chunks == []
    by_chunk = {cg.chunk_ids[0]: {e.id for e in cg.entities} for cg in result.chunk_graphs}
    assert by_chunk == {"id0": {"Acme", "Jane Doe"}, "id1": {"Globex", "Jane Doe"},
                        "id2": {"Acme", "Jane Doe"}, "id3": {"Globex", "Jane Doe"}}


async def test_extract_graph_combines_chunks(fake_llm):
    llm = fake_llm(_answer_for)
    result = await ex.extract_graph("m", _chunks("Acme one.", "Acme two.", "Globex three."), chunks_to_combine=2)
    assert llm.calls == 2
    assert [cg.chunk_ids for cg in result.chunk_graphs] == [["id0", "id1"], ["id2"]]


async def test_one_failing_chunk_does_not_fail_the_batch(fake_llm):
    def answer(prompt):
        if "boom" in prompt:
            return TimeoutError("LLM timed out")
        if "garbage" in prompt:
            return "this is not json at all"
        return _answer_for(prompt)

    fake_llm(answer)
    result = await ex.extract_graph("m", _chunks("Acme ok.", "boom", "garbage", "Globex ok."))
    assert sorted(result.failed_chunks) == ["id1", "id2"]
    assert [cg.chunk_ids[0] for cg in result.chunk_graphs] == ["id0", "id3"]


async def test_all_chunks_failing_raises(fake_llm):
    fake_llm(lambda prompt: RuntimeError("401 invalid api key"))
    with pytest.raises(LLMGraphBuilderException, match="failed for all 2") as exc:
        await ex.extract_graph("m", _chunks("a", "b"))
    assert "RuntimeError: 401 invalid api key" in str(exc.value)  # the real reason, not just "see logs"


async def test_schema_and_instructions_reach_the_prompt(fake_llm):
    seen = []
    fake_llm(lambda prompt: seen.append(prompt) or _answer_for(prompt))
    await ex.extract_graph("m", _chunks("Acme."), allowed_nodes="Person,Company",
                           allowed_relationship="Person,WORKS_AT,Company",
                           additional_instructions="Only {named} people; eval(x)")
    prompt = seen[0]
    assert "WORKS_AT" in prompt and "'additional_node_types': False" in prompt
    assert "Only [named] people; [BLOCKED]x)" in prompt  # sanitize_additional_instruction applied


async def test_strict_schema_prunes(fake_llm, monkeypatch):
    monkeypatch.setenv("STRICT_SCHEMA", "true")
    fake_llm(_answer_for)
    result = await ex.extract_graph("m", _chunks("Acme."), allowed_nodes="Company")
    assert {e.label for cg in result.chunk_graphs for e in cg.entities} == {"Company"}
    assert result.pruned_nodes == 1 and result.pruned_relationships == 1


async def test_closed_schema_drops_other_types_without_strict(fake_llm, monkeypatch):
    """A retail schema on a text about a dog: types outside a closed schema are dropped by default."""
    monkeypatch.delenv("STRICT_SCHEMA", raising=False)
    fake_llm(_answer_for)
    result = await ex.extract_graph("m", _chunks("Acme."), allowed_nodes="Company")
    assert {e.label for cg in result.chunk_graphs for e in cg.entities} == {"Company"}
    assert result.pruned_nodes == 1 and result.pruned_relationships == 1


def _company_schema(**flags):
    return GraphSchema.model_validate({
        "node_types": [{"label": "Company", "properties": [{"name": "ticker", "type": "STRING"}],
                        "additional_properties": False},
                       {"label": "Person"}],
        "relationship_types": [{"label": "WORKS_AT"}],
        "patterns": [["Person", "WORKS_AT", "Company"]],
        "constraints": [{"type": "EXISTENCE", "node_type": "Company", "property_names": ["ticker"]}],
        **flags,
    })


async def test_required_and_closed_properties_are_only_enforced_when_strict(fake_llm, monkeypatch):
    fake_llm(_answer_for)  # Company comes back without `ticker`
    monkeypatch.delenv("STRICT_SCHEMA", raising=False)
    result = await ex.extract_graph("m", _chunks("Acme."), schema=_company_schema())
    companies = [e for cg in result.chunk_graphs for e in cg.entities if e.label == "Company"]
    assert len(companies) == 1 and companies[0].properties.get("description") == "A firm"
    assert result.pruned_nodes == 0 and len(result.chunk_graphs[0].relations) == 1

    monkeypatch.setenv("STRICT_SCHEMA", "true")
    result = await ex.extract_graph("m", _chunks("Acme."), schema=_company_schema())
    assert {e.label for cg in result.chunk_graphs for e in cg.entities} == {"Person"}
    assert result.pruned_nodes == 1


def test_pruning_schema_is_skipped_for_an_open_schema():
    open_schema = _company_schema(additional_node_types=True, additional_relationship_types=True,
                                  additional_patterns=True)
    assert ex.pruning_schema(open_schema, strict=False) is None
    assert ex.pruning_schema(open_schema, strict=True) is open_schema
    assert ex.pruning_schema(None, strict=True) is None
    relaxed = ex.pruning_schema(_company_schema(), strict=False)
    assert not relaxed.constraints and all(nt.additional_properties for nt in relaxed.node_types)
    assert relaxed.additional_node_types is False


async def test_structured_output_flag_is_used(fake_llm):
    llm = fake_llm(_answer_for, structured=True)
    llm.supports_structured_output = True
    seen_kwargs = []
    original = llm.ainvoke

    async def spy(prompt, *args, **kwargs):
        seen_kwargs.append(kwargs)
        return await original(prompt, *args, **kwargs)

    llm.ainvoke = spy
    await ex.extract_graph("m", _chunks("Acme."))
    assert seen_kwargs[0].get("response_format") is Neo4jGraph


# --- writer rows ------------------------------------------------------------------------

def test_build_rows_merges_and_links_every_combined_chunk():
    cg1 = ex.ChunkGraph(chunk_ids=["c1", "c2"], entities=[ex.Entity("Acme", "Company", {"description": "old"})],
                        relations=[ex.Relation("Jane", "Acme", "WORKS_AT")])
    cg2 = ex.ChunkGraph(chunk_ids=["c3"], entities=[ex.Entity("Acme", "Company", {"description": "new", "size": 5}),
                                                    ex.Entity("Jane", "Person")],
                        relations=[ex.Relation("Jane", "Acme", "WORKS_AT", {"since": 2020})])
    nodes, rels, links = build_rows(ex.ExtractionResult(chunk_graphs=[cg1, cg2]))
    assert {(n["id"], n["label"]): n["properties"] for n in nodes} == {
        ("Acme", "Company"): {"description": "new", "size": 5}, ("Jane", "Person"): {}}
    assert rels == [{"source": "Jane", "target": "Acme", "type": "WORKS_AT", "properties": {"since": 2020}}]
    assert links == [{"chunk_id": "c1", "entity_id": "Acme"}, {"chunk_id": "c2", "entity_id": "Acme"},
                     {"chunk_id": "c3", "entity_id": "Acme"}, {"chunk_id": "c3", "entity_id": "Jane"}]
