"""Reuse controlled HTTP and server dependencies without external services."""

from pathlib import Path

import pytest

from tests.unit.api.test_documents_contract import documents_api as documents_api

from .test_api_client import http as http


@pytest.fixture(autouse=True)
def streamlit_import_path(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).parents[3] / "ui"))
