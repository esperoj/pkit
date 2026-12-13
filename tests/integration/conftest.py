"""Fixtures shared by the meta integration tests."""

import pytest

from pkit.meta.wikidata import WikidataClient


@pytest.fixture
def wikidata(fake_http, monkeypatch):
    """Point pkit.meta.fetch at a WikidataClient with a fake transport."""
    monkeypatch.setattr("pkit.meta.fetch._client", lambda: WikidataClient(http=fake_http))
    return fake_http
