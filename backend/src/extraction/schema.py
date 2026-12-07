"""GraphSchema handling for the graphrag engine.

GraphSchema (neo4j_graphrag.components.schema) is the schema contract. It is built from the
legacy allowedNodes / allowedRelationship form fields.

Every node type carries `name` (the entity key) and `description` (used by fulltext search,
entity embeddings, communities and chat), with additional_properties=True so the LLM can add
typed properties. An empty schema means open (schema-free) extraction.
"""
from typing import Iterable, Optional

from neo4j_graphrag.components.schema import GraphSchema, NodeType, Pattern, PropertyType, RelationshipType

from src.shared.llm_graph_builder_exception import LLMGraphBuilderException

NAME = "name"
DESCRIPTION = "description"


def _base_properties() -> list[PropertyType]:
    return [
        PropertyType(name=NAME, type="STRING", description="Name of the entity; used as its identifier"),
        PropertyType(name=DESCRIPTION, type="STRING", description="One or two sentences describing the entity"),
    ]


def parse_allowed(allowed_nodes: Optional[str], allowed_relationship: Optional[str]) -> tuple[list[str], list[tuple[str, str, str]]]:
    """Parse the legacy comma-separated form fields (same rules as src/llm.py::get_graph_from_llm)."""
    nodes = [n.strip() for n in (allowed_nodes or "").split(",") if n.strip()]
    triples: list[tuple[str, str, str]] = []
    items = [i.strip() for i in (allowed_relationship or "").split(",") if i.strip()]
    if items:
        if len(items) % 3 != 0:
            raise LLMGraphBuilderException("allowedRelationship must be a multiple of 3 (source, relationship, target)")
        for i in range(0, len(items), 3):
            source, rel, target = items[i:i + 3]
            if source not in nodes or target not in nodes:
                raise LLMGraphBuilderException(
                    f"Invalid relationship ({source}, {rel}, {target}): source or target not in allowedNodes")
            triples.append((source, rel, target))
    return nodes, triples


def schema_from_allowed(nodes: Iterable[str], triples: Iterable[tuple[str, str, str]]) -> Optional[GraphSchema]:
    """Legacy allowedNodes/allowedRelationship -> GraphSchema. None when nothing was selected (open extraction)."""
    nodes = list(dict.fromkeys(nodes))
    triples = list(dict.fromkeys(triples))
    if not nodes:
        return None
    node_types = [NodeType(label=label, properties=_base_properties(), additional_properties=True) for label in nodes]
    rel_labels = list(dict.fromkeys(rel for _, rel, _ in triples))
    return GraphSchema(
        node_types=tuple(node_types),
        relationship_types=tuple(RelationshipType(label=rel) for rel in rel_labels),
        patterns=tuple(Pattern(source=s, relationship=r, target=t) for s, r, t in triples),
        # A selected schema is a closed set of types, as with the langchain engine's allowed_nodes.
        additional_node_types=False,
        additional_relationship_types=not rel_labels,
        additional_patterns=not triples,
    )


def ensure_name_and_description(schema: Optional[GraphSchema]) -> Optional[GraphSchema]:
    """Return a copy of `schema` where every node type has `name` and `description` properties."""
    if schema is None:
        return None
    node_types = []
    for nt in schema.node_types:
        have = {p.name for p in nt.properties}
        extra = [p for p in _base_properties() if p.name not in have]
        node_types.append(nt.model_copy(update={"properties": [*extra, *nt.properties]}) if extra else nt)
    data = schema.model_dump()
    data["node_types"] = [nt.model_dump() for nt in node_types]
    return GraphSchema.model_validate(data)


def key_property_for(schema: Optional[GraphSchema], label: str) -> str:
    """The property that identifies entities of `label`: a single-property KEY constraint, else `name`."""
    if schema is not None:
        for c in schema.constraints:
            if c.node_type == label and getattr(c.type, "value", c.type) == "KEY" and len(c.property_names) == 1:
                return c.property_names[0]
    return NAME
