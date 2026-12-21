"""Import / export of typed schemas: JSON, YAML and OWL/RDF (Turtle, RDF/XML, JSON-LD, N-Triples, N3).

OWL/RDF mapping
  owl:Class / rdfs:Class                    -> node type   (rdfs:label -> label, rdfs:comment -> description)
  owl:DatatypeProperty + rdfs:domain        -> property of that node type (xsd range -> property type)
  owl:ObjectProperty + rdfs:domain / range  -> relationship type + patterns (owl:unionOf lists expanded)
  rdfs:subClassOf                           -> subclasses inherit their ancestors' properties

Safety: nothing is fetched over the network (owl:imports is not followed, JSON-LD remote @context is
refused), XML with DOCTYPE/ENTITY declarations is refused, and the input size is capped.
"""
import json
import re
from typing import Any, Optional

import yaml
from neo4j_graphrag.components.schema import GraphSchema

from src.schema_store.model import RESERVED_LABELS, RESERVED_REL_TYPES, parse_graph_schema, schema_to_dict
from src.shared.llm_graph_builder_exception import LLMGraphBuilderException

MAX_IMPORT_BYTES = 2 * 1024 * 1024

_RDF_FORMATS = {".ttl": "turtle", ".turtle": "turtle", ".owl": "xml", ".rdf": "xml", ".xml": "xml",
                ".jsonld": "json-ld", ".nt": "nt", ".n3": "n3"}

_XSD_TYPES = {
    **dict.fromkeys(["string", "normalizedString", "token", "language", "anyURI", "Name", "NCName", "ID",
                     "langString", "PlainLiteral", "Literal", "gYear", "gYearMonth", "gMonth", "gDay",
                     "gMonthDay", "hexBinary", "base64Binary"], "STRING"),
    **dict.fromkeys(["integer", "int", "long", "short", "byte", "nonNegativeInteger", "positiveInteger",
                     "nonPositiveInteger", "negativeInteger", "unsignedLong", "unsignedInt", "unsignedShort",
                     "unsignedByte"], "INTEGER"),
    **dict.fromkeys(["decimal", "float", "double"], "FLOAT"),
    "boolean": "BOOLEAN",
    "date": "DATE",
    "dateTime": "LOCAL_DATETIME",
    "dateTimeStamp": "ZONED_DATETIME",
    "time": "LOCAL_TIME",
    **dict.fromkeys(["duration", "dayTimeDuration", "yearMonthDuration"], "DURATION"),
}


# --- JSON / YAML ------------------------------------------------------------------------

def export_schema(schema: GraphSchema, fmt: str = "json") -> str:
    data = schema_to_dict(schema)
    if fmt == "yaml":
        return yaml.safe_dump(data, sort_keys=False, allow_unicode=True)
    return json.dumps(data, indent=2, ensure_ascii=False)


def _check_size(content: bytes | str) -> bytes:
    raw = content.encode("utf-8") if isinstance(content, str) else content
    if len(raw) > MAX_IMPORT_BYTES:
        raise LLMGraphBuilderException(f"Schema file is larger than {MAX_IMPORT_BYTES // (1024 * 1024)} MB")
    if not raw.strip():
        raise LLMGraphBuilderException("Schema file is empty")
    return raw


def detect_format(file_name: str) -> str:
    """'json' | 'yaml' | an rdflib format name, from the file extension."""
    ext = ("." + file_name.rsplit(".", 1)[-1].lower()) if "." in (file_name or "") else ""
    if ext == ".json":
        return "json"
    if ext in (".yaml", ".yml"):
        return "yaml"
    if ext in _RDF_FORMATS:
        return _RDF_FORMATS[ext]
    raise LLMGraphBuilderException(
        "Unsupported schema file type. Use .json, .yaml/.yml, or OWL/RDF (.ttl, .owl, .rdf, .xml, .jsonld, .nt, .n3)")


def import_schema(content: bytes | str, file_name: str) -> tuple[GraphSchema, str, list[str]]:
    """File content -> (schema, source, warnings). `source` is 'json', 'yaml' or 'owl'."""
    raw = _check_size(content)
    fmt = detect_format(file_name)
    if fmt == "json":
        try:
            data = json.loads(raw)
        except ValueError as e:
            raise LLMGraphBuilderException(f"Invalid JSON: {e}")
        if isinstance(data, dict) and ("@context" in data or "@graph" in data):
            return _owl_result(raw, "json-ld")  # JSON-LD saved with a .json extension
        return parse_graph_schema(data), "json", []
    if fmt == "yaml":
        try:
            data = yaml.safe_load(raw)
        except yaml.YAMLError as e:
            raise LLMGraphBuilderException(f"Invalid YAML: {e}")
        return parse_graph_schema(data), "yaml", []
    return _owl_result(raw, fmt)


def _owl_result(raw: bytes, fmt: str) -> tuple[GraphSchema, str, list[str]]:
    schema, warnings = owl_to_schema(raw, fmt)
    return schema, "owl", warnings


# --- Pasted into the "Text" box -------------------------------------------------------------

_FENCE_RE = re.compile(r"^```[\w-]*[ \t]*\n(.*?)\n?```$", re.S)
# Person-WORKS_AT->Company, also (Person)-[:WORKS_AT]->(Company)
_TRIPLE_RE = re.compile(r"^\(?\s*([A-Za-z_]\w*)\s*\)?\s*-\s*\[?\s*:?\s*([A-Za-z_]\w*)\s*\]?\s*->\s*\(?\s*([A-Za-z_]\w*)\s*\)?$")


def _triples(items: list[str]) -> Optional[list[tuple[str, str, str]]]:
    """All items `Source-REL->Target`, or None."""
    found = []
    for item in items:
        m = _TRIPLE_RE.match(item.strip())
        if not m:
            return None
        found.append((m.group(1), m.group(2).upper(), m.group(3)))
    return found or None


def triples_to_schema(triples: list[tuple[str, str, str]]) -> GraphSchema:
    labels = list(dict.fromkeys(x for s, _, t in triples for x in (s, t)))
    rels = list(dict.fromkeys(r for _, r, _ in triples))
    return parse_graph_schema({
        "node_types": [{"label": label} for label in labels],
        "relationship_types": [{"label": r} for r in rels],
        "patterns": [list(t) for t in dict.fromkeys(triples)],
        "additional_node_types": False, "additional_relationship_types": False, "additional_patterns": False,
    })


def read_pasted_schema(text: str) -> Optional[tuple[GraphSchema, str, list[str]]]:
    """A schema pasted as text -> (schema, source, warnings); None when the text is not a schema.

    Read as-is, without the LLM: our JSON / YAML format (as exported), OWL/RDF (Turtle, RDF/XML,
    JSON-LD), or `Person-WORKS_AT->Company` triples (one per line or comma separated; also a JSON
    list of them, or the old `{"triplet": [...]}` form). Text that only looks like a schema but is
    invalid raises, so the user sees what is wrong instead of an LLM guess.
    """
    body = (text or "").strip()
    fenced = _FENCE_RE.match(body)
    if fenced:
        body = fenced.group(1).strip()
    if not body:
        return None
    raw = _check_size(body)
    if body[0] in "{[":
        try:
            data = json.loads(body)
        except ValueError:
            data = None
        if isinstance(data, dict) and ("@context" in data or "@graph" in data):
            return _owl_result(raw, "json-ld")
        if isinstance(data, dict) and "node_types" in data:
            return parse_graph_schema(data), "json", []
        items = data.get("triplet") if isinstance(data, dict) else data
        if isinstance(items, list) and items and all(isinstance(x, str) for x in items):
            found = _triples(items)
            if found:
                return triples_to_schema(found), "manual", []
        if data is not None:
            return None  # JSON data, not a schema: let the model read it
    if re.search(r"<rdf:RDF\b|<owl:Ontology\b", body):
        return _owl_result(raw, "xml")
    if re.search(r"^\s*(@prefix|PREFIX)\s", body, re.M) and re.search(r"\bowl:|\brdfs:", body):
        return _owl_result(raw, "turtle")
    if re.search(r"^node_types\s*:", body, re.M):
        try:
            data = yaml.safe_load(body)
        except yaml.YAMLError as e:
            raise LLMGraphBuilderException(f"Invalid YAML: {e}")
        if isinstance(data, dict):
            return parse_graph_schema(data), "yaml", []
    found = _triples([x for x in re.split(r"[\n,;]", body) if x.strip()])
    if found:
        return triples_to_schema(found), "manual", []
    return None


# --- OWL / RDF ----------------------------------------------------------------------------

def _refuse_unsafe(raw: bytes, fmt: str) -> None:
    head = raw.decode("utf-8", errors="replace")
    if fmt == "xml" and re.search(r"<!\s*(DOCTYPE|ENTITY)", head, re.IGNORECASE):
        raise LLMGraphBuilderException("RDF/XML with DOCTYPE or ENTITY declarations is not accepted")
    if fmt == "json-ld":
        try:
            data = json.loads(raw)
        except ValueError as e:
            raise LLMGraphBuilderException(f"Invalid JSON-LD: {e}")

        def remote_context(node: Any) -> bool:
            if isinstance(node, dict):
                ctx = node.get("@context")
                if isinstance(ctx, str) or (isinstance(ctx, list) and any(isinstance(c, str) for c in ctx)):
                    return True
                return any(remote_context(v) for v in node.values())
            if isinstance(node, list):
                return any(remote_context(v) for v in node)
            return False

        if remote_context(data):
            raise LLMGraphBuilderException("JSON-LD with a remote @context is not accepted; inline the context")


def _local_name(term) -> str:
    text = str(term)
    for sep in ("#", "/", ":"):
        if sep in text:
            text = text.rsplit(sep, 1)[-1]
    return text


def _words(text: str) -> list[str]:
    text = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", text)
    return [w for w in re.split(r"[^A-Za-z0-9]+", text) if w]


def _pascal(text: str) -> str:
    words = _words(text)
    label = "".join(w[:1].upper() + w[1:] for w in words)
    return label if label[:1].isalpha() else ("C" + label if label else "")


def _upper_snake(text: str) -> str:
    label = "_".join(w.upper() for w in _words(text))
    return label if label[:1].isalpha() else ("R_" + label if label else "")


def _prop_name(text: str) -> str:
    words = _words(text)
    if not words:
        return ""
    name = words[0][:1].lower() + words[0][1:] + "".join(w[:1].upper() + w[1:] for w in words[1:])
    return name if name[:1].isalpha() else "p" + name


def owl_to_schema(content: bytes | str, fmt: str) -> tuple[GraphSchema, list[str]]:
    """OWL/RDF ontology -> (GraphSchema, warnings)."""
    from rdflib import BNode, Graph, Literal, URIRef
    from rdflib.collection import Collection
    from rdflib.namespace import OWL, RDF, RDFS, SKOS, XSD

    raw = _check_size(content)
    _refuse_unsafe(raw, fmt)
    g = Graph()
    try:
        g.parse(data=raw, format=fmt)
    except Exception as e:  # noqa: BLE001 - rdflib raises many parser-specific errors
        raise LLMGraphBuilderException(f"Could not parse the ontology ({fmt}): {str(e)[:200]}")
    warnings: list[str] = []

    def text_of(term, *preds) -> Optional[str]:
        best = None
        for pred in preds:
            for value in g.objects(term, pred):
                if isinstance(value, Literal):
                    if value.language in (None, "en"):
                        return str(value).strip()
                    best = best or str(value).strip()
        return best

    def members(term) -> list:
        """A class expression -> named classes (expands owl:unionOf lists)."""
        if isinstance(term, URIRef):
            return [term]
        if isinstance(term, BNode):
            for lst in g.objects(term, OWL.unionOf):
                return [m for m in Collection(g, lst) if isinstance(m, URIRef)]
        return []

    skip = {OWL.Thing, OWL.Nothing, RDFS.Resource, RDFS.Class, OWL.Class}
    classes = {c for c in set(g.subjects(RDF.type, OWL.Class)) | set(g.subjects(RDF.type, RDFS.Class))
               if isinstance(c, URIRef) and c not in skip}
    if not classes:
        raise LLMGraphBuilderException("No classes (owl:Class / rdfs:Class) found in the ontology")

    labels: dict = {}
    used: set[str] = set()
    for c in sorted(classes, key=str):
        label = _pascal(text_of(c, RDFS.label, SKOS.prefLabel) or _local_name(c))
        if not label or label.lower() in RESERVED_LABELS:
            warnings.append(f"Skipped class {c}: no usable or a reserved label")
            continue
        base, n = label, 2
        while label in used:
            label, n = f"{base}{n}", n + 1
        used.add(label)
        labels[c] = label

    node_props: dict = {c: {} for c in labels}
    for p in sorted(set(g.subjects(RDF.type, OWL.DatatypeProperty)), key=str):
        name = _prop_name(text_of(p, RDFS.label) or _local_name(p))
        if not name:
            continue
        rng = next(iter(g.objects(p, RDFS.range)), None)
        ptype = "STRING"
        if rng is not None:
            local = _local_name(rng)
            if str(rng).startswith(str(XSD)) or local in _XSD_TYPES:
                ptype = _XSD_TYPES.get(local, "STRING")
        domains = [m for d in g.objects(p, RDFS.domain) for m in members(d) if m in labels]
        if not domains:
            warnings.append(f"Datatype property '{name}' has no class domain; skipped")
            continue
        prop = {"name": name, "type": ptype}
        desc = text_of(p, RDFS.comment, SKOS.definition)
        if desc:
            prop["description"] = desc[:500]
        for d in domains:
            node_props[d].setdefault(name, prop)

    # subclasses inherit ancestors' properties (transitively)
    parents = {c: [p for p in g.objects(c, RDFS.subClassOf) if p in labels] for c in labels}

    def ancestors(c, seen=None) -> list:
        seen = seen or set()
        result = []
        for parent in parents.get(c, []):
            if parent not in seen:
                seen.add(parent)
                result.append(parent)
                result.extend(ancestors(parent, seen))
        return result

    node_types = []
    for c, label in labels.items():
        props = dict(node_props[c])
        for anc in ancestors(c):
            for name, prop in node_props[anc].items():
                props.setdefault(name, prop)
        nt: dict[str, Any] = {"label": label, "additional_properties": True}
        if props:  # without properties GraphSchema adds a `name` property itself
            nt["properties"] = list(props.values())
        desc = text_of(c, RDFS.comment, SKOS.definition)
        if desc:
            nt["description"] = desc[:500]
        node_types.append(nt)

    rel_types: dict[str, dict] = {}
    patterns: list[dict] = []
    for p in sorted(set(g.subjects(RDF.type, OWL.ObjectProperty)), key=str):
        rel = _upper_snake(text_of(p, RDFS.label) or _local_name(p))
        if not rel or rel in RESERVED_REL_TYPES:
            warnings.append(f"Skipped object property {p}: no usable or a reserved type")
            continue
        rt: dict[str, Any] = {"label": rel}
        desc = text_of(p, RDFS.comment, SKOS.definition)
        if desc:
            rt["description"] = desc[:500]
        rel_types.setdefault(rel, rt)
        sources = [m for d in g.objects(p, RDFS.domain) for m in members(d) if m in labels]
        targets = [m for r in g.objects(p, RDFS.range) for m in members(r) if m in labels]
        if not sources or not targets:
            warnings.append(f"Object property '{rel}' has no class domain or range; kept as a relationship type only")
        for s in sources:
            for t in targets:
                pat = {"source": labels[s], "relationship": rel, "target": labels[t]}
                if pat not in patterns:
                    patterns.append(pat)

    if any(True for _ in g.subjects(RDF.type, OWL.Restriction)):
        warnings.append("owl:Restriction axioms are not mapped (cardinality and value constraints are ignored)")
    if any(True for _ in g.objects(None, OWL.imports)):
        warnings.append("owl:imports are not followed; import the referenced ontologies separately")

    schema = parse_graph_schema({
        "node_types": node_types,
        "relationship_types": list(rel_types.values()),
        "patterns": patterns,
        "additional_node_types": False,
        "additional_relationship_types": False,
        # patterns are declared on parent classes; allow the LLM to use them on subclasses too
        "additional_patterns": True,
    })
    return schema, warnings
