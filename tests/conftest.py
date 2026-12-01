import os
import sys

import pytest
from hypothesis import HealthCheck, settings

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
sys.path.insert(0, os.path.dirname(__file__))

settings.register_profile("ci", max_examples=60, deadline=None, suppress_health_check=list(HealthCheck))
settings.register_profile("thorough", max_examples=400, deadline=None, suppress_health_check=list(HealthCheck))
settings.load_profile(os.environ.get("HYPOTHESIS_PROFILE", "ci"))


@pytest.fixture
def env(tmp_path):
    from helpers import Env
    e = Env(tmp_path / "data")
    yield e
    try:
        e.engine.close()
    except Exception:
        pass


@pytest.fixture
def penv(tmp_path):
    from helpers import PayEnv
    e = PayEnv(tmp_path / "data")
    yield e
    try:
        e.engine.close()
    except Exception:
        pass
