"""Offline tests for arXiv metadata handling in main.py."""
from __future__ import annotations

import sys
from pathlib import Path

import feedparser

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import main  # noqa: E402
import storage  # noqa: E402

# Shape of an item in https://rss.arxiv.org/rss/<cats> (RSS 2.0 + dc:creator).
SAMPLE_RSS = """<?xml version="1.0" encoding="UTF-8"?>
<rss xmlns:arxiv="http://arxiv.org/schemas/atom" xmlns:dc="http://purl.org/dc/elements/1.1/" version="2.0">
  <channel>
    <title>cond-mat.soft updates on arXiv.org</title>
    <item>
      <title>Collective coordination through delayed mechanical feedback</title>
      <link>https://arxiv.org/abs/2612.08626</link>
      <description>arXiv:2612.08626v1 Announce Type: new
Abstract: Ants carry a &lt;i&gt;flexible&lt;/i&gt; load; we find 2 regimes.</description>
      <guid isPermaLink="false">oai:arXiv.org:2612.08626v1</guid>
      <category>cond-mat.soft</category>
      <category>nlin.AO</category>
      <pubDate>Tue, 08 Dec 2026 00:00:00 -0500</pubDate>
      <arxiv:announce_type>new</arxiv:announce_type>
      <dc:creator>Atanu Chatterjee, Itai Madar, Nir Gov, Ofer Feinerman</dc:creator>
    </item>
  </channel>
</rss>"""


def parsed_paper():
    entry = feedparser.parse(SAMPLE_RSS).entries[0]
    return main.paper_from_rss(entry)


def test_rss_entry_keeps_authors_and_clean_abstract():
    paper = parsed_paper()
    assert paper["arxiv_id"] == "2612.08626"
    assert paper["authors"] == "Atanu Chatterjee, Itai Madar, Nir Gov, Ofer Feinerman"
    assert paper["abstract"] == "Ants carry a flexible load; we find 2 regimes."
    assert paper["all_cats"] == ["cond-mat.soft", "nlin.AO"]


def test_ledger_row_matches_sheet_header():
    paper = parsed_paper()
    row = main.ledger_row(paper, {"score": 5, "one_line_summary": "要約"}, "2026-12-08")
    record = dict(zip(storage.SHEET_HEADER, row))
    assert len(row) == len(storage.SHEET_HEADER)
    assert record["arxiv_id"] == "2612.08626"
    assert record["relevance_score"] == 5
    assert record["abs_url"] == "https://arxiv.org/abs/2612.08626"
    assert record["processed_date"] == "2026-12-08"
    assert record["authors"].startswith("Atanu Chatterjee")
    assert record["abstract"].startswith("Ants carry")


def test_ledger_row_tolerates_missing_metadata():
    paper = {**parsed_paper()}
    paper.pop("authors")
    paper.pop("abstract")
    row = main.ledger_row(paper, {"score": 1, "one_line_summary": "s"}, "2026-12-08")
    assert row[-2:] == ["", ""]


# ------------------------------------------------------------ metadata backfill
import io  # noqa: E402

import pytest  # noqa: E402

SAMPLE_ATOM = """<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <entry>
    <id>http://arxiv.org/abs/2612.13672v1</id>
    <published>2026-12-08T10:00:00Z</published>
    <title>Collective ordering regulates escape in confined active systems</title>
    <summary>  We study microswimmers escaping
      a spherical domain.  </summary>
    <author><name>A. Sanchez Arias</name></author>
    <author><name>I. Tuval</name></author>
    <category term="cond-mat.soft"/>
    <category term="physics.bio-ph"/>
  </entry>
  <entry>
    <id>http://arxiv.org/api/errors#incorrect_id_format_for_9999.99999</id>
    <title>Error</title>
    <summary>incorrect id format for 9999.99999</summary>
  </entry>
</feed>"""


class FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def test_fetch_api_by_ids_keeps_only_requested_papers(monkeypatch):
    urls = []

    def fake_urlopen(request, timeout):
        urls.append(request.full_url)
        return FakeResponse(SAMPLE_ATOM.encode())

    monkeypatch.setattr(main.urllib.request, "urlopen", fake_urlopen)
    found = main.fetch_api_by_ids(["2612.13672", "9999.99999"])
    assert list(found) == ["2612.13672"]
    paper = found["2612.13672"]
    assert paper["authors"] == "A. Sanchez Arias, I. Tuval"
    assert paper["abstract"] == "We study microswimmers escaping a spherical domain."
    assert "id_list=2612.13672%2C9999.99999" in urls[0]


@pytest.fixture
def backfill_env(monkeypatch):
    calls = {"written": None, "api": None}
    missing = {"2612.00001": 2, "2612.00002": 3, "2612.00003": 4}
    monkeypatch.setattr(main.storage, "find_rows_missing_metadata",
                        lambda creds, sid, tab, since: dict(missing))

    def fake_write(creds, sid, tab, updates):
        calls["written"] = updates
        return len(updates)

    monkeypatch.setattr(main.storage, "write_metadata", fake_write)

    def fake_api(ids):
        calls["api"] = list(ids)
        return {"2612.00003": {"authors": "C", "abstract": "from api"}}

    monkeypatch.setattr(main, "fetch_api_by_ids", fake_api)
    monkeypatch.delenv("BACKFILL_DAYS", raising=False)
    monkeypatch.delenv("BACKFILL_MAX_API_LOOKUPS", raising=False)
    return calls


def test_backfill_prefers_feed_then_api_newest_first(backfill_env):
    fetched = [{"arxiv_id": "2612.00001", "authors": "A", "abstract": "from feed"}]
    main.backfill_metadata(None, "sid", fetched, "2026-12-09")
    assert backfill_env["api"] == ["2612.00003", "2612.00002"]  # newest row first
    assert backfill_env["written"] == {
        "2612.00001": (2, "A", "from feed"),
        "2612.00003": (4, "C", "from api"),
    }


def test_backfill_caps_api_lookups(backfill_env, monkeypatch):
    monkeypatch.setenv("BACKFILL_MAX_API_LOOKUPS", "1")
    main.backfill_metadata(None, "sid", [], "2026-12-09")
    assert backfill_env["api"] == ["2612.00003"]


def test_backfill_never_raises(monkeypatch, capsys):
    def boom(*args):
        raise RuntimeError("sheet unavailable")

    monkeypatch.setattr(main.storage, "find_rows_missing_metadata", boom)
    main.backfill_metadata(None, "sid", [], "2026-12-09")
    assert "skipped after error" in capsys.readouterr().out


def test_backfill_keeps_feed_results_when_api_fails(backfill_env, monkeypatch):
    def api_down(ids):
        raise OSError("export.arxiv.org unreachable")

    monkeypatch.setattr(main, "fetch_api_by_ids", api_down)
    fetched = [{"arxiv_id": "2612.00002", "authors": "B", "abstract": "feed"}]
    main.backfill_metadata(None, "sid", fetched, "2026-12-09")
    assert backfill_env["written"] == {"2612.00002": (3, "B", "feed")}


def test_backfill_ignores_invalid_setting(monkeypatch, capsys):
    monkeypatch.setenv("BACKFILL_DAYS", "seven")
    main.backfill_metadata(None, "sid", [], "2026-12-09")
    assert "skipped after error" in capsys.readouterr().out


def test_backfill_disabled_with_zero_days(backfill_env, monkeypatch):
    monkeypatch.setenv("BACKFILL_DAYS", "0")
    main.backfill_metadata(None, "sid", [], "2026-12-09")
    assert backfill_env["written"] is None


def test_fetch_api_by_ids_returns_partial_results_on_failure(monkeypatch):
    calls = []

    def flaky(params):
        calls.append(params["id_list"])
        if len(calls) == 2:
            raise OSError("503")
        import xml.etree.ElementTree as ET
        return ET.fromstring(SAMPLE_ATOM).findall("atom:entry", main.ATOM_NS)

    monkeypatch.setattr(main, "fetch_api_entries", flaky)
    monkeypatch.setattr(main.time, "sleep", lambda s: None)
    found = main.fetch_api_by_ids(["2612.13672", "2612.00002"], chunk_size=1)
    assert list(found) == ["2612.13672"]
    assert calls == ["2612.13672", "2612.00002"]


def test_catchup_days_defaults_to_zero(monkeypatch):
    monkeypatch.delenv("CATCHUP_DAYS", raising=False)
    assert main.catchup_days_from_env() == 0
    monkeypatch.setenv("CATCHUP_DAYS", "")
    assert main.catchup_days_from_env() == 0


def test_catchup_days_rejects_bad_values(monkeypatch):
    for bad in ("abc", "-1", str(main.MAX_CATCHUP_DAYS + 1)):
        monkeypatch.setenv("CATCHUP_DAYS", bad)
        with pytest.raises(ValueError):
            main.catchup_days_from_env()
    monkeypatch.setenv("CATCHUP_DAYS", " 6 ")
    assert main.catchup_days_from_env() == 6


def test_merge_papers_keeps_feed_entry_and_adds_api_only_papers():
    feed = [{"arxiv_id": "2612.00001", "title": "feed", "all_cats": ["cond-mat.soft"]}]
    api = [
        {"arxiv_id": "2612.00001", "title": "api", "all_cats": ["nlin.AO"]},
        {"arxiv_id": "2612.00002", "title": "missed", "all_cats": ["physics.soc-ph"]},
    ]
    merged = {paper["arxiv_id"]: paper for paper in main.merge_papers(feed, api)}
    assert merged["2612.00001"]["title"] == "feed"
    assert merged["2612.00001"]["all_cats"] == ["cond-mat.soft", "nlin.AO"]
    assert merged["2612.00002"]["title"] == "missed"
    assert feed[0]["all_cats"] == ["cond-mat.soft"]
