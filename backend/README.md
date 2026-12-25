# Project Overview
Welcome to our project! This project is built using FastAPI framework to create a fast and modern API with Python.

## Prerequisites

- Python 3.12 or higher
- pip (Python package manager)

## Feature
API Endpoint : This project provides various API endpoint to perform specific tasks.
Data Validation : Utilize FastAPI data validation and serialization feature.
Interactive Documentation : Access Swagger UI and ReDoc for interactive API documentation.

## Getting Started 

Follow these steps to set up and run the project locally:

1. Clone the Repository:

> git clone https://github.com/neo4j-labs/llm-graph-builder.git

> cd llm-graph-builder

2. Create a virtual environment (recommended):

> python3.12 -m venv venv
> source venv/bin/activate  # On Windows: venv\Scripts\activate

3. Install Dependency :

> pip install -r requirements.txt

4. Install system packages (only needed without Docker; the Dockerfile installs them):

`requirements.txt` covers Python packages only. Some file types also need these programs:

| Program | Needed for |
|---|---|
| Tesseract OCR | Text in images (PNG, JPG) and scanned PDFs |
| LibreOffice | Word, PowerPoint and other Office files |
| Poppler | Some PDF processing |
| libmagic, libGL, glib, libgomp | File type detection and image handling |

Debian / Ubuntu:

> sudo apt-get install -y --no-install-recommends libmagic1 libgl1 libglib2.0-0 libglx-mesa0 libgomp1 libreoffice cmake poppler-utils tesseract-ocr

macOS (Homebrew):

> brew install libmagic tesseract poppler cmake && brew install --cask libreoffice

Plain text and normal PDF files work without them.

## Run backend project using unicorn
Run the server:
> uvicorn score:app --reload

## Run project using docker
## prerequisite 
Before proceeding, ensure the following software is installed on your machine

Docker: https://www.docker.com/

1. Build the docker image
   > docker build -t your_image_name .
   
   Replace `your_image_name` with the meaningful name for your Docker image

2. Run the Docker Container
   > docker run -it -p 8000:8000 your_image_name
   
   Replace `8000` with the desired port.

## Access the API Documentation
Open your browser and navigate to
http://127.0.0.1:8000/docs for Swagger UI or
http://127.0.0.1:8000/redocs for ReDoc.

## Project Structure
`score.py`: Score entry point for FastAPI application

## Configuration

Update the environment variable in `.env` file. Refer example.env in backend folder for more config.

`OPENAI_API_KEY`: Open AI key to use incase of openai embeddings

`NEO4J_URI` : Neo4j URL

`NEO4J_USERNAME` : Neo4J database username

`NEO4J_PASSWORD` : Neo4j database user password

### Extraction engine

`EXTRACTION_ENGINE` : `langchain` (default, `LLMGraphTransformer`) or `graphrag` (neo4j-graphrag `LLMEntityRelationExtractor`, `src/extraction/`). Both write the same graph shape. Diffbot always uses `langchain`.

### Typed schemas (ontologies)

A typed schema lists node and relationship types with typed, described properties (STRING, INTEGER, DATE, ...), allowed patterns, and required properties (EXISTENCE constraints). Schemas are saved in the connected database as `:__Schema__` nodes, one per version (saving adds a version, it never overwrites). Code: `src/schema_store/`.

- Create: `/schemas/generate`, `/schemas/from_db`, `/schemas/import` (JSON, YAML, or OWL/RDF: `.ttl`, `.owl`, `.rdf`, `.xml`, `.jsonld`, `.nt`, `.n3`). Ready-made templates (12 domains) live in the frontend (`frontend/src/assets/schemaTemplates.json`) and load without a backend call.
- `/schemas/generate` with `text`: a pasted schema is used as-is with no LLM call (our JSON/YAML, OWL/RDF, or `Person-WORKS_AT->Company` lines); anything else (a description or document text) goes to the LLM. The response says which: `read_as` is `schema` or `model`.
- `/schemas/generate` with `file_names` (JSON list, up to 5): the LLM reads a sample of about 20 chunks spread over the documents (start, middle, end). Processed documents are sampled from their chunks; local uploads not processed yet are read from the uploaded file (nothing is chunked or saved). Other sources must be processed first and are returned in `warnings`.
- Manage: `/schemas/save`, `/schemas/list`, `/schemas/get`, `/schemas/delete`, `/schemas/export`.
- Use: send `schema_name` (and optionally `schema_version`, latest by default) to `/extract`. The `Document` node records `schemaName` and `schemaVersion`. `/connect` returns `extraction_engine` so the UI can tell whether schemas apply.
- **Schemas are a graphrag-engine feature.** With `EXTRACTION_ENGINE=langchain` (and for Diffbot) extraction never uses a schema: `schema_name`, `allowedNodes` and `allowedRelationship` are ignored and the model decides the types. With graphrag and no `schema_name`, the legacy `allowedNodes` / `allowedRelationship` fields still work for API callers.

The schema guides the LLM, and its own settings are enforced after each chunk: with `additional_node_types`, `additional_relationship_types` or `additional_patterns` false (the UI saves schemas closed for entity types; templates are fully closed), entities, relationships and patterns outside the schema are dropped. Required properties and properties not in the schema are only enforced with `STRICT_SCHEMA=true` (which drops entities missing a required property); by default those entities and properties are kept. KEY constraints are treated as "required" during extraction and do not change how entities are matched.

### Security and sessions

`ENV` : `DEV` (default) or `PROD`. With `PROD` the server refuses to start unless `ALLOWED_FRONTEND_ORIGINS` lists explicit origins (no `*`), `AUTHENTICATION_REQUIRED=true` with `AUTH0_DOMAIN` set, and `SESSION_SECRET` is set.

`SESSION_SECRET` : key for the encrypted, HttpOnly session cookie that the status endpoints (`/update_extract_status`, `/document_status`) read the Neo4j credentials from. Use the same value on every instance. In DEV, if empty, a key is generated once in `backend/.session_secret` (git-ignored).

In `PROD`, Neo4j URIs must use `neo4j+s://` or `bolt+s://` and a public host. Only if your prod database has no TLS or is on a private network, set `ALLOW_INSECURE_NEO4J=true` / `ALLOW_PRIVATE_NEO4J=true`.

## Tests

Use Python 3.12 (same as the Docker image) and install the dev requirements:
> pip install -r requirements-dev.txt

Unit and API tests (no database or LLM needed):
> pytest

End-to-end tests against a real Neo4j (they create uniquely named data and delete it afterwards; use a test database):
> NEO4J_URI=... NEO4J_USERNAME=... NEO4J_PASSWORD=... NEO4J_DATABASE=... pytest -m neo4j

Live check of the graphrag engine against real LLM providers, using the keys in `.env` (spends a few tokens):
> GRAPHRAG_LIVE_MODELS=openai_gpt_6_luna,anthropic_claude_5_5_sonnet pytest -m llm -s

Lint:
> ruff check .

Compare extraction engines on the golden documents (`tests/golden/`) with a running backend:
> python scripts/golden_baseline.py --model openai_gpt_6_luna --engine graphrag

## Contact
For questions or support, feel free to contact us at christopher.crosbie@neo4j.com or michael.hunger@neo4j.com
