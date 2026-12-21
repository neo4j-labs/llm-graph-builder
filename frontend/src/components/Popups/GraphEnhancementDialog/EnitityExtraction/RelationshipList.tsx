import { Button, TextInput, Typography } from '@neo4j-ndl/react';
import { useState } from 'react';
import { LABEL_RE, TypedSchema, addPattern, removePattern } from '../../../../utils/typedSchema';
import { FieldSelect } from './SchemaFields';

/** Allowed relationships between entity types: (From)-[:TYPE]->(To). */
export default function RelationshipList({
  schema,
  onChange,
}: {
  schema: TypedSchema;
  onChange: (schema: TypedSchema) => void;
}) {
  const [source, setSource] = useState('');
  const [type, setType] = useState('');
  const [target, setTarget] = useState('');
  const labels = schema.node_types.map((t) => t.label);
  const options = labels.map((l) => ({ value: l, label: l }));
  const relType = type.trim().toUpperCase().replace(/\s+/g, '_');
  const canAdd = labels.includes(source) && labels.includes(target) && LABEL_RE.test(relType);

  const add = () => {
    if (!canAdd) {
      return;
    }
    onChange(addPattern(schema, { source, relationship: relType, target }));
    setType('');
  };

  return (
    <div className='flex flex-col gap-2'>
      <div className='flex flex-wrap gap-2'>
        {schema.patterns.map((p) => (
          <span
            key={`${p.source},${p.relationship},${p.target}`}
            className='inline-flex items-center gap-1 rounded-full border n-border-palette-neutral-border-strong pl-3 pr-1 n-body-small'
          >
            {p.source} <span className='n-text-palette-neutral-text-weak'>—{p.relationship}→</span> {p.target}
            <button
              type='button'
              aria-label={`Remove ${p.source} ${p.relationship} ${p.target}`}
              className='rounded-full w-5 h-5 leading-4 hover:n-bg-palette-neutral-bg-strong'
              onClick={() => onChange(removePattern(schema, p))}
            >
              ×
            </button>
          </span>
        ))}
        {!schema.patterns.length && (
          <Typography variant='body-small' className='n-text-palette-neutral-text-weak'>
            No relationships yet.
          </Typography>
        )}
      </div>
      {labels.length > 0 && (
        <div className='flex flex-wrap items-end gap-2 rounded-lg border border-dashed n-border-palette-neutral-border-strong p-3'>
          <FieldSelect label='From' value={source} options={options} onChange={setSource} placeholder='Entity type' />
          <TextInput
            size='small'
            className='w-44'
            label='Relationship'
            placeholder='e.g. WORKS_AT'
            value={type}
            onChange={(e) => setType(e.target.value)}
            htmlAttributes={{ list: 'schema-relationship-types', onKeyDown: (e) => e.key === 'Enter' && add() }}
          />
          <datalist id='schema-relationship-types'>
            {schema.relationship_types.map((t) => (
              <option key={t.label} value={t.label} />
            ))}
          </datalist>
          <FieldSelect label='To' value={target} options={options} onChange={setTarget} placeholder='Entity type' />
          <Button size='small' fill='outlined' onClick={add} isDisabled={!canAdd}>
            Add relationship
          </Button>
        </div>
      )}
    </div>
  );
}
