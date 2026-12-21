import { Banner, Button, DropdownButton, Menu, TextArea, TextInput, Typography } from '@neo4j-ndl/react';
import { useEffect, useRef, useState } from 'react';
import { useCredentials } from '../../../../context/UserCredentials';
import { useFileContext } from '../../../../context/UsersFiles';
import {
  deleteSchema,
  exportSchema,
  generateFromFiles,
  generateFromText,
  getSchema,
  importSchemaFile,
  listSchemas,
  saveSchema,
  schemaFromDatabase,
} from '../../../../services/SchemaStoreAPI';
import { showErrorToast, showNormalToast, showSuccessToast } from '../../../../utils/Toasts';
import { SchemaSummary, TypedSchema, emptyDraft, toGraphView, toSchemaName } from '../../../../utils/typedSchema';
import schemaTemplates from '../../../../assets/schemaTemplates.json';
import SchemaViz from '../../../Graph/SchemaViz';
import ButtonWithToolTip from '../../../UI/ButtonWithToolTip';
import NodeTypeList from './NodeTypeList';
import { FieldSelect } from './SchemaFields';
import RelationshipList from './RelationshipList';

const DEFAULT_NAME = 'My schema';
// Same limit as the backend (generate.MAX_FILES).
const MAX_SAMPLE_FILES = 5;
const TEMPLATES = schemaTemplates as { id: string; name: string; description: string; schema: TypedSchema }[];
const TEMPLATE_OPTIONS = TEMPLATES.map((t) => ({ value: t.id, label: t.name }));
const IMPORT_ACCEPT = '.json,.yaml,.yml,.ttl,.turtle,.owl,.rdf,.xml,.jsonld,.nt,.n3';
const errorText = (e: unknown) => (e instanceof Error ? e.message : String(e));

const download = (content: string, fileName: string) => {
  const url = URL.createObjectURL(new Blob([content], { type: 'text/plain' }));
  const a = document.createElement('a');
  a.href = url;
  a.download = fileName;
  a.click();
  URL.revokeObjectURL(url);
};

const Section = ({ title, hint, children }: { title: string; hint: string; children: React.ReactNode }) => (
  <div className='flex flex-col gap-2'>
    <div>
      <Typography variant='subheading-medium'>{title}</Typography>
      <Typography variant='body-small' className='n-text-palette-neutral-text-weak block'>
        {hint}
      </Typography>
    </div>
    {children}
  </div>
);

/**
 * Graph schema for extraction (graphrag engine only): entity types with typed properties and the
 * relationships between them. Apply saves it in the connected database as a new version and uses it.
 */
export default function GraphSchemaTab({ onApplied }: { onApplied?: () => void }) {
  const { extractionEngine } = useCredentials();
  const { model, typedDraft, setTypedDraft, activeTypedSchema, setActiveTypedSchema, filesData, selectedRows } =
    useFileContext();
  const [saved, setSaved] = useState<SchemaSummary[]>([]);
  const [busy, setBusy] = useState('');
  const [showTextBox, setShowTextBox] = useState(false);
  const [text, setText] = useState('');
  const [showGraph, setShowGraph] = useState(false);
  const [moreOpen, setMoreOpen] = useState(false);
  const moreRef = useRef<HTMLButtonElement>(null);
  const fileRef = useRef<HTMLInputElement>(null);
  const { schema } = typedDraft;
  const hasContent = schema.node_types.length > 0;

  const refreshSaved = () =>
    listSchemas()
      .then(setSaved)
      .catch(() => setSaved([]));

  useEffect(() => {
    if (extractionEngine === 'langchain') {
      return;
    }
    refreshSaved();
    // After a reload the schema in use is shown again.
    if (activeTypedSchema && !hasContent && !typedDraft.dirty) {
      getSchema(activeTypedSchema.name, activeTypedSchema.version)
        .then((s) => setTypedDraft({ name: s.name, schema: s.schema, source: s.source ?? 'manual', dirty: false }))
        .catch(() => undefined);
    }
  }, [extractionEngine]);

  if (extractionEngine === 'langchain') {
    return (
      <Banner
        type='info'
        usage='inline'
        title='Graph schemas need the graphrag extraction engine'
        description='This server extracts with LangChain, which finds entity and relationship types on its own. To define entity types, properties and relationships, set EXTRACTION_ENGINE=graphrag on the backend.'
      />
    );
  }

  const edit = (next: TypedSchema) => setTypedDraft((d) => ({ ...d, schema: next, dirty: true }));

  const okToReplace = () => !hasContent || window.confirm('Replace the current schema?');

  const run = async (label: string, fn: () => Promise<void>) => {
    setBusy(label);
    try {
      await fn();
    } catch (e) {
      showErrorToast(errorText(e));
    } finally {
      setBusy('');
    }
  };

  const generate = () =>
    okToReplace() &&
    run('text', async () => {
      const result = await generateFromText(model, text);
      setTypedDraft({ name: '', schema: result.schema, source: result.source, dirty: true });
      setShowTextBox(false);
      setText('');
      showNormalToast(
        result.read_as === 'schema'
          ? 'Read your text as a schema and loaded it as-is. Review it, then apply.'
          : `${model} suggested a schema from your text. Review it, then apply.`
      );
    });

  const loadTemplate = (id: string) => {
    const template = TEMPLATES.find((t) => t.id === id);
    if (!template || !okToReplace()) {
      return;
    }
    setTypedDraft({
      name: toSchemaName(template.name),
      schema: structuredClone(template.schema),
      source: 'template',
      dirty: true,
    });
    showNormalToast(`Loaded the "${template.name}" template. Change anything you need, then apply.`);
  };

  // Files ticked in the main file table: processed ones are sampled from their chunks, local uploads
  // that are not processed yet from the uploaded file. Other sources must be processed first.
  const selectedFiles = filesData.filter((f) => selectedRows.includes(f.id));
  const readable = selectedFiles.filter((f) => f.status === 'Completed' || f.fileSource === 'local file');
  const filesHint = (() => {
    if (!selectedFiles.length) {
      return 'Tick up to 5 files in the file table, then click here to suggest a schema from a sample of them.';
    }
    if (readable.length > MAX_SAMPLE_FILES) {
      return `Select at most ${MAX_SAMPLE_FILES} files.`;
    }
    if (!readable.length) {
      return 'Process these files first. Only uploaded files can be read before processing.';
    }
    return `Suggest a schema with ${model} from a sample of ${readable.length} selected file(s).`;
  })();

  const fromFiles = () =>
    okToReplace() &&
    run('files', async () => {
      const result = await generateFromFiles(model, readable.map((f) => f.name ?? '').filter(Boolean));
      setTypedDraft({ name: '', schema: result.schema, source: 'files', dirty: true });
      const skipped = result.warnings?.length ? ` Skipped: ${result.warnings.join('; ')}` : '';
      showNormalToast(`${model} suggested a schema from the selected files. Review it, then apply.${skipped}`);
    });

  const fromDatabase = () =>
    okToReplace() &&
    run('db', async () => {
      const result = await schemaFromDatabase();
      setTypedDraft({ name: '', schema: result.schema, source: 'database', dirty: true });
      showNormalToast('Schema read from the entity types already in your graph.');
    });

  const importFile = (file?: File) => {
    if (fileRef.current) {
      fileRef.current.value = '';
    }
    if (!file || !okToReplace()) {
      return;
    }
    run('import', async () => {
      const result = await importSchemaFile(file);
      setTypedDraft({
        name: file.name.replace(/\.[^.]+$/, ''),
        schema: result.schema,
        source: result.source,
        dirty: true,
      });
      const notes = result.warnings?.length ? ` ${result.warnings.slice(0, 2).join(' ')}` : '';
      showNormalToast(`Imported ${file.name}.${notes}`);
    });
  };

  const openSaved = (name: string) =>
    name &&
    okToReplace() &&
    run('open', async () => {
      const s = await getSchema(name);
      setTypedDraft({ name: s.name, schema: s.schema, source: s.source ?? 'manual', dirty: false });
    });

  const apply = () =>
    run('apply', async () => {
      const name = toSchemaName(typedDraft.name, DEFAULT_NAME);
      const result = await saveSchema(name, schema, typedDraft.source);
      setActiveTypedSchema({ name: result.name, version: result.version });
      setTypedDraft((d) => ({ ...d, name: result.name, dirty: false }));
      showSuccessToast(`"${result.name}" saved (version ${result.version}). New extractions will use it.`);
      refreshSaved();
      onApplied?.();
    });

  const clear = () => {
    setTypedDraft(emptyDraft());
    setActiveTypedSchema(null);
    showNormalToast('Schema cleared. The model will decide which entities to extract.');
  };

  const removeSaved = () => {
    setMoreOpen(false);
    const { name } = typedDraft;
    if (!window.confirm(`Delete the saved schema "${name}" (all versions) from this database?`)) {
      return;
    }
    run('delete', async () => {
      await deleteSchema(name);
      if (activeTypedSchema?.name === name) {
        setActiveTypedSchema(null);
      }
      setTypedDraft((d) => ({ ...d, name: '', dirty: true }));
      refreshSaved();
      showNormalToast(`Deleted "${name}"`);
    });
  };

  const exportAs = (format: 'json' | 'yaml') => {
    setMoreOpen(false);
    run('export', async () => {
      const result = await exportSchema(schema, format, typedDraft.name || 'schema');
      download(result.content, result.file_name);
    });
  };

  const isSaved = saved.some((s) => s.name === typedDraft.name);
  const inUse = activeTypedSchema && activeTypedSchema.name === typedDraft.name && !typedDraft.dirty;
  const graph = toGraphView(schema);

  return (
    <div className='flex flex-col gap-5'>
      <div className='flex flex-wrap items-start justify-between gap-2'>
        <Typography variant='body-medium'>
          Tell the model which entities, properties and relationships to extract. Without a schema it decides on its
          own.
        </Typography>
        <Typography variant='body-small' className='n-text-palette-neutral-text-weak'>
          {activeTypedSchema
            ? `In use: ${activeTypedSchema.name}${activeTypedSchema.version ? ` v${activeTypedSchema.version}` : ''}`
            : 'No schema in use'}
          {typedDraft.dirty && hasContent ? ' · unsaved changes' : ''}
        </Typography>
      </div>

      {/* Start from */}
      <div className='flex flex-wrap items-center gap-2'>
        <Typography variant='body-medium'>Start from:</Typography>
        <FieldSelect
          ariaLabel='Start from a template'
          className='w-56'
          value=''
          options={TEMPLATE_OPTIONS}
          onChange={loadTemplate}
          placeholder='Template…'
        />
        <Button size='small' fill='outlined' onClick={() => setShowTextBox((v) => !v)}>
          Text
        </Button>
        <ButtonWithToolTip
          label='Schema from selected files'
          text={filesHint}
          size='small'
          fill='outlined'
          onClick={fromFiles}
          loading={busy === 'files'}
          disabled={!readable.length || readable.length > MAX_SAMPLE_FILES}
          alwaysShowTooltip
        >
          {readable.length ? `Selected files (${readable.length})` : 'Selected files'}
        </ButtonWithToolTip>
        <Button size='small' fill='outlined' onClick={fromDatabase} isLoading={busy === 'db'}>
          My graph
        </Button>
        <Button size='small' fill='outlined' onClick={() => fileRef.current?.click()} isLoading={busy === 'import'}>
          File
        </Button>
        <FieldSelect
          ariaLabel='Open a saved schema'
          className='w-56'
          value={isSaved ? typedDraft.name : ''}
          options={saved.map((s) => ({ value: s.name, label: `${s.name} (v${s.version})` }))}
          onChange={openSaved}
          placeholder={saved.length ? 'Saved schemas…' : 'No saved schemas'}
          isDisabled={!saved.length}
        />
        <input
          ref={fileRef}
          type='file'
          className='hidden'
          accept={IMPORT_ACCEPT}
          aria-label='Schema file'
          onChange={(e) => importFile(e.target.files?.[0])}
        />
      </div>
      {showTextBox && (
        <div className='flex flex-col gap-2 rounded-lg border n-border-palette-neutral-border-weak p-3'>
          <TextArea
            label='Paste a schema, describe your domain, or paste sample text'
            isFluid
            value={text}
            placeholder={
              'e.g. Contracts between companies: parties, signing date, value, governing law…\n' +
              'or a schema:  Person-WORKS_AT->Company'
            }
            htmlAttributes={{ onChange: (e) => setText(e.target.value), rows: 6 }}
          />
          <Typography variant='body-small' className='n-text-palette-neutral-text-weak'>
            Both work. A schema (JSON or YAML as exported here, OWL/RDF, or lines like Person-WORKS_AT-&gt;Company) is
            loaded as-is, with no model call. Anything else, a description or real document text, is sent to {model},
            which suggests entity types, properties and relationships.
          </Typography>
          <div className='flex items-center gap-2'>
            <Button size='small' onClick={generate} isLoading={busy === 'text'} isDisabled={!text.trim()}>
              Create schema
            </Button>
            <Button size='small' fill='text' onClick={() => setShowTextBox(false)}>
              Cancel
            </Button>
          </div>
        </div>
      )}

      <Section
        title='Entity types'
        hint='Only these entity types are extracted; anything else is left out. Click a type to set its properties. * = required: the model looks for it in every entity of that type, but never invents a value.'
      >
        <NodeTypeList schema={schema} onChange={edit} />
      </Section>

      <Section title='Relationships' hint='How entity types can be connected.'>
        <RelationshipList schema={schema} onChange={edit} />
      </Section>

      {/* Footer */}
      <div className='flex flex-wrap items-center justify-between gap-3 border-t n-border-palette-neutral-border-weak pt-4'>
        <div className='flex items-center gap-2'>
          <Button size='small' fill='text' onClick={() => setShowGraph(true)} isDisabled={!hasContent}>
            Graph view
          </Button>
          <DropdownButton ref={moreRef} isOpen={moreOpen} htmlAttributes={{ onClick: () => setMoreOpen((o) => !o) }}>
            More
          </DropdownButton>
          <Menu isOpen={moreOpen} anchorRef={moreRef} onClose={() => setMoreOpen(false)}>
            <Menu.Items>
              <Menu.Item title='Export as JSON' isDisabled={!hasContent} onClick={() => exportAs('json')} />
              <Menu.Item title='Export as YAML' isDisabled={!hasContent} onClick={() => exportAs('yaml')} />
              <Menu.Item title='Delete saved schema' isDisabled={!isSaved} onClick={removeSaved} />
            </Menu.Items>
          </Menu>
        </div>
        <div className='flex items-center gap-2'>
          <TextInput
            size='small'
            value={typedDraft.name}
            placeholder={DEFAULT_NAME}
            onChange={(e) => setTypedDraft((d) => ({ ...d, name: e.target.value }))}
            htmlAttributes={{ 'aria-label': 'Schema name', title: 'Saved in your database under this name' }}
          />
          <Button size='small' fill='outlined' onClick={clear} isDisabled={!hasContent && !activeTypedSchema}>
            Clear
          </Button>
          <Button size='small' onClick={apply} isLoading={busy === 'apply'} isDisabled={!hasContent || Boolean(inUse)}>
            {inUse ? 'Applied' : 'Apply schema'}
          </Button>
        </div>
      </div>

      {showGraph && (
        <SchemaViz
          open={showGraph}
          setGraphViewOpen={setShowGraph}
          viewPoint='showSchemaView'
          nodeValues={graph.nodes}
          relationshipValues={graph.rels}
        />
      )}
    </div>
  );
}
