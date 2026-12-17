from __future__ import annotations

from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.skipif(not (ROOT / "data" / "warehouse.duckdb").exists(), reason="run the pipeline first")
def test_dashboard_renders_without_errors() -> None:
    app = AppTest.from_file(str(ROOT / "app" / "streamlit_app.py"), default_timeout=60).run()
    assert not app.exception
    assert len(app.metric) == 4
    assert len(app.dataframe) >= 3
