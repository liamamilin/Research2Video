"""Tests for video store db_revision cache and read_cache invalidation."""
from __future__ import annotations

from core.video import store
from web.services import read_cache


def test_db_revision_and_current_versions_cache_invalidate_on_write(tmp_path):
    prev = store.db_path()
    try:
        store.set_db_path(str(tmp_path / "video.db"))
        store.init_db()
        script = store.create_script("flash", {"title": "初始标题"})
        store.add_version(script["id"], title="v1", sections=[{"title": "一", "paragraphs": [{"text": "甲"}]}],
                          length_check={}, meta={}, edit_type="generate")

        rev1 = store.db_revision()
        first = store.current_versions([script["id"]])
        assert first[script["id"]]["title"] == "v1"
        assert store.db_revision() == rev1

        # Adding v2 writes through connect(write=True), bumping db_revision immediately.
        store.add_version(script["id"], title="v2-新标题", sections=[{"title": "一", "paragraphs": [{"text": "乙"}]}],
                          length_check={}, meta={}, edit_type="manual")
        rev2 = store.db_revision()
        assert rev2 != rev1
        second = store.current_versions([script["id"]])
        assert second[script["id"]]["title"] == "v2-新标题"
    finally:
        store.set_db_path(prev)


def test_read_cache_hits_and_invalidates():
    read_cache.invalidate("test_ns")
    calls = {"n": 0}

    def compute():
        calls["n"] += 1
        return {"count": calls["n"]}

    assert read_cache.cached("test_ns", ("k1",), 15.0, compute) == {"count": 1}
    assert read_cache.cached("test_ns", ("k1",), 15.0, compute) == {"count": 1}
    assert read_cache.cached("test_ns", ("k2",), 15.0, compute) == {"count": 2}
    read_cache.invalidate("test_ns")
    assert read_cache.cached("test_ns", ("k1",), 15.0, compute) == {"count": 3}


def test_read_cache_single_flight_coalesces_concurrent_misses():
    import threading
    import time

    read_cache.invalidate("sf_ns")
    calls = {"n": 0}
    barrier = threading.Barrier(6)

    def compute():
        calls["n"] += 1
        time.sleep(0.05)
        return {"value": calls["n"]}

    results: list[dict] = []

    def worker():
        barrier.wait()
        results.append(read_cache.cached("sf_ns", ("shared",), 15.0, compute))

    threads = [threading.Thread(target=worker) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5)
    assert len(results) == 6
    assert all(r == {"value": 1} for r in results)
    assert calls["n"] == 1


def test_read_cache_stale_while_revalidate_serves_stale_and_refreshes():
    import time

    read_cache.invalidate("swr_ns")
    calls = {"n": 0}

    def compute():
        calls["n"] += 1
        return {"v": calls["n"]}

    assert read_cache.cached("swr_ns", ("k",), 0.05, compute, stale_seconds=2.0) == {"v": 1}
    time.sleep(0.08)
    # Past TTL but within stale_seconds: returns stale value immediately and refreshes in background.
    assert read_cache.cached("swr_ns", ("k",), 0.05, compute, stale_seconds=2.0) == {"v": 1}
    for _ in range(40):
        time.sleep(0.02)
        val = read_cache.cached("swr_ns", ("k",), 5.0, compute, stale_seconds=2.0)
        if val == {"v": 2}:
            break
    assert val == {"v": 2}
    assert calls["n"] == 2


def test_heartbeat_keeps_db_revision_and_current_versions_warm(tmp_path):
    prev = store.db_path()
    try:
        store.set_db_path(str(tmp_path / "video.db"))
        store.init_db()
        script = store.create_script("flash", {"title": "初始标题"})
        store.add_version(script["id"], title="v1", sections=[{"title": "一", "paragraphs": [{"text": "甲"}]}],
                          length_check={}, meta={}, edit_type="generate")
        assert store.current_versions([script["id"]])[script["id"]]["title"] == "v1"
        rev_before = store.db_revision()
        vrev_before = store._versions_revision()

        store.touch_script(script["id"])
        assert store.db_revision() == rev_before
        assert store._versions_revision() == vrev_before

        # Non-version script status update bumps db_revision (lists refresh) but keeps version cache warm.
        store.update_script(script["id"], status="DRAFT")
        assert store.db_revision() != rev_before
        assert store._versions_revision() == vrev_before

        # New version invalidates both.
        store.add_version(script["id"], title="v2", sections=[{"title": "一", "paragraphs": [{"text": "乙"}]}],
                          length_check={}, meta={}, edit_type="manual")
        assert store._versions_revision() != vrev_before
        assert store.current_versions([script["id"]])[script["id"]]["title"] == "v2"
    finally:
        store.set_db_path(prev)


def test_report_has_content_handles_v2_quiet_scan_receipt_and_empty_body(tmp_path):
    import json
    from core.video import topic_store

    report = tmp_path / "2026-12-01.md"
    report.write_text("---\ntitle: 测试\n---\n\n# 正常报告\n\n具体正文内容。\n", encoding="utf-8")
    assert topic_store.report_has_content(None, "2026-12-01.md", str(tmp_path)) is True

    receipt = tmp_path / "2026-12-01.scan-receipt.json"
    receipt.write_text(json.dumps({"status": "no_material_updates"}), encoding="utf-8")
    assert topic_store.report_has_content(None, "2026-12-01.md", str(tmp_path)) is False

    receipt.unlink()
    report.write_text("---\ntitle: 测试\n---\n\n本次暂无新题材。\n", encoding="utf-8")
    assert topic_store.report_has_content(None, "2026-12-01.md", str(tmp_path)) is False


def test_list_scripts_http_returns_valid_json_with_and_without_gzip(monkeypatch):
    import gzip
    import json
    from starlette.requests import Request
    from web.routes import video as vr

    read_cache.invalidate()
    sample = [{"id": f"s{i}", "title": "标题" * 20} for i in range(40)]
    monkeypatch.setattr(vr, "list_scripts", lambda **kw: sample)

    def _req(encoding: str = "") -> Request:
        headers = [(b"accept-encoding", encoding.encode())] if encoding else []
        return Request({"type": "http", "method": "GET", "path": "/api/video/scripts", "headers": headers})

    resp_gz = vr.list_scripts_http(_req("gzip, deflate"), user={})
    assert resp_gz.headers.get("content-encoding") == "gzip"
    assert json.loads(gzip.decompress(resp_gz.body).decode("utf-8")) == sample

    resp_plain = vr.list_scripts_http(_req(""), user={})
    assert "content-encoding" not in resp_plain.headers
    assert json.loads(resp_plain.body.decode("utf-8")) == sample
