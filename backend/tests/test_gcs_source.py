"""GCS reads: a user-chosen bucket/object is only read with the user's own Google token.

Without a token the backend used to read with its own service account (ADC), so any API user could
fetch any object that account can read. The app's own upload cache keeps the server identity, but
only for BUCKET_UPLOAD_FILE, a sha1 folder and a single file name.
"""
import hashlib

import pytest

from src.document_sources import gcs_bucket as g
from src.shared.llm_graph_builder_exception import LLMGraphBuilderException

FOLDER = hashlib.sha1(b"neo4j+s://db.example.comreport.pdf").hexdigest()


class _Blob:
    def __init__(self, name):
        self.name = name

    def exists(self):
        return True

    def download_as_bytes(self):
        return b"not a pdf"


class _Bucket:
    def __init__(self, name):
        self.name = name

    def blob(self, name):
        return _Blob(name)


@pytest.fixture
def storage_calls(monkeypatch):
    """Record every storage.Client created, and which credentials it got."""
    calls = []

    class _Client:
        def __init__(self, project=None, credentials=None):
            calls.append({"project": project, "credentials": credentials})

        def bucket(self, name):
            calls[-1]["bucket"] = name
            return _Bucket(name)

    class _Loader:
        def __init__(self, project_name, bucket, blob, loader_func):
            calls[-1]["blob"] = blob

        def load(self):
            return ["page"]

    monkeypatch.setattr(g.storage, "Client", _Client)
    monkeypatch.setattr(g, "GCSFileLoader", _Loader)
    monkeypatch.setattr(g, "ensure_nltk_resources", lambda: None)
    return calls


@pytest.mark.parametrize("token", [None, ""])
def test_user_chosen_object_without_token_is_refused_before_any_storage_call(storage_calls, token):
    with pytest.raises(LLMGraphBuilderException, match="requires a Google access token"):
        g.get_documents_from_gcs("proj", "llm-graph-builder-upload", "abc", "secret.txt", token)
    assert storage_calls == []  # the server's service account was never used


def test_user_chosen_object_is_read_with_the_users_token(storage_calls):
    with pytest.raises(LLMGraphBuilderException):  # the fake blob is not a PDF; the identity is what matters
        g.get_documents_from_gcs("proj", "their-bucket", "docs", "a.pdf", "ya29.user-token")
    (call,) = storage_calls
    assert call["credentials"] is not None and call["credentials"].token == "ya29.user-token"
    assert call["bucket"] == "their-bucket"


def test_upload_cache_uses_the_server_identity_for_its_own_location(storage_calls):
    name, pages = g.get_documents_from_upload_cache("proj", "llm-graph-builder-upload", FOLDER, "report.pdf")
    assert (name, pages) == ("report.pdf", ["page"])
    (call,) = storage_calls
    assert call["credentials"] is None and call["bucket"] == "llm-graph-builder-upload"
    assert call["blob"] == f"{FOLDER}/report.pdf"


@pytest.mark.parametrize("bucket, folder, file_name", [
    ("", FOLDER, "report.pdf"),                       # cache bucket not configured
    ("llm-graph-builder-upload", "test", "report.pdf"),  # not a sha1 folder
    ("llm-graph-builder-upload", FOLDER, "../other/secret.txt"),
    ("llm-graph-builder-upload", FOLDER, "sub/secret.txt"),
    ("llm-graph-builder-upload", FOLDER, ".."),
    ("llm-graph-builder-upload", FOLDER, ""),
])
def test_upload_cache_refuses_anything_but_a_cache_location(storage_calls, bucket, folder, file_name):
    with pytest.raises(LLMGraphBuilderException):
        g.get_documents_from_upload_cache("proj", bucket, folder, file_name)
    assert storage_calls == []


@pytest.mark.parametrize("creds", [None, g.Credentials(None)])
def test_bucket_listing_without_token_is_refused(storage_calls, creds):
    with pytest.raises(LLMGraphBuilderException, match="requires a Google access token"):
        g.get_gcs_bucket_files_info("proj", "any-bucket", "", creds)
    assert storage_calls == []
