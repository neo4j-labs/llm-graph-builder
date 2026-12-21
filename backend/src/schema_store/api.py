"""HTTP endpoints for typed schemas (all POST with form fields, like the rest of the API).

  /schemas/list | get | save | delete          saved schemas in the connected database
  /schemas/generate                            pasted schema (as-is) or text / selected documents (LLM)
  /schemas/from_db                             from the entity types already in the database
  /schemas/import | export                     JSON, YAML, OWL/RDF in; JSON or YAML out

Generate / from_db / import return a schema without saving it: the UI shows it, the user
reviews it, then calls /schemas/save.
"""
import json
import logging
import time
from typing import Any, Optional

from fastapi import APIRouter, Depends, File, Form, UploadFile

from src.api_response import create_api_response
from src.entities.user_credential import Neo4jCredentials, get_neo4j_credentials
from src.schema_store import convert, generate, store
from src.schema_store.model import parse_graph_schema, schema_to_dict
from src.shared.common_fn import create_graph_database_connection, get_value_from_env, track_token_usage
from src.shared.llm_graph_builder_exception import LLMGraphBuilderException

router = APIRouter(prefix="/schemas", tags=["schemas"])


def _failed(action: str, e: Exception):
    if isinstance(e, LLMGraphBuilderException):
        logging.warning("%s: %s", action, e)
        return create_api_response("Failed", message=f"{action}: {e}", error=str(e))
    logging.exception(action)
    return create_api_response("Failed", message=action, error="Internal server error")


def _track(credentials: Neo4jCredentials, tokens: int, model: Optional[str]) -> None:
    if tokens and get_value_from_env("TRACK_USER_USAGE", "false", "bool"):
        track_token_usage(credentials.email, credentials.uri, tokens, model, operation_type="schema")


def _json_list(value: Optional[str]) -> list[str]:
    if not value:
        return []
    try:
        data = json.loads(value)
    except ValueError:
        raise LLMGraphBuilderException("file_names must be a JSON list of document names")
    if not isinstance(data, list):
        raise LLMGraphBuilderException("file_names must be a JSON list of document names")
    return [str(x) for x in data]


def _schema_payload(schema, **extra: Any) -> dict[str, Any]:
    return {"schema": schema_to_dict(schema), **extra}


def _resolve_schema(graph, graph_schema: Optional[str], name: Optional[str], version: Optional[int]):
    if graph_schema:
        return parse_graph_schema(graph_schema)
    if name:
        return store.get_schema(graph, name, version).graph_schema
    raise LLMGraphBuilderException("Provide graph_schema or a saved schema name")


@router.post("/list")
async def list_schemas(credentials: Neo4jCredentials = Depends(get_neo4j_credentials)):
    try:
        graph = create_graph_database_connection(credentials)
        return create_api_response("Success", data=store.list_schemas(graph))
    except Exception as e:  # noqa: BLE001
        return _failed("Unable to list schemas", e)


@router.post("/get")
async def get_schema(credentials: Neo4jCredentials = Depends(get_neo4j_credentials),
                     name: str = Form(...), version: Optional[int] = Form(None)):
    try:
        saved = store.get_schema(create_graph_database_connection(credentials), name, version)
        return create_api_response("Success", data={**saved.summary(), "schema": schema_to_dict(saved.graph_schema)})
    except Exception as e:  # noqa: BLE001
        return _failed("Unable to load the schema", e)


@router.post("/save")
async def save_schema(credentials: Neo4jCredentials = Depends(get_neo4j_credentials),
                      name: str = Form(...), graph_schema: str = Form(...),
                      description: Optional[str] = Form(None), source: Optional[str] = Form(None)):
    try:
        graph = create_graph_database_connection(credentials)
        saved = store.save_schema(graph, name, graph_schema, description=description, source=source or "manual",
                                  created_by=credentials.email)
        return create_api_response("Success", data=saved.summary(),
                                   message=f"Saved '{saved.name}' version {saved.version}")
    except Exception as e:  # noqa: BLE001
        return _failed("Unable to save the schema", e)


@router.post("/delete")
async def delete_schema(credentials: Neo4jCredentials = Depends(get_neo4j_credentials),
                        name: str = Form(...), version: Optional[int] = Form(None)):
    try:
        deleted = store.delete_schema(create_graph_database_connection(credentials), name, version)
        return create_api_response("Success", data={"deleted": deleted})
    except Exception as e:  # noqa: BLE001
        return _failed("Unable to delete the schema", e)


@router.post("/generate")
async def generate_schema(credentials: Neo4jCredentials = Depends(get_neo4j_credentials),
                          model: str = Form(...), text: Optional[str] = Form(None),
                          file_names: Optional[str] = Form(None)):
    try:
        start = time.time()
        names = _json_list(file_names)
        if names:
            graph = create_graph_database_connection(credentials)
            schema, tokens, warnings = await generate.schema_from_files(model, graph, credentials.uri, names)
            source = "files"
        else:
            schema, tokens, source, warnings = await generate.schema_from_input(model, text or "")
        _track(credentials, tokens, model)
        # read_as: "schema" when pasted text was a schema used as-is, "model" when the LLM proposed it
        data = _schema_payload(schema, source=source, token_usage=tokens, warnings=warnings,
                               read_as="model" if source in ("text", "files") else "schema")
        return create_api_response("Success", data=data,
                                   message=f"Schema generated in {time.time() - start:.2f} seconds")
    except Exception as e:  # noqa: BLE001
        return _failed("Unable to generate a schema", e)


@router.post("/from_db")
async def schema_from_db(credentials: Neo4jCredentials = Depends(get_neo4j_credentials)):
    try:
        schema = await generate.schema_from_database(create_graph_database_connection(credentials))
        return create_api_response("Success", data=_schema_payload(schema, source="database"))
    except Exception as e:  # noqa: BLE001
        return _failed("Unable to read the schema from the database", e)


@router.post("/import")
async def import_schema(credentials: Neo4jCredentials = Depends(get_neo4j_credentials),
                        file: UploadFile = File(...)):
    try:
        content = await file.read(convert.MAX_IMPORT_BYTES + 1)
        schema, source, warnings = convert.import_schema(content, file.filename or "")
        return create_api_response("Success", data=_schema_payload(schema, source=source, warnings=warnings))
    except Exception as e:  # noqa: BLE001
        return _failed("Unable to import the schema", e)


@router.post("/export")
async def export_schema(credentials: Neo4jCredentials = Depends(get_neo4j_credentials),
                        graph_schema: Optional[str] = Form(None), name: Optional[str] = Form(None),
                        version: Optional[int] = Form(None), format: str = Form("json")):
    try:
        fmt = "yaml" if (format or "").lower() in ("yaml", "yml") else "json"
        graph = create_graph_database_connection(credentials) if not graph_schema else None
        schema = _resolve_schema(graph, graph_schema, name, version)
        base = (name or "schema").replace(" ", "_")
        return create_api_response("Success", data={"content": convert.export_schema(schema, fmt),
                                                    "file_name": f"{base}.{'yaml' if fmt == 'yaml' else 'json'}"})
    except Exception as e:  # noqa: BLE001
        return _failed("Unable to export the schema", e)

