"""Live checks against public endpoints. Run with: uv run pytest -m network"""

from __future__ import annotations

import pytest

from clearcare.config import load_config
from clearcare.http import PoliteClient

pytestmark = pytest.mark.network

TEMPLATE = (
    "https://raw.githubusercontent.com/CMSgov/hospital-price-transparency/master/"
    "Machine-readable%20file/documentation/CSV/templates/V3.0.0_Tall_CSV_Format_Template.csv"
)


@pytest.fixture(scope="module")
def client():
    cfg = load_config()
    with PoliteClient.from_settings(cfg.scope.http) as c:
        yield c


def test_fetch_cms_template_with_provenance(client):
    body, rec = client.get_bytes(TEMPLATE)
    assert body.startswith(b"hospital_name,last_updated_on,version")
    assert rec.complete and len(rec.sha256 or "") == 64


def test_data_cms_gov_crawl_delay_detected(client):
    info = client.robots_for("https://data.cms.gov/")
    assert info.status == "ok"
    assert info.crawl_delay and info.crawl_delay >= 10
