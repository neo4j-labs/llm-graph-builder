"""Create typed schemas with neo4j-graphrag's schema builders.

  from text           a pasted schema (JSON / YAML / OWL / triples) is read as-is; anything else
                      goes to SchemaFromTextExtractor (the LLM proposes types, properties, patterns)
  from files          the same extractor over a sample of the selected documents: chunks of
                      processed ones, or the uploaded file itself for local uploads not yet processed
  from the database   SchemaFromExistingGraphExtractor (the app's own labels and properties removed)
"""
import asyncio
import logging
import os
from pathlib import Path
from typing import Any, Iterable, get_args

from neo4j_graphrag.components.schema import (
    GraphSchema,
    Neo4jPropertyTypeName,
    SchemaFromExistingGraphExtractor,
    SchemaFromTextExtractor,
)
from neo4j_graphrag.schema import get_structured_schema

from src.extraction.extractor import _UsageRecordingLLM
from src.extraction.llm_factory import get_graphrag_llm
from src.schema_store.convert import read_pasted_schema
from src.schema_store.model import RESERVED_LABELS, RESERVED_REL_TYPES, check_schema, schema_to_dict
from src.shared.common_fn import create_gcs_bucket_folder_name_hashed, get_value_from_env
from src.shared.llm_graph_builder_exception import LLMGraphBuilderException

MAX_TEXT_CHARS = 20000
# Files: about SAMPLE_CHUNKS chunks in all, spread over each document (start, middle, end), and at
# most MAX_TEXT_CHARS characters, shared equally by the selected files.
SAMPLE_CHUNKS = 20
MAX_FILES = 5
LOCAL_SOURCE = "local file"
MERGED_DIR = Path(__file__).resolve().parents[2] / "merged_files"  # where score.py keeps uploads

# Properties the app writes on every entity: not part of a user's ontology.
_APP_PROPERTIES = {"id", "embedding", "communities"}

def _llm(model: str) -> tuple[Any, _UsageRecordingLLM, str]:
    cfg = get_graphrag_llm(model)
    llm = _UsageRecordingLLM(cfg.llm)
    structured = bool(cfg.structured_output and getattr(cfg.llm, "supports_structured_output", False))
    return cfg, llm, ("structured" if structured else "prompt")


async def _run_text_extractor(model: str, text: str) -> tuple[GraphSchema, int]:
    cfg, llm, mode = _llm(model)
    extractor = SchemaFromTextExtractor(llm=llm, use_structured_output=mode == "structured")  # type: ignore[arg-type]
    try:
        schema = await extractor.run(text=text)
    except Exception as e:  # noqa: BLE001 - LLM / parsing errors from the library
        logging.exception("Schema generation failed with model %s", cfg.model_name)
        raise LLMGraphBuilderException(f"The model could not produce a valid schema: {str(e)[:200]}")
    return schema, llm.total_tokens


def drop_reserved(schema: GraphSchema) -> GraphSchema:
    """Remove app labels / relationship types (and anything referencing them)."""
    data = schema_to_dict(schema)
    labels = {nt["label"] for nt in data["node_types"]
              if nt["label"].lower() not in RESERVED_LABELS and not nt["label"].startswith("_")}
    rels = {rt["label"] for rt in data["relationship_types"] if rt["label"].upper() not in RESERVED_REL_TYPES}
    data["node_types"] = [nt for nt in data["node_types"] if nt["label"] in labels]
    data["relationship_types"] = [rt for rt in data["relationship_types"] if rt["label"] in rels]
    data["patterns"] = [p for p in data["patterns"]
                        if p["source"] in labels and p["target"] in labels and p["relationship"] in rels]
    data["constraints"] = [c for c in data.get("constraints") or ()
                           if ((c.get("node_type") in labels) or (c.get("relationship_type") in rels))
                           and not set(c.get("property_names") or ()) & _APP_PROPERTIES]
    for nt in data["node_types"]:
        props = [p for p in nt.get("properties") or () if p["name"] not in _APP_PROPERTIES]
        if props:
            nt["properties"] = props
        else:  # an empty list is invalid; without the key GraphSchema adds a `name` property
            nt.pop("properties", None)
    if not data["node_types"]:
        raise LLMGraphBuilderException("No usable node types found")
    result = GraphSchema.model_validate(data)
    check_schema(result)
    return result


async def schema_from_text(model: str, text: str) -> tuple[GraphSchema, int]:
    text = (text or "").strip()
    if not text:
        raise LLMGraphBuilderException("No text to generate a schema from")
    schema, tokens = await _run_text_extractor(model, text[:MAX_TEXT_CHARS])
    return drop_reserved(schema), tokens


async def schema_from_input(model: str, text: str) -> tuple[GraphSchema, int, str, list[str]]:
    """The "Text" box: a pasted schema is used as-is, anything else goes to the model.

    Returns (schema, tokens, source, warnings); source is 'text' when the model was used.
    """
    if not (text or "").strip():
        raise LLMGraphBuilderException("No text to generate a schema from")
    pasted = read_pasted_schema(text)
    if pasted:
        schema, source, warnings = pasted
        return schema, 0, source, warnings
    schema, tokens = await schema_from_text(model, text)
    return schema, tokens, "text", []


def _spread(texts: list[str], count: int, budget: int) -> str:
    """Up to `count` evenly spaced pieces (start, middle and end of a document), at most `budget` chars."""
    texts = [t.strip() for t in texts if t and t.strip()]
    if len(texts) > count:
        step = len(texts) / count
        texts = [texts[int(i * step)] for i in range(count)]
    return "\n\n".join(texts)[:budget]


def _local_upload_pages(uri: str, file_name: str) -> list[str]:
    """Text of an uploaded file that has not been processed yet, read with the app's loaders."""
    if os.path.basename(file_name) != file_name or file_name in ("", ".", ".."):
        raise LLMGraphBuilderException("Invalid file name")
    if get_value_from_env("GCS_FILE_CACHE", "False", "bool"):
        from src.document_sources.gcs_bucket import get_documents_from_gcs
        _, pages = get_documents_from_gcs(get_value_from_env("PROJECT_ID", None, str),
                                          get_value_from_env("BUCKET_UPLOAD_FILE", None, str),
                                          create_gcs_bucket_folder_name_hashed(uri, file_name), file_name)
    else:
        from src.document_sources.local_file import get_documents_from_file_by_path
        path = (MERGED_DIR / file_name).resolve()
        if path.parent != MERGED_DIR.resolve() or not path.is_file():
            return []
        _, pages, _ = get_documents_from_file_by_path(path, file_name)
    return [p.page_content for p in pages or []]


def sample_text_from_files(graph, uri: str, file_names: Iterable[str]) -> tuple[str, list[str]]:
    """A sample of the selected documents -> (text, skipped-file notes).

    Processed documents: their chunks. Local uploads not processed yet: the uploaded file itself
    (nothing is chunked or written). Other sources must be processed first.
    """
    names = [n for n in dict.fromkeys(file_names) if n]
    if not names:
        raise LLMGraphBuilderException("Select at least one document")
    if len(names) > MAX_FILES:
        raise LLMGraphBuilderException(f"Select up to {MAX_FILES} files")
    per_file = max(2, SAMPLE_CHUNKS // len(names))
    budget = MAX_TEXT_CHARS // len(names)
    rows = graph.query("""
        UNWIND $names AS name
        OPTIONAL MATCH (d:Document {fileName: name})
        OPTIONAL MATCH (d)<-[:PART_OF]-(c:Chunk)
        WITH name, d, c ORDER BY c.position
        WITH name, d, collect(c) AS chunks
        WITH name, d, chunks, toInteger(ceil(toFloat(size(chunks)) / $per_file)) AS step
        RETURN name, d IS NOT NULL AS known, d.fileSource AS source,
               [i IN range(0, size(chunks) - 1) WHERE i % step = 0 | chunks[i].text][..$per_file] AS texts
    """, {"names": names, "per_file": per_file})
    parts, skipped = [], []
    for row in rows:
        name = row["name"]
        if row["texts"]:
            parts.append(_spread(row["texts"], per_file, budget))
        elif not row["known"]:
            skipped.append(f"{name}: not found in this database")
        elif row["source"] != LOCAL_SOURCE:
            skipped.append(f"{name}: process it first (only uploaded files can be read before processing)")
        else:
            try:
                pages = _local_upload_pages(uri, name)
            except Exception as e:  # noqa: BLE001 - loader errors are per file
                logging.warning("Could not read %s for a schema sample: %s", name, e)
                pages = []
            if pages:
                parts.append(_spread(pages, per_file, budget))
            else:
                skipped.append(f"{name}: the uploaded file could not be read")
    text = "\n\n".join(p for p in parts if p)
    if not text:
        raise LLMGraphBuilderException("None of the selected files could be read. " + "; ".join(skipped))
    return text, skipped


async def schema_from_files(model: str, graph, uri: str, file_names: Iterable[str]) -> tuple[GraphSchema, int, list[str]]:
    text, skipped = await asyncio.to_thread(sample_text_from_files, graph, uri, list(file_names))
    schema, tokens = await schema_from_text(model, text)
    return schema, tokens, skipped


def _internal(name: str) -> bool:
    """`__X__` labels (GraphSchema rejects them outright) and the app's own labels / relationship types.

    Both must go before validation: app nodes such as Document carry datetime properties, and any
    property that fails validation fails the whole schema.
    """
    return (name.startswith("__") or name.endswith("__") or name.lower() in RESERVED_LABELS
            or name.upper() in RESERVED_REL_TYPES)


# apoc.meta.data (used by get_structured_schema) and GraphSchema name temporal types differently
_APOC_TYPES = {"DATE_TIME": "ZONED_DATETIME", "LOCAL_DATE_TIME": "LOCAL_DATETIME", "TIME": "ZONED_TIME"}
_SCHEMA_TYPES = frozenset(get_args(Neo4jPropertyTypeName))


def _schema_type(apoc_type: str) -> str:
    t = _APOC_TYPES.get(str(apoc_type).upper(), str(apoc_type).upper())
    return t if t in _SCHEMA_TYPES else "STRING"


def _with_schema_types(props: list[dict]) -> list[dict]:
    return [{**p, "type": _schema_type(p.get("type", "STRING"))} for p in props]


def _database_schema(graph) -> GraphSchema:
    """SchemaFromExistingGraphExtractor.run without the app's `__Schema__` / `__Community__` labels.

    The library already skips `__Entity__` and `__KGBuilder__`, but any other `__` label in the database
    (saved schemas, communities) made the whole GraphSchema fail validation.
    """
    extractor = SchemaFromExistingGraphExtractor(driver=graph._driver, neo4j_database=graph._database,
                                                 additional_properties=True, additional_node_types=False,
                                                 additional_relationship_types=False, additional_patterns=True)
    structured = get_structured_schema(graph._driver, database=graph._database)
    structured["node_props"] = {k: _with_schema_types(v) for k, v in structured["node_props"].items()
                                if not _internal(k)}
    structured["rel_props"] = {k: _with_schema_types(v) for k, v in structured["rel_props"].items()
                               if not _internal(k)}
    structured["relationships"] = [r for r in structured["relationships"]
                                   if not (_internal(r["start"]) or _internal(r["type"]) or _internal(r["end"]))]
    metadata = structured.get("metadata") or {}
    metadata["constraint"] = [c for c in metadata.get("constraint") or []
                              if not any(_internal(x) for x in c.get("labelsOrTypes") or [])]
    structured["metadata"] = metadata

    node_types = [extractor._to_schema_entity_dict(k, v) for k, v in structured["node_props"].items()]
    rel_types = [extractor._to_schema_entity_dict(k, v) for k, v in structured["rel_props"].items()]
    patterns = [(r["start"], r["type"], r["end"]) for r in structured["relationships"]]
    nodes, rels = set(structured["node_props"]), set(structured["rel_props"])
    for source, rel, target in patterns:  # labels / types seen only in patterns have no properties
        for label in (source, target):
            if label not in nodes:
                nodes.add(label)
                node_types.append({"label": label})
        if rel not in rels:
            rels.add(rel)
            rel_types.append({"label": rel})
    return GraphSchema.model_validate({
        "node_types": node_types, "relationship_types": rel_types, "patterns": patterns,
        "constraints": extractor._extract_graph_constraints_from_metadata(structured),
        "additional_node_types": False, "additional_relationship_types": False, "additional_patterns": True,
    })


async def schema_from_database(graph) -> GraphSchema:
    try:
        schema = await asyncio.to_thread(_database_schema, graph)
    except Exception as e:  # noqa: BLE001
        logging.exception("Reading the schema from the database failed")
        raise LLMGraphBuilderException(f"Could not read the schema from the database: {str(e)[:200]}")
    try:
        return drop_reserved(schema)
    except LLMGraphBuilderException:
        raise LLMGraphBuilderException("The database has no entity types yet; extract some documents first")

