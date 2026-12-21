"""Typed schema (ontology) model, validation, conversions and diffs.

A saved schema is neo4j-graphrag's GraphSchema plus metadata (name, version, source, ...).
Typed schemas drive the graphrag extraction engine. For the langchain engine they are reduced
to the legacy allowedNodes / allowedRelationship strings, so that engine is unchanged.
"""
import copy
import json
import re
from datetime import datetime, timezone
from typing import Any, Optional

from neo4j_graphrag.components.schema import GraphSchema
from neo4j_graphrag.exceptions import SchemaValidationError
from pydantic import BaseModel, Field, ValidationError

from src.shared.llm_graph_builder_exception import LLMGraphBuilderException

SCHEMA_LABEL = "__Schema__"
SOURCES = ("manual", "template", "text", "files", "database", "json", "yaml", "owl", "legacy")

# Labels and relationship types the app itself uses; a user schema must not redefine them.
RESERVED_LABELS = frozenset({"document", "chunk", "session", "message", "user", "__entity__",
                             "__community__", "__schema__", "_bloom_perspective_"})
RESERVED_REL_TYPES = frozenset({"PART_OF", "FIRST_CHUNK", "NEXT_CHUNK", "HAS_ENTITY", "SIMILAR",
                                "IN_COMMUNITY", "PARENT_COMMUNITY", "NEXT", "LAST_MESSAGE", "HAS_SESSION"})

_NAME_RE = re.compile(r"^[\w][\w .\-]{0,79}$")
_LABEL_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,99}$")
MAX_NODE_TYPES = 300
MAX_PROPERTIES_PER_TYPE = 100


class SavedSchema(BaseModel):
    name: str
    version: int = Field(ge=1)
    description: Optional[str] = None
    source: str = "manual"
    created_by: Optional[str] = None
    created_at: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat(timespec="seconds"))
    graph_schema: GraphSchema

    def summary(self) -> dict[str, Any]:
        """Metadata for lists, without the schema body."""
        return {
            "name": self.name, "version": self.version, "description": self.description, "source": self.source,
            "created_by": self.created_by, "created_at": self.created_at,
            "node_types": len(self.graph_schema.node_types),
            "relationship_types": len(self.graph_schema.relationship_types),
            "patterns": len(self.graph_schema.patterns),
        }


def validate_name(name: Optional[str]) -> str:
    value = (name or "").strip()
    if not _NAME_RE.match(value):
        raise LLMGraphBuilderException(
            "Schema name must be 1-80 characters: letters, digits, spaces, '.', '-' or '_'")
    return value


def _pattern_parts(p: Any) -> Optional[tuple[str, str, str]]:
    if isinstance(p, dict):
        parts = (p.get("source"), p.get("relationship"), p.get("target"))
    elif isinstance(p, (list, tuple)) and len(p) == 3:
        parts = tuple(p)
    else:
        return None
    return parts if all(isinstance(x, str) and x for x in parts) else None  # type: ignore[return-value]


def _fill_from_patterns(data: dict) -> dict:
    """Hand-written schemas often list only patterns: add the node / relationship types they name."""
    triples = [t for t in (_pattern_parts(p) for p in data.get("patterns") or ()) if t]
    if not triples:
        return data
    data = copy.deepcopy(data)
    nodes = data.setdefault("node_types", [])
    rels = data.get("relationship_types") or []
    data["relationship_types"] = rels

    def known(items: list) -> set:
        return {i if isinstance(i, str) else (i or {}).get("label") for i in items}

    for source, rel, target in triples:
        for label in (source, target):
            if label not in known(nodes):
                nodes.append({"label": label})
        if rel not in known(rels):
            rels.append({"label": rel})
    return data


def parse_graph_schema(data: Any) -> GraphSchema:
    """dict / JSON string -> validated GraphSchema (types, patterns and constraints cross-checked).

    Lenient where it is safe: node and relationship types named only in patterns are added.
    """
    if isinstance(data, GraphSchema):
        schema = data
    else:
        try:
            if isinstance(data, (str, bytes)):
                try:
                    data = json.loads(data)
                except ValueError as e:
                    raise LLMGraphBuilderException(f"Invalid JSON: {e}")
            if not isinstance(data, dict):
                raise LLMGraphBuilderException("Invalid schema: expected an object with node_types")
            # deepcopy: GraphSchema's validators rewrite the input dict in place (they migrate
            # `required` to EXISTENCE constraints and swap lists for tuples).
            schema = GraphSchema.model_validate(copy.deepcopy(_fill_from_patterns(data)))
        except ValidationError as e:
            first = e.errors()[0]
            where = ".".join(str(p) for p in first.get("loc", ()))
            raise LLMGraphBuilderException(f"Invalid schema: {first.get('msg')}" + (f" (at {where})" if where else ""))
        except SchemaValidationError as e:  # the library's own cross-checks (patterns, constraints)
            raise LLMGraphBuilderException(f"Invalid schema: {e}")
    check_schema(schema)
    return schema


def check_schema(schema: GraphSchema) -> None:
    """App-level rules on top of GraphSchema's own validation."""
    if not schema.node_types:
        raise LLMGraphBuilderException("Invalid schema: at least one node type is required")
    if len(schema.node_types) > MAX_NODE_TYPES:
        raise LLMGraphBuilderException(f"Invalid schema: more than {MAX_NODE_TYPES} node types")
    for nt in schema.node_types:
        if not _LABEL_RE.match(nt.label) or nt.label.lower() in RESERVED_LABELS:
            raise LLMGraphBuilderException(
                f"Invalid node type '{nt.label}': use letters, digits and '_' (starting with a letter); "
                "app labels such as Document or Chunk are reserved")
        if len(nt.properties) > MAX_PROPERTIES_PER_TYPE:
            raise LLMGraphBuilderException(f"Invalid node type '{nt.label}': more than {MAX_PROPERTIES_PER_TYPE} properties")
    for rt in schema.relationship_types:
        if not _LABEL_RE.match(rt.label) or rt.label.upper() in RESERVED_REL_TYPES:
            raise LLMGraphBuilderException(
                f"Invalid relationship type '{rt.label}': use letters, digits and '_'; "
                "app relationship types such as HAS_ENTITY are reserved")


def schema_to_dict(schema: GraphSchema) -> dict[str, Any]:
    """Canonical JSON form. "Required" lives in EXISTENCE / KEY constraints (neo4j-graphrag 1.23
    deprecates PropertyType.required and migrates it to EXISTENCE constraints), so the deprecated
    `required` and `property_name` keys are left out. `required: true` in input is still accepted."""
    data = schema.model_dump(mode="json", exclude_none=True)
    for key in ("node_types", "relationship_types"):
        for item in data.get(key) or ():
            for prop in item.get("properties") or ():
                prop.pop("required", None)
    for c in data.get("constraints") or ():
        c.pop("property_name", None)
    return data


def required_properties(schema: GraphSchema, label: str) -> set[str]:
    """Properties that must be present on a node type (EXISTENCE or KEY constraints)."""
    return schema.mandatory_property_names_for_node(label)


def for_extraction(schema: GraphSchema) -> GraphSchema:
    """The schema as passed to the graphrag extractor.

    KEY constraints become EXISTENCE constraints: the properties stay required in the prompt, but
    they do not become the entity's MERGE key (the writer treats a single-property KEY as the
    identity; constraint-based identity is a separate, deliberate step, not on by default).
    """
    keys = [c for c in schema.constraints if getattr(c.type, "value", c.type) == "KEY"]
    if not keys:
        return schema
    data = schema_to_dict(schema)
    constraints = [c for c in data["constraints"] if c["type"] != "KEY"]
    existing = {(c.get("node_type"), c.get("relationship_type"), tuple(c["property_names"]))
                for c in constraints if c["type"] == "EXISTENCE"}
    for c in keys:
        for name in c.property_names:
            key = (c.node_type, c.relationship_type, (name,))
            if key not in existing:
                existing.add(key)
                constraints.append({"type": "EXISTENCE", "property_names": [name],
                                    **({"node_type": c.node_type} if c.node_type else {}),
                                    **({"relationship_type": c.relationship_type} if c.relationship_type else {})})
    data["constraints"] = constraints
    return GraphSchema.model_validate(data)

