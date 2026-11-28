import numpy as np
import pytest

from sats_theta.config import Config


@pytest.fixture
def short_cfg(tmp_path):
    """A 1-minute render configuration writing into a temp directory."""
    return Config(duration_min=1.0, out=str(tmp_path / "t"), format="wav").validated(warn=lambda m: None)


@pytest.fixture
def rng():
    return np.random.default_rng(1234)
