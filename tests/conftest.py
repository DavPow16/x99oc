import pytest

from x99oc.fake import FakeHardware
from x99oc.state import Paths


@pytest.fixture
def hw():
    return FakeHardware()


@pytest.fixture
def paths(tmp_path):
    return Paths(tmp_path / "run", tmp_path / "state")
