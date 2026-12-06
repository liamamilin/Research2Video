"""Regression tests for senior-architect review fixes across AutoVideo g2/g3."""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from uuid import uuid4

import pytest

from g2 import incremental_render
from g3 import app as g3_app
from g3.config import Settings
from g3.store import JobStore, PRESERVED_OPTION_KEYS, StoreError


def _sample_request(title: str = "测试任务", key: str | None = None) -> dict:
    req = {
        "title": title,
        "source_text": "这是一段用于验证架构修复的测试讲稿，内容简洁明确，用来确认入库、并发和状态守卫行为正确。" * 2,
        "target_duration_sec": 30,
        "theme": "minimal_dark",
        "voice_id": "zf_xiaoxiao",
        "video_form": "knowledge_cards",
        "duration_mode": "fixed",
    }
    if key is not None:
        req["idempotency_key"] = key
    return req


def test_create_job_prepares_workspace_outside_sqlite_write_lock(tmp_path: Path, monkeypatch):
    """Heavy I/O inside create_job() must not block concurrent worker DB updates."""
    store = JobStore(tmp_path)
    store.initialize()

    running_id = str(uuid4())
    store.create_job(running_id, _sample_request("先运行的任务"))
    claimed = store.claim_next()
    assert claimed is not None and claimed["job_id"] == running_id

    entered = threading.Event()
    release = threading.Event()

    from g3 import music_assets

    real_freeze = music_assets.freeze

    def slow_freeze(data_dir, input_dir, request):
        entered.set()
        assert release.wait(timeout=5.0), "concurrent update_stage never completed while freeze was running"
        return real_freeze(data_dir, input_dir, request)

    monkeypatch.setattr(music_assets, "freeze", slow_freeze)

    second_id = str(uuid4())
    created_holder: list[dict] = []
    errors: list[BaseException] = []

    def submit_second():
        try:
            created_holder.append(store.create_job(second_id, _sample_request("并发提交的任务")))
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    t = threading.Thread(target=submit_second)
    t.start()
    assert entered.wait(timeout=5.0)
    # If create_job held BEGIN IMMEDIATE, this would block until release/timeout.
    store.update_stage(running_id, claimed["attempt_no"], "VOICE_ALIGN", "RUNNING")
    release.set()
    t.join(timeout=5.0)

    assert not errors
    assert len(created_holder) == 1 and created_holder[0]["job_id"] == second_id
    assert store.get_job(running_id)["active_stage"] == "PLAN"


def test_store_state_guards_reject_stale_attempt_and_terminal_cancel(tmp_path: Path):
    store = JobStore(tmp_path)
    store.initialize()

    jid = str(uuid4())
    store.create_job(jid, _sample_request("状态守卫测试"))
    claimed = store.claim_next()
    assert claimed is not None

    # Stale attempt_no must not complete or cancel a running attempt.
    assert store.mark_completed(jid, claimed["attempt_no"] + 1, []) is False
    store.mark_cancelled(jid, claimed["attempt_no"] + 1)
    assert store.get_job(jid)["status"] == "RUNNING"

    # Completing with real attempt succeeds; subsequent cancel raises INVALID_STATE.
    assert store.mark_completed(jid, claimed["attempt_no"], []) is True
    assert store.get_job(jid)["status"] == "COMPLETED"
    with pytest.raises(StoreError) as exc_info:
        store.request_cancel(jid)
    assert exc_info.value.code == "INVALID_STATE"


def test_artifact_pattern_allows_jpg_and_settings_data_dir_reads_env_dynamically(tmp_path: Path, monkeypatch):
    assert g3_app.ARTIFACT_NAME_PATTERN.fullmatch("package-contact-sheet.jpg") is not None
    assert "illustration_style" in PRESERVED_OPTION_KEYS

    custom = tmp_path / "dynamic-data"
    monkeypatch.setenv("AUTOVIDEO_DATA_DIR", str(custom))
    assert Settings().data_dir == custom


def test_incremental_window_rejects_recap_dependency_and_illustrated_explainer():
    base_ir = {
        "video": {"fps": 30},
        "narration": {"segments": []},
        "style": {"preset": "minimal_light"},
        "presentation": {"preset": "explanation"},
        "assets": [],
        "scenes": [
            {"id": "s1", "component": "concept_reveal", "props": {"title": "旧标题"}},
            {"id": "s2", "component": "concept_reveal", "props": {"title": "后续", "story": {"recap": ["s1"]}}},
        ],
    }
    revised_ir = json.loads(json.dumps(base_ir))
    revised_ir["scenes"][0]["props"]["title"] = "新标题"
    compiled = {
        "total_frames": 300,
        "presentation": {"preset": "explanation"},
        "scenes": [
            {"id": "s1", "start_frame": 0, "end_frame": 150, "props": {}},
            {"id": "s2", "start_frame": 150, "end_frame": 300, "props": {}},
        ],
    }
    window, reason = incremental_render.plan_incremental_window(base_ir, revised_ir, compiled, compiled, "s1")
    assert window is None
    assert reason == "recap_depends_on_target:s2"

    illustrated = json.loads(json.dumps(compiled))
    illustrated["presentation"] = {"preset": "illustrated_explainer"}
    window2, reason2 = incremental_render.plan_incremental_window(base_ir, revised_ir, illustrated, illustrated, "s1")
    assert window2 is None
    assert reason2 == "illustrated_explainer_chapter_span"
