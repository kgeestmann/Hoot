import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.app.main import api_docs_urls

DOCS_PATHS = ["/docs", "/redoc", "/openapi.json"]


@pytest.mark.parametrize("path", DOCS_PATHS)
def test_api_reference_is_served_by_default(client, path):
    assert client.get(path).status_code == 200


@pytest.mark.parametrize("path", DOCS_PATHS)
def test_api_reference_can_be_turned_off(path):
    app = FastAPI(**api_docs_urls(False))

    assert TestClient(app).get(path).status_code == 404
