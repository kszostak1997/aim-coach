import pytest

from aimcoach.paths import Paths


@pytest.fixture
def paths(tmp_path, monkeypatch):
    monkeypatch.setenv("AIMCOACH_HOME", str(tmp_path / "home"))
    return Paths(tmp_path / "home").ensure()
