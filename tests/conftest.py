from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SAMPLE = ROOT / "samples" / "shopcart"


@pytest.fixture
def sample_repo() -> Path:
    return SAMPLE


@pytest.fixture
def flaky_repo() -> Path:
    return ROOT / "samples" / "flakylab"
