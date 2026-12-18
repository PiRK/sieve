import pytest


@pytest.fixture(autouse=True)
def data_home(tmp_path, monkeypatch):
    """Don't use the files of the user. The commands run by the tests inherit this."""
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data_home"))
