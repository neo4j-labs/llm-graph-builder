import { Dispatch, lazy, SetStateAction, Suspense, useCallback, useEffect, useMemo, useReducer, useState } from 'react';
import SideNav from './SideNav';
import DrawerDropzone from './DrawerDropzone';
import DrawerChatbot from './DrawerChatbot';
import Content from '../Content';
import { clearChatAPI, getChatHistoryAPI } from '../../services/QnaAPI';
import { useCredentials } from '../../context/UserCredentials';
import { connectionState, Messages } from '../../types';
import { useMessageContext } from '../../context/UserMessages';
import { useMediaQuery, Spotlight, SpotlightTour, useSpotlightContext } from '@neo4j-ndl/react';
import useSpeechSynthesis from '../../hooks/useSpeech';
import FallBackDialog from '../UI/FallBackDialog';
import { envConnectionAPI } from '../../services/ConnectAPI';
import { healthStatus } from '../../services/HealthStatus';
import { verifyAuthAPI } from '../../services/AuthVerify';
import { useAuth0 } from '@auth0/auth0-react';
import { showErrorToast } from '../../utils/Toasts';
import { APP_SOURCES } from '../../utils/Constants';
import { createDefaultFormData } from '../../API/Index';
import { SKIP_AUTH } from '../../utils/Constants';
import { useNavigate } from 'react-router';
import { convertChatHistoryToMessages, fetchAndStoreEmbeddingSettings } from '../../utils/Utils';
import { getStoredPassword } from '../../utils/credentialStorage';

const loadChatHistory = async (setMessages: Dispatch<SetStateAction<Messages[]>>) => {
  try {
    const chatHistoryResponse = await getChatHistoryAPI();
    const history = chatHistoryResponse?.data?.data?.messages;
    if (Array.isArray(history) && history.length) {
      setMessages(convertChatHistoryToMessages(history));
    }
  } catch (error) {
    console.log('Error loading chat history:', error);
  }
};
const GCSModal = lazy(() => import('../DataSources/GCS/GCSModal'));
const S3Modal = lazy(() => import('../DataSources/AWS/S3Modal'));
const GenericModal = lazy(() => import('../WebSources/GenericSourceModal'));
const ConnectionModal = lazy(() => import('../Popups/ConnectionModal/ConnectionModal'));
const spotlightsforunauthenticated = [
  {
    target: 'loginbutton',
    children: (
      <>
        <Spotlight.Header>Login with Neo4j</Spotlight.Header>
        <Spotlight.Body>Using Google Account or Email Address</Spotlight.Body>
      </>
    ),
  },
  {
    target: 'connectbutton',
    children: (
      <>
        <Spotlight.Header>Connect To Neo4j Database</Spotlight.Header>
        <Spotlight.Body>Fill out the neo4j credentials and click on connect</Spotlight.Body>
      </>
    ),
  },
  {
    target: 'dropzone',
    children: (
      <>
        <Spotlight.Header>Upload documents </Spotlight.Header>
        <Spotlight.Body>Upload any unstructured files</Spotlight.Body>
      </>
    ),
  },
  {
    target: 'llmdropdown',
    children: (
      <>
        <Spotlight.Header>Choose The Desired LLM</Spotlight.Header>
      </>
    ),
  },
  {
    target: 'generategraphbtn',
    children: (
      <>
        <Spotlight.Header>Start The Extraction Process</Spotlight.Header>
        <Spotlight.Body>Click On Generate Graph</Spotlight.Body>
      </>
    ),
  },
  {
    target: 'visualizegraphbtn',
    children: (
      <>
        <Spotlight.Header>Visualize The Knowledge Graph</Spotlight.Header>
        <Spotlight.Body>Select At Least One or More Completed Files From The Table For Visualization</Spotlight.Body>
      </>
    ),
  },
  {
    target: 'chatbtn',
    children: (
      <>
        <Spotlight.Header>Ask Questions Related To Documents</Spotlight.Header>
      </>
    ),
  },
];
const spotlights = [
  {
    target: 'connectbutton',
    children: (
      <>
        <Spotlight.Header>Connect To Neo4j Database</Spotlight.Header>
        <Spotlight.Body>Fill out the neo4j credentials and click on connect</Spotlight.Body>
      </>
    ),
  },
  {
    target: 'dropzone',
    children: (
      <>
        <Spotlight.Header>Upload documents </Spotlight.Header>
        <Spotlight.Body>Upload any unstructured files</Spotlight.Body>
      </>
    ),
  },
  {
    target: 'llmdropdown',
    children: (
      <>
        <Spotlight.Header>Choose The Desired LLM</Spotlight.Header>
      </>
    ),
  },
  {
    target: 'generategraphbtn',
    children: (
      <>
        <Spotlight.Header>Start The Extraction Process</Spotlight.Header>
        <Spotlight.Body>Click On Generate Graph</Spotlight.Body>
      </>
    ),
  },
  {
    target: 'visualizegraphbtn',
    children: (
      <>
        <Spotlight.Header>Visualize The Knowledge Graph</Spotlight.Header>
        <Spotlight.Body>Select At Least One or More Completed Files From The Table For Visualization</Spotlight.Body>
      </>
    ),
  },
  {
    target: 'chatbtn',
    children: (
      <>
        <Spotlight.Header>Ask Questions Related To Documents</Spotlight.Header>
      </>
    ),
  },
];
const PageLayout: React.FC = () => {
  const [openConnection, setOpenConnection] = useState<connectionState>({
    openPopUp: false,
    chunksExists: false,
    vectorIndexMisMatch: false,
    chunksExistsWithDifferentDimension: false,
  });
  const isLargeDesktop = useMediaQuery(`(min-width:1440px )`);
  const [isLeftExpanded, setIsLeftExpanded] = useState<boolean>(false);
  const [isRightExpanded, setIsRightExpanded] = useState<boolean>(false);
  const [showChatBot, setShowChatBot] = useState<boolean>(false);
  const [showDrawerChatbot, setShowDrawerChatbot] = useState<boolean>(true);
  const [showEnhancementDialog, toggleEnhancementDialog] = useReducer((s) => !s, false);
  const [shows3Modal, toggleS3Modal] = useReducer((s) => !s, false);
  const [showGCSModal, toggleGCSModal] = useReducer((s) => !s, false);
  const [showGenericModal, toggleGenericModal] = useReducer((s) => !s, false);
  const {
    connectionStatus,
    setIsReadOnlyUser,
    setConnectionStatus,
    setGdsActive,
    setIsBackendConnected,
    setUserCredentials,
    setErrorMessage,
    setShowDisconnectButton,
    showDisconnectButton,
    setIsGCSActive,
    setExtractionEngine,
  } = useCredentials();
  const navigate = useNavigate();
  const { user, isAuthenticated, isLoading: isAuthLoading } = useAuth0();

  useEffect(() => {
    try {
      const email = user?.email?.trim();
      if (isAuthenticated && email) {
        localStorage.setItem('currentUserEmail', email);
        const existing = localStorage.getItem('neo4j.connection');
        if (existing) {
          const parsed = JSON.parse(existing);
          parsed.email = email;
          localStorage.setItem('neo4j.connection', JSON.stringify(parsed));
        }
      } else if (!isAuthenticated) {
        localStorage.removeItem('currentUserEmail');
        const existing = localStorage.getItem('neo4j.connection');
        if (existing) {
          const parsed = JSON.parse(existing);
          parsed.email = '';
          localStorage.setItem('neo4j.connection', JSON.stringify(parsed));
        }
      }
    } catch (e) {
      console.warn('localStorage email sync failed', e);
    }
  }, [isAuthenticated, user?.email]);

  useEffect(() => {
    if (!isLargeDesktop) {
      setIsLeftExpanded(false);
      setIsRightExpanded(false);
      setShowDrawerChatbot(false);
    } else {
      setShowDrawerChatbot(true);
    }
  }, [isLargeDesktop]);

  const { cancel } = useSpeechSynthesis();
  const { setActiveSpotlight } = useSpotlightContext();
  const isYoutubeOnly = useMemo(
    () => APP_SOURCES.includes('youtube') && !APP_SOURCES.includes('wiki') && !APP_SOURCES.includes('web'),
    []
  );
  const isWikipediaOnly = useMemo(
    () => APP_SOURCES.includes('wiki') && !APP_SOURCES.includes('youtube') && !APP_SOURCES.includes('web'),
    []
  );
  const isWebOnly = useMemo(
    () => APP_SOURCES.includes('web') && !APP_SOURCES.includes('youtube') && !APP_SOURCES.includes('wiki'),
    []
  );
  const { messages, setClearHistoryData, clearHistoryData, setMessages, setIsDeleteChatLoading } = useMessageContext();
  const isFirstTimeUser = useMemo(() => localStorage.getItem('neo4j.connection') === null, []);

  useEffect(() => {
    // Wait until Auth0 has restored the session (refresh / new tab) so startup calls
    // carry a valid bearer token and this effect does not run twice per page load.
    if (!SKIP_AUTH && isAuthLoading) {
      return;
    }
    async function initializeConnection() {
      // Verify authentication before any other API call
      if (!SKIP_AUTH && isAuthenticated) {
        const isTokenValid = await verifyAuthAPI();
        if (!isTokenValid) {
          showErrorToast('Session verification failed. Please log in again.');
          return;
        }
      }
      // Fetch backend health status
      try {
        const response = await healthStatus();
        setIsBackendConnected(response.data.healthy);
      } catch (error) {
        setIsBackendConnected(false);
      }
      // To set the disconnect button state
      const handleDisconnectButtonState = (isModalOpen: boolean) => {
        setShowDisconnectButton(isModalOpen);
        localStorage.setItem('disconnectButtonState', isModalOpen ? 'true' : 'false');
      };
      try {
        const backendApiResponse = await envConnectionAPI();
        const connectionData = backendApiResponse.data;
        console.log('Connection Data:', connectionData.data);
        if (connectionData.data && connectionData.status === 'Success') {
          localStorage.setItem(
            'embedding.dimensions',
            JSON.stringify({
              db_vector_dimension: connectionData.data.db_vector_dimension,
              application_dimension: connectionData.data.application_dimension,
              userDbVectorIndex: connectionData.data.db_vector_dimension,
            })
          );

          const credentials = {
            uri: connectionData.data.uri,
            isReadonlyUser: !connectionData.data.write_access,
            isgdsActive: connectionData.data.gds_status,
            isGCSActive: connectionData.data.gcs_file_cache === 'True',
            chunksTobeProcess: Number(connectionData.data.chunk_to_be_created),
            email: user?.email ?? '',
            connection: 'backendApi',
            database: connectionData.data.database,
          };
          setIsGCSActive(credentials.isGCSActive);
          setExtractionEngine(connectionData.data.extraction_engine ?? '');
          setUserCredentials(credentials);
          createDefaultFormData({ uri: credentials.uri, email: credentials.email ?? '' });
          setGdsActive(credentials.isgdsActive);
          setConnectionStatus(Boolean(connectionData.data.graph_connection));
          setIsReadOnlyUser(!connectionData.data.write_access);
          handleDisconnectButtonState(false);
          await fetchAndStoreEmbeddingSettings(credentials.uri, credentials.email ?? '');
          if (connectionData.data.graph_connection) {
            await loadChatHistory(setMessages);
          }
        } else if (!connectionData.data && connectionData.status === 'Success') {
          const storedCredentials = localStorage.getItem('neo4j.connection');
          if (storedCredentials) {
            const credentials = JSON.parse(storedCredentials);
            const authedEmail = user?.email ?? '';
            credentials.email = authedEmail || credentials.email || '';

            // The password lives in sessionStorage only; after the tab was closed it is
            // empty and the user re-enters it in the connection dialog (uri/user stay prefilled).
            credentials.password = getStoredPassword();
            const hasPassword = Boolean(credentials.password);
            setUserCredentials(credentials);
            createDefaultFormData({
              uri: credentials.uri,
              database: credentials.database,
              userName: credentials.userName,
              password: credentials.password,
              email: credentials.email,
            });
            setIsGCSActive(credentials.isGCSActive);
            setExtractionEngine(credentials.extractionEngine ?? '');
            setGdsActive(credentials.isgdsActive);
            setConnectionStatus(hasPassword && credentials.connection === 'connectAPI');
            if (credentials.isReadonlyUser !== undefined) {
              setIsReadOnlyUser(credentials.isReadonlyUser);
            }
            handleDisconnectButtonState(true);
            await fetchAndStoreEmbeddingSettings(credentials.uri, credentials.email ?? '');
            if (hasPassword && credentials.connection === 'connectAPI') {
              await loadChatHistory(setMessages);
            } else if (!hasPassword && credentials.connection === 'connectAPI') {
              setOpenConnection((prev) => ({ ...prev, openPopUp: true }));
            }
          } else {
            handleDisconnectButtonState(true);
          }
        } else {
          setErrorMessage(backendApiResponse?.data?.error);
          handleDisconnectButtonState(true);
          console.log('from else cndition error is there');
        }
      } catch (error) {
        if (error instanceof Error) {
          showErrorToast(error.message);
        }
      }
    }
    initializeConnection();
    if (!isAuthenticated && isFirstTimeUser) {
      setActiveSpotlight('loginbutton');
    }

    if ((isAuthenticated || SKIP_AUTH) && isFirstTimeUser) {
      setActiveSpotlight('connectbutton');
    }
  }, [isAuthenticated, isAuthLoading, isFirstTimeUser]);

  const toggleLeftDrawer = useCallback(() => {
    if (isLargeDesktop) {
      setIsLeftExpanded((old) => !old);
    } else {
      setIsLeftExpanded(false);
    }
  }, [isLargeDesktop]);
  const toggleRightDrawer = useCallback(() => {
    if (isLargeDesktop) {
      setIsRightExpanded((prev) => !prev);
    } else {
      setIsRightExpanded(false);
    }
  }, [isLargeDesktop]);

  const deleteOnClick = useCallback(async () => {
    try {
      setClearHistoryData(true);
      setIsDeleteChatLoading(true);
      cancel();
      const response = await clearChatAPI(sessionStorage.getItem('session_id') ?? '');
      setIsDeleteChatLoading(false);
      if (response.data.status === 'Success') {
        const date = new Date();
        setMessages([
          {
            datetime: `${date.toLocaleDateString()} ${date.toLocaleTimeString()}`,
            id: 2,
            modes: {
              'graph+vector+fulltext': {
                message:
                  ' Welcome to the Neo4j Knowledge Graph Chat. You can ask questions related to documents which have been completely processed.',
              },
            },
            user: 'chatbot',
            currentMode: 'graph+vector+fulltext',
          },
        ]);
        navigate('.', { replace: true, state: null });
      }
    } catch (error) {
      setIsDeleteChatLoading(false);
      console.log(error);
      setClearHistoryData(false);
    }
  }, []);

  const openChatBot = useCallback(() => setShowChatBot(true), []);

  return (
    <>
      {!isAuthenticated && !SKIP_AUTH && isFirstTimeUser ? (
        <SpotlightTour
          spotlights={spotlightsforunauthenticated}
          onAction={(target, action) => {
            if (target == 'connectbutton' && action == 'next') {
              if (!isLeftExpanded) {
                toggleLeftDrawer();
              }
            }
            if (target === 'visualizegraphbtn' && action === 'next' && !isRightExpanded) {
              toggleRightDrawer();
            }
            console.log(`Action ${action} was performed in spotlight ${target}`);
          }}
        />
      ) : (isAuthenticated || SKIP_AUTH) && isFirstTimeUser ? (
        <SpotlightTour
          spotlights={spotlights}
          onAction={(target, action) => {
            if (target == 'connectbutton' && action == 'next') {
              if (!isLeftExpanded) {
                toggleLeftDrawer();
              }
            }
            if (target === 'visualizegraphbtn' && action === 'next' && !isRightExpanded) {
              toggleRightDrawer();
            }
            console.log(`Action ${action} was performed in spotlight ${target}`);
          }}
        />
      ) : null}

      <Suspense fallback={<FallBackDialog />}>
        <ConnectionModal
          open={openConnection.openPopUp}
          setOpenConnection={setOpenConnection}
          setConnectionStatus={setConnectionStatus}
          isVectorIndexMatch={openConnection.vectorIndexMisMatch}
          chunksExistsWithoutEmbedding={openConnection.chunksExists}
          chunksExistsWithDifferentEmbedding={openConnection.chunksExistsWithDifferentDimension}
        />
      </Suspense>
      {isLargeDesktop ? (
        <div
          className={`layout-wrapper ${!isLeftExpanded ? 'drawerdropzoneclosed' : ''} ${
            !isRightExpanded ? 'drawerchatbotclosed' : ''
          } ${!isRightExpanded && !isLeftExpanded ? 'drawerclosed' : ''}`}
        >
          <SideNav
            toggles3Modal={toggleS3Modal}
            toggleGCSModal={toggleGCSModal}
            toggleGenericModal={toggleGenericModal}
            isExpanded={isLeftExpanded}
            position='left'
            toggleDrawer={toggleLeftDrawer}
          />
          {isLeftExpanded && (
            <DrawerDropzone
              shows3Modal={shows3Modal}
              showGCSModal={showGCSModal}
              showGenericModal={showGenericModal}
              toggleGCSModal={toggleGCSModal}
              toggleGenericModal={toggleGenericModal}
              toggleS3Modal={toggleS3Modal}
              isExpanded={isLeftExpanded}
            />
          )}
          <Content
            openChatBot={openChatBot}
            showChatBot={showChatBot}
            showEnhancementDialog={showEnhancementDialog}
            toggleEnhancementDialog={toggleEnhancementDialog}
            setOpenConnection={setOpenConnection}
            showDisconnectButton={showDisconnectButton}
            connectionStatus={connectionStatus}
          />
          {isRightExpanded && (
            <DrawerChatbot
              messages={messages}
              isExpanded={isRightExpanded}
              clearHistoryData={clearHistoryData}
              connectionStatus={connectionStatus}
            />
          )}
          <SideNav
            messages={messages}
            isExpanded={isRightExpanded}
            position='right'
            toggleDrawer={toggleRightDrawer}
            deleteOnClick={deleteOnClick}
            showDrawerChatbot={showDrawerChatbot}
            setShowDrawerChatbot={setShowDrawerChatbot}
            setIsRightExpanded={setIsRightExpanded}
            clearHistoryData={clearHistoryData}
            toggleGCSModal={toggleGCSModal}
            toggles3Modal={toggleS3Modal}
            toggleGenericModal={toggleGenericModal}
            setIsleftExpanded={setIsLeftExpanded}
          />
        </div>
      ) : (
        <>
          {APP_SOURCES.includes('gcs') && (
            <Suspense fallback={<FallBackDialog />}>
              <GCSModal openGCSModal={toggleGCSModal} open={showGCSModal} hideModal={toggleGCSModal} />
            </Suspense>
          )}
          {APP_SOURCES.includes('s3') && (
            <Suspense fallback={<FallBackDialog />}>
              <S3Modal hideModal={toggleS3Modal} open={shows3Modal} />
            </Suspense>
          )}

          <Suspense fallback={<FallBackDialog />}>
            <GenericModal
              isOnlyYoutube={isYoutubeOnly}
              isOnlyWikipedia={isWikipediaOnly}
              isOnlyWeb={isWebOnly}
              open={showGenericModal}
              closeHandler={toggleGenericModal}
            />
          </Suspense>
          <div className='layout-wrapper drawerclosed'>
            <SideNav
              toggles3Modal={toggleS3Modal}
              toggleGCSModal={toggleGCSModal}
              toggleGenericModal={toggleGenericModal}
              isExpanded={isLeftExpanded}
              position='left'
              toggleDrawer={toggleLeftDrawer}
            />

            <Content
              openChatBot={openChatBot}
              showChatBot={showChatBot}
              showEnhancementDialog={showEnhancementDialog}
              toggleEnhancementDialog={toggleEnhancementDialog}
              setOpenConnection={setOpenConnection}
              showDisconnectButton={showDisconnectButton}
              connectionStatus={connectionStatus}
            />
            {isRightExpanded && (
              <DrawerChatbot
                messages={messages}
                isExpanded={isRightExpanded}
                clearHistoryData={clearHistoryData}
                connectionStatus={connectionStatus}
              />
            )}
            <SideNav
              messages={messages}
              isExpanded={isRightExpanded}
              position='right'
              toggleDrawer={toggleRightDrawer}
              deleteOnClick={deleteOnClick}
              showDrawerChatbot={showDrawerChatbot}
              setShowDrawerChatbot={setShowDrawerChatbot}
              setIsRightExpanded={setIsRightExpanded}
              clearHistoryData={clearHistoryData}
              toggleGCSModal={toggleGCSModal}
              toggles3Modal={toggleS3Modal}
              toggleGenericModal={toggleGenericModal}
              setIsleftExpanded={setIsLeftExpanded}
            />
          </div>
        </>
      )}
    </>
  );
};

export default PageLayout;
