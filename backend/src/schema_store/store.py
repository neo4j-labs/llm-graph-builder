"""Saved schemas, stored in the user's own Neo4j database.

One node per version: (:__Schema__ {name, version, description, source, created_by, created_at, schema_json}).
Saving never overwrites; it adds the next version. The app's cleanup and listing queries exclude
__Schema__, so schemas survive "delete orphan nodes" and never show up as entities.
"""
import json
from typing import Any, Optional

from src.schema_store.model import SCHEMA_LABEL, SOURCES, SavedSchema, parse_graph_schema, schema_to_dict, validate_name
from src.shared.llm_graph_builder_exception import LLMGraphBuilderException

_SAVE = f"""
OPTIONAL MATCH (old:`{SCHEMA_LABEL}` {{name: $name}})
WITH coalesce(max(old.version), 0) + 1 AS version
CREATE (s:`{SCHEMA_LABEL}` {{name: $name, version: version, description: $description, source: $source,
                            created_by: $created_by, created_at: $created_at, schema_json: $schema_json}})
RETURN s.version AS version
"""
_LIST = f"""
MATCH (s:`{SCHEMA_LABEL}`)
WITH s.name AS name, s ORDER BY s.version DESC
WITH name, collect(s) AS versions
WITH name, versions[0] AS latest, [v IN versions | v.version] AS all_versions
RETURN latest {{.name, .version, .description, .source, .created_by, .created_at, .schema_json}} AS schema,
       all_versions AS versions
ORDER BY name
"""
_GET = f"""
MATCH (s:`{SCHEMA_LABEL}` {{name: $name}})
WHERE $version IS NULL OR s.version = $version
RETURN s {{.name, .version, .description, .source, .created_by, .created_at, .schema_json}} AS schema
ORDER BY s.version DESC LIMIT 1
"""
_DELETE = f"""
MATCH (s:`{SCHEMA_LABEL}` {{name: $name}})
WHERE $version IS NULL OR s.version = $version
DETACH DELETE s
RETURN count(*) AS deleted
"""


def _from_record(rec: dict[str, Any]) -> SavedSchema:
    data = dict(rec)
    data["graph_schema"] = parse_graph_schema(json.loads(data.pop("schema_json")))
    return SavedSchema.model_validate(data)


def save_schema(graph, name: str, graph_schema: Any, description: Optional[str] = None,
                source: str = "manual", created_by: Optional[str] = None) -> SavedSchema:
    name = validate_name(name)
    schema = parse_graph_schema(graph_schema)
    if source not in SOURCES:
        source = "manual"
    record = SavedSchema(name=name, version=1, description=(description or "").strip()[:500] or None,
                         source=source, created_by=created_by, graph_schema=schema)
    rows = graph.query(_SAVE, {
        "name": record.name, "description": record.description, "source": record.source,
        "created_by": record.created_by, "created_at": record.created_at,
        "schema_json": json.dumps(schema_to_dict(schema)),
    })
    return record.model_copy(update={"version": rows[0]["version"]})


def list_schemas(graph) -> list[dict[str, Any]]:
    """Latest version of every schema (metadata only) plus the list of its versions."""
    result = []
    for row in graph.query(_LIST):
        try:
            summary = _from_record(row["schema"]).summary()
        except Exception:  # noqa: BLE001 - a hand-edited node must not break the list
            continue
        summary["versions"] = row["versions"]
        result.append(summary)
    return result


def get_schema(graph, name: str, version: Optional[int] = None) -> SavedSchema:
    rows = graph.query(_GET, {"name": validate_name(name), "version": version})
    if not rows:
        suffix = f" version {version}" if version else ""
        raise LLMGraphBuilderException(f"Schema '{name}'{suffix} not found")
    return _from_record(rows[0]["schema"])


def delete_schema(graph, name: str, version: Optional[int] = None) -> int:
    """Delete one version, or every version when `version` is None. Returns the number deleted."""
    rows = graph.query(_DELETE, {"name": validate_name(name), "version": version})
    return rows[0]["deleted"] if rows else 0
