import os
import sys

import pytest

# Make ``app`` importable when pytest is launched from the repo root,
# including under ``python -I`` (isolated mode).
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from fastapi.testclient import TestClient  # noqa: E402

from app import main as main_module  # noqa: E402


@pytest.fixture
def client(monkeypatch, tmp_path):
    vol_dir = tmp_path / "volumes"
    vol_dir.mkdir()
    monkeypatch.setattr(main_module, "VOLUME_DIR", str(vol_dir))
    with TestClient(main_module.app) as c:
        yield c, str(vol_dir)
