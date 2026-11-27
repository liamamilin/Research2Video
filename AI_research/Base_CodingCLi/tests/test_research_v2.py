"""Unit tests for opt-in v2 OpenCode research workflows (core/research_v2.py)."""
from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from core import opencode_pipeline, research_v2, system_schema


class _FakeEngine:
    def __init__(self, workspace_dir: Path, reported: str = ""):
        self.workspace_dir = str(workspace_dir)
        self._cancel = None
        self._reported = reported
        self.phases: list[dict] = []

    def _now(self) -> datetime:
        return datetime(2026, 11, 26, 10, 0, 0)

    def _reported_events(self, job_name: str | None = None) -> str:
        return self._reported

    def _progress(self, event: dict) -> None:
        self.phases.append(event)


SAMPLE_SCAN = """## 一、覆盖角度速览
- 头部公司：英伟达暂停对东南亚出货。

## 二、候选资讯卡

### 1. Nvidia 暂停向东南亚四国发 AI 服务器
- 发生日期：2026-11-25【已读原页】
- 核心事实：暂停向马新泰印尼出货。
- 来源：[FT](https://example.com/fresh-ft)

## 三、旧闻/已报排除
| 事件 | 原因 |
|---|---|
| 旧闻示例 [OldLink](https://example.com/excluded-old) | 已报，排除 |

## 四、深度研究选题推荐

### 选题 1：Nvidia 复职背后的政府背书是什么？
一句话核心张力：董事会说有政府高层输入，但 DOJ 未正式调查。
已确认一手来源：https://example.com/fresh-hearing
"""


def test_opt_in_isolation_from_legacy_opencode_pipeline():
    global_cfg = {"enabled": True, "pipeline_mode": "opencode_topic_v1"}
    legacy_job = {"name": "legacy_job", "prompt": "hi"}
    scan_job = {"name": "scan", "research_mode": "news_scan_v1"}
    deep_job = {"name": "deep", "research_mode": "deep_research_v1"}

    assert not research_v2.enabled(legacy_job, global_cfg)
    assert opencode_pipeline.enabled(legacy_job, global_cfg)

    assert research_v2.enabled(scan_job, global_cfg)
    assert not opencode_pipeline.enabled(scan_job, global_cfg)

    assert research_v2.enabled(deep_job, global_cfg)
    assert not opencode_pipeline.enabled(deep_job, global_cfg)


def test_split_news_scan_strips_excluded_urls_and_parses_deep_candidates():
    parsed = research_v2.split_news_scan_output(SAMPLE_SCAN)
    assert not parsed["quiet"]
    assert "https://example.com/fresh-ft" in parsed["clean_report"]
    assert "https://example.com/excluded-old" not in parsed["clean_report"]
    assert "旧闻/已报排除" not in parsed["clean_report"]
    assert "https://example.com/excluded-old" in parsed["excluded_section"]
    assert len(parsed["deep_candidates"]) == 1
    assert parsed["deep_candidates"][0]["title"] == "Nvidia 复职背后的政府背书是什么？"


def test_news_scan_quiet_window_returns_empty_report_and_writes_receipt(tmp_path: Path):
    engine = _FakeEngine(tmp_path)
    out_md = tmp_path / "output" / "scan.md"
    job = {"_file": "v2_gray/ai_news_digest_v2", "research_mode": "news_scan_v1", "topic": "AI"}
    quiet_output = "## 一、覆盖角度速览\n无\n\n## 二、候选资讯卡\nNO_MATERIAL_UPDATES\n" + (" " * 120)

    with patch("core.research_v2.opencode_cli.run", return_value=(quiet_output, {"model": "test", "usage": {"total_tokens": 10}})):
        report, material, receipt = research_v2.run(engine, job, {"enabled": True}, output_path=str(out_md))

    assert report == ""
    assert material == ""
    assert receipt["status"] == "no_material_updates"
    assert Path(receipt["artifact_path"]).is_file()


def test_news_scan_saves_clean_urls_and_upstream_candidate_pointer(tmp_path: Path):
    engine = _FakeEngine(tmp_path, reported="- [2026-11-24] 某旧闻")
    out_md = tmp_path / "output" / "scan.md"
    job = {"_file": "v2_gray/ai_news_digest_v2", "research_mode": "news_scan_v1", "topic": "AI"}

    with patch("core.research_v2.opencode_cli.run", return_value=(SAMPLE_SCAN, {"model": "m", "usage": {"total_tokens": 100}})):
        report, _, receipt = research_v2.run(engine, job, {"enabled": True}, output_path=str(out_md))

    assert receipt["status"] == "ok"
    assert receipt["urls"] == ["https://example.com/fresh-ft"]
    assert "excluded-old" not in report
    ptr = tmp_path / "state" / "research_v2" / "v2_gray_ai_news_digest_v2_latest_candidates.json"
    assert ptr.is_file()
    saved = json.loads(ptr.read_text(encoding="utf-8"))
    assert saved["candidates"][0]["title"] == "Nvidia 复职背后的政府背书是什么？"


def test_deep_research_patch_pass_and_drop_paths(tmp_path: Path):
    engine = _FakeEngine(tmp_path)
    out_md = tmp_path / "output" / "deep.md"
    job = {
        "_file": "v2_gray/ai_deep_research_v2",
        "research_mode": "deep_research_v1",
        "topic_brief": "### 选题 1：测试深挖题\n核心张力：A vs B。",
    }
    draft = ("# 深度报告初稿\n" + "正文证据与机制拆解 [来源](https://example.com/p1)。\n" * 35)
    patched = ("# 深度报告修补版\n" + "修正后的完整证据 [来源](https://example.com/p2)。\n" * 35)

    # PATCH -> runs Step 4 once
    calls = [
        (draft, {"model": "m", "usage": {"total_tokens": 200}}),
        ("VERDICT: PATCH\nSUMMARY: 需要修正一处口径。\n- 详情" + ("x" * 90), {"model": "m", "usage": {"total_tokens": 50}}),
        (patched, {"model": "m", "usage": {"total_tokens": 210}}),
    ]
    with patch("core.research_v2.opencode_cli.run", side_effect=calls):
        report, _, receipt = research_v2.run(engine, job, {"enabled": True}, output_path=str(out_md))
    assert receipt["status"] == "ok"
    assert receipt["verdict"] == "PATCH"
    assert "深度报告修补版" in report
    assert receipt["usage"]["total_tokens"] == 460

    # PASS -> skips Step 4
    calls_pass = [
        (draft, {"model": "m", "usage": {"total_tokens": 200}}),
        ("VERDICT: PASS\nSUMMARY: 证据扎实无硬伤。" + ("x" * 90), {"model": "m", "usage": {"total_tokens": 40}}),
    ]
    with patch("core.research_v2.opencode_cli.run", side_effect=calls_pass):
        report_p, _, receipt_p = research_v2.run(engine, job, {"enabled": True}, output_path=str(out_md))
    assert receipt_p["verdict"] == "PASS"
    assert "深度报告初稿" in report_p

    # DROP -> returns empty report and status="dropped"
    calls_drop = [
        (draft, {"model": "m", "usage": {"total_tokens": 200}}),
        ("VERDICT: DROP\nSUMMARY: 核心前提为旧闻，不可挽救。" + ("x" * 90), {"model": "m", "usage": {"total_tokens": 40}}),
    ]
    with patch("core.research_v2.opencode_cli.run", side_effect=calls_drop):
        report_d, _, receipt_d = research_v2.run(engine, job, {"enabled": True}, output_path=str(out_md))
    assert report_d == ""
    assert receipt_d["status"] == "dropped"
    assert receipt_d["verdict"] == "DROP"


def test_system_schema_accepts_v2_timeouts():
    before = {"gather": {"opencode_cli": {"enabled": True}}}
    after = {
        "gather": {
            "opencode_cli": {
                "enabled": True,
                "v2_scan_timeout_seconds": 900,
                "v2_deep_timeout_seconds": 1200,
                "v2_review_timeout_seconds": 900,
            }
        }
    }
    system_schema.validate_system_change(before, after)


def test_engine_skips_quiet_news_scan_without_writing_markdown(tmp_path: Path, monkeypatch):
    from core import state as state_mod
    from core.engine import ResearchEngine
    from core.state import StateManager

    monkeypatch.chdir(tmp_path)
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "system.yaml").write_text("gather:\n  opencode_cli:\n    enabled: true\n", encoding="utf-8")
    (tmp_path / "jobs" / "v2_gray").mkdir(parents=True)
    (tmp_path / "jobs" / "v2_gray" / "quiet_scan.yaml").write_text(
        "name: Quiet Scan\nenabled: true\nresearch_mode: news_scan_v1\ntopic: AI\n"
        "prompt: scan\noutput: output/v2_gray/{date}_quiet.md\n",
        encoding="utf-8",
    )
    state_mod.use_state_dir(str(tmp_path / "state"))
    monkeypatch.setattr("core.opencode_cli.available", lambda cfg=None: True)
    monkeypatch.setattr(
        "core.research_v2.opencode_cli.run",
        lambda *a, **kw: ("## 二、候选资讯卡\nNO_MATERIAL_UPDATES", {"model": "m", "usage": {}}),
    )

    eng = ResearchEngine(
        config_dir=str(tmp_path / "config"),
        jobs_dir=str(tmp_path / "jobs"),
        workspace_dir=str(tmp_path),
    )
    out = eng.run_job("v2_gray/quiet_scan")
    assert out is None
    assert not list((tmp_path / "output").rglob("*.md"))
    assert StateManager.get("v2_gray/quiet_scan")["last_status"] == "skipped"


def test_upstream_brief_tracks_consumed_titles_and_staleness(tmp_path: Path):
    ptr = research_v2._candidates_pointer(str(tmp_path), "v2_gray/ai_news_digest_v2")
    research_v2._save_receipt(ptr, {
        "job": "v2_gray/ai_news_digest_v2",
        "date": "2026-11-27",
        "candidates": [
            {"index": 1, "title": "选题甲", "brief": "甲的完整深挖简报" * 10},
            {"index": 2, "title": "选题乙", "brief": "乙的完整深挖简报" * 10},
        ],
        "consumed_titles": [],
    })

    first = research_v2._load_upstream_brief(str(tmp_path), "v2_gray/ai_news_digest_v2", today="2026-11-27")
    assert first is not None and first["title"] == "选题甲"

    second = research_v2._load_upstream_brief(str(tmp_path), "v2_gray/ai_news_digest_v2", today="2026-11-27")
    assert second is not None and second["title"] == "选题乙"

    third = research_v2._load_upstream_brief(str(tmp_path), "v2_gray/ai_news_digest_v2", today="2026-11-27")
    assert third is None

    # Stale pointer (>2 days old) is ignored so deep_research falls back to a fresh 7-day scan.
    research_v2._save_receipt(ptr, {
        "job": "v2_gray/ai_news_digest_v2",
        "date": "2026-11-20",
        "candidates": [{"index": 1, "title": "旧选题", "brief": "旧简报" * 10}],
        "consumed_titles": [],
    })
    assert research_v2._load_upstream_brief(str(tmp_path), "v2_gray/ai_news_digest_v2", today="2026-11-27") is None
