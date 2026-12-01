"""The selection refinement must retain the research Job's own topic boundaries."""
import pytest

from core.video import audience_strategy as strategy
from tests.test_audience_rollout import chosen, MATERIAL


@pytest.mark.parametrize("job_name,scope", [
    ("chatgpt_acquisition/t09_updates", "只研究 ChatGPT 用户可用的变化；其他产品更新只能作比较背景"),
    ("chatgpt_acquisition/t05_comparison", "比较至少两家公司的 AI 产品，不限定为 ChatGPT"),
    ("ai_media/ai_tool_tutorials", "必须有具体输入、操作步骤和输出，专业教程保留前置条件"),
    ("science/science_weekly", "解释实验现象和机制，不改写为购买软件建议"),
])
def test_both_selection_passes_receive_job_scope_without_system_configuration(monkeypatch, job_name, scope):
    requests = []
    class Client:
        usage = {}
        def __init__(self, *args, **kwargs): pass
        def close(self): pass

    def model(client, system, user, *args, **kwargs):
        requests.append((system, user))
        return chosen()

    monkeypatch.setattr("core.llm.LLMClient", Client)
    monkeypatch.setattr(strategy, "call_json", model)
    job = {"_file": job_name, "content_strategy": strategy.MARKER,
           "name": "原栏目名称", "description": "原栏目要回答的问题", "keywords": ["指定对象"],
           "prompt": scope, "unrelated_setting": "must-not-be-forwarded"}
    report, detail = strategy.prepare_report(job, "# 已有研究\n原研究底稿", MATERIAL, object())
    assert len(requests) == 2
    for system, user in requests:
        assert scope in user
        assert "原栏目名称" in user and "原栏目要回答的问题" in user and "指定对象" in user
        assert "must-not-be-forwarded" not in user
    assert detail.get("status") != "kept_original"
    assert detail["candidate_count"] == 1
    assert "原栏目名称" not in report  # instructions are context, not manuscript material


def test_covered_history_is_injected_into_both_selection_passes_and_built_from_video_db(monkeypatch, tmp_path):
    from core.engine import ResearchEngine
    from core.video import store

    # 1. Build a small isolated workspace with production binding + video.db rows
    (tmp_path / "config" / "production").mkdir(parents=True)
    (tmp_path / "jobs" / "ai_media").mkdir(parents=True)
    (tmp_path / "jobs" / "ai_media" / "ai_tool_tutorials.yaml").write_text(
        "name: AI 工具教程\noutput: output/ai_tutorial/{date}.md\n", encoding="utf-8"
    )
    (tmp_path / "config" / "production" / "ai_tool_tutorials.yaml").write_text(
        "name: AI 工具教程\njob: ai_media/ai_tool_tutorials\nrecipe: chatgpt_acquisition\nauto: 1\n",
        encoding="utf-8",
    )
    prev_db = store.db_path()
    try:
        store.set_db_path(str(tmp_path / "state" / "video.db"))
        store.init_db()
        s_ok = store.create_script(
            "chatgpt_acquisition",
            {"title": "Qoder Worktree 隔离修改", "story": {"title": "Qoder Worktree 隔离修改"}},
            production="ai_tool_tutorials",
        )
        store.update_script(s_ok["id"], status="APPROVED")
        s_skip = store.create_script(
            "chatgpt_acquisition",
            {"title": "已被跳过的重复题"},
            production="ai_tool_tutorials",
        )
        store.update_script(s_skip["id"], status="SKIPPED")
    finally:
        store.set_db_path(prev_db)

    eng = ResearchEngine.__new__(ResearchEngine)
    eng.workspace_dir = str(tmp_path)
    eng.config_dir = str(tmp_path / "config")
    eng.jobs_dir = str(tmp_path / "jobs")
    eng.sys = {}

    covered = eng._covered_videos_block("ai_media/ai_tool_tutorials")
    assert "Qoder Worktree 隔离修改" in covered
    assert "已被跳过的重复题" not in covered

    # 2. Both selection passes receive covered_history
    seen_users = []

    class Client:
        usage = {}
        def __init__(self, *args, **kwargs): pass
        def close(self): pass

    def model(client, system, user, *args, **kwargs):
        seen_users.append(user)
        return chosen()

    monkeypatch.setattr("core.llm.LLMClient", Client)
    monkeypatch.setattr(strategy, "call_json", model)
    job = {"_file": "ai_media/ai_tool_tutorials", "content_strategy": strategy.MARKER, "name": "AI 工具教程"}
    strategy.prepare_report(job, "# 原稿", MATERIAL, object(), covered_history=covered)
    assert len(seen_users) == 2
    assert all("Qoder Worktree 隔离修改" in u for u in seen_users)

