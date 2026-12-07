"""Diffbot Natural Language API -> LangChain GraphDocuments.

In-house replacement for `langchain_experimental.graph_transformers.DiffbotGraphTransformer`
(langchain-experimental is archived). Ported from that MIT-licensed implementation
(Copyright (c) LangChain, Inc.) with the same output, so the rest of the pipeline is unchanged:

  * entities  -> Node(id = first Diffbot/Wikidata URI or the name, type = first type, capitalised,
                 properties: name, sentiment)
  * facts     -> Relationship(source, target, type = property name in UPPER_SNAKE_CASE,
                 mapped through a small simplified schema; properties: evidence, qualifiers),
                 or a node property when the value is a date/number/title (FACT_TO_PROPERTY_TYPE)
  * facts below the confidence threshold are skipped

Changes from the original: a request timeout, HTTP errors raised instead of parsed as data, the
API token passed as a request parameter (and never included in error messages), and facts
without evidence no longer raise IndexError.
"""
import logging
from enum import Enum
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union

import requests
from langchain_community.graphs.graph_document import GraphDocument, Node, Relationship
from langchain_core.documents import Document

DIFFBOT_NL_URL = "https://nl.diffbot.com/v1/"
REQUEST_TIMEOUT_SECONDS = 120

# Fact values of these types become a property of the source node instead of a relationship.
FACT_TO_PROPERTY_TYPE = [
    "Date",
    "Number",
    "Job title",
    "Cause of death",
    "Organization type",
    "Academic title",
]

# Diffbot relationship type -> simplified type
SCHEMA_MAPPING = {
    "HEADQUARTERS": "ORGANIZATION_LOCATIONS",
    "RESIDENCE": "PERSON_LOCATION",
    "ALL_PERSON_LOCATIONS": "PERSON_LOCATION",
    "CHILD": "HAS_CHILD",
    "PARENT": "HAS_PARENT",
    "CUSTOMERS": "HAS_CUSTOMER",
    "SKILLED_AT": "INTERESTED_IN",
}


class TypeOption(str, Enum):
    FACTS = "facts"
    ENTITIES = "entities"
    SENTIMENT = "sentiment"


def format_property_key(s: str) -> str:
    """'date of birth' -> 'dateOfBirth'."""
    words = s.split()
    if not words:
        return s
    return "".join([words[0].lower()] + [w.capitalize() for w in words[1:]])


class _NodesList:
    """Nodes keyed by (id, type); properties are merged when a node is seen again."""

    def __init__(self) -> None:
        self.nodes: Dict[Tuple[Union[str, int], str], Dict[str, Any]] = {}

    def add_node_property(self, node: Tuple[Union[str, int], str], properties: Dict[str, Any]) -> None:
        self.nodes.setdefault(node, {}).update(properties)

    def return_node_list(self) -> List[Node]:
        return [Node(id=key[0], type=key[1], properties=props) for key, props in self.nodes.items()]


def _entity_ref(entity: Dict[str, Any]) -> Tuple[str, str, str]:
    """(id, label, name) for a Diffbot entity record."""
    entity_id = entity["allUris"][0] if entity.get("allUris") else entity["name"]
    return entity_id, entity["allTypes"][0]["name"].capitalize(), entity["name"]


class DiffbotGraphTransformer:
    """Transform documents into graph documents using the Diffbot Natural Language API."""

    def __init__(
        self,
        diffbot_api_key: str,
        fact_confidence_threshold: float = 0.7,
        include_qualifiers: bool = True,
        include_evidence: bool = True,
        simplified_schema: bool = True,
        extract_types: Optional[List[Union[TypeOption, str]]] = None,
        *,
        include_confidence: bool = False,
        timeout: float = REQUEST_TIMEOUT_SECONDS,
    ) -> None:
        if not diffbot_api_key:
            raise ValueError("A Diffbot API key is required")
        extract_types = list(extract_types) if extract_types is not None else [TypeOption.FACTS]
        if not extract_types:
            raise ValueError("`extract_types` cannot be empty. Allowed values are 'facts', 'entities', 'sentiment'.")
        self.diffbot_api_key = diffbot_api_key
        self.fact_threshold_confidence = fact_confidence_threshold
        self.include_qualifiers = include_qualifiers
        self.include_evidence = include_evidence
        self.include_confidence = include_confidence
        self.simplified_schema = simplified_schema
        self.extract_types = [t.value if isinstance(t, TypeOption) else str(t) for t in extract_types]
        self.timeout = timeout

    def nlp_request(self, text: str) -> Dict[str, Any]:
        """Call the Diffbot NL API for one text and return its JSON response."""
        params = {"fields": ",".join(self.extract_types), "token": self.diffbot_api_key, "language": "en"}
        try:
            response = requests.post(DIFFBOT_NL_URL, params=params, data={"content": text, "lang": "en"},
                                     timeout=self.timeout)
            response.raise_for_status()
            return response.json()
        except requests.RequestException as exc:
            status = getattr(getattr(exc, "response", None), "status_code", None)
            # Never include the URL: it carries the API token.
            raise RuntimeError(f"Diffbot NL API request failed ({type(exc).__name__}, status={status})") from None

    def process_response(self, payload: Dict[str, Any], document: Document) -> GraphDocument:
        """Diffbot NL API response -> GraphDocument."""
        if not payload.get("facts") and not payload.get("entities"):
            return GraphDocument(nodes=[], relationships=[], source=document)

        nodes_list = _NodesList()
        for record in payload.get("entities") or []:
            if not record.get("allTypes"):
                continue
            node_id, label, name = _entity_ref(record)
            nodes_list.add_node_property((node_id, label), {"name": name})
            if record.get("sentiment") is not None:
                nodes_list.add_node_property((node_id, label), {"sentiment": record["sentiment"]})
            if self.include_confidence:
                nodes_list.add_node_property((node_id, label), {"confidence": record.get("confidence")})

        relationships: List[Relationship] = []
        for record in payload.get("facts") or []:
            if record.get("confidence", 0) < self.fact_threshold_confidence:
                continue
            if not record.get("value", {}).get("allTypes") or not record.get("entity", {}).get("allTypes"):
                continue
            source_id, source_label, source_name = _entity_ref(record["entity"])
            nodes_list.add_node_property((source_id, source_label), {"name": source_name})
            target_id, target_label, target_name = _entity_ref(record["value"])
            property_name = record["property"]["name"]

            if target_label in FACT_TO_PROPERTY_TYPE:
                nodes_list.add_node_property((source_id, source_label),
                                             {format_property_key(property_name): target_name})
                continue

            nodes_list.add_node_property((target_id, target_label), {"name": target_name})
            rel_type = property_name.replace(" ", "_").upper()
            if self.simplified_schema:
                rel_type = SCHEMA_MAPPING.get(rel_type, rel_type)
            rel_properties: Dict[str, Any] = {}
            evidence = [el.get("passage") for el in record.get("evidence") or [] if el.get("passage")]
            if self.include_evidence and evidence:
                rel_properties["evidence"] = evidence[0]
            if self.include_confidence:
                rel_properties["confidence"] = record.get("confidence")
            if self.include_qualifiers:
                for qualifier in record.get("qualifiers") or []:
                    rel_properties[format_property_key(qualifier["property"]["name"])] = qualifier["value"]["name"]
            relationships.append(Relationship(
                source=Node(id=source_id, type=source_label),
                target=Node(id=target_id, type=target_label),
                type=rel_type,
                properties=rel_properties,
            ))

        return GraphDocument(nodes=nodes_list.return_node_list(), relationships=relationships, source=document)

    def convert_to_graph_documents(self, documents: Sequence[Document]) -> List[GraphDocument]:
        """One Diffbot request per document."""
        results = []
        for document in documents:
            payload = self.nlp_request(document.page_content)
            results.append(self.process_response(payload, document))
        logging.info("Diffbot: converted %d document(s)", len(results))
        return results
