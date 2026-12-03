"""In-house Diffbot NL API transformer (src/shared/diffbot.py)."""
import json
from pathlib import Path

import pytest
import requests
from langchain_core.documents import Document

from src.shared import diffbot
from src.shared.diffbot import DiffbotGraphTransformer

PAYLOAD = json.loads((Path(__file__).parent / "fixtures" / "diffbot_nl_response.json").read_text())
DOC = Document(page_content="Mike Tung is the CEO of Diffbot.")
Q1, Q2 = "http://www.wikidata.org/entity/Q1", "http://www.wikidata.org/entity/Q2"


def test_process_response_matches_expected_graph():
    gd = DiffbotGraphTransformer(diffbot_api_key="k").process_response(PAYLOAD, DOC)
    nodes = {(n.id, n.type): n.properties for n in gd.nodes}
    assert nodes == {
        (Q1, "Person"): {"name": "Mike Tung", "sentiment": 0.4, "dateOfBirth": "1980-01-01"},  # date -> property
        (Q2, "Organization"): {"name": "Diffbot"},
        ("Menlo Park", "Location"): {"name": "Menlo Park"},  # no URI -> name as id
    }
    rels = {(r.source.id, r.type, r.target.id): r.properties for r in gd.relationships}
    assert rels == {
        (Q1, "EMPLOYEE_OR_MEMBER_OF", Q2): {"evidence": "Mike Tung is the CEO of Diffbot.", "positionHeld": "CEO"},
        (Q2, "ORGANIZATION_LOCATIONS", "Menlo Park"): {"evidence": "Diffbot is based in Menlo Park."},  # mapped
    }  # the 0.3-confidence fact is skipped
    assert gd.source is DOC


def test_options_and_empty_payload():
    t = DiffbotGraphTransformer(diffbot_api_key="k", simplified_schema=False, include_confidence=True)
    gd = t.process_response(PAYLOAD, DOC)
    assert {r.type for r in gd.relationships} == {"EMPLOYEE_OR_MEMBER_OF", "HEADQUARTERS"}
    assert all("confidence" in r.properties for r in gd.relationships)
    empty = t.process_response({}, DOC)
    assert empty.nodes == [] and empty.relationships == []


def test_fact_without_evidence_does_not_crash():
    payload = json.loads(json.dumps(PAYLOAD))
    payload["facts"][0]["evidence"] = []
    gd = DiffbotGraphTransformer(diffbot_api_key="k").process_response(payload, DOC)
    rel = next(r for r in gd.relationships if r.type == "EMPLOYEE_OR_MEMBER_OF")
    assert "evidence" not in rel.properties


class _Resp:
    def __init__(self, status=200, body=None):
        self.status_code, self._body = status, body or PAYLOAD

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"{self.status_code} for url https://nl.diffbot.com/v1/?token=SECRET", response=self)

    def json(self):
        return self._body


def test_request_uses_timeout_and_params(monkeypatch):
    seen = {}

    def fake_post(url, params=None, data=None, timeout=None):
        seen.update(url=url, params=params, data=data, timeout=timeout)
        return _Resp()

    monkeypatch.setattr(diffbot.requests, "post", fake_post)
    t = DiffbotGraphTransformer(diffbot_api_key="SECRET", extract_types=["entities", "facts"])
    docs = t.convert_to_graph_documents([DOC, Document(page_content="second")])
    assert len(docs) == 2 and docs[0].relationships
    assert seen["url"] == "https://nl.diffbot.com/v1/" and "SECRET" not in seen["url"]
    assert seen["params"] == {"fields": "entities,facts", "token": "SECRET", "language": "en"}
    assert seen["timeout"] == diffbot.REQUEST_TIMEOUT_SECONDS


def test_http_error_raises_without_leaking_token(monkeypatch):
    monkeypatch.setattr(diffbot.requests, "post", lambda *a, **k: _Resp(status=401))
    with pytest.raises(RuntimeError) as exc:
        DiffbotGraphTransformer(diffbot_api_key="SECRET").nlp_request("text")
    assert "status=401" in str(exc.value) and "SECRET" not in str(exc.value)


def test_requires_key_and_types():
    with pytest.raises(ValueError):
        DiffbotGraphTransformer(diffbot_api_key="")
    with pytest.raises(ValueError):
        DiffbotGraphTransformer(diffbot_api_key="k", extract_types=[])


def test_get_llm_returns_in_house_transformer(monkeypatch):
    from src.llm import get_llm

    monkeypatch.setenv("LLM_MODEL_CONFIG_DIFFBOT", "diffbot,the-key")
    llm, model_name, callback = get_llm("diffbot")
    assert isinstance(llm, DiffbotGraphTransformer) and llm.diffbot_api_key == "the-key"
    assert llm.extract_types == ["entities", "facts"] and callback is None


async def test_langchain_engine_routes_diffbot_to_transformer(monkeypatch):
    from src import llm as llm_module

    monkeypatch.setattr(diffbot.requests, "post", lambda *a, **k: _Resp())
    t = DiffbotGraphTransformer(diffbot_api_key="k")
    docs, tokens = await llm_module.get_graph_document_list(t, [DOC], [], [], None)
    assert len(docs) == 1 and {r.type for r in docs[0].relationships} == {"EMPLOYEE_OR_MEMBER_OF", "ORGANIZATION_LOCATIONS"}
    assert tokens == 0
