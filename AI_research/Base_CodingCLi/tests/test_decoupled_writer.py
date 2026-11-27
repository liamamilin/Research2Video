"""Unit tests for 4-stage context-decoupled writer (core/video/decoupled_writer.py)."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from core.video import columns, credibility, decoupled_writer, narration_stance, recipes
from web.services.video_autopilot import _run_dispatch_order


@dataclass
class _FakeResponse:
    content: str
    model: str = "deepseek-v4.1-flash"


class _FakeClient:
    def __init__(self, replies: list[str]):
        self._replies = list(replies)
        self.prompts: list[str] = []
        self.usage = {"total_tokens": 500}
        self.model_switches: list = []

    def chat(self, messages, temperature=0.3):
        self.prompts.append(messages[-1]["content"])
        return _FakeResponse(content=self._replies.pop(0))

    def close(self):
        pass


def test_clean_script_markdown_strips_labels_and_guillemets():
    raw = "**标题：** 《测试主标题》\n\n**口播正文：**\n第一段正文。\n\n---\n\n第二段正文。\n"
    title, paras = decoupled_writer.clean_script_markdown(raw)
    assert title == "测试主标题"
    assert paras == ["第一段正文。", "第二段正文。"]


def test_decoupled_writer_context_isolation_persona_and_gates(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(
        decoupled_writer.narrator,
        "load",
        lambda config_dir=None: {
            "name": "洛洛",
            "opening_greeting": "大家好",
            "introduce": "我是洛洛。",
            "farewell": "我是洛洛，我们下期见。",
        },
    )

    source_report = (
        "## 一、覆盖角度速览\n概览\n\n"
        "## 二、候选资讯卡\n"
        "### 1. 秘密原卡编号 SECRET_CARD_TOKEN_999\n"
        "核心事实：某芯片出口新规生效，交付受阻。[来源](https://example.com/a)\n"
    )
    draft_reply = "AI硬件进入合规实操期\n\n第一段开场钩子。大家好，我是洛洛。\n\n目前三家公司都没回应，消息还停在知情人士层面。\n\n这些研究里，有的还是预印本，还没经过同行评审，先当趋势看。我是洛洛，我们下期见。"
    review_reply = "1. 节奏不错，稍微收紧第二段。"
    rewritten_reply = "AI硬件进入合规实操期\n\n第一段开场钩子。大家好，我是洛洛。\n\n目前三家公司都没回应，消息还停在知情人士层面。\n\n这些研究里，有的还是预印本，还没经过同行评审，先当趋势看。我是洛洛，我们下期见。"
    fc_reply = (
        "VERDICT: PASS\n"
        "NOTES: 无事实或口径偏差\n"
        "=== FINAL_SCRIPT ===\n"
        + rewritten_reply
    )
    chap_reply = '{"chapters": [{"title": "合规与关税风向", "start": 0, "end": 2}, {"title": "服务端效率", "start": 2, "end": 3}]}'
    headline_reply = (
        '{"title": "AI硬件合规落地：三家公司暂未回应，服务端效率先提速", '
        '"douyin_title": "AI硬件合规落地，三家公司暂未回应", '
        '"cover_headline": "AI硬件合规落地", '
        '"reason": "亮出核心主体与事件反差"}'
    )

    fake = _FakeClient([draft_reply, review_reply, rewritten_reply, fc_reply, chap_reply, headline_reply])
    col = SimpleNamespace(key="news_digest_v2", topic_kind="roundup", voice_id="voxcpm_anchor", script_style="")

    with patch("core.video.decoupled_writer.LLMClient", return_value=fake):
        written = decoupled_writer.write(
            report=source_report,
            column=col,
            topic={"title": "资讯速览"},
            llm_config=SimpleNamespace(model="deepseek-v4.1-flash"),
            config_dir=str(tmp_path),
        )

    # Context decoupling invariant: Stage 2 (review), Stage 3 (rewrite), Stage 6 (headline) MUST NOT see raw source report!
    assert len(fake.prompts) == 6
    assert "SECRET_CARD_TOKEN_999" in fake.prompts[0]
    assert "SECRET_CARD_TOKEN_999" not in fake.prompts[1]
    assert "SECRET_CARD_TOKEN_999" not in fake.prompts[2]
    assert "SECRET_CARD_TOKEN_999" in fake.prompts[3]
    assert "SECRET_CARD_TOKEN_999" not in fake.prompts[5]

    # Persona injected into Stage 1 & preserved in Stage 3
    assert "洛洛" in fake.prompts[0]
    assert "洛洛" in fake.prompts[2]

    # Verbatim chapterization check + Stage 6 multi-platform headline
    assert written.title == "AI硬件合规落地：三家公司暂未回应，服务端效率先提速"
    assert written.meta["headline"]["before"] == "AI硬件进入合规实操期"
    assert written.meta["headline"]["douyin_title"] == "AI硬件合规落地，三家公司暂未回应"
    assert written.meta["headline"]["cover_headline"] == "AI硬件合规落地"
    assert written.meta["headline"]["applied"] is True
    assert [s["title"] for s in written.sections] == ["合规与关税风向", "服务端效率"]
    all_paras = [p["text"] for s in written.sections for p in s["paragraphs"]]
    assert all_paras == [
        "第一段开场钩子。大家好，我是洛洛。",
        "目前三家公司都没回应，消息还停在知情人士层面。",
        "这些研究里，有的还是预印本，还没经过同行评审，先当趋势看。我是洛洛，我们下期见。",
    ]

    # Downstream auto-approval gates compatibility (credibility + narration_stance)
    version = {"sections": written.sections, "meta": written.meta, "length_check": written.length_check}
    cred = credibility.label(version)
    assert cred["tier"] == "generated"
    assert narration_stance.auto_approval_hold(version) == ""


def test_v2_recipes_validate_cleanly_in_repo():
    repo_cfg = Path(__file__).resolve().parents[1] / "config"
    loaded = recipes.load(str(repo_cfg))
    for key in ("news_digest_v2", "deep_research_v2"):
        assert key in loaded, f"missing recipe {key}"
        assert not loaded[key].error, f"recipe {key} error: {loaded[key].error}"
    cols = columns.load(str(repo_cfg))
    assert cols["news_digest_v2"].writer == "decoupled_v1"
    assert cols["deep_research_v2"].writer == "decoupled_v1"


def test_autopilot_dispatch_order_prioritizes_news_over_deep_research():
    deep_older = {
        "started_at": "2026-11-26T08:00:00+08:00",
        "spec": {"job": "v2_gray/ai_deep_research_v2", "picks": [{"column": "deep_research_v2"}]},
    }
    news_newer = {
        "started_at": "2026-11-26T09:00:00+08:00",
        "spec": {"job": "v2_gray/ai_news_digest_v2", "picks": [{"column": "news_digest_v2"}]},
    }
    ordered = sorted([deep_older, news_newer], key=_run_dispatch_order)
    assert ordered[0] is news_newer
    assert ordered[1] is deep_older


def test_narration_stance_broken_join_no_false_positive_and_reports_location():
    # Normal Chinese "不是……第一，而是……" must NEVER trigger broken_join.
    normal = "这周最反常识的一幕，不是哪家模型又拿了第一，而是地面数据中心还在为电和审批排队。"
    assert not narration_stance.broken_join(normal)
    assert narration_stance.defects(normal) == []

    # True sentence-start dangling ordinal "第二，而……" still triggers and reports exact location.
    broken_ver = {
        "sections": [{"title": "价格对比", "paragraphs": [{"text": "第二，而 Gemini 在免费版里就有入口。"}]}],
        "meta": {},
    }
    msg = narration_stance.narration_problem(broken_ver)
    assert "第 1 节「价格对比」第 1 段" in msg
    assert "第二，而" in msg

    # decoupled_v1 scripts are exempt from legacy narration_stance hard gates.
    v2_ver = {**broken_ver, "meta": {"generation": "decoupled_v1"}}
    assert narration_stance.narration_problem(v2_ver) == ""
    assert narration_stance.auto_approval_hold(v2_ver) == ""
