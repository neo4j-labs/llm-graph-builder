"""Regression tests: text loading, non-Latin passwords, chat summary, Cypher syntax.

Session-cookie tests are in test_session.py.
"""
import base64
import re
from pathlib import Path

import pytest

from tests.conftest import TEST_MODEL


# --- .txt files are read directly --------------------------------------------------------

def test_utf8_txt_is_read_without_unstructured(tmp_path, monkeypatch):
    from src.document_sources import local_file

    def boom(*args, **kwargs):
        raise AssertionError("UnstructuredFileLoader must not be used for .txt")

    monkeypatch.setattr(local_file, "UnstructuredFileLoader", boom)
    f = tmp_path / "notes.txt"
    f.write_text("First paragraph ends here.\nSecond paragraph: café, 東京.\n", encoding="utf-8")
    name, pages, ext = local_file.get_documents_from_file_by_path(str(f), "notes.txt")
    assert (name, ext, len(pages)) == ("notes.txt", ".txt", 1)
    assert pages[0].page_content == "First paragraph ends here.\nSecond paragraph: café, 東京.\n"


def test_non_utf8_txt_uses_detected_encoding(tmp_path):
    from src.document_sources import local_file

    f = tmp_path / "latin.txt"
    f.write_bytes("Müller und Söhne GmbH liefert Käse nach Zürich. ".encode("latin-1") * 20)
    _, pages, _ = local_file.get_documents_from_file_by_path(str(f), "latin.txt")
    assert "Müller" in pages[0].page_content and "Zürich" in pages[0].page_content


# --- non-Latin passwords ------------------------------------------------------------------

@pytest.mark.parametrize("password", ["pässwörd", "密码123", "пароль", "p@ss🔑"])
def test_utf8_base64_password_is_decoded(client, creds, fake_graph, monkeypatch, score_module, password):
    seen = {}

    def check(graph, database, email, uri):
        seen["password"] = graph.credentials.password
        return {"message": "ok"}

    monkeypatch.setattr(score_module, "connection_check_and_get_vector_dimensions", check)
    # Same bytes the frontend's toBase64Utf8() produces.
    encoded = base64.b64encode(password.encode("utf-8")).decode()
    assert client.post("/connect", data={**creds, "password": encoded}).json()["status"] == "Success"
    assert seen["password"] == password


# --- chat summary: DB failure is handled --------------------------------------------------

class _History:
    def __init__(self, fail=False):
        self.fail, self.messages = fail, []

    def clear(self):
        if self.fail:
            raise RuntimeError("Driver closed")
        self.messages = []

    def add_user_message(self, text):
        self.messages.append(("user", text))

    def add_message(self, msg):
        self.messages.append(("ai", msg.content))


def _llm():
    from langchain_core.language_models.fake_chat_models import FakeListChatModel

    return FakeListChatModel(responses=["Summary: the user asked about Acme."])


def test_summary_saved():
    from langchain_core.messages import HumanMessage

    from src.QA_integration import summarize_and_log

    history = _History()
    assert summarize_and_log(history, [HumanMessage(content="Tell me about Acme")], _llm()) is True
    assert history.messages[-1] == ("ai", "Summary: the user asked about Acme.")


def test_summary_db_failure_is_handled(caplog):
    from langchain_core.messages import HumanMessage

    from src.QA_integration import summarize_and_log

    history = _History(fail=True)
    assert summarize_and_log(history, [HumanMessage(content="hi")], _llm()) is False
    assert "Could not save the chat summary" in caplog.text
    assert "NameError" not in caplog.text and "An error occurred while summarizing" not in caplog.text


# --- no deprecated CALL { WITH x } subqueries -----------------------------------------------

def test_no_unscoped_call_subqueries():
    src = Path(__file__).resolve().parents[1] / "src"
    offenders = []
    for py in src.rglob("*.py"):
        for no, line in enumerate(py.read_text().splitlines(), 1):
            if re.search(r"\bCALL\s*\{", line, re.IGNORECASE):
                offenders.append(f"{py.relative_to(src)}:{no}: {line.strip()}")
    assert offenders == [], "Use the scoped form CALL (vars) { ... }:\n" + "\n".join(offenders)
