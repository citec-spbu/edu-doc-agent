"""Reuse controlled HTTP and server dependencies without external services."""

import importlib
from pathlib import Path

import pytest

from tests.unit.api.test_documents_contract import documents_api as documents_api

from .test_api_client import http as http


@pytest.fixture(autouse=True)
def browser_index(monkeypatch):
    """AppTest has no browser JS; model localStorage independently of Streamlit state."""
    monkeypatch.syspath_prepend(str(Path(__file__).parents[3] / "ui"))
    module = importlib.import_module("browser_storage")
    storage = {}

    def bridge(*, data, **kwargs):
        key = data["storage_key"]
        if data["snapshot"] is None:
            return {"loaded": {"raw": storage.get(key), "error": False}}
        storage[key] = data["snapshot"]
        return {"storage_error": False}

    monkeypatch.setattr(module, "_bridge", bridge)
    return storage
