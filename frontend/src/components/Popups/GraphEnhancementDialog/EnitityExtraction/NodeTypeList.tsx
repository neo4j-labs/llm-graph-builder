import { Button, Checkbox, TextInput, Typography } from '@neo4j-ndl/react';
import { TrashIconOutline } from '@neo4j-ndl/react/icons';
import { useState } from 'react';
import { IconButtonWithToolTip } from '../../../UI/IconButtonToolTip';
import {
  DraftProperty,
  LABEL_RE,
  PROPERTY_TYPE_OPTIONS,
  TypedSchema,
  addNodeType,
  nodeProperties,
  propertyTypeLabel,
  removeNodeType,
  setNodeProperties,
} from '../../../../utils/typedSchema';
import { FieldSelect } from './SchemaFields';

// Every entity gets a name (its id) even when the schema doesn't list it.
const summary = (props: DraftProperty[]) => {
  const shown = props.map(
    (p) =>
      `${p.name}${p.required ? '*' : ''}${p.type === 'STRING' ? '' : ` (${propertyTypeLabel(p.type).toLowerCase()})`}`
  );
  return (props.some((p) => p.name === 'name') ? shown : ['name', ...shown]).join(', ');
};

// A type outside the short list (from an imported or loaded schema) stays selectable.
const typeOptions = (value: string) => {
  if (PROPERTY_TYPE_OPTIONS.some((o) => o.value === value)) {
    return PROPERTY_TYPE_OPTIONS;
  }
  return [...PROPERTY_TYPE_OPTIONS, { value, label: propertyTypeLabel(value) }];
};

const TypeSelect = ({
  value,
  onChange,
  label,
  showLabel = false,
}: {
  value: string;
  onChange: (v: string) => void;
  label: string;
  showLabel?: boolean;
}) => (
  <FieldSelect
    label={showLabel ? 'Type' : undefined}
    ariaLabel={label}
    value={value}
    options={typeOptions(value)}
    onChange={onChange}
    className='w-40'
  />
);

/** Entity types, each with its properties (name, type, required). */
export default function NodeTypeList({
  schema,
  onChange,
}: {
  schema: TypedSchema;
  onChange: (schema: TypedSchema) => void;
}) {
  const [editing, setEditing] = useState<string | null>(null);
  const [newLabel, setNewLabel] = useState('');
  const [newProp, setNewProp] = useState({ name: '', type: 'STRING' });

  const addType = () => {
    const label = newLabel.trim();
    if (!LABEL_RE.test(label)) {
      return;
    }
    onChange(addNodeType(schema, label));
    setNewLabel('');
    setEditing(label);
  };

  const addProp = (label: string, props: DraftProperty[]) => {
    const name = newProp.name.trim();
    if (!LABEL_RE.test(name) || props.some((p) => p.name === name)) {
      return;
    }
    onChange(setNodeProperties(schema, label, [...props, { name, type: newProp.type, required: false }]));
    setNewProp((p) => ({ ...p, name: '' }));
  };

  return (
    <div className='flex flex-col gap-1'>
      {schema.node_types.length === 0 && (
        <Typography variant='body-small' className='n-text-palette-neutral-text-weak'>
          No entity types yet.
        </Typography>
      )}
      {schema.node_types.map(({ label }) => {
        const props = nodeProperties(schema, label);
        const isEditing = editing === label;
        const update = (next: DraftProperty[]) => onChange(setNodeProperties(schema, label, next));
        return (
          <div key={label} className='rounded-lg border n-border-palette-neutral-border-weak px-3 py-2'>
            <div className='flex items-center justify-between gap-2'>
              <button
                type='button'
                className='text-left flex-1 min-w-0'
                onClick={() => setEditing(isEditing ? null : label)}
                aria-expanded={isEditing}
              >
                <span className='n-body-medium font-bold'>{label}</span>
                <span className='n-body-small n-text-palette-neutral-text-weak ml-2 truncate'>{summary(props)}</span>
              </button>
              <Button size='small' fill='text' onClick={() => setEditing(isEditing ? null : label)}>
                {isEditing ? 'Done' : 'Edit properties'}
              </Button>
              <IconButtonWithToolTip
                label={`Remove ${label}`}
                text={`Remove ${label} and its relationships`}
                size='small'
                clean
                onClick={() => onChange(removeNodeType(schema, label))}
              >
                <TrashIconOutline />
              </IconButtonWithToolTip>
            </div>
            {isEditing && (
              <div className='flex flex-col gap-2 pt-2'>
                {!props.length && (
                  <Typography variant='body-small' className='n-text-palette-neutral-text-weak'>
                    Only the name is extracted. Add properties the documents state about each {label}.
                  </Typography>
                )}
                {props.map((p, i) => (
                  <div key={`${label}-${i}`} className='flex flex-wrap items-center gap-2'>
                    <TextInput
                      size='small'
                      className='w-48'
                      value={p.name}
                      onChange={(e) =>
                        update(props.map((x, j) => (j === i ? { ...x, name: e.target.value.trim() } : x)))
                      }
                      htmlAttributes={{ 'aria-label': `${label} property name` }}
                    />
                    <TypeSelect
                      label={`${label}.${p.name} type`}
                      value={p.type}
                      onChange={(type) => update(props.map((x, j) => (j === i ? { ...x, type } : x)))}
                    />
                    <Checkbox
                      label='Required'
                      isChecked={p.required}
                      onChange={(e) =>
                        update(props.map((x, j) => (j === i ? { ...x, required: e.target.checked } : x)))
                      }
                    />
                    <IconButtonWithToolTip
                      label={`Remove ${p.name}`}
                      text='Remove property'
                      size='small'
                      clean
                      onClick={() => update(props.filter((_, j) => j !== i))}
                    >
                      <TrashIconOutline />
                    </IconButtonWithToolTip>
                  </div>
                ))}
                <div className='flex flex-wrap items-end gap-2 rounded-md n-bg-palette-neutral-bg-weak p-2'>
                  <TextInput
                    size='small'
                    className='w-48'
                    label='New property'
                    placeholder='e.g. birth_date'
                    value={newProp.name}
                    onChange={(e) => setNewProp((x) => ({ ...x, name: e.target.value }))}
                    htmlAttributes={{ onKeyDown: (e) => e.key === 'Enter' && addProp(label, props) }}
                  />
                  <TypeSelect
                    label='New property type'
                    showLabel
                    value={newProp.type}
                    onChange={(type) => setNewProp((x) => ({ ...x, type }))}
                  />
                  <Button
                    size='small'
                    fill='outlined'
                    onClick={() => addProp(label, props)}
                    isDisabled={!LABEL_RE.test(newProp.name.trim())}
                  >
                    Add property
                  </Button>
                </div>
              </div>
            )}
          </div>
        );
      })}
      <div className='flex flex-wrap items-end gap-2 rounded-lg border border-dashed n-border-palette-neutral-border-strong p-3 mt-1'>
        <TextInput
          size='small'
          className='w-60'
          label='New entity type'
          placeholder='e.g. Person'
          value={newLabel}
          onChange={(e) => setNewLabel(e.target.value)}
          htmlAttributes={{ onKeyDown: (e) => e.key === 'Enter' && addType() }}
        />
        <Button size='small' fill='outlined' onClick={addType} isDisabled={!LABEL_RE.test(newLabel.trim())}>
          Add entity type
        </Button>
      </div>
    </div>
  );
}
