"""Offline tests for the concurrent Gemini stages in main.py.

No network access: Gemini calls are replaced by fakes. arXiv fetching is not
exercised here; it stays sequential and is unaffected by these changes.
"""
from __future__ import annotations

import json
import random
import re
import sys
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import main  # noqa: E402


def make_papers(n: int) -> list[dict]:
    return [
        {
            "arxiv_id": f"2612.{10000 + i}",
            "title": f"Paper {i}",
            "authors": "A. Author",
            "primary_cat": "cond-mat.soft",
            "all_cats": ["cond-mat.soft"],
            "submit_date": "",
            "abstract": f"Abstract {i}",
            "abs_url": f"https://arxiv.org/abs/2612.{10000 + i}",
            "pdf_url": "",
        }
        for i in range(n)
    ]


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def clock(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)


# ---------------------------------------------------------------- RateLimiter

def test_rate_limiter_spaces_request_starts():
    fake = FakeClock()
    limiter = main.RateLimiter(5, clock=fake.clock, sleep=fake.sleep)
    for _ in range(3):
        limiter.wait()
    # First request goes immediately; the next two reserve later slots.
    assert fake.sleeps == [5, 10]


def test_rate_limiter_does_not_wait_after_idle_gap():
    fake = FakeClock()
    limiter = main.RateLimiter(5, clock=fake.clock, sleep=fake.sleep)
    limiter.wait()
    fake.now = 30.0
    limiter.wait()
    assert fake.sleeps == []


def test_rate_limiter_is_thread_safe():
    fake = FakeClock()
    limiter = main.RateLimiter(5, clock=fake.clock, sleep=fake.sleep)
    threads = [threading.Thread(target=limiter.wait) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    # Eight distinct slots: 0 (no sleep), 5, 10, ..., 35.
    assert sorted(fake.sleeps) == [5 * k for k in range(1, 8)]


# ------------------------------------------------------------- run_in_parallel

def test_run_in_parallel_keeps_input_order_and_runs_concurrently():
    barrier = threading.Barrier(3, timeout=5)

    def work(x: int) -> int:
        if x < 3:
            barrier.wait()  # would deadlock if the first 3 items ran serially
        time.sleep(random.uniform(0, 0.01))
        return x * 10

    assert main.run_in_parallel(work, list(range(7)), max_workers=3) == [
        0, 10, 20, 30, 40, 50, 60
    ]


def test_run_in_parallel_propagates_error_and_cancels_pending():
    started: list[int] = []
    lock = threading.Lock()

    def work(x: int) -> int:
        with lock:
            started.append(x)
        if x == 0:
            raise ValueError("boom")
        time.sleep(0.05)
        return x

    with pytest.raises(ValueError, match="boom"):
        main.run_in_parallel(work, list(range(50)), max_workers=2)
    assert len(started) < 50


def test_run_in_parallel_empty():
    assert main.run_in_parallel(lambda x: x, []) == []


# ------------------------------------------------------- call_gemini_with_retry

class CountingLimiter:
    def __init__(self) -> None:
        self.calls = 0

    def wait(self) -> None:
        self.calls += 1


class FakeResponse:
    def __init__(self, text: str) -> None:
        self.text = text


class FlakyModels:
    def __init__(self) -> None:
        self.calls = 0

    def generate_content(self, **_kwargs):
        self.calls += 1
        if self.calls == 1:
            error = RuntimeError("429 RESOURCE_EXHAUSTED")
            error.code = 429
            raise error
        return FakeResponse("ok")


class FakeClient:
    def __init__(self) -> None:
        self.models = FlakyModels()


def test_every_gemini_attempt_takes_a_rate_limiter_slot(monkeypatch):
    limiter = CountingLimiter()
    monkeypatch.setattr(main, "GEMINI_RATE_LIMITER", limiter)
    monkeypatch.setattr(main.time, "sleep", lambda _s: None)
    client = FakeClient()
    assert main.call_gemini_with_retry(client, contents="x", config=None) == "ok"
    assert client.models.calls == 2
    assert limiter.calls == 2  # the retry is rate-limited too


# ------------------------------------------------------------------- Stage 1

def test_stage1_parallel_scores_all_papers_and_recovers_omissions(monkeypatch):
    papers = make_papers(45)  # 3 batches of 20/20/5
    dropped = papers[7]["arxiv_id"]
    calls: list[int] = []
    lock = threading.Lock()

    def fake_call(_client, *, contents, config):
        payload = json.loads(contents)
        with lock:
            calls.append(len(payload))
        time.sleep(random.uniform(0, 0.01))
        items = [
            {"arxiv_id": p["arxiv_id"], "score": 4, "one_line_summary": p["title"]}
            for p in payload
            # Omit one paper from its 20-paper batch to force individual recovery.
            if not (p["arxiv_id"] == dropped and len(payload) > 1)
        ]
        return json.dumps(items)

    monkeypatch.setattr(main, "call_gemini_with_retry", fake_call)
    results = main.screen_papers_stage1(object(), papers)

    assert set(results) == {p["arxiv_id"] for p in papers}
    assert results[dropped] == {"score": 4, "one_line_summary": "Paper 7"}
    assert sorted(calls) == [1, 5, 20, 20]


def test_stage1_failure_is_raised(monkeypatch):
    def fake_call(_client, *, contents, config):
        return json.dumps([])  # never returns anything valid

    monkeypatch.setattr(main, "call_gemini_with_retry", fake_call)
    with pytest.raises(ValueError, match="Stage 1 could not obtain valid results"):
        main.screen_papers_stage1(object(), make_papers(3))


# ------------------------------------------------------------------- Stage 2

def test_stage2_parallel_keeps_section_order(monkeypatch):
    papers = make_papers(35)  # 4 chunks; they will finish out of order

    def fake_call(_client, *, contents, config):
        ids = re.findall(r"対象arXiv ID: (.*)", contents)
        time.sleep(random.uniform(0, 0.03))
        if ids:
            return "\n".join(f"### {paper_id}" for paper_id in ids[0].split(", "))
        single = re.search(r"完全一致で単独記載してください: (\S+)", contents).group(1)
        return f"### {single}"

    monkeypatch.setattr(main, "call_gemini_with_retry", fake_call)
    doc = main.generate_detailed_review_stage2(object(), papers, "2026-12-07")

    positions = [doc.index(p["arxiv_id"]) for p in papers]
    assert positions == sorted(positions)
    assert doc.startswith("# arXiv Physics 日次レビュー (2026-12-07 JST)")


def test_stage2_recovers_omitted_paper_within_its_chunk(monkeypatch):
    papers = make_papers(12)
    omitted = papers[3]["arxiv_id"]

    def fake_call(_client, *, contents, config):
        ids = re.findall(r"対象arXiv ID: (.*)", contents)
        if ids:
            return "\n".join(
                f"### {paper_id}" for paper_id in ids[0].split(", ") if paper_id != omitted
            )
        single = re.search(r"完全一致で単独記載してください: (\S+)", contents).group(1)
        return f"### {single} (recovered)"

    monkeypatch.setattr(main, "call_gemini_with_retry", fake_call)
    doc = main.generate_detailed_review_stage2(object(), papers, "2026-12-07")
    assert f"### {omitted} (recovered)" in doc
    # The recovered section stays with chunk 1, before chunk 2's papers.
    assert doc.index(f"{omitted} (recovered)") < doc.index(papers[10]["arxiv_id"])
