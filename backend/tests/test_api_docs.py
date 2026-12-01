import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
DOCS_PATHS = ["/docs", "/redoc", "/openapi.json"]

# The app reads API_DOCS when it is imported, so the turned-off case needs a process of its own.
STATUS_CODES_OF_THE_APP = f"""
import json
from fastapi.testclient import TestClient
from backend.app.main import app
client = TestClient(app)
print(json.dumps({{path: client.get(path).status_code for path in {DOCS_PATHS!r} + ["/"]}}))
"""


@pytest.mark.parametrize("path", DOCS_PATHS)
def test_api_reference_is_served_when_turned_on(client, path):
    assert client.get(path).status_code == 200


def test_api_docs_false_turns_the_api_reference_off(tmp_path):
    env = {
        **os.environ,
        "API_DOCS": "false",
        "DATABASE_URL": f"sqlite:///{(tmp_path / 'api-docs.db').as_posix()}",
    }

    result = subprocess.run(
        [sys.executable, "-c", STATUS_CODES_OF_THE_APP],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )

    status_codes = json.loads(result.stdout.strip().splitlines()[-1])
    assert status_codes == {"/docs": 404, "/redoc": 404, "/openapi.json": 404, "/": 200}
