// Client for the backend /schemas/* endpoints (typed schemas stored in the connected database).
// Credentials are added to every FormData by the shared axios interceptor (API/Index.ts).
import api from '../API/Index';
import { SchemaSummary, TypedSchema, toPayload } from '../utils/typedSchema';

interface ApiEnvelope<T> {
  status: 'Success' | 'Failed';
  data: T;
  message?: string;
  error?: string;
}

const send = async <T>(path: string, formData: FormData) => {
  const response = await api.post<ApiEnvelope<T>>(`/schemas/${path}`, formData);
  if (response.data.status !== 'Success') {
    throw new Error(response.data.error || response.data.message || 'Request failed');
  }
  return response.data;
};

const post = <T>(path: string, fields: Record<string, string | undefined>) => {
  const formData = new FormData();
  Object.entries(fields).forEach(([key, value]) => {
    if (value) {
      formData.append(key, value);
    }
  });
  return send<T>(path, formData);
};

export const listSchemas = async () => {
  const response = await post<SchemaSummary[]>('list', {});
  return response.data ?? [];
};

export const getSchema = async (name: string, version?: number | null) => {
  const response = await post<SchemaSummary & { schema: TypedSchema }>('get', {
    name,
    version: version ? String(version) : undefined,
  });
  return response.data;
};

export const saveSchema = async (name: string, schema: TypedSchema, source = 'manual') => {
  const response = await post<SchemaSummary>('save', { name, graph_schema: toPayload(schema), source });
  return response.data;
};

export const deleteSchema = (name: string) => post<{ deleted: number }>('delete', { name });

export const importSchemaFile = async (file: File) => {
  const formData = new FormData();
  formData.append('file', file, file.name);
  const response = await send<{ schema: TypedSchema; source: string; warnings?: string[] }>('import', formData);
  return response.data;
};

export const exportSchema = async (schema: TypedSchema, format: 'json' | 'yaml', name?: string) => {
  const response = await post<{ content: string; file_name: string }>('export', {
    graph_schema: toPayload(schema),
    format,
    name,
  });
  return response.data;
};

type Generated = {
  schema: TypedSchema;
  source: string;
  token_usage?: number;
  warnings?: string[];
  // "schema": the pasted text was a schema, used as-is; "model": the LLM proposed it
  read_as?: 'schema' | 'model';
};

export const generateFromText = async (model: string, text: string) => {
  const response = await post<Generated>('generate', { model, text });
  return response.data;
};

export const generateFromFiles = async (model: string, fileNames: string[]) => {
  const response = await post<Generated>('generate', { model, file_names: JSON.stringify(fileNames) });
  return response.data;
};

export const schemaFromDatabase = async () => {
  const response = await post<Generated>('from_db', {});
  return response.data;
};
