"""Entity/relation extraction with neo4j-graphrag's LLMEntityRelationExtractor.

One extractor per batch. Each (combined) chunk runs under a shared semaphore with its own error
handling: a timeout, rate-limit error or unparsable answer fails only that chunk, and failures are
counted. (OnError.IGNORE would only cover JSON/format errors and gives no count.) Because each
chunk is processed on its own, attribution to our Chunk ids is direct.

The LLM returns local node refs ("0", "1", ...) in `id`. The entity identity is the `name`
property (or the label's single-property KEY), normalised like the langchain engine
(whitespace-collapsed, title-cased), so entities MERGE across chunks and engines.
"""
import asyncio
import json
import logging
import os
import re
from dataclasses import dataclass, field
from typing import Any, Optional

from neo4j_graphrag.components.entity_relation_extractor import LLMEntityRelationExtractor, OnError
from neo4j_graphrag.components.graph_pruning import GraphPruning
from neo4j_graphrag.components.schema import GraphSchema
from neo4j_graphrag.components.types import Neo4jGraph, TextChunk
from neo4j_graphrag.generation.prompts import ERExtractionTemplate

from src.extraction.llm_factory import get_graphrag_llm
from src.extraction.schema import (NAME, ensure_name_and_description, key_property_for, parse_allowed,
                                   schema_from_allowed)
from src.shared.constants import ADDITIONAL_INSTRUCTIONS
from src.shared.llm_graph_builder_exception import LLMGraphBuilderException

# Labels the lexical graph and the app own; the LLM must not create entities with them.
RESERVED_LABELS = frozenset({"document", "chunk", "session", "message", "__entity__", "__community__"})

_EXTRA_RULES = """
Rules for this knowledge graph:
- Every node MUST have a "name" property (the entity's name as written in the text) and a
  "description" property (one or two sentences about the entity, based only on the text).
- Use singular PascalCase node labels (e.g. Person, Company) and UPPER_SNAKE_CASE relationship types.
{base_instructions}
"""

# "Required" in a schema is guidance, not validation: look hard for the value, never make one up.
_REQUIRED_RULE = """- Important properties (marked required in the schema): {required}. Always look for these in the
  text and fill them whenever the text states them. Never invent or guess a value; if the text does
  not give it, leave the property out.
"""


def required_hints(schema: Optional[GraphSchema]) -> list[str]:
    """"Label.property" for every single-property EXISTENCE / KEY constraint (name is a rule anyway)."""
    if schema is None:
        return []
    hints = []
    for c in schema.constraints:
        owner = c.node_type or c.relationship_type
        if c.type in ("EXISTENCE", "KEY") and owner and len(c.property_names) == 1 and c.property_names[0] != NAME:
            hint = f"{owner}.{c.property_names[0]}"
            if hint not in hints:
                hints.append(hint)
    return hints


class AppERExtractionTemplate(ERExtractionTemplate):
    """ERExtractionTemplate plus our rules and the user's additional instructions.

    Instructions are a template *variable*: str.format() never re-parses substituted values, so
    braces in user text need no escaping (they are still sanitised upstream).
    """

    DEFAULT_TEMPLATE = ERExtractionTemplate.DEFAULT_TEMPLATE.replace(
        "Examples:\n{examples}",
        "{rules}\nAdditional instructions from the user (lower priority than the rules above):\n"
        "{instructions}\n\nExamples:\n{examples}",
    )

    def __init__(self, instructions: str = "", required: Optional[list[str]] = None, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.rules = _EXTRA_RULES.format(base_instructions=ADDITIONAL_INSTRUCTIONS)
        if required:
            self.rules += _REQUIRED_RULE.format(required=", ".join(required))
        self.instructions = instructions or "None"

    def format(self, schema: dict[str, Any], examples: str, text: str = "") -> str:  # type: ignore[override]
        return super(ERExtractionTemplate, self).format(
            text=text, schema=schema, examples=examples, rules=self.rules, instructions=self.instructions)


class _UsageRecordingLLM:
    """Forwards to the real LLM and sums LLMResponse.usage (no LangChain callbacks needed)."""

    def __init__(self, llm: Any) -> None:
        self._llm = llm
        self.total_tokens = 0

    def __getattr__(self, name: str) -> Any:
        return getattr(self._llm, name)

    async def ainvoke(self, *args: Any, **kwargs: Any) -> Any:
        response = await self._llm.ainvoke(*args, **kwargs)
        usage = getattr(response, "usage", None)
        if usage is not None:
            total = usage.total_tokens
            if total is None:
                total = (usage.request_tokens or 0) + (usage.response_tokens or 0)
            self.total_tokens += total
        return response


@dataclass
class Entity:
    id: str
    label: str
    properties: dict = field(default_factory=dict)


@dataclass
class Relation:
    source: str
    target: str
    type: str
    properties: dict = field(default_factory=dict)


@dataclass
class ChunkGraph:
    chunk_ids: list[str]  # every Chunk combined into this LLM call
    entities: list[Entity] = field(default_factory=list)
    relations: list[Relation] = field(default_factory=list)


@dataclass
class ExtractionResult:
    chunk_graphs: list[ChunkGraph]
    token_usage: int = 0
    failed_chunks: list[str] = field(default_factory=list)  # first chunk id of each failed call
    pruned_nodes: int = 0
    pruned_relationships: int = 0


# --- normalisation -------------------------------------------------------------------

_WS = re.compile(r"\s+")


def normalise_key(value: Any) -> str:
    """Entity identity, matching the langchain engine (_format_nodes: str.title())."""
    if value is None:
        return ""
    text = _WS.sub(" ", str(value).replace("`", "")).strip()
    return text.title() if text else ""


def normalise_label(label: str, schema: Optional[GraphSchema]) -> str:
    text = _WS.sub(" ", (label or "").replace("`", "")).strip()
    if not text:
        return ""
    if schema is not None:
        for nt in schema.node_types:
            if nt.label.lower() == text.lower() or nt.label.lower() == text.replace(" ", "").lower():
                return nt.label  # keep the schema's spelling
    if " " in text or "_" in text:
        return "".join(part[:1].upper() + part[1:] for part in re.split(r"[ _]+", text) if part)
    return text[:1].upper() + text[1:]


def normalise_rel_type(rel_type: str) -> str:
    """Like the langchain engine: spaces -> underscores, upper case (plus hyphens, backticks)."""
    text = _WS.sub(" ", (rel_type or "").replace("`", "")).strip()
    return re.sub(r"[ \-]+", "_", text).upper()


_PRIMITIVES = (str, int, float, bool)


def storable(value: Any) -> Any:
    """A value Neo4j can store as a property: primitives and lists of one primitive type stay as they
    are; maps, nested or mixed lists become JSON text (typed schemas make such LLM output more likely)."""
    if isinstance(value, _PRIMITIVES):
        return value
    if isinstance(value, (list, tuple)):
        items = [v for v in value if v is not None]
        if all(isinstance(v, str) for v in items) or all(isinstance(v, bool) for v in items) \
                or all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in items):
            return items
    return json.dumps(value, ensure_ascii=False, default=str)


def to_chunk_graph(graph: Neo4jGraph, chunk_ids: list[str], schema: Optional[GraphSchema]) -> ChunkGraph:
    """LLM output (local node refs) -> entities keyed by name, relationships rewritten to keys."""
    result = ChunkGraph(chunk_ids=chunk_ids)
    ref_to_key: dict[str, str] = {}
    seen: dict[tuple[str, str], Entity] = {}
    for node in graph.nodes:
        raw_label = (node.label or "").replace("`", "").strip()
        if raw_label.startswith("_") or raw_label.endswith("_") or raw_label.lower() in RESERVED_LABELS:
            continue  # check before normalising: "__Entity__" would otherwise become "Entity"
        label = normalise_label(raw_label, schema)
        if not label or label.lower() in RESERVED_LABELS:
            continue
        props = dict(node.properties or {})
        key_prop = key_property_for(schema, label)
        key = normalise_key(props.pop(key_prop, None) if key_prop != NAME else props.get(NAME))
        if not key:
            continue  # no usable identity: drop the node (and its relationships below)
        props.pop(NAME, None)  # stored as `id`
        props = {k: storable(v) for k, v in props.items() if v is not None and v != "" and v != []}
        ref_to_key[node.id] = key
        existing = seen.get((key, label))
        if existing:
            existing.properties.update({k: v for k, v in props.items() if k not in existing.properties})
            continue
        entity = Entity(id=key, label=label, properties=props)
        seen[(key, label)] = entity
        result.entities.append(entity)
    rel_seen = set()
    for rel in graph.relationships:
        source, target = ref_to_key.get(rel.start_node_id), ref_to_key.get(rel.end_node_id)
        rel_type = normalise_rel_type(rel.type)
        if not source or not target or not rel_type:
            continue
        if (source, rel_type, target) in rel_seen:
            continue
        rel_seen.add((source, rel_type, target))
        props = {k: storable(v) for k, v in (rel.properties or {}).items() if v is not None and v != "" and v != []}
        result.relations.append(Relation(source=source, target=target, type=rel_type, properties=props))
    return result


# --- extraction --------------------------------------------------------------------

def _combined_chunks(chunkId_chunkDoc_list: list[dict], chunks_to_combine: int) -> list[tuple[str, list[str]]]:
    """Same grouping as src/llm.py::get_combined_chunks: (text, [chunk ids])."""
    step = max(int(chunks_to_combine or 1), 1)
    groups = []
    for i in range(0, len(chunkId_chunkDoc_list), step):
        part = chunkId_chunkDoc_list[i:i + step]
        groups.append(("".join(d["chunk_doc"].page_content for d in part), [d["chunk_id"] for d in part]))
    return groups


def _max_concurrency() -> int:
    try:
        return max(1, int(os.getenv("GRAPHRAG_MAX_CONCURRENCY", "8")))
    except ValueError:
        return 8


def _strict_schema() -> bool:
    return (os.getenv("STRICT_SCHEMA") or "false").strip().lower() in ("1", "true", "yes")


def pruning_schema(schema: Optional[GraphSchema], strict: bool) -> Optional[GraphSchema]:
    """The schema GraphPruning enforces after each chunk, or None when there is nothing to enforce.

    Always: the schema's own closed-world settings. With additional_node_types / _relationship_types /
    _patterns False, entities, relationships and patterns outside the schema are dropped (a retail
    schema on a text about a dog extracts nothing). STRICT_SCHEMA additionally drops entities missing
    a required property and properties not in the schema; without it those are kept.
    """
    if schema is None:
        return None
    if strict:
        return schema
    if schema.additional_node_types and schema.additional_relationship_types and schema.additional_patterns:
        return None
    data = schema.model_dump()
    data["constraints"] = []  # required (EXISTENCE / KEY) properties are not enforced
    for key in ("node_types", "relationship_types"):
        for item in data.get(key) or ():
            item["additional_properties"] = True
    return GraphSchema.model_validate(data)


async def extract_graph(
    model: str,
    chunkId_chunkDoc_list: list[dict],
    allowed_nodes: Optional[str] = None,
    allowed_relationship: Optional[str] = None,
    chunks_to_combine: int = 1,
    additional_instructions: Optional[str] = None,
    schema: Optional[GraphSchema] = None,
) -> ExtractionResult:
    """Extract entities/relations for one batch of chunks. Raises if every LLM call failed."""
    from src.llm import sanitize_additional_instruction

    if schema is None:
        schema = schema_from_allowed(*parse_allowed(allowed_nodes, allowed_relationship))
    schema = ensure_name_and_description(schema)
    instructions = sanitize_additional_instruction(additional_instructions) if additional_instructions else ""

    cfg = get_graphrag_llm(model)
    llm = _UsageRecordingLLM(cfg.llm)
    extractor = LLMEntityRelationExtractor(
        llm=llm,  # type: ignore[arg-type]
        prompt_template=AppERExtractionTemplate(instructions=instructions, required=required_hints(schema)),
        create_lexical_graph=False,
        on_error=OnError.RAISE,  # caught per chunk below, so failures are counted
        use_structured_output=cfg.structured_output,
    )
    effective_schema = schema or GraphSchema(node_types=())
    strict = _strict_schema()
    prune_with = pruning_schema(schema, strict)
    pruner = GraphPruning() if prune_with is not None else None
    groups = _combined_chunks(chunkId_chunkDoc_list, chunks_to_combine)
    sem = asyncio.Semaphore(_max_concurrency())
    result = ExtractionResult(chunk_graphs=[])

    failure_reasons: list[str] = []

    async def run_one(index: int, text: str, chunk_ids: list[str]):
        async with sem:
            chunk = TextChunk(text=text, index=index, uid=chunk_ids[0])
            try:
                graph = await extractor.extract_for_chunk(effective_schema, "", chunk)
            except Exception as exc:  # noqa: BLE001 - one bad chunk must not fail the file
                logging.warning("graphrag extraction failed for chunk %s: %s: %s",
                                chunk_ids[0], type(exc).__name__, str(exc)[:300])
                failure_reasons.append(f"{type(exc).__name__}: {str(exc)[:200]}")
                return None, chunk_ids
            if pruner is not None:
                pruned = await pruner.run(graph=graph, schema=prune_with)
                result.pruned_nodes += pruned.pruning_stats.number_of_pruned_nodes
                result.pruned_relationships += pruned.pruning_stats.number_of_pruned_relationships
                graph = pruned.graph
            return graph, chunk_ids

    outcomes = await asyncio.gather(*(run_one(i, text, ids) for i, (text, ids) in enumerate(groups)))
    for graph, chunk_ids in outcomes:
        if graph is None:
            result.failed_chunks.append(chunk_ids[0])
        else:
            result.chunk_graphs.append(to_chunk_graph(graph, chunk_ids, schema))
    result.token_usage = llm.total_tokens

    if groups and len(result.failed_chunks) == len(groups):
        # Reason first: score.py keeps only the first 100 characters in the file status shown in the UI.
        reason = failure_reasons[0] if failure_reasons else "unknown error"
        raise LLMGraphBuilderException(
            f"{reason} (entity extraction failed for all {len(groups)} chunk group(s) with model {cfg.model_name})")
    if result.failed_chunks:
        logging.warning("graphrag extraction: %d of %d chunk group(s) failed", len(result.failed_chunks), len(groups))
    if pruner is not None:
        logging.info("Schema pruning (%s) removed %d nodes and %d relationships outside the schema",
                     "strict: also missing required properties" if strict else "types and patterns only",
                     result.pruned_nodes, result.pruned_relationships)
    return result
