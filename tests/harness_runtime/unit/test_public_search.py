import xml.etree.ElementTree as ET

import pytest

from harness.personal import public_search


@pytest.mark.asyncio
async def test_arxiv_search_uses_only_source_records_and_normalizes_versions(monkeypatch):
    params = {}

    async def feed(request_params):
        params.update(request_params)
        upper = request_params["search_query"].rsplit(" ", 1)[-1].rstrip("]")
        published = f"{upper[:4]}-{upper[4:6]}-{upper[6:8]}T{upper[8:10]}:{upper[10:12]}:00Z"
        source = ET.Element("{http://www.w3.org/2005/Atom}feed")
        total = ET.SubElement(source, "{http://a9.com/-/spec/opensearch/1.1/}totalResults")
        total.text = "4"
        for address in ("http://arxiv.org/abs/2401.12345v1", "https://arxiv.org/abs/2401.12345v2",
                        "https://example.test/abs/2401.12346", "http://arxiv.org/abs/old"):
            entry = ET.SubElement(source, "{http://www.w3.org/2005/Atom}entry")
            for field, text in (("id", address), ("published", published), ("title", "Bounded paper"),
                                ("summary", "Abstract from arXiv")):
                ET.SubElement(entry, "{http://www.w3.org/2005/Atom}" + field).text = text
        return ET.tostring(source)

    monkeypatch.setattr(public_search, "_request", feed)
    papers = await public_search.search_public('contrastive "learning"', lookback_days=90)
    assert [(x["id"], x["url"], x["summary"]) for x in papers] == [
        ("arxiv:2401.12345", "https://arxiv.org/abs/2401.12345", "Abstract from arXiv")
    ]
    assert 'all:"contrastive" AND all:"learning"' in params["search_query"]
    assert "submittedDate:[" in params["search_query"]


@pytest.mark.asyncio
async def test_arxiv_separates_no_papers_from_unusable_service(monkeypatch):
    source = b"""<feed xmlns="http://www.w3.org/2005/Atom"
       xmlns:opensearch="http://a9.com/-/spec/opensearch/1.1/">
       <opensearch:totalResults>0</opensearch:totalResults></feed>"""

    async def feed(_):
        return source

    monkeypatch.setattr(public_search, "_request", feed)
    assert not await public_search.search_public("rare paper")
    source = b"""<!DOCTYPE feed [<!ENTITY example "untrusted">]><feed/>"""
    with pytest.raises(ConnectionError):
        await public_search.search_public("rare paper")
    with pytest.raises(ValueError):
        await public_search.search_public("rare paper", limit=200)
