// Graph schema (typed ontology) for the graphrag extraction engine, in the backend's JSON format
// (neo4j-graphrag GraphSchema). "Required" is stored as EXISTENCE constraints (or KEY), as in the backend.
import { OptionType } from '../types';

// The types offered when adding a property. The type is a hint to the model; other GraphSchema types
// (ZONED_DATETIME, DURATION, POINT…) are kept and shown as-is when an imported or loaded schema uses them.
export const PROPERTY_TYPE_OPTIONS: OptionType[] = [
  { value: 'STRING', label: 'Text' },
  { value: 'INTEGER', label: 'Whole number' },
  { value: 'FLOAT', label: 'Decimal number' },
  { value: 'BOOLEAN', label: 'Yes / No' },
  { value: 'DATE', label: 'Date' },
  { value: 'LOCAL_DATETIME', label: 'Date & time' },
  { value: 'LIST', label: 'List' },
];

export const propertyTypeLabel = (type: string): string =>
  PROPERTY_TYPE_OPTIONS.find((o) => o.value === type)?.label ?? type.toLowerCase();

export const LABEL_RE = /^[A-Za-z_][A-Za-z0-9_]*$/;

// Saved-schema names follow the backend rule (model.validate_name): 1-80 of letters, digits, space, '.', '-', '_'.
// "&" becomes "and"; anything else not allowed becomes a space.
export const toSchemaName = (value: string, fallback = 'My schema'): string => {
  const name = value
    .replace(/&/g, ' and ')
    .replace(/[^\p{L}\p{N}_ .-]+/gu, ' ')
    .replace(/\s+/g, ' ')
    .replace(/^[ .-]+/, '')
    .trim()
    .slice(0, 80)
    .trim();
  return name || fallback;
};

export interface SchemaProperty {
  name: string;
  type: string;
  description?: string;
}

export interface SchemaElementType {
  label: string;
  description?: string;
  properties?: SchemaProperty[];
  additional_properties?: boolean;
}

export interface SchemaConstraint {
  type: string;
  property_names: string[];
  node_type?: string | null;
  relationship_type?: string | null;
}

export interface SchemaPattern {
  source: string;
  relationship: string;
  target: string;
}

export interface TypedSchema {
  node_types: SchemaElementType[];
  relationship_types: SchemaElementType[];
  patterns: SchemaPattern[];
  constraints: SchemaConstraint[];
  additional_node_types?: boolean;
  additional_relationship_types?: boolean;
  additional_patterns?: boolean;
}

export interface SchemaSummary {
  name: string;
  version: number;
  source?: string | null;
  versions?: number[];
}

/** Saved schema used for extraction (sent to /extract as schema_name / schema_version). */
export interface ActiveTypedSchema {
  name: string;
  version?: number | null;
}

/** A property as the editor shows it. */
export interface DraftProperty {
  name: string;
  type: string;
  required: boolean;
}

/** What the Graph Schema tab edits. */
export interface TypedDraft {
  name: string;
  schema: TypedSchema;
  source: string;
  dirty: boolean;
}

export const emptySchema = (): TypedSchema => ({
  node_types: [],
  relationship_types: [],
  patterns: [],
  constraints: [],
});

export const emptyDraft = (): TypedDraft => ({ name: '', schema: emptySchema(), source: 'manual', dirty: false });

const isSingle = (c: SchemaConstraint, label: string, name: string) =>
  c.node_type === label && c.property_names.length === 1 && c.property_names[0] === name;

const isRequiredConstraint = (c: SchemaConstraint) => c.type === 'EXISTENCE' || c.type === 'KEY';

export const nodeProperties = (schema: TypedSchema, label: string): DraftProperty[] =>
  (schema.node_types.find((t) => t.label === label)?.properties ?? []).map((p) => ({
    name: p.name,
    type: p.type,
    required: schema.constraints.some((c) => isRequiredConstraint(c) && isSingle(c, label, p.name)),
  }));

/** Replaces one node type's properties; required ones become EXISTENCE constraints (a KEY stays a KEY). */
export const setNodeProperties = (schema: TypedSchema, label: string, props: DraftProperty[]): TypedSchema => {
  const node = schema.node_types.find((t) => t.label === label);
  const kept = props.filter((p) => LABEL_RE.test(p.name));
  const properties = kept.map((p) => ({
    name: p.name,
    type: p.type,
    description: node?.properties?.find((b) => b.name === p.name)?.description ?? '',
  }));
  const others = schema.constraints.filter((c) => c.node_type !== label);
  const ownOther = schema.constraints.filter(
    (c) =>
      c.node_type === label &&
      !(isRequiredConstraint(c) && c.property_names.length === 1) &&
      c.property_names.every((n) => kept.some((p) => p.name === n))
  );
  const required = kept
    .filter((p) => p.required)
    .map(
      (p) =>
        schema.constraints.find((c) => c.type === 'KEY' && isSingle(c, label, p.name)) ?? {
          type: 'EXISTENCE',
          node_type: label,
          property_names: [p.name],
        }
    );
  return {
    ...schema,
    node_types: schema.node_types.map((t) => (t.label === label ? { ...t, properties } : t)),
    constraints: [...others, ...ownOther, ...required],
  };
};

export const addNodeType = (schema: TypedSchema, label: string): TypedSchema => {
  if (schema.node_types.some((t) => t.label === label)) {
    return schema;
  }
  return { ...schema, node_types: [...schema.node_types, { label, description: '', properties: [] }] };
};

/** Keeps only relationship types that some pattern still uses. */
const pruneRelationshipTypes = (schema: TypedSchema): TypedSchema => {
  const used = new Set(schema.patterns.map((p) => p.relationship));
  return {
    ...schema,
    relationship_types: schema.relationship_types.filter((t) => used.has(t.label)),
    constraints: schema.constraints.filter((c) => !c.relationship_type || used.has(c.relationship_type)),
  };
};

export const removeNodeType = (schema: TypedSchema, label: string): TypedSchema =>
  pruneRelationshipTypes({
    ...schema,
    node_types: schema.node_types.filter((t) => t.label !== label),
    patterns: schema.patterns.filter((p) => p.source !== label && p.target !== label),
    constraints: schema.constraints.filter((c) => c.node_type !== label),
  });

export const addPattern = (schema: TypedSchema, pattern: SchemaPattern): TypedSchema => {
  const exists = schema.patterns.some(
    (p) => p.source === pattern.source && p.relationship === pattern.relationship && p.target === pattern.target
  );
  if (exists) {
    return schema;
  }
  const relationship_types = schema.relationship_types.some((t) => t.label === pattern.relationship)
    ? schema.relationship_types
    : [...schema.relationship_types, { label: pattern.relationship, description: '', properties: [] }];
  return { ...schema, relationship_types, patterns: [...schema.patterns, pattern] };
};

export const removePattern = (schema: TypedSchema, pattern: SchemaPattern): TypedSchema =>
  pruneRelationshipTypes({ ...schema, patterns: schema.patterns.filter((p) => p !== pattern) });

/** Node types and patterns in the shape the existing graph view (SchemaViz) takes. */
export const toGraphView = (schema: TypedSchema): { nodes: OptionType[]; rels: OptionType[] } => ({
  nodes: schema.node_types.map((t) => ({ value: t.label, label: t.label })),
  rels: schema.patterns.map((p) => {
    const value = `${p.source},${p.relationship},${p.target}`;
    return { value, label: value };
  }),
});

/** JSON for /schemas/save and /schemas/export. */
export const toPayload = (schema: TypedSchema): string =>
  JSON.stringify({
    ...schema,
    // An empty properties list is invalid in GraphSchema; left out, the backend adds `name`.
    node_types: schema.node_types.map(({ properties, ...t }) => (properties?.length ? { ...t, properties } : t)),
    // Same defaults as the label-only schema the backend builds from allowedNodes / allowedRelationship.
    additional_node_types: schema.additional_node_types ?? false,
    additional_relationship_types: schema.additional_relationship_types ?? schema.patterns.length === 0,
    additional_patterns: schema.additional_patterns ?? schema.patterns.length === 0,
  });

// --- Active schema per database, kept in this browser -------------------------------------------------------

const ACTIVE_KEY = 'selectedTypedSchema';

export const loadActiveSchema = (uri?: string, database?: string): ActiveTypedSchema | null => {
  try {
    const stored = JSON.parse(localStorage.getItem(ACTIVE_KEY) ?? 'null');
    if (stored && stored.db === uri && (stored.database ?? '') === (database ?? '') && stored.name) {
      return { name: stored.name, version: stored.version ?? null };
    }
  } catch {
    /* ignore a corrupt value */
  }
  return null;
};

export const storeActiveSchema = (active: ActiveTypedSchema | null, uri?: string, database?: string) => {
  if (!active) {
    localStorage.removeItem(ACTIVE_KEY);
    return;
  }
  localStorage.setItem(ACTIVE_KEY, JSON.stringify({ db: uri, database: database ?? '', ...active }));
};
