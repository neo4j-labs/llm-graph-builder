import { createContext, useContext, useState, FC, useEffect } from 'react';
import { CustomFile, FileContextProviderProps, FileContextType } from '../types';
import { llms, PRODMODELS, chunkOverlap, chunksToCombine, tokenchunkSize } from '../utils/Constants';
import { useCredentials } from './UserCredentials';
import Queue from '../utils/Queue';
import { getChunkConfig } from '../utils/EmbeddingConfigUtils';
import { chatModeLables } from '../utils/Utils';
import { ActiveTypedSchema, TypedDraft, emptyDraft, loadActiveSchema, storeActiveSchema } from '../utils/typedSchema';

const FileContext = createContext<FileContextType | undefined>(undefined);

const FileContextProvider: FC<FileContextProviderProps> = ({ children }) => {
  const isProdEnv = import.meta.env.VITE_ENV === 'PROD';
  const chunkConfig = getChunkConfig();
  const persistedQueue = localStorage.getItem('waitingQueue');
  const selectedModel = localStorage.getItem('selectedModel');
  const isProdDefaultModel = isProdEnv && selectedModel && PRODMODELS.includes(selectedModel);
  const { userCredentials } = useCredentials();
  const [files, setFiles] = useState<(File | null)[] | []>([]);
  const [filesData, setFilesData] = useState<CustomFile[] | []>([]);
  const [queue, setQueue] = useState<Queue<CustomFile>>(
    new Queue(JSON.parse(persistedQueue ?? JSON.stringify({ queue: [] })).queue)
  );
  const [model, setModel] = useState<string>(isProdDefaultModel ? selectedModel : isProdEnv ? PRODMODELS[0] : llms[0]);
  const [graphType, setGraphType] = useState<string>('Knowledge Graph Entities');
  const [selectedTokenChunkSize, setSelectedTokenChunkSize] = useState<number>(
    chunkConfig?.chunkSize || tokenchunkSize
  );
  const [selectedChunk_overlap, setSelectedChunk_overlap] = useState<number>(chunkConfig?.chunkOverlap || chunkOverlap);
  const [selectedChunks_to_combine, setSelectedChunks_to_combine] = useState<number>(
    chunkConfig?.chunksToCombine || chunksToCombine
  );
  const [rowSelection, setRowSelection] = useState<Record<string, boolean>>({});
  const [selectedRows, setSelectedRows] = useState<string[]>([]);
  const [chatModes, setchatModes] = useState<string[]>([chatModeLables['graph+vector+fulltext']]);

  const [postProcessingTasks, setPostProcessingTasks] = useState<string[]>([
    'materialize_text_chunk_similarities',
    'enable_hybrid_search_and_fulltext_search_in_bloom',
    'materialize_entity_similarities',
    'enable_communities',
  ]);
  const [processedCount, setProcessedCount] = useState<number>(0);
  const [postProcessingVal, setPostProcessingVal] = useState<boolean>(false);
  const [additionalInstructions, setAdditionalInstructions] = useState<string>(chunkConfig?.instructions || '');
  // Typed schema chosen for extraction, remembered per database in this browser
  const [activeTypedSchema, setActiveTypedSchemaState] = useState<ActiveTypedSchema | null>(null);
  const setActiveTypedSchema = (schema: ActiveTypedSchema | null) => {
    setActiveTypedSchemaState(schema);
    storeActiveSchema(schema, userCredentials?.uri, userCredentials?.database);
  };
  const [typedDraft, setTypedDraft] = useState<TypedDraft>(emptyDraft);

  useEffect(() => {
    setActiveTypedSchemaState(loadActiveSchema(userCredentials?.uri, userCredentials?.database));
    setTypedDraft(emptyDraft());
    // Label/pattern selections from before graph schemas: no longer used.
    ['selectedNodeLabels', 'selectedRelationshipLabels', 'selectedPattern', 'selectedSchemas'].forEach((key) =>
      localStorage.removeItem(key)
    );
  }, [userCredentials?.uri, userCredentials?.database]);

  const value: FileContextType = {
    files,
    filesData,
    setFiles,
    setFilesData,
    model,
    setModel,
    graphType,
    setGraphType,
    selectedTokenChunkSize,
    setSelectedTokenChunkSize,
    selectedChunk_overlap,
    setSelectedChunk_overlap,
    selectedChunks_to_combine,
    setSelectedChunks_to_combine,
    rowSelection,
    setRowSelection,
    selectedRows,
    setSelectedRows,
    chatModes,
    setchatModes,
    postProcessingTasks,
    setPostProcessingTasks,
    queue,
    setQueue,
    processedCount,
    setProcessedCount,
    postProcessingVal,
    setPostProcessingVal,
    additionalInstructions,
    setAdditionalInstructions,
    activeTypedSchema,
    setActiveTypedSchema,
    typedDraft,
    setTypedDraft,
  };
  return <FileContext.Provider value={value}>{children}</FileContext.Provider>;
};
const useFileContext = () => {
  const context = useContext(FileContext);
  if (!context) {
    throw new Error('useFileContext must be used within a FileContextProvider');
  }
  return context;
};
export { FileContextProvider, useFileContext };
