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
