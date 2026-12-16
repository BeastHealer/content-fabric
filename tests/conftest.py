import os
import tempfile

os.environ["CEH_DATA"] = tempfile.mkdtemp(prefix="ceh-test-")
os.environ["CEH_SEED"] = "0"

import pytest
from fastapi.testclient import TestClient

from app.db import init_db
from app.main import app


@pytest.fixture(scope="session", autouse=True)
def _db():
    init_db()


@pytest.fixture
def client():
    return TestClient(app)
