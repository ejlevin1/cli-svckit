from __future__ import annotations

import pytest
from consumer_helpers import Fake, install_fake_feature


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> Fake:
    f = Fake()
    install_fake_feature(monkeypatch, f)
    return f
