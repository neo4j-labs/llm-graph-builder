import asyncio
import base64
import gc
import hashlib
import json
import logging
import os
import re
import time
from datetime import datetime, timezone
from typing import List

import uvicorn
from dotenv import load_dotenv
from fastapi import Depends, FastAPI, File, Form, Request, Response, UploadFile
from fastapi.responses import JSONResponse
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi_health import health
from google.oauth2.credentials import Credentials
from langchain_neo4j import Neo4jGraph
from sse_starlette.sse import EventSourceResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from src.QA_integration import QA_RAG, clear_chat_history, get_chat_history
from src.api_response import create_api_response
from src.auth_middleware import BearerAuthMiddleware
from src.chunkid_entities import get_entities_from_chunkids
from src.communities import create_communities
from src.entities.source_extract_params import SourceScanExtractParams, get_source_scan_extract_params
from src.entities.source_extract_params import SourceScanExtractParams, get_source_scan_extract_params
from src.extraction.llm_factory import is_configured_model
from src.entities.user_credential import (
    Neo4jCredentials,
    get_neo4j_credentials,
    get_neo4j_credentials_from_session,
)
from src.graphDB_dataAccess import graphDBdataAccess
from src.graph_query import get_chunktext_results, get_graph_results, visualize_schema
from src.logger import CustomLogger, configure_neo4j_notification_logging
from src.main import (
    connection_check_and_get_vector_dimensions, create_source_node_graph_url_gcs, create_source_node_graph_url_s3,
    create_source_node_graph_url_youtube,create_source_node_graph_web_url,
    create_graph_database_connection, create_source_node_graph_url_wikipedia,
    extract_graph_from_file_Wikipedia, extract_graph_from_file_gcs,
    extract_graph_from_file_local_file, extract_graph_from_file_s3, extract_graph_from_file_youtube,
    extract_graph_from_web_page, failed_file_process, get_labels_and_relationtypes, get_source_list_from_graph,
    manually_cancelled_job, populate_graph_schema_from_text, set_status_retry, update_graph, upload_file
)
from src.neighbours import get_neighbour_nodes
from src.post_processing import create_entity_embedding, create_vector_fulltext_indexes, graph_schema_consolidation
from src.ragas_eval import get_additional_metrics, get_ragas_metrics
from src.security import InvalidNeo4jURI, ServerAccountNotAllowed, validate_startup_config
from src.session import clear_session_cookie, validate_session_config
from src.shared.common_fn import (
    change_user_embedding_model,
    formatted_time,
    get_remaining_token_limits,
    get_user_embedding_model,
    get_value_from_env,
    track_token_usage,
)
from src.shared.llm_graph_builder_exception import LLMGraphBuilderException
from Secweb.XContentTypeOptions import XContentTypeOptions
from Secweb.XFrameOptions import XFrame

load_dotenv(override=True)
# With ENV=PROD, refuse to start if CORS is '*' or auth is off (raises RuntimeError).
validate_startup_config()
# Session-cookie key (PROD: SESSION_SECRET required; DEV: local key file).
validate_session_config()

logger = CustomLogger()
configure_neo4j_notification_logging()
CHUNK_DIR = os.path.join(os.path.dirname(__file__), "chunks")
MERGED_DIR = os.path.join(os.path.dirname(__file__), "merged_files")
MAX_SCHEMA_INPUT_CHARS = 20000
MAX_METRIC_TEXT_CHARS = 20000
ALLOWED_FRONTEND_ORIGINS = [
    o.strip() for o in get_value_from_env("ALLOWED_FRONTEND_ORIGINS", "", str).split(",") if o.strip()
]


def _owner_merged_dir(credentials: Neo4jCredentials) -> str:
    owner_key = (credentials.email or "").strip().lower() or f"{credentials.uri or ''}:{credentials.userName or ''}"
    return os.path.join(MERGED_DIR, hashlib.sha256(owner_key.encode("utf-8")).hexdigest())

def sanitize_filename(filename: str) -> str:
    """Sanitize a filename to prevent directory traversal."""
    filename = os.path.basename(filename)
    filename = os.path.normpath(filename)
    filename = filename.replace("\x00", "").strip()           # drop null bytes
    if not filename or filename in (".", "..") or "/" in filename or "\\" in filename:
        raise ValueError("Invalid file name")
    return filename


def validate_safe_filename(filename: str) -> str:
    """Reject empty names, null bytes, path separators, and traversal segments without stripping."""
    cleaned = (filename or "").strip()
    if not cleaned or "\x00" in cleaned or cleaned in (".", "..") or "/" in cleaned or "\\" in cleaned:
        raise ValueError("Invalid file name")
    return cleaned


def sanitize_upload_id(upload_id: str) -> str:
    """Validate the per-upload-attempt id used to namespace chunk staging directories."""
    if not upload_id or not re.fullmatch(r"[A-Za-z0-9-]{1,100}", upload_id):
        raise ValueError("Invalid upload id")
    return upload_id


def validate_file_path(directory: str, filename: str) -> str:
    """Validate that the file path is within the given directory using path-aware containment."""
    abs_directory = os.path.realpath(directory)
    abs_file_path = os.path.realpath(os.path.join(abs_directory, filename))
    if os.path.commonpath([abs_directory, abs_file_path]) != abs_directory or abs_file_path == abs_directory:
        raise ValueError("Invalid file path")
    return abs_file_path


def healthy_condition() -> dict:
    """Return a healthy status for health check."""
    return {"healthy": True}


def healthy() -> bool:
    """Return True for health check."""
    return True


class CustomGZipMiddleware:
    """Custom GZip middleware to compress responses for specific paths."""

    def __init__(self, app: ASGIApp, paths: List[str], minimum_size: int = 1000, compresslevel: int = 5):
        self.app = app
        self.paths = paths
        self.minimum_size = minimum_size
        self.compresslevel = compresslevel

    async def __call__(self, scope: Scope, receive: Receive, send: Send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        path = scope["path"]
        should_compress = any(path.startswith(gzip_path) for gzip_path in self.paths)
        if not should_compress:
            return await self.app(scope, receive, send)
        gzip_middleware = GZipMiddleware(
            app=self.app,
            minimum_size=self.minimum_size,
            compresslevel=self.compresslevel
        )
        await gzip_middleware(scope, receive, send)


app = FastAPI()
app.add_middleware(XContentTypeOptions)
app.add_middleware(XFrame, Option={'X-Frame-Options': 'DENY'})
app.add_middleware(
    CustomGZipMiddleware,
    minimum_size=1000,
    compresslevel=5,
    paths=[
        "/sources_list", "/url/scan", "/extract", "/chat_bot", "/chunk_entities", "/get_neighbours", "/graph_query",
        "/schema", "/populate_graph_schema", "/get_unconnected_nodes_list", "/get_duplicate_nodes", "/fetch_chunktext",
        "/schema_visualization"
    ]
)
# Added before CORSMiddleware so CORS wraps it and 401 responses carry CORS headers
app.add_middleware(BearerAuthMiddleware)
# The browser sends the session cookie (credentials) cross-origin. With credentials a
# literal "Access-Control-Allow-Origin: *" is rejected by browsers, so in DEV "*" echoes the
# caller's origin instead. ENV=PROD refuses "*" at startup.
_ANY_ORIGIN = "*" in [o.strip() for o in ALLOWED_FRONTEND_ORIGINS]
app.add_middleware(
    CORSMiddleware,
    allow_origins=[] if _ANY_ORIGIN else [o.strip() for o in ALLOWED_FRONTEND_ORIGINS],
    allow_origin_regex=".*" if _ANY_ORIGIN else None,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
app.add_api_route("/health", health([healthy_condition, healthy]))


@app.exception_handler(InvalidNeo4jURI)
async def invalid_neo4j_uri_handler(request: Request, exc: InvalidNeo4jURI):
    """A rejected Neo4j URI returns the usual "Failed" envelope so the UI shows the reason."""
    return JSONResponse(status_code=200, content=create_api_response(
        "Failed", message="Neo4j connection not allowed", error=str(exc)))


@app.exception_handler(ServerAccountNotAllowed)
async def server_account_not_allowed_handler(request: Request, exc: ServerAccountNotAllowed):
    """Return the usual {"status": "Failed", ...} envelope so the UI shows the reason."""
    logging.warning("Refused password-less Neo4j connection to a host other than NEO4J_URI")
    return JSONResponse(status_code=200, content=create_api_response(
        "Failed", message="Neo4j connection not allowed", error=str(exc)))


@app.post("/clear_session")
async def clear_session(response: Response):
    """Forget the encrypted Neo4j session cookie (called on disconnect)."""
    clear_session_cookie(response)
    return create_api_response("Success", message="Session cleared")


@app.get("/verify_auth")
async def verify_auth(request: Request):
    """Lightweight auth pre-flight: BearerAuthMiddleware validates the token before this
    handler runs, so reaching it means the caller is authenticated (or auth is disabled)."""
    email = getattr(request.state, "token_email", None)
    return create_api_response("Success", message="Token verified", data={"email": email})


@app.post("/url/scan")
async def create_source_knowledge_graph_url(
    credentials: Neo4jCredentials = Depends(get_neo4j_credentials),
    params: SourceScanExtractParams = Depends(get_source_scan_extract_params)
):
    """Create a source node in the knowledge graph from a given URL or bucket."""
    try:
        start = time.time()
        source = params.source_url if params.source_url is not None else params.wiki_query
        graph = create_graph_database_connection(credentials)
        if params.source_type == 's3 bucket' and params.aws_access_key_id and params.aws_secret_access_key:
            lst_file_name, success_count, failed_count = await asyncio.to_thread(create_source_node_graph_url_s3, graph, params)
        elif params.source_type == 'gcs bucket':
            lst_file_name, success_count, failed_count = create_source_node_graph_url_gcs(
                graph, params, Credentials(params.access_token)
            )
        elif params.source_type == 'web-url':
            lst_file_name, success_count, failed_count = await asyncio.to_thread(
                create_source_node_graph_web_url, graph, params)
        elif params.source_type == 'youtube':
            lst_file_name, success_count, failed_count = await asyncio.to_thread(
                create_source_node_graph_url_youtube, graph, params)
        elif params.source_type == 'Wikipedia':
            lst_file_name, success_count, failed_count = await asyncio.to_thread(
                create_source_node_graph_url_wikipedia, graph, params)
        else:
            return create_api_response('Failed', message='source_type is other than accepted source')

        message = f"Source Node created successfully for source type: {params.source_type} and source: {source}"
        end = time.time()
        elapsed_time = end - start
        json_obj = {
            'api_name': 'url_scan',
            'db_url': credentials.uri,
            'url_scanned_file': lst_file_name,
            'source_url': params.source_url,
            'wiki_query': params.wiki_query,
            'logging_time': formatted_time(datetime.now(timezone.utc)),
            'elapsed_api_time': f'{elapsed_time:.2f}',
            'userName': credentials.userName,
            'database': credentials.database,
            'model': params.model,
            'gcs_bucket_name': params.gcs_bucket_name,
            'gcs_bucket_folder': params.gcs_bucket_folder,
            'source_type': params.source_type,
            'gcs_project_id': params.gcs_project_id,
            'email': credentials.email
        }
        logger.log_struct(json_obj, "INFO")
        result = {'elapsed_api_time': f'{elapsed_time:.2f}'}
        return create_api_response("Success", message=message, success_count=success_count, failed_count=failed_count, file_name=lst_file_name, data=result)
    except LLMGraphBuilderException as e:
        error_details = str(e)
        message = f"Unable to create source node for source type: {params.source_type} and source: {source} due to {error_details[:100]}"
        # Set the status "Success" becuase we are treating these error already handled by application as like custom errors.
        json_obj = {'error_message':message, 'error': error_details, 'status':'Success','db_url':credentials.uri, 'userName':credentials.userName, 'database':credentials.database,'success_count':1, 'source_type': params.source_type, 'source_url':params.source_url, 'wiki_query':params.wiki_query, 'logging_time': formatted_time(datetime.now(timezone.utc)),'email':credentials.email}
        logger.log_struct(json_obj, "INFO")
        logging.exception(f'File Failed in upload: {error_details}')
        return create_api_response('Failed',message=message,error=error_details,file_source=params.source_type)
    except Exception as e:
        error_details = str(e)
        message = f"Unable to create source node for source type: {params.source_type} and source: {source} due to {error_details[:100]}"
        json_obj = {'error_message':message, 'error': error_details, 'status':'Failed','db_url':credentials.uri, 'userName':credentials.userName, 'database':credentials.database,'failed_count':1, 'source_type': params.source_type, 'source_url':params.source_url, 'wiki_query':params.wiki_query, 'logging_time': formatted_time(datetime.now(timezone.utc)),'email':credentials.email}
        logger.log_struct(json_obj, "ERROR")
        logging.exception(f'Exception Stack trace upload: {error_details}')
        return create_api_response('Failed',message=message,error=error_details,file_source=params.source_type)
    finally:
        gc.collect()

@app.post("/extract")
async def extract_knowledge_graph_from_file(
    credentials: Neo4jCredentials = Depends(get_neo4j_credentials),
    params: SourceScanExtractParams = Depends(get_source_scan_extract_params)
):
    """Extract a knowledge graph from a file or URL source."""
    missing = [name for name in ("token_chunk_size", "chunk_overlap", "chunks_to_combine",
                                 "embedding_provider", "embedding_model") if getattr(params, name) in (None, "")]
    if missing:
        return create_api_response('Failed', message='Invalid request', error=f"Missing required fields: {', '.join(missing)}")
    if not is_configured_model(params.model):
        return create_api_response('Failed', message='Invalid request', error='Unsupported model')
    try:
        start_time = time.time()
        graph = create_graph_database_connection(credentials)
        graphDb_data_Access = graphDBdataAccess(graph)

        if params.source_type == 'local file':
            file_name = sanitize_filename(params.file_name)
            params.file_name = file_name
            merged_file_path = validate_file_path(_owner_merged_dir(credentials), file_name)
        
        auth_required = get_value_from_env("AUTHENTICATION_REQUIRED", True, bool)
        if auth_required:
            if not getattr(credentials, "email", None) or not getattr(credentials, "uri", None):
                error_message = "Authentication required: Your session is missing required credentials. Please log in again to continue."
                raise LLMGraphBuilderException(error_message)
            
        if params.source_type == 'local file':
            uri_latency, result = await extract_graph_from_file_local_file(credentials, params, merged_file_path)
        elif params.source_type == 's3 bucket' and params.source_url:
            uri_latency, result = await extract_graph_from_file_s3(credentials, params)
        elif params.source_type == 'web-url':
            uri_latency, result = await extract_graph_from_web_page(credentials, params)
        elif params.source_type == 'youtube' and params.source_url:
            uri_latency, result = await extract_graph_from_file_youtube(credentials, params)
        elif params.source_type == 'Wikipedia' and params.wiki_query:
            uri_latency, result = await extract_graph_from_file_Wikipedia(credentials, params)
        elif params.source_type == 'gcs bucket' and params.gcs_bucket_name:
            uri_latency, result = await extract_graph_from_file_gcs(credentials, params)
        else:
            return create_api_response('Failed', message='source_type is other than accepted source')
        extract_api_time = time.time() - start_time
        json_obj = result.copy()
        if result is not None:
            logging.info("Going for counting nodes and relationships in extract")
            count_node_time = time.time()
            graph = create_graph_database_connection(credentials)   
            graphDb_data_Access = graphDBdataAccess(graph)
            count_response = graphDb_data_Access.update_node_relationship_count(params.file_name)
            logging.info("Nodes and Relationship Counts updated")
            if count_response :
                result['chunkNodeCount'] = count_response[params.file_name].get('chunkNodeCount',"0")
                result['chunkRelCount'] =  count_response[params.file_name].get('chunkRelCount',"0")
                result['entityNodeCount']=  count_response[params.file_name].get('entityNodeCount',"0")
                result['entityEntityRelCount']=  count_response[params.file_name].get('entityEntityRelCount',"0")
                result['communityNodeCount']=  count_response[params.file_name].get('communityNodeCount',"0")
                result['communityRelCount']= count_response[params.file_name].get('communityRelCount',"0")
                result['nodeCount'] = count_response[params.file_name].get('nodeCount',"0")
                result['relationshipCount']  = count_response[params.file_name].get('relationshipCount',"0")
                logging.info(f"counting completed in {(time.time()-count_node_time):.2f}")

            json_obj['db_url'] = credentials.uri
            json_obj['api_name'] = 'extract'
            json_obj['source_url'] = params.source_url
            json_obj['wiki_query'] = params.wiki_query
            json_obj['source_type'] = params.source_type
            json_obj['logging_time'] = formatted_time(datetime.now(timezone.utc))
            json_obj['elapsed_api_time'] = f'{extract_api_time:.2f}'
            json_obj['userName'] = credentials.userName
            json_obj['database'] = credentials.database
            json_obj['email'] = credentials.email
            json_obj['model'] = params.model
        logger.log_struct(json_obj, "INFO")
        result.update(uri_latency)
        logging.info(f"extraction completed in {extract_api_time:.2f} seconds for file name {params.file_name}")
        return create_api_response('Success', data=result, file_source= params.source_type)
    except LLMGraphBuilderException as e:
        error_details = str(e)
        error_message = f"Failed To Process File:{params.file_name} or LLM Unable To Parse Content due to {error_details[:100]}"
        graph = create_graph_database_connection(credentials)   
        graphDb_data_Access = graphDBdataAccess(graph)
        graphDb_data_Access.update_exception_db(params.file_name,error_message, params.retry_condition)
        if params.source_type == 'local file':
            failed_file_process(credentials.uri,params.file_name, merged_file_path)
        node_detail = graphDb_data_Access.get_current_status_document_node(params.file_name)
        # Set the status "Completed" in logging becuase we are treating these error already handled by application as like custom errors.
        json_obj = {'api_name':'extract','message':error_message,'file_created_at':formatted_time(node_detail[0]['created_time']),'error_message':error_message, 'filename': params.file_name,'status':'Completed',
                    'db_url':credentials.uri,'model': params.model, 'userName':credentials.userName, 'database':credentials.database,'failed_count':1, 'source_type': params.source_type, 'source_url':params.source_url, 'wiki_query':params.wiki_query, 'logging_time': formatted_time(datetime.now(timezone.utc)),'email':credentials.email}
        if "Token usage limit exceeded" in error_message:
            logger.log_struct(json_obj, "WARNING")
        else:
            json_obj['error_details'] = error_details
            logger.log_struct(json_obj, "ERROR")
        error_details = str(e)
        logging.exception(f'File Failed in extraction: {error_details}')
        return create_api_response("Failed", message = error_message, error=error_details, file_name=params.file_name)
    except Exception as e:
        error_details = str(e)
        message=f"Failed To Process File:{params.file_name} or LLM Unable To Parse Content due to {error_details[:100]}"
        graph = create_graph_database_connection(credentials)   
        graphDb_data_Access = graphDBdataAccess(graph)
        graphDb_data_Access.update_exception_db(params.file_name,message, params.retry_condition)
        if params.source_type == 'local file':
            failed_file_process(credentials.uri,params.file_name, merged_file_path)
        node_detail = graphDb_data_Access.get_current_status_document_node(params.file_name)

        json_obj = {'api_name':'extract','message':message,'error':error_details,'file_created_at':formatted_time(node_detail[0]['created_time']),'error_message':message, 'filename': params.file_name,'status':'Failed',
                    'db_url':credentials.uri,'model': params.model, 'userName':credentials.userName, 'database':credentials.database,'failed_count':1, 'source_type': params.source_type, 'source_url':params.source_url, 'wiki_query':params.wiki_query, 'logging_time': formatted_time(datetime.now(timezone.utc)),'email':credentials.email}
        logger.log_struct(json_obj, "ERROR")
        logging.exception(f'File Failed in extraction: {error_details}')
        return create_api_response('Failed', message=message, error=error_details, file_name = params.file_name)
    finally:
        gc.collect()
            
@app.post("/sources_list")
async def get_source_list(credentials: Neo4jCredentials = Depends(get_neo4j_credentials)):
    """Get the list of sources already present in the database."""
    try:
        start = time.time()
        result = await asyncio.to_thread(get_source_list_from_graph,credentials)
        end = time.time()
        elapsed_time = end - start
        json_obj = {'api_name':'sources_list','db_url':credentials.uri, 'userName':credentials.userName, 'database':credentials.database, 'logging_time': formatted_time(datetime.now(timezone.utc)), 'elapsed_api_time':f'{elapsed_time:.2f}','email':credentials.email}
        logger.log_struct(json_obj, "INFO")
        return create_api_response("Success",data=result, message=f"Total elapsed API time {elapsed_time:.2f}")
    except Exception as e:
        job_status = "Failed"
        message="Unable to fetch source list"
        logging.exception(message)
        return create_api_response(job_status, message=message, error="Internal server error")

@app.post("/post_processing")
async def post_processing(credentials: Neo4jCredentials = Depends(get_neo4j_credentials), tasks=Form(None), embedding_provider=Form(None), embedding_model=Form(None)):
    """Run post-processing tasks on the graph database."""
    try:
        graph = create_graph_database_connection(credentials)
        auth_required = get_value_from_env("AUTHENTICATION_REQUIRED", True, bool)
        if auth_required:
            if not getattr(credentials, "email", None) or not getattr(credentials, "uri", None):
                error_message = "Authentication required: Your session is missing required credentials. Please log in again to continue."
                raise Exception(error_message)
        tasks = set(map(str.strip, json.loads(tasks)))
        api_name = 'post_processing'
        count_response = []
        start = time.time()
        if "materialize_text_chunk_similarities" in tasks:
            await asyncio.to_thread(update_graph, graph, embedding_provider, embedding_model)
            api_name = 'post_processing/update_similarity_graph'
            logging.info('Updated KNN Graph')

        if "enable_hybrid_search_and_fulltext_search_in_bloom" in tasks:
            await asyncio.to_thread(create_vector_fulltext_indexes, credentials, embedding_provider, embedding_model)
            api_name = 'post_processing/enable_hybrid_search_and_fulltext_search_in_bloom'
            logging.info('Full Text index created')

        if get_value_from_env("ENTITY_EMBEDDING","False","bool") and "materialize_entity_similarities" in tasks:
            await asyncio.to_thread(create_entity_embedding, graph, embedding_provider, embedding_model)
            api_name = 'post_processing/create_entity_embedding'
            logging.info('Entity Embeddings created')

        if "graph_schema_consolidation" in tasks :
            await asyncio.to_thread(graph_schema_consolidation, graph)
            api_name = 'post_processing/graph_schema_consolidation'
            logging.info('Updated nodes and relationship labels')
            
        if "enable_communities" in tasks:
            api_name = 'create_communities'
            await asyncio.to_thread(create_communities, credentials.uri, credentials.userName, credentials.password, credentials.database, email=credentials.email, embedding_provider=embedding_provider, embedding_model=embedding_model)
            logging.info('created communities') 

        graphDb_data_Access = graphDBdataAccess(graph)
        document_name = ""
        count_response = graphDb_data_Access.update_node_relationship_count(document_name)
        if count_response:
            count_response = [{"filename": filename, **counts} for filename, counts in count_response.items()]
            logging.info('Updated source node with community related counts')
        
        end = time.time()
        elapsed_time = end - start
        for task in tasks:
            api_name = "post_processing/" + task
            json_obj = {
                'api_name': api_name,
                'db_url': credentials.uri,
                'userName': credentials.userName,
                'database': credentials.database,
                'logging_time': formatted_time(datetime.now(timezone.utc)),
                'elapsed_api_time': f'{elapsed_time:.2f}',
                'email': credentials.email
            }
            logger.log_struct(json_obj)
        return create_api_response('Success', data=count_response, message='All tasks completed successfully')
    
    except Exception as e:
        job_status = "Failed"
        message = "Unable to complete post processing tasks"
        logging.exception(message)
        return create_api_response(job_status, message=message, error="Internal server error")
    
    finally:
        gc.collect()
                
@app.post("/chat_bot")
async def chat_bot(
    credentials: Neo4jCredentials = Depends(get_neo4j_credentials),
    model=Form(None),
    question=Form(None),
    document_names=Form(None),
    session_id=Form(None),
    mode=Form(None),
    embedding_provider=Form(None),
    embedding_model=Form(None)
):
    """Run QA chat bot on the graph database."""
    logging.info(f"QA_RAG called at {datetime.now()}")
    qa_rag_start_time = time.time()
    try:
        if get_value_from_env("LIMIT_TOKEN_USAGE_PER_USER", "False", bool):
            track_token_usage(email=credentials.email, uri=credentials.uri, usage=0, operation_type="precheck")
        if mode == "graph":
            if not credentials.uri or not credentials.userName or not credentials.password:
                raise ValueError("Neo4j uri, userName and password are required")
            graph = Neo4jGraph(url=credentials.uri, username=credentials.userName, password=credentials.password, database=credentials.database, sanitize=True, refresh_schema=True)
        else:
            graph = create_graph_database_connection(credentials)
        
        result = await asyncio.to_thread(QA_RAG, graph=graph, model=model, question=question, document_names=document_names, mode=mode, email=credentials.email, uri=credentials.uri, embedding_provider=embedding_provider, embedding_model=embedding_model)

        total_call_time = time.time() - qa_rag_start_time
        logging.info(f"Total Response time is  {total_call_time:.2f} seconds")
        result["info"]["response_time"] = round(total_call_time, 2)
        
        json_obj = {'api_name':'chat_bot','db_url':credentials.uri, 'userName':credentials.userName, 'database':credentials.database, 'document_names':document_names,
                             'session_id':session_id, 'mode':mode, 'logging_time': formatted_time(datetime.now(timezone.utc)), 'elapsed_api_time':f'{total_call_time:.2f}','email':credentials.email}
        logger.log_struct(json_obj, "INFO")
        
        return create_api_response('Success',data=result)
    except Exception as e:
        error_details = str(e)
        job_status = "Failed"
        message=f"Unable to get chat response due to {error_details[:100]}"
        logging.exception(f"{message}: {error_details}")
        return create_api_response(job_status,message=message, error=error_details, data=mode)
    finally:
        gc.collect()

@app.post("/chunk_entities")
async def chunk_entities(
    credentials: Neo4jCredentials = Depends(get_neo4j_credentials),
    nodedetails=Form(None),
    entities=Form(),
    mode=Form()
):
    """Extract entities from chunk IDs."""
    try:
        start = time.time()
        result = await asyncio.to_thread(get_entities_from_chunkids,credentials, nodedetails, entities, mode)
        end = time.time()
        elapsed_time = end - start
        json_obj = {'api_name':'chunk_entities','db_url':credentials.uri, 'userName':credentials.userName, 'database':credentials.database, 'nodedetails':nodedetails,'entities':entities,
                            'mode':mode, 'logging_time': formatted_time(datetime.now(timezone.utc)), 'elapsed_api_time':f'{elapsed_time:.2f}','email':credentials.email}
        logger.log_struct(json_obj, "INFO")
        return create_api_response('Success',data=result,message=f"Total elapsed API time {elapsed_time:.2f}")
    except Exception as e:
        job_status = "Failed"
        message="Unable to extract entities from chunk ids"
        logging.exception(message)
        return create_api_response(job_status, message=message, error="Internal server error")
    finally:
        gc.collect()

@app.post("/get_neighbours")
async def get_neighbours(
    credentials: Neo4jCredentials = Depends(get_neo4j_credentials),
    elementId=Form(None)
):
    """Get neighbour nodes for a given element ID."""
    try:
        start = time.time()
        result = await asyncio.to_thread(get_neighbour_nodes, credentials, element_id=elementId)
        end = time.time()
        elapsed_time = end - start
        json_obj = {'api_name':'get_neighbours', 'userName':credentials.userName, 'database':credentials.database,'db_url':credentials.uri, 'logging_time': formatted_time(datetime.now(timezone.utc)), 'elapsed_api_time':f'{elapsed_time:.2f}','email':credentials.email}
        logger.log_struct(json_obj, "INFO")
        return create_api_response('Success',data=result,message=f"Total elapsed API time {elapsed_time:.2f}")
    except Exception as e:
        job_status = "Failed"
        message="Unable to extract neighbour nodes for given element ID"
        logging.exception(message)
        return create_api_response(job_status, message=message, error="Internal server error")
    finally:
        gc.collect()

@app.post("/graph_query")
async def graph_query(
    credentials: Neo4jCredentials = Depends(get_neo4j_credentials),
    document_names: str = Form(None)
):
    """Query the graph for results based on document names."""
    try:
        start = time.time()
        result = await asyncio.to_thread(
            get_graph_results,
            credentials,
            document_names=document_names
        )
        end = time.time()
        elapsed_time = end - start
        json_obj = {'api_name':'graph_query','db_url':credentials.uri, 'userName':credentials.userName, 'database':credentials.database, 'document_names':document_names, 'logging_time': formatted_time(datetime.now(timezone.utc)), 'elapsed_api_time':f'{elapsed_time:.2f}','email':credentials.email}
        logger.log_struct(json_obj, "INFO")
        return create_api_response('Success', data=result,message=f"Total elapsed API time {elapsed_time:.2f}")
    except Exception as e:
        job_status = "Failed"
        message = "Unable to get graph query response"
        logging.exception(message)
        return create_api_response(job_status, message=message, error="Internal server error")
    finally:
        gc.collect()
    

@app.post("/chat_history")
async def chat_history(
    credentials: Neo4jCredentials = Depends(get_neo4j_credentials)
):
    """Get the persisted chat history for the requesting user."""
    try:
        start = time.time()
        graph = create_graph_database_connection(credentials)
        result = await asyncio.to_thread(get_chat_history, graph=graph, email=credentials.email, uri=credentials.uri)
        end = time.time()
        elapsed_time = end - start
        json_obj = {'api_name':'chat_history', 'db_url':credentials.uri, 'userName':credentials.userName, 'database':credentials.database, 'logging_time': formatted_time(datetime.now(timezone.utc)), 'elapsed_api_time':f'{elapsed_time:.2f}','email':credentials.email}
        logger.log_struct(json_obj, "INFO")
        return create_api_response('Success', data=result)
    except Exception as e:
        job_status = "Failed"
        message="Unable to fetch chat history"
        logging.exception('Exception in chat history')
        return create_api_response(job_status, message=message, error="Internal server error")
    finally:
        gc.collect()

@app.post("/clear_chat_bot")
async def clear_chat_bot(
    credentials: Neo4jCredentials = Depends(get_neo4j_credentials),
    session_id=Form(None)
):
    """Clear chat history for a given session."""
    try:
        start = time.time()
        graph = create_graph_database_connection(credentials)
        result = await asyncio.to_thread(clear_chat_history, graph=graph, email=credentials.email, uri=credentials.uri)
        end = time.time()
        elapsed_time = end - start
        json_obj = {'api_name':'clear_chat_bot', 'db_url':credentials.uri, 'userName':credentials.userName, 'database':credentials.database, 'logging_time': formatted_time(datetime.now(timezone.utc)), 'elapsed_api_time':f'{elapsed_time:.2f}','email':credentials.email}
        logger.log_struct(json_obj, "INFO")
        return create_api_response('Success',data=result)
    except Exception as e:
        job_status = "Failed"
        message="Unable to clear chat History"
        logging.exception('Exception in chat bot')
        return create_api_response(job_status, message=message, error="Internal server error")
    finally:
        gc.collect()
            
@app.post("/connect")
async def connect(credentials: Neo4jCredentials = Depends(get_neo4j_credentials),
                  embedding_provider=Form(None), embedding_model=Form(None)):
    """Connect to the Neo4j database and check vector dimensions."""
    try:
        start = time.time()
        graph = create_graph_database_connection(credentials)
        auth_required = get_value_from_env("AUTHENTICATION_REQUIRED", True, bool)
        if auth_required:
            if not getattr(credentials, "email", None) or not getattr(credentials, "uri", None):
                error_message = "Authentication required: Your session is missing required credentials. Please log in to the application."
                raise Exception(error_message)
        
        # Credentials are automatically cached in get_neo4j_credentials dependency
        
        result = await asyncio.to_thread(connection_check_and_get_vector_dimensions, graph, credentials.database, credentials.email, credentials.uri)
        gcs_cache = get_value_from_env("GCS_FILE_CACHE","False","bool")
        end = time.time()
        elapsed_time = end - start
        json_obj = {'api_name':'connect','db_url':credentials.uri, 'userName':credentials.userName, 'database':credentials.database, 'count':1, 'logging_time': formatted_time(datetime.now(timezone.utc)), 'elapsed_api_time':f'{elapsed_time:.2f}','email':credentials.email}
        logger.log_struct(json_obj, "INFO")
        result['elapsed_api_time'] = f'{elapsed_time:.2f}'
        result['gcs_file_cache'] = gcs_cache
        return create_api_response('Success',data=result)
    except Exception as e:
        error_details = str(e)
        job_status = "Failed"
        message=f"Connection failed to connect Neo4j database due to {error_details[:100]}"
        logging.exception(f'Failed to connect Neo4j database: {error_details}')
        return create_api_response(job_status, message=message, error=error_details)

@app.post("/upload")
async def upload_large_file_into_chunks(
    file: UploadFile = File(...),
    chunkNumber=Form(None),
    totalChunks=Form(None),
    originalname=Form(None),
    model=Form(None),
    uploadId=Form(None),
    credentials: Neo4jCredentials = Depends(get_neo4j_credentials)
):
    """Upload a large file in chunks and create a source node."""
    try:
        start = time.time()
        originalname = sanitize_filename(originalname)
        upload_id = sanitize_upload_id(uploadId)
        graph = create_graph_database_connection(credentials)
        result = await asyncio.to_thread(upload_file, graph, model, file, chunkNumber, totalChunks, originalname, credentials.uri, CHUNK_DIR, _owner_merged_dir(credentials), upload_id)
        end = time.time()
        elapsed_time = end - start
        if int(chunkNumber) == int(totalChunks):
            json_obj = {'api_name':'upload','db_url':credentials.uri,'userName':credentials.userName, 'database':credentials.database, 'chunkNumber':chunkNumber,'totalChunks':totalChunks,
                                'filename':originalname,'model':model, 'logging_time': formatted_time(datetime.now(timezone.utc)), 'elapsed_api_time':f'{elapsed_time:.2f}','email':credentials.email}
            logger.log_struct(json_obj, "INFO")
        if int(chunkNumber) == int(totalChunks):
            return create_api_response('Success',data=result, message='Source Node Created Successfully')
        else:
            return create_api_response('Success', message=result)
    except Exception as e:
        message="Unable to upload file in chunks"
        graph = create_graph_database_connection(credentials)   
        graphDb_data_Access = graphDBdataAccess(graph)
        graphDb_data_Access.update_exception_db(originalname, message)
        logging.info(message)
        return create_api_response('Failed', message=message, error="Internal server error", file_name=originalname)
    finally:
        gc.collect()
            
@app.post("/schema")
async def get_structured_schema(credentials: Neo4jCredentials = Depends(get_neo4j_credentials)):
    """Get the structured schema (labels and relation types) from Neo4j."""
    try:
        start = time.time()
        result = await asyncio.to_thread(get_labels_and_relationtypes, credentials)
        end = time.time()
        elapsed_time = end - start
        logging.info(f'Schema result from DB: {result}')
        json_obj = {'api_name':'schema','db_url':credentials.uri, 'userName':credentials.userName, 'database':credentials.database, 'logging_time': formatted_time(datetime.now(timezone.utc)), 'elapsed_api_time':f'{elapsed_time:.2f}','email':credentials.email}
        logger.log_struct(json_obj, "INFO")
        return create_api_response('Success', data=result,message=f"Total elapsed API time {elapsed_time:.2f}")
    except Exception as e:
        message="Unable to get the labels and relationtypes from neo4j database"
        logging.info(message)
        logging.exception('Exception occurred while getting schema')
        return create_api_response("Failed", message=message, error="Internal server error")
    finally:
        gc.collect()
            
@app.get("/update_extract_status/{file_name}")
async def update_extract_status(
    request: Request,
    file_name: str,
    credentials: Neo4jCredentials = Depends(get_neo4j_credentials_from_session)
):
    """Stream updates on extract status for a given file name."""
    try:
        file_name = validate_safe_filename(file_name)
    except ValueError:
        return JSONResponse(status_code=400, content=create_api_response("Failed", message="Invalid file name", error="Invalid file name"))
    async def generate():
        status = ''
        
        graph = create_graph_database_connection(credentials)
        graphDb_data_Access = graphDBdataAccess(graph)
        while True:
            try:
                if await request.is_disconnected():
                    logging.info(" SSE Client disconnected")
                    break
                # get the current status of document node
                
                else:
                    result = graphDb_data_Access.get_current_status_document_node(file_name)
                    if len(result) > 0:
                        status = json.dumps({'fileName':file_name, 
                        'status':result[0]['Status'],
                        'processingTime':result[0]['processingTime'],
                        'nodeCount':result[0]['nodeCount'],
                        'relationshipCount':result[0]['relationshipCount'],
                        'model':result[0]['model'],
                        'total_chunks':result[0]['total_chunks'],
                        'fileSize':result[0]['fileSize'],
                        'processed_chunk':result[0]['processed_chunk'],
                        'fileSource':result[0]['fileSource'],
                        'chunkNodeCount' : result[0]['chunkNodeCount'],
                        'chunkRelCount' : result[0]['chunkRelCount'],
                        'entityNodeCount' : result[0]['entityNodeCount'],
                        'entityEntityRelCount' : result[0]['entityEntityRelCount'],
                        'communityNodeCount' : result[0]['communityNodeCount'],
                        'communityRelCount' : result[0]['communityRelCount'],
                        'token_usage' : result[0]['token_usage'],
                        'embedding_model' : result[0]['embedding_model']
                        })
                    yield status
            except asyncio.CancelledError:
                logging.info("SSE Connection cancelled")
    
    return EventSourceResponse(generate(),ping=60)

@app.post("/delete_document_and_entities")
async def delete_document_and_entities(
    credentials: Neo4jCredentials = Depends(get_neo4j_credentials),
    filenames=Form(),
    source_types=Form(),
    deleteEntities=Form()
):
    """Delete documents and their entities from the graph database."""
    try:
        start = time.time()
        filename_list = [f.strip() for f in json.loads(filenames)]
        source_types_list = [s.strip() for s in json.loads(source_types)]
        owner_dir = _owner_merged_dir(credentials)
        for fn, st in zip(filename_list, source_types_list):
            if st == "local file":
                safe_fn = validate_safe_filename(fn)
                validate_file_path(owner_dir, safe_fn)
        graph = create_graph_database_connection(credentials)
        graphDb_data_Access = graphDBdataAccess(graph)
        files_list_size = await asyncio.to_thread(graphDb_data_Access.delete_file_from_graph, filenames, source_types, deleteEntities, owner_dir, credentials.uri)
        message = f"Deleted {files_list_size} documents with entities from database"
        end = time.time()
        elapsed_time = end - start
        json_obj = {'api_name':'delete_document_and_entities','db_url':credentials.uri, 'userName':credentials.userName, 'database':credentials.database, 'filenames':filenames,'deleteEntities':deleteEntities,
                            'source_types':source_types, 'logging_time': formatted_time(datetime.now(timezone.utc)), 'elapsed_api_time':f'{elapsed_time:.2f}','email':credentials.email}
        logger.log_struct(json_obj, "INFO")
        return create_api_response('Success',message=message)
    except Exception as e:
        job_status = "Failed"
        message=f"Unable to delete document {filenames}"
        logging.exception(message)
        return create_api_response(job_status, message=message, error="Internal server error")
    finally:
        gc.collect()

@app.get('/document_status/{file_name}')
async def get_document_status(
    file_name: str,
    credentials: Neo4jCredentials = Depends(get_neo4j_credentials_from_session)
):
    """Get the status of a document in the graph database."""
    try:
        file_name = validate_safe_filename(file_name)
        graph = create_graph_database_connection(credentials)
        graphDb_data_Access = graphDBdataAccess(graph)
        result = graphDb_data_Access.get_current_status_document_node(file_name)
        if len(result) > 0:
            status = {'fileName':file_name, 
                'status':result[0]['Status'],
                'processingTime':result[0]['processingTime'],
                'nodeCount':result[0]['nodeCount'],
                'relationshipCount':result[0]['relationshipCount'],
                'model':result[0]['model'],
                'total_chunks':result[0]['total_chunks'],
                'fileSize':result[0]['fileSize'],
                'processed_chunk':result[0]['processed_chunk'],
                'fileSource':result[0]['fileSource'],
                'chunkNodeCount' : result[0]['chunkNodeCount'],
                'chunkRelCount' : result[0]['chunkRelCount'],
                'entityNodeCount' : result[0]['entityNodeCount'],
                'entityEntityRelCount' : result[0]['entityEntityRelCount'],
                'communityNodeCount' : result[0]['communityNodeCount'],
                'communityRelCount' : result[0]['communityRelCount'],
                'token_usage' : result[0]['token_usage'],
                'embedding_model' : result[0]['embedding_model']
                }
        else:
            status = {'fileName':file_name, 'status':'Failed'}
        logging.info(f'Result of document status in refresh : {result}')
        return create_api_response('Success',message="",file_name=status)
    except Exception as e:
        message="Unable to get the document status"
        logging.exception(message)
        return create_api_response('Failed',message=message, error="Internal server error")
    
@app.post("/cancelled_job")
async def cancelled_job(
    credentials: Neo4jCredentials = Depends(get_neo4j_credentials),
    filenames=Form(None),
    source_types=Form(None)
):
    """Cancel a running job for the given filenames and source types."""
    try:
        start = time.time()
        if filenames and source_types:
            for fn, st in zip(json.loads(filenames), json.loads(source_types)):
                if str(st).strip() == "local file":
                    validate_safe_filename(str(fn))
        graph = create_graph_database_connection(credentials)
        result = manually_cancelled_job(graph, filenames, source_types, _owner_merged_dir(credentials), credentials.uri)
        end = time.time()
        elapsed_time = end - start
        json_obj = {'api_name':'cancelled_job','db_url':credentials.uri, 'userName':credentials.userName, 'database':credentials.database, 'filenames':filenames,
                            'source_types':source_types, 'logging_time': formatted_time(datetime.now(timezone.utc)), 'elapsed_api_time':f'{elapsed_time:.2f}','email':credentials.email}
        logger.log_struct(json_obj, "INFO")
        return create_api_response('Success',message=result)
    except Exception as e:
        job_status = "Failed"
        message="Unable to cancel the running job"
        logging.exception(message)
        return create_api_response(job_status, message=message, error="Internal server error")
    finally:
        gc.collect()

@app.post("/populate_graph_schema")
async def populate_graph_schema(
    request: Request,
    input_text=Form(None),
    model=Form(None),
    is_schema_description_checked=Form(None),
    is_local_storage=Form(None)
):
    """Populate the graph schema from input text."""
    try:
        email = getattr(request.state, "token_email", None)
        if input_text and len(input_text) > MAX_SCHEMA_INPUT_CHARS:
            return create_api_response('Failed', message=f"input_text exceeds {MAX_SCHEMA_INPUT_CHARS} characters")
        if get_value_from_env("LIMIT_TOKEN_USAGE_PER_USER", "False", bool):
            track_token_usage(email=email, uri=os.getenv("NEO4J_URI"), usage=0, operation_type="precheck")
        start = time.time()
        result = populate_graph_schema_from_text(input_text, model, is_schema_description_checked, is_local_storage)
        end = time.time()
        elapsed_time = end - start
        json_obj = {'api_name':'populate_graph_schema', 'model':model, 'is_schema_description_checked':is_schema_description_checked, 'logging_time': formatted_time(datetime.now(timezone.utc)), 'elapsed_api_time':f'{elapsed_time:.2f}','email':email}
        logger.log_struct(json_obj, "INFO")
        return create_api_response('Success',data=result)
    except Exception as e:
        job_status = "Failed"
        message="Unable to get the schema from text"
        logging.exception(message)
        return create_api_response(job_status, message=message, error="Internal server error")
    finally:
        gc.collect()
        
@app.post("/get_unconnected_nodes_list")
async def get_unconnected_nodes_list(credentials: Neo4jCredentials = Depends(get_neo4j_credentials)):
    """Get the list of unconnected nodes in the graph database."""
    try:
        start = time.time()
        graph = create_graph_database_connection(credentials)
        graphDb_data_Access = graphDBdataAccess(graph)
        nodes_list, total_nodes = graphDb_data_Access.list_unconnected_nodes()
        end = time.time()
        elapsed_time = end - start
        json_obj = {'api_name':'get_unconnected_nodes_list','db_url':credentials.uri, 'userName':credentials.userName, 'database':credentials.database, 'logging_time': formatted_time(datetime.now(timezone.utc)), 'elapsed_api_time':f'{elapsed_time:.2f}','email':credentials.email}
        logger.log_struct(json_obj, "INFO")
        return create_api_response('Success',data=nodes_list,message=total_nodes)
    except Exception as e:
        job_status = "Failed"
        message="Unable to get the list of unconnected nodes"
        logging.exception(message)
        return create_api_response(job_status, message=message, error="Internal server error")
    finally:
        gc.collect()
        
@app.post("/delete_unconnected_nodes")
async def delete_orphan_nodes(
    credentials: Neo4jCredentials = Depends(get_neo4j_credentials),
    unconnected_entities_list=Form()
):
    """Delete unconnected (orphan) nodes from the graph database."""
    try:
        start = time.time()
        graph = create_graph_database_connection(credentials)
        graphDb_data_Access = graphDBdataAccess(graph)
        result = graphDb_data_Access.delete_unconnected_nodes(unconnected_entities_list)
        end = time.time()
        elapsed_time = end - start
        json_obj = {'api_name':'delete_unconnected_nodes','db_url':credentials.uri, 'userName':credentials.userName, 'database':credentials.database,'unconnected_entities_list':unconnected_entities_list, 'logging_time': formatted_time(datetime.now(timezone.utc)), 'elapsed_api_time':f'{elapsed_time:.2f}','email':credentials.email}
        logger.log_struct(json_obj, "INFO")
        return create_api_response('Success',data=result,message="Unconnected entities delete successfully")
    except Exception as e:
        job_status = "Failed"
        message="Unable to delete the unconnected nodes"
        logging.exception(message)
        return create_api_response(job_status, message=message, error="Internal server error")
    finally:
        gc.collect()
        
@app.post("/get_duplicate_nodes")
async def get_duplicate_nodes(credentials: Neo4jCredentials = Depends(get_neo4j_credentials)):
    """Get the list of duplicate nodes in the graph database."""
    try:
        start = time.time()
        graph = create_graph_database_connection(credentials)
        graphDb_data_Access = graphDBdataAccess(graph)
        nodes_list, total_nodes = graphDb_data_Access.get_duplicate_nodes_list()
        end = time.time()
        elapsed_time = end - start
        json_obj = {'api_name':'get_duplicate_nodes','db_url':credentials.uri,'userName':credentials.userName, 'database':credentials.database, 'logging_time': formatted_time(datetime.now(timezone.utc)), 'elapsed_api_time':f'{elapsed_time:.2f}','email':credentials.email}
        logger.log_struct(json_obj, "INFO")
        return create_api_response('Success',data=nodes_list, message=total_nodes)
    except Exception as e:
        job_status = "Failed"
        message="Unable to get the list of duplicate nodes"
        logging.exception(message)
        return create_api_response(job_status, message=message, error="Internal server error")
    finally:
        gc.collect()
        
@app.post("/merge_duplicate_nodes")
async def merge_duplicate_nodes(
    credentials: Neo4jCredentials = Depends(get_neo4j_credentials),
    duplicate_nodes_list=Form()
):
    """Merge duplicate nodes in the graph database."""
    try:
        start = time.time()
        graph = create_graph_database_connection(credentials)
        graphDb_data_Access = graphDBdataAccess(graph)
        result = graphDb_data_Access.merge_duplicate_nodes(duplicate_nodes_list)
        end = time.time()
        elapsed_time = end - start
        json_obj = {'api_name':'merge_duplicate_nodes','db_url':credentials.uri, 'userName':credentials.userName, 'database':credentials.database,
                            'duplicate_nodes_list':duplicate_nodes_list, 'logging_time': formatted_time(datetime.now(timezone.utc)), 'elapsed_api_time':f'{elapsed_time:.2f}','email':credentials.email}
        logger.log_struct(json_obj, "INFO")
        return create_api_response('Success',data=result,message="Duplicate entities merged successfully")
    except Exception as e:
        job_status = "Failed"
        message="Unable to merge the duplicate nodes"
        logging.exception(message)
        return create_api_response(job_status, message=message, error="Internal server error")
    finally:
        gc.collect()
        
@app.post("/drop_create_vector_index")
async def drop_create_vector_index(
    credentials: Neo4jCredentials = Depends(get_neo4j_credentials),
    isVectorIndexExist=Form(None),
    embedding_provider=Form(None),
    embedding_model=Form(None)
):
    """Drop and re-create the vector index in the graph database."""
    try:
        start = time.time()
        graph = create_graph_database_connection(credentials)
        graphDb_data_Access = graphDBdataAccess(graph)
        result = graphDb_data_Access.drop_create_vector_index(isVectorIndexExist, embedding_provider, embedding_model)
        end = time.time()
        elapsed_time = end - start
        json_obj = {'api_name':'drop_create_vector_index', 'db_url':credentials.uri, 'userName':credentials.userName, 'database':credentials.database,
                            'isVectorIndexExist':isVectorIndexExist, 'logging_time': formatted_time(datetime.now(timezone.utc)), 'elapsed_api_time':f'{elapsed_time:.2f}','email':credentials.email}
        logger.log_struct(json_obj, "INFO")
        return create_api_response('Success',message=result)
    except Exception as e:
        job_status = "Failed"
        message="Unable to drop and re-create vector index with correct dimesion as per application configuration"
        logging.exception(message)
        return create_api_response(job_status, message=message, error="Internal server error")
    finally:
        gc.collect()
        
@app.post("/retry_processing")
async def retry_processing(
    credentials: Neo4jCredentials = Depends(get_neo4j_credentials),
    file_name=Form(),
    retry_condition=Form()
):
    """Set status to retry for a given file name and condition."""
    try:
        start = time.time()
        file_name = validate_safe_filename(file_name)
        graph = create_graph_database_connection(credentials)
        # chunks = execute_graph_query(graph,QUERY_TO_GET_CHUNKS,params={"filename":file_name})
        end = time.time()
        elapsed_time = end - start
        json_obj = {'api_name':'retry_processing', 'db_url':credentials.uri, 'userName':credentials.userName, 'database':credentials.database, 'filename':file_name,'retry_condition':retry_condition,
                            'logging_time': formatted_time(datetime.now(timezone.utc)), 'elapsed_api_time':f'{elapsed_time:.2f}','email':credentials.email}
        logger.log_struct(json_obj, "INFO")
        await asyncio.to_thread(set_status_retry, graph,file_name,retry_condition)
        return create_api_response('Success',message=f"Status set to Ready to Reprocess for filename : {file_name}")
    except Exception as e:
        job_status = "Failed"
        message="Unable to set status to Retry"
        logging.exception(message)
        return create_api_response(job_status, message=message, error="Internal server error")
    finally:
        gc.collect()    

@app.post('/metric')
async def calculate_metric(
    request: Request,
    question: str = Form(),
    context: str = Form(),
    answer: str = Form(),
    model: str = Form(),
    mode: str = Form(),
    embedding_provider: str = Form(None),
    embedding_model: str = Form(None)
):
    """Calculate RAGAS metrics for a given question, context, and answer."""
    try:
        email = getattr(request.state, "token_email", None)
        if any(len(s or "") > MAX_METRIC_TEXT_CHARS for s in (question, context, answer)):
            return create_api_response('Failed', message=f"Input exceeds {MAX_METRIC_TEXT_CHARS} characters")
        if get_value_from_env("LIMIT_TOKEN_USAGE_PER_USER", "False", bool):
            track_token_usage(email=email, uri=os.getenv("NEO4J_URI"), usage=0, operation_type="precheck")
        start = time.time()
        context_list = [str(item).strip() for item in json.loads(context)] if context else []
        answer_list = [str(item).strip() for item in json.loads(answer)] if answer else []
        mode_list = [str(item).strip() for item in json.loads(mode)] if mode else []

        result = await asyncio.to_thread(
            get_ragas_metrics, question, context_list, answer_list, model, embedding_provider, embedding_model
        )
        if result is None or "error" in result:
            return create_api_response(
                'Failed',
                message='Failed to calculate evaluation metrics.',
                error=result.get("error", "Ragas evaluation returned null")
            )
        data = {mode: {metric: result[metric][i] for metric in result} for i, mode in enumerate(mode_list)}
        end = time.time()
        elapsed_time = end - start
        json_obj = {'api_name':'metric', 'model':model, 'mode':mode,
                            'logging_time': formatted_time(datetime.now(timezone.utc)), 'elapsed_api_time':f'{elapsed_time:.2f}', 'email': email}
        logger.log_struct(json_obj, "INFO")
        return create_api_response('Success', data=data)
    except Exception as e:
        logging.exception(f"Error while calculating evaluation metrics: {e}")
        return create_api_response(
            'Failed',
            message="Error while calculating evaluation metrics",
            error="Internal server error"
        )
    finally:
        gc.collect()
       

@app.post('/additional_metrics')
async def calculate_additional_metrics(request: Request,
                                        question: str = Form(),
                                        context: str = Form(),
                                        answer: str = Form(),
                                        reference: str = Form(),
                                        model: str = Form(),
                                        mode: str = Form(),
                                        embedding_provider: str = Form(None),
                                        embedding_model: str = Form(None)
):
   try:
       email = getattr(request.state, "token_email", None)
       if any(len(s or "") > MAX_METRIC_TEXT_CHARS for s in (question, context, answer, reference)):
           return create_api_response('Failed', message=f"Input exceeds {MAX_METRIC_TEXT_CHARS} characters")
       if get_value_from_env("LIMIT_TOKEN_USAGE_PER_USER", "False", bool):
           track_token_usage(email=email, uri=os.getenv("NEO4J_URI"), usage=0, operation_type="precheck")
       context_list = [str(item).strip() for item in json.loads(context)] if context else []
       answer_list = [str(item).strip() for item in json.loads(answer)] if answer else []
       mode_list = [str(item).strip() for item in json.loads(mode)] if mode else []
       result = await get_additional_metrics(question, context_list,answer_list, reference, model, embedding_provider, embedding_model)
       if result is None or "error" in result:
           return create_api_response(
               'Failed',
               message='Failed to calculate evaluation metrics.',
               error=result.get("error", "Ragas evaluation returned null")
           )
       data = {mode: {metric: result[i][metric] for metric in result[i]} for i, mode in enumerate(mode_list)}
       return create_api_response('Success', data=data)
   except Exception as e:
       logging.exception(f"Error while calculating evaluation metrics: {e}")
       return create_api_response(
           'Failed',
           message="Error while calculating evaluation metrics",
           error="Internal server error"
       )
   finally:
       gc.collect()

@app.post("/fetch_chunktext")
async def fetch_chunktext(
   credentials: Neo4jCredentials = Depends(get_neo4j_credentials),document_name: str = Form(),page_no: int = Form(1)
):
   try:
       start = time.time()
       result = await asyncio.to_thread(
           get_chunktext_results,
           credentials,
           document_name=document_name,
           page_no=page_no
       )
       end = time.time()
       elapsed_time = end - start
       json_obj = {
           'api_name': 'fetch_chunktext',
           'db_url': credentials.uri,
           'userName': credentials.userName,
           'database': credentials.database,
           'document_name': document_name,
           'page_no': page_no,
           'logging_time': formatted_time(datetime.now(timezone.utc)),
           'elapsed_api_time': f'{elapsed_time:.2f}',
           'email': credentials.email
       }
       logger.log_struct(json_obj, "INFO")
       return create_api_response('Success', data=result, message=f"Total elapsed API time {elapsed_time:.2f}")
   except Exception as e:
       job_status = "Failed"
       message = "Unable to get chunk text response"
       logging.exception(message)
       return create_api_response(job_status, message=message, error="Internal server error")
   finally:
       gc.collect()


@app.post("/backend_connection_configuration")
async def backend_connection_configuration(request: Request):
    try:
        start = time.time()
        uri = get_value_from_env("NEO4J_URI")
        username= get_value_from_env("NEO4J_USERNAME")
        database= get_value_from_env("NEO4J_DATABASE")
        password= get_value_from_env("NEO4J_PASSWORD")
        gcs_cache = get_value_from_env("GCS_FILE_CACHE","False","bool")
        if all([uri, username, database, password]):
            auth_required = get_value_from_env("AUTHENTICATION_REQUIRED", True, bool)
            if auth_required and not getattr(request.state, "token_email", None):
                result = {
                    'graph_connection': True,
                    'connection_from': 'backendAPI',
                    'gcs_file_cache': gcs_cache,
                }
                return create_api_response('Success', message="Backend connection successful", data=result)
            graph = Neo4jGraph()
            logging.info(f'login connection status of object: {graph}')
            if graph is not None:
                graph_connection = True        
                result = await asyncio.to_thread(connection_check_and_get_vector_dimensions, graph, database, None, uri)
                result['gcs_file_cache'] = gcs_cache
                result['uri'] = uri
                result['database'] = database
                end = time.time()
                elapsed_time = end - start
                result['api_name'] = 'backend_connection_configuration'
                result['elapsed_api_time'] = f'{elapsed_time:.2f}'
                result['graph_connection'] = f'{graph_connection}',
                result['connection_from'] = 'backendAPI'
                logger.log_struct(result, "INFO")
                return create_api_response('Success',message="Backend connection successful",data=result)
        else:
            graph_connection = False
            return create_api_response('Success',message="Backend connection is not successful",data=graph_connection)
    except Exception as e:
        graph_connection = False
        job_status = "Failed"
        message="Unable to connect backend DB"
        logging.exception(message)
        return create_api_response(job_status, message=message, error="Internal server error", data=graph_connection)
    finally:
        gc.collect()
    
@app.post("/schema_visualization")
async def get_schema_visualization(credentials: Neo4jCredentials = Depends(get_neo4j_credentials)):
    try:
        start = time.time()
        result = await asyncio.to_thread(visualize_schema,credentials)
        if result:
            logging.info("Graph schema visualization query successful")
        end = time.time()
        elapsed_time = end - start
        logging.info(f'Schema result from DB: {result}')
        json_obj = {'api_name':'schema_visualization','db_url':credentials.uri, 'userName':credentials.userName, 'database':credentials.database, 'logging_time': formatted_time(datetime.now(timezone.utc)), 'elapsed_api_time':f'{elapsed_time:.2f}','email':credentials.email}
        logger.log_struct(json_obj, "INFO")
        return create_api_response('Success', data=result,message=f"Total elapsed API time {elapsed_time:.2f}")
    except Exception as e:
        message="Unable to get schema visualization from neo4j database"
        logging.exception(message)
        return create_api_response("Failed", message=message, error="Internal server error")
    finally:
        gc.collect()



@app.post("/get_token_limits")
async def get_token_limits(credentials: Neo4jCredentials = Depends(get_neo4j_credentials)):
    """
    Returns the remaining daily and monthly token limits for a user, given email and/or uri.
    Only enabled if TRACK_USER_USAGE env variable is set to 'true'.
    """
    job_status = "Success"
    message = "Token limits fetched successfully"
    try:
        if os.environ.get("TRACK_USER_USAGE", "false").strip().lower() != "true":
            message = "Token tracking is not enabled."
            return create_api_response(job_status, data=None, message=message)
        start = time.time()
        limits = get_remaining_token_limits(credentials.email, credentials.uri)
        end = time.time()
        elapsed_time = end - start
        json_obj = {
            'api_name': 'get_token_limits',
            'db_url': credentials.uri,
            'email': credentials.email,
            'logging_time': formatted_time(datetime.now(timezone.utc)),
            'elapsed_api_time': f'{elapsed_time:.2f}'
        }
        logger.log_struct(json_obj, "INFO")
        return create_api_response(job_status, data=limits, message=message)
    except Exception as e:
        job_status = "Failed"
        message = "Unable to fetch token limits"
        error_details = str(e)
        logger.log_struct({'api_name': 'get_token_limits', 'db_url': credentials.uri, 'email': credentials.email, 'error_details': error_details, 'logging_time': formatted_time(datetime.now(timezone.utc))}, "ERROR")
        logging.exception(f"{message}: {error_details}")
        return create_api_response(job_status, message=message+ error_details[:100], error=error_details)

@app.post("/fetch_embedding_model")
async def fetch_embedding_model(credentials: Neo4jCredentials = Depends(get_neo4j_credentials)):
    """Fetch available embedding models for a given provider."""
    try:
        start = time.time()
        result = await asyncio.to_thread(get_user_embedding_model, credentials.email, credentials.uri)
        end = time.time()
        elapsed_time = end - start
        json_obj = {
            'api_name':'fetch_embedding_model',
            'db_url': credentials.uri,
            'email': credentials.email,
            'logging_time': formatted_time(datetime.now(timezone.utc)),
            'elapsed_api_time':f'{elapsed_time:.2f}'
            }
        logger.log_struct(json_obj, "INFO")
        return create_api_response('Success',data=result)
    except Exception as e:
        job_status = "Failed"
        message="Unable to fetch embedding model"
        logging.exception(message)
        return create_api_response(job_status, message=message, error="Internal server error")
    finally:
        gc.collect() 

@app.post("/change_embedding_model")
async def change_embedding_model(
    credentials: Neo4jCredentials = Depends(get_neo4j_credentials),
    embedding_provider=Form(None),
    embedding_model=Form(None)
):
    """Change the embedding model for a user."""
    try:
        start_time = time.time()
        result = await asyncio.to_thread(change_user_embedding_model, credentials.email, credentials.uri, embedding_provider, embedding_model)
        if result.get("status") == "Failed":
            return create_api_response(
                status="Failed",
                message=result.get("message", "Failed to change embedding model."),
                error=result.get("message", "Failed to change embedding model.")
            )
        message = "Embedding model changed successfully."
        change_index = result.get("change_index")
        if change_index:
            create_vector_fulltext_indexes(credentials, embedding_provider, embedding_model)
            message += " Vector index was dropped and recreated."
            
        elapsed_time = time.time() - start_time
        json_obj = {
            'api_name':'change_embedding_model',
            'db_url': credentials.uri,
            'email': credentials.email,
            'embedding_provider': embedding_provider,
            'embedding_model': embedding_model,
            'logging_time': formatted_time(datetime.now(timezone.utc)),
            'elapsed_api_time':f'{elapsed_time:.2f}'
            }
        logger.log_struct(json_obj, "INFO")
        return create_api_response(
            status="Success",
            message=message,
            data={"embedding_provider": result.get("new_embedding_provider"),
                  "embedding_model": result.get("new_embedding_model"),
                  "embedding_dimension": result.get("new_dimension"),
                  "change_index": change_index}
        )
    except Exception as e:
        logging.exception("Exception in change_embedding_model")
        return create_api_response("Failed", message="An unexpected error occurred.", error="Internal server error")
    finally:
        gc.collect()

if __name__ == "__main__":
    uvicorn.run(app,timeout_keep_alive=150)

