"""Regression tests for senior-architect review fixes in AI_research."""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from pathlib import Path

import httpx
import pytest

from core import lock, research, research_v2
from core.llm import LLMClient, LLMConfig
from core.video import store as video_store
from web.indexer import db as index_db
from web.services import chain_runner, read_cache, video_autopilot, video_render


def test_tool_list_files_blocks_sensitive_and_traversal_paths(tmp_path: Path):
    ws = tmp_path / "ws"
    (ws / "output").mkdir(parents=True)
    (ws / "state").mkdir(parents=True)
    (ws / "output" / "report.md").write_text("# ok\n", encoding="utf-8")
    (ws / ".env").write_text("SECRET=1\n", encoding="utf-8")
    (ws / "state" / "video.db").write_text("db", encoding="utf-8")
    (tmp_path / "outside.txt").write_text("secret", encoding="utf-8")

    agent = research.ResearchAgent.__new__(research.ResearchAgent)
    agent.workspace = str(ws)

    listed_all = agent._tool_list_files({"directory": ".", "pattern": "**/*"})
    assert "output/report.md" in listed_all
    assert ".env" not in listed_all
    assert "video.db" not in listed_all

    traversal = agent._tool_list_files({"directory": ".", "pattern": "../*"})
    assert "outside.txt" not in traversal


def test_report_problem_allows_ordinary_numbers_and_catches_http_errors():
    assert research.report_problem("# 算力观察\n2026 年市场规模达 502 亿元，RTX 5030 备受关注。") is None
    assert research.report_problem("HTTP 502 Bad Gateway") is not None
    assert research.report_problem("Error 503 Service Unavailable") is not None


def test_llm_retryable_handles_httpx_stream_errors_and_strict_credit_matching():
    client = LLMClient(LLMConfig(api_key="k", base_url="https://example.com/v1", model="m"))
    try:
        assert client._is_retryable(httpx.ReadTimeout("stream timeout")) is True
        assert client._is_retryable(httpx.RemoteProtocolError("peer closed")) is True
        assert client._is_quota_exhausted(RuntimeError("accreditation required")) is False
        assert client._is_quota_exhausted(RuntimeError("insufficient credit balance")) is True
    finally:
        client.close()


def test_read_cache_state_revision_tracks_actual_platform_dbs(tmp_path: Path, monkeypatch):
    video_store.use_state_dir(str(tmp_path))
    video_store.init_db()
    p_db = tmp_path / "platforms.db"
    s_db = tmp_path / "platforms" / "kuaishou" / "queue.db"
    s_db.parent.mkdir(parents=True)
    p_db.write_bytes(b"a")
    s_db.write_bytes(b"b")

    rev1 = read_cache.state_revision(str(tmp_path))
    p_db.write_bytes(b"aa")
    rev2 = read_cache.state_revision(str(tmp_path))
    assert rev2 != rev1

    s_db.write_bytes(b"bb")
    rev3 = read_cache.state_revision(str(tmp_path))
    assert rev3 != rev2


def test_video_store_filters_removed_publications_and_restores_approved_on_restart(tmp_path: Path):
    video_store.use_state_dir(str(tmp_path))
    video_store.init_db()

    script = video_store.create_script("col", {"id": "t1", "title": "测试题"})
    v = video_store.add_version(
        script["id"], title="标题",
        sections=[{"title": "一", "paragraphs": [{"text": "正文"}]}],
        length_check={}, edit_type="generated",
    )
    video_store.update_script(script["id"], status="APPROVED", approved_version=v)

    pub = video_store.add_publication(
        script["id"], url="https://www.bilibili.com/video/BV1xx411c7mD",
        published_on="2026-11-27", version=v, platform="bilibili",
    )
    assert script["id"] in video_store.published_script_ids()
    assert "t1" in video_store.published_topic_ids()
    assert v in video_store.published_versions_by_script().get(script["id"], set())

    video_store.delete_publication(pub["id"])
    assert script["id"] not in video_store.published_script_ids()
    assert "t1" not in video_store.published_topic_ids()
    assert script["id"] not in video_store.published_versions_by_script()

    # Simulate restart during rewrite of an APPROVED script.
    video_store.update_script(script["id"], status="WRITING", stage="重写", heartbeat_at=time.time() - 999)
    settled = video_store.fail_interrupted(stale_after=10)
    assert settled >= 1
    restored = video_store.get_script(script["id"])
    assert restored["status"] == "APPROVED"
    assert restored["approved_version"] == v


def test_chain_runner_tick_swallows_lock_timeout_and_detects_active_audit(tmp_path: Path, monkeypatch):
    video_store.use_state_dir(str(tmp_path))
    video_store.init_db()

    script = video_store.create_script("col", {"id": "t-audit", "title": "审计中"})
    video_store.update_script(script["id"], status="DRAFT", stage="事实审计")
    assert video_store.is_script_busy(video_store.get_script(script["id"])) is True

    # Holding chain-observer lock must make chain_runner.tick() return cleanly, not raise TimeoutError.
    from core.fileio import file_lock
    from web.services import chains

    monkeypatch.setattr(chains, "paths", lambda: type("P", (), {"state_dir": str(tmp_path)})())
    lock_key = str(tmp_path / "chain-observer")
    entered = threading.Event()
    release = threading.Event()

    def hold():
        with file_lock(lock_key):
            entered.set()
            release.wait(timeout=5.0)

    t = threading.Thread(target=hold)
    t.start()
    assert entered.wait(timeout=5.0)
    try:
        chain_runner.tick()  # must not raise TimeoutError
    finally:
        release.set()
        t.join(timeout=5.0)


def test_indexer_empty_paths_and_distinct_latest_round_date(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(index_db, "_DB_PATH_OVERRIDE", str(tmp_path / "reports.db"))
    index_db.init_db()
    # Insert 20 reports on the newer date without 09_*, and 1 synthesis report on an older date.
    with index_db.connect() as conn:
        for i in range(20):
            conn.execute(
                "INSERT INTO reports (path, title, category, job_name, report_date, mtime, size_bytes, indexed_at)"
                " VALUES (?, ?, '', 'j', '2026-11-27', 1.0, 10, 1.0)",
                (f"ad_hoc/2026-11-27/r{i:02d}.md", f"r{i}"),
            )
        conn.execute(
            "INSERT INTO reports (path, title, category, job_name, report_date, mtime, size_bytes, indexed_at)"
            " VALUES ('practical_ai_intelligence/2026-11-26/09_synth.md', 'synth', '', 'j', '2026-11-26', 1.0, 10, 1.0)"
        )
    assert index_db.latest_round_date() == "2026-11-26"
    assert index_db.list_reports(paths=[])["total"] == 0


def test_lock_reclaims_dead_thread_in_same_process(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(lock, "_LOCK_DIR", str(tmp_path / "locks"))

    def acquire_and_abandon():
        lm = lock.LockManager("same_proc_job")
        assert lm.acquire() is True
        # Intentionally exit thread without releasing lock.

    t = threading.Thread(target=acquire_and_abandon)
    t.start()
    t.join(timeout=5.0)

    next_owner = lock.LockManager("same_proc_job")
    assert next_owner.acquire() is True
    next_owner.release()
