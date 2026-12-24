"""LLM_MODEL_CONFIG_<MODEL> -> neo4j-graphrag LLM.

Same env formats as src/llm.py::get_llm (the langchain engine), so one .env serves both engines:

  OPENAI*     "model,api_key"
  AZURE*      "deployment,endpoint,api_key,api_version"
  ANTHROPIC*  "model,api_key"
  GEMINI*     "model"                        (Vertex AI via ADC; GOOGLE_CLOUD_LOCATION, default "global")
  FIREWORKS*  "model,api_key"                (OpenAI-compatible endpoint)
  GROQ*       "model,base_url,api_key"       (OpenAI-compatible endpoint)
  BEDROCK*    "model,access_key,secret_key,region"
  OLLAMA*     "model,base_url"
  other       "model,base_url,api_key"       (any OpenAI-compatible server)

`structured_output` is our own per-provider decision, not the class flag: OpenAILLM claims
structured output, but Fireworks/Groq/custom servers behind it don't all support json_schema.
"""
import logging
import os
from dataclasses import dataclass
from functools import lru_cache
from typing import Any

from src.shared.common_fn import get_value_from_env

FIREWORKS_BASE_URL = "https://api.fireworks.ai/inference/v1"
# Reasoning-style OpenAI models reject a custom temperature; the langchain engine sets none either.
_NO_TEMPERATURE_PREFIXES = ("gpt-5", "gpt-6", "o1", "o3", "o4")


@dataclass(frozen=True)
class GraphragLLM:
    llm: Any
    model_name: str
    provider: str
    structured_output: bool


def _env_key(model: str) -> str:
    return "LLM_MODEL_CONFIG_" + model.upper().replace(".", "_").strip()


def is_configured_model(model: Any) -> bool:
    """True when `model` is a non-empty name with an LLM_MODEL_CONFIG_* entry."""
    return isinstance(model, str) and bool(model.strip()) and bool((os.getenv(_env_key(model)) or "").strip())


def _parts(value: str, n: int, key: str, fmt: str) -> list[str]:
    parts = [p.strip() for p in value.split(",")]
    if len(parts) != n:
        raise ValueError(f"{key} must have the format \"{fmt}\" ({n} comma-separated values)")
    return parts


def _openai_params(model_name: str) -> dict:
    return {} if model_name.lower().startswith(_NO_TEMPERATURE_PREFIXES) else {"temperature": 0}


@lru_cache(maxsize=32)
def get_graphrag_llm(model: str) -> GraphragLLM:
    """Build (and cache per model key) the neo4j-graphrag LLM for a frontend model key."""
    key = _env_key(model)
    value = get_value_from_env(key)
    if not value:
        logging.warning("No configuration for model key %s", key)
        raise ValueError("Unsupported model")
    upper = key.upper()

    if "DIFFBOT" in upper:
        raise ValueError("Diffbot is not an LLM; it uses the langchain extraction engine")

    if "GEMINI" in upper:
        import google.auth
        from neo4j_graphrag.llm import GeminiLLM

        model_name = value.strip()
        credentials, project_id = google.auth.default()
        llm = GeminiLLM(
            model_name=model_name,
            model_params={
                "temperature": 0,
                # No tools are used; disabling AFC also drops a log line per call.
                "automatic_function_calling": {"disable": True},
                # Same as the langchain engine: don't block extraction on safety filters.
                "safety_settings": [
                    {"category": c, "threshold": "BLOCK_NONE"}
                    for c in ("HARM_CATEGORY_DANGEROUS_CONTENT", "HARM_CATEGORY_HATE_SPEECH",
                              "HARM_CATEGORY_HARASSMENT", "HARM_CATEGORY_SEXUALLY_EXPLICIT")
                ],
            },
            vertexai=True, credentials=credentials, project=project_id,
            location=os.getenv("GOOGLE_CLOUD_LOCATION") or "global",
        )
        result = GraphragLLM(llm, model_name, "gemini", structured_output=False)
    elif "OPENAI" in upper:
        from neo4j_graphrag.llm import OpenAILLM

        model_name, api_key = _parts(value, 2, key, "model,api_key")
        llm = OpenAILLM(model_name=model_name, model_params=_openai_params(model_name), api_key=api_key)
        result = GraphragLLM(llm, model_name, "openai", structured_output=True)
    elif "AZURE" in upper:
        from neo4j_graphrag.llm import AzureOpenAILLM

        model_name, endpoint, api_key, api_version = _parts(value, 4, key, "deployment,endpoint,api_key,api_version")
        llm = AzureOpenAILLM(model_name=model_name, model_params=_openai_params(model_name),
                             azure_endpoint=endpoint, api_key=api_key, api_version=api_version)
        result = GraphragLLM(llm, model_name, "azure", structured_output=False)
    elif "ANTHROPIC" in upper:
        from neo4j_graphrag.llm import AnthropicLLM

        model_name, api_key = _parts(value, 2, key, "model,api_key")
        llm = AnthropicLLM(model_name=model_name, model_params={"max_tokens": 8192}, api_key=api_key)
        result = GraphragLLM(llm, model_name, "anthropic", structured_output=True)
    elif "FIREWORKS" in upper:
        from neo4j_graphrag.llm import OpenAILLM

        model_name, api_key = _parts(value, 2, key, "model,api_key")
        llm = OpenAILLM(model_name=model_name, model_params={"temperature": 0}, api_key=api_key,
                        base_url=FIREWORKS_BASE_URL)
        result = GraphragLLM(llm, model_name, "fireworks", structured_output=False)
    elif "GROQ" in upper:
        from neo4j_graphrag.llm import OpenAILLM

        model_name, base_url, api_key = _parts(value, 3, key, "model,base_url,api_key")
        llm = OpenAILLM(model_name=model_name, model_params={"temperature": 0}, api_key=api_key, base_url=base_url)
        result = GraphragLLM(llm, model_name, "groq", structured_output=False)
    elif "BEDROCK" in upper:
        from neo4j_graphrag.llm import BedrockLLM

        model_name, access_key, secret_key, region = _parts(value, 4, key, "model,access_key,secret_key,region")
        llm = BedrockLLM(model_name=model_name, model_params={"temperature": 0}, region_name=region,
                         aws_access_key_id=access_key, aws_secret_access_key=secret_key)
        result = GraphragLLM(llm, model_name, "bedrock", structured_output=False)
    elif "OLLAMA" in upper:
        from neo4j_graphrag.llm import OllamaLLM

        model_name, base_url = _parts(value, 2, key, "model,base_url")
        llm = OllamaLLM(model_name=model_name, model_params={"options": {"temperature": 0}}, host=base_url)
        result = GraphragLLM(llm, model_name, "ollama", structured_output=False)
    else:
        from neo4j_graphrag.llm import OpenAILLM

        model_name, base_url, api_key = _parts(value, 3, key, "model,base_url,api_key")
        llm = OpenAILLM(model_name=model_name, model_params={"temperature": 0}, api_key=api_key, base_url=base_url)
        result = GraphragLLM(llm, model_name, "openai-compatible", structured_output=False)

    logging.info("graphrag LLM ready: provider=%s model=%s structured_output=%s",
                 result.provider, result.model_name, result.structured_output)
    return result
