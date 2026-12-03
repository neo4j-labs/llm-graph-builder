"""Graph-mode chat: Diffbot is swapped for a chat model, and chain errors give a clean error reply."""
import pytest

import src.QA_integration as qa


class _Graph:
    _driver = object()
    _database = "neo4j"
    timeout = None
    sanitize = True


def test_chat_model_for(monkeypatch):
    monkeypatch.delenv("DEFAULT_DIFFBOT_CHAT_MODEL", raising=False)
    assert qa.chat_model_for("diffbot") == "openai_gpt_6_luna"
    monkeypatch.setenv("DEFAULT_DIFFBOT_CHAT_MODEL", "anthropic_claude_5_5_haiku")
    assert qa.chat_model_for("Diffbot ") == "anthropic_claude_5_5_haiku"
    assert qa.chat_model_for("openai_gpt_6_luna") == "openai_gpt_6_luna"


def test_graph_chain_uses_chat_model_for_diffbot(monkeypatch):
    monkeypatch.setenv("DEFAULT_DIFFBOT_CHAT_MODEL", "openai_gpt_6_luna")
    asked = []
    monkeypatch.setattr(qa, "get_llm", lambda model: asked.append(model) or (object(), "gpt-6-luna", None))
    monkeypatch.setattr(qa.GraphCypherQAChain, "from_llm", classmethod(lambda cls, **kw: "chain"))
    chain, _, model_name = qa.create_graph_chain("diffbot", _Graph())
    assert chain == "chain" and model_name == "gpt-6-luna"
    assert asked == ["openai_gpt_6_luna", "openai_gpt_6_luna"]  # never get_llm("diffbot")


def test_graph_chain_error_is_raised_not_swallowed(monkeypatch):
    def boom(model):
        raise RuntimeError("bad model config")

    monkeypatch.setattr(qa, "get_llm", boom)
    with pytest.raises(RuntimeError, match="bad model config"):
        qa.create_graph_chain("openai_gpt_6_luna", _Graph())


def test_graph_response_returns_clean_error(monkeypatch):
    def boom(model):
        raise RuntimeError("bad model config")

    monkeypatch.setattr(qa, "get_llm", boom)
    result = qa.process_graph_response("openai_gpt_6_luna", _Graph(), "q", [], history=None)
    assert result["message"] == "Something went wrong"
    assert result["info"]["model"] == "N/A"
    assert result["info"]["error"] == "RuntimeError: bad model config"
