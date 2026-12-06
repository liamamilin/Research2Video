"""Opt-in v2 OpenCode research workflows: ``news_scan_v1`` and ``deep_research_v1``.

Activated strictly per Job YAML via:
- ``research_mode: news_scan_v1`` — Unified Step 1 broad scan with primary-page
  date verification, cross-day ``reported_events`` deduplication, sequel tagging
  (``【续集】``), quiet-window handling (``NO_MATERIAL_UPDATES``), and clean
  separation of excluded old news into a sibling receipt JSON so ``source_card``
  and ``core/events.py`` only see accepted current sources.
- ``research_mode: deep_research_v1`` — 4-stage deep research pipeline validated
  in ``spec/insight-report-workflow-experiments-20261126.md``:
    Step 1 Broad scan (or explicit/upstream brief) ->
    Step 2 Unbudgeted single-topic deep dive (1200s timeout, 1 retry, Python unit check) ->
    Step 3 Clean-context independent review (PASS / PATCH / DROP) ->
    Step 4 Author verification & single-round patch (only on PATCH).

Legacy jobs without these ``research_mode`` values are completely untouched.
"""
from __future__ import annotations

import json
import logging
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import Any

from . import opencode_cli
from .errors import CancelledError
from .fileio import atomic_write
from .provenance import extract_urls

logger = logging.getLogger(__name__)

NEWS_SCAN_MODE = "news_scan_v1"
DEEP_RESEARCH_MODE = "deep_research_v1"
MODES = frozenset({NEWS_SCAN_MODE, DEEP_RESEARCH_MODE})
VERSION = 1

DEFAULT_SCAN_TIMEOUT = 900
DEFAULT_DEEP_TIMEOUT = 1200
DEFAULT_REVIEW_TIMEOUT = 900
NO_MATERIAL_MARKER = "NO_MATERIAL_UPDATES"


# ---------------------------------------------------------------------------
# Prompt templates (soft constraints, quality-first, empirically validated v1.1)
# ---------------------------------------------------------------------------

NEWS_SCAN_PROMPT = """今天是 {date}。
主题：{topic}。时间窗口：{window}。

本轮是【第一步：广度扫描与避重选题】。目标是给后续「资讯合集（资讯速览）」提供准确、无重复的新鲜候选池，并顺带标出真正值得单独立项的「深度研究」候选。质量优先：你可以按需要多搜、多读原页。

一、近期已报清单（严格避重与续集区分）
以下事件我们在前几天已经报过：
{reported_events}

避重纪律：
- **纯重复一律排除**：如果某条新闻只是前几天已报事件的媒体转载、二次评论或换壳重炒，**绝不要**放进「二、候选资讯卡」，直接放进「三、旧闻/已报排除」。
- **真续集才收，且标清增量**：只有当已报事件在本次时间窗口内出现了**确凿的新进展、新数据、新监管动作或结果反转**时，才可收入候选卡，并在标题前标注 `【续集】`，核心事实重点写“最新发生了什么变化”，前情一句带过即可。

二、扫描与日期纪律
1. 覆盖面：尽量兼顾头部机构/公司一手动作、行业数据/财报/论文/实测、争议/风险/反面事件、商业化/成本/政策/标准变化。某切面本窗口没有新动态就写“本窗口未发现”，绝不硬凑。
2. 日期纪律：每张卡的“发生日期”必须是你在原始页面上读到的发布/披露/发生日期，严格区分事件发生日与媒体二次报道日（播客/采访/论文注意区分录制/提交日与页面发布日）；窗口前的旧闻绝不进候选卡。每张卡标注【已读原页】或【仅见搜索摘要】。
3. 宁缺毋滥（允许冷清期）：有多少真正有信息增量的新动态就写几张卡，绝不为凑数拉旧闻或公关通稿。如果整个窗口确实没有任何够分量的新动态，请在「二、候选资讯卡」下明确写 `NO_MATERIAL_UPDATES`。
4. 每张候选卡包含：标题（续集标 `【续集】`）；发生日期及核实程度；说清核心事实（含关键数字/主体/机制）；初步看点；附一手优先来源链接。

三、深度研究推荐（可选，宁缺毋滥，不设数量配额）
仅当本窗口确有值得做独立深度研究的反常识且有时效价值的选题时，有多少真正够格的独立大题就列多少个（依次标 `### 选题 1：`、`### 选题 2：`……），没有够格的就写“本窗口无新增深度研究推荐”；既不为凑数硬加，也不因已经列了 1 个而漏掉同日同样够硬的其他独立大题。每题写清：
- 一句话核心张力（表面看是什么 vs 真正值得拆解的机制/矛盾是什么）
- 可挖性检查（已确认可打开并读到正文/数据的一手来源 + 缺失数据）
- 下一步深挖必须正面回答的关键硬问题（包含反例、成本、边界或风险维度）

四、输出结构（严格保留以下二级标题方便下游自动读取，严禁调用 write/edit 工具创建或修改任何本地文件）
- `## 一、覆盖角度速览`
- `## 二、候选资讯卡`
- `## 三、旧闻/已报排除`
- `## 四、深度研究选题推荐`

请用中文输出。
"""

DEEP_DIVE_PROMPT = """今天是 {date}。
本轮是【第二步：单题深度研究】。质量优先：你可以按需要充分检索、读透一手原始页面（SEC 财报/公告/FDA/arXiv 论文/官方工程博客/源码/社区实测），不必刻意压缩工具调用次数。

下面是本轮要深挖的唯一选题简报：
{brief}

研究与写作要求：
1. **逐一正面回答简报里的硬问题**：用一手原始数据、条款、机制和对比把张力拆透；不要回避反例、边界、口径差异或未公开的缺失项。
2. **一手核实与日期纪律**：关键数字、引号原话、发布/生效/录制日期尽量回到原始一手页面核对并附带可点击 Markdown 链接 `[来源名](https://...)`；拿不到一手或被付费墙挡住的，明确标出核实程度，绝不脑补编造。
3. **关键数值与单位换算必须用脚本验算**：文中涉及跨币种/量级换算（特别注意英文 `1 billion = 10 亿`，绝不能漏零写成 1 亿）、百分比变化、倍数或成本账时，优先用 bash/python 算一遍核实无误后再落笔。
4. **不要写成新闻汇编或口播稿**：写出一份逻辑严密、证据扎实、可直接支撑一期深度研究视频的中文深度研究报告（篇幅由机制复杂度和证据密度自然决定，不注水也不硬砍）。结构自然清晰，包含：核心结论、核心机制与证据拆解、反例与边界/未核实缺口、以及文末完整的来源清单。
5. **不要写入任何本地文件**：直接把完整 Markdown 研究报告输出在最终回复中。

请用中文输出。
"""

REVIEW_PROMPT = """今天是 {date}。
本轮是【第三步：独立洁净审稿】。你没有参与撰写下面这份深度研究报告，请以最挑剔、最诚实的事实核查与研究主编视角审读它，并可以主动检索/打开关键一手链接抽查核实。

重点检查 5 类致命或高危问题（没有就别硬挑小刺）：
1. **硬事实与数字/单位错误**：关键数字、百分比、币种量级（重点复核 `billion → 亿` 有没有少乘 10）、计算口径、归属主体有没有错。
2. **时间与因果错位**：是否把报道日期当成事件发生日、把播客发布日当成录制日、或把旧闻包装成新变化。
3. **过度推论与口径偷换**：是否把相对风险当绝对获益、把厂商自报或估算当独立实测、把未公开信息硬脑补成定论。
4. **核心硬问题回避或逻辑断层**：结论有没有被报告自己的反例打脸、最关键的矛盾是否被绕开。
5. **致命不可挽救缺陷**：只有在核心论点完全建立在假事实/过期旧闻上且无法通过修补成立时，才判 `DROP`。

严格按以下格式在开头给出判定，随后给出精炼具体的审稿意见（每条标明问题位置、核实依据与建议）：
VERDICT: PASS 或 PATCH 或 DROP
SUMMARY: 一两句话概括总评与最关键发现。

====== 待审深度研究报告 ======

{draft_report}
"""

PATCH_PROMPT = """今天是 {date}。
本轮是【第四步：作者独立复核与精准修补】（仅此一轮）。
下面有两份材料：你之前撰写的【深度研究报告初稿】，以及一位独立审稿人给出的【审稿意见】。

修补纪律（非常重要）：
1. **不要盲从审稿人**：对审稿人指出的每一条实质问题，亲自去核对一手原始页面后再决定是否采纳。审稿人说对的，彻底修干净；审稿人误判或过度吹毛求疵的，坚持原一手证据即可。
2. **新引入来源的二次自检**：如果为了修补而新查了任何网页/播客/财报/论文，**务必核清它的真实发生或录制日期**（不要把发布日当发生日），不要在修补时引入新的时间或数字错漏。
3. **数值与单位强制验算**：对所有修改或新增的金额、换算（牢记 `1 billion = 10 亿`）、百分比和账本计算，用 bash/python 复核一遍。
4. **保留整篇深度与完整来源链接**：不要因为修补把原有扎实论证删薄，也不要在正文中留下“根据审稿意见修改”这类内部痕迹。
5. **不要写入任何本地文件**：直接输出修补后的完整最终中文 Markdown 研究报告。

====== 深度研究报告初稿 ======

{draft_report}

====== 独立审稿意见 ======

{review_text}
"""


# ---------------------------------------------------------------------------
# Mode detection & settings
# ---------------------------------------------------------------------------

def mode_of(job: dict) -> str:
    return str((job or {}).get("research_mode") or "").strip().lower()


def enabled(job: dict, config: dict | None = None) -> bool:
    """Whether ``job`` explicitly opts into ``news_scan_v1`` or ``deep_research_v1``."""
    if not isinstance(job, dict) or job.get("opencode_gather") is False:
        return False
    mode = mode_of(job)
    if mode not in MODES:
        return False
    cfg = config or {}
    return bool(cfg.get("enabled", True))


def _model_for(job: dict, gather_cfg: dict) -> str | None:
    explicit = str(job.get("opencode_model") or "").strip()
    if explicit:
        return explicit
    paid = gather_cfg.get("paid_models") or []
    if isinstance(paid, list) and paid:
        return str(paid[0]).strip() or None
    return None


def _timeout_for(job: dict, gather_cfg: dict, key: str, default: int) -> int:
    runtime = job.get("runtime") or {}
    for candidate in (runtime.get(key), job.get(key), gather_cfg.get(key)):
        if candidate is not None:
            try:
                val = int(candidate)
                if val >= 60:
                    return val
            except (TypeError, ValueError):
                pass
    return default


def _check_cancel(cancel_token) -> None:
    if cancel_token is not None and cancel_token.is_set():
        raise CancelledError("research_v2 已取消")


def _merge_usage(acc: dict, meta: dict) -> None:
    usage = (meta or {}).get("usage") or {}
    for k, v in usage.items():
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            acc[k] = acc.get(k, 0) + v


def _run_opencode_with_retry(
    prompt: str,
    *,
    gather_cfg: dict,
    model: str | None,
    timeout: int,
    cancel_token=None,
    attempts: int = 2,
    min_chars: int = 200,
    stage: str = "stage",
) -> tuple[str, dict]:
    last_err: Exception | None = None
    for attempt in range(1, max(1, attempts) + 1):
        _check_cancel(cancel_token)
        t0 = time.time()
        try:
            text, meta = opencode_cli.run(
                prompt,
                config=gather_cfg,
                model=model,
                timeout=timeout,
                cancel_token=cancel_token,
            )
            cleaned = (text or "").strip()
            if len(cleaned) < min_chars and NO_MATERIAL_MARKER not in cleaned:
                raise RuntimeError(f"{stage} 输出过短（{len(cleaned)} 字符）")
            meta = {**meta, "attempt": attempt, "elapsed_seconds": round(time.time() - t0, 2)}
            return cleaned, meta
        except CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            last_err = exc
            logger.warning("research_v2 %s attempt %d/%d failed: %s", stage, attempt, attempts, exc)
            if attempt >= attempts:
                break
    raise RuntimeError(f"research_v2 {stage} 失败（已重试 {attempts} 次）：{last_err}") from last_err


# ---------------------------------------------------------------------------
# Markdown parsing & clean report/receipt splitting
# ---------------------------------------------------------------------------

def _section_slice(md: str, start_pat: str, end_pats: tuple[str, ...]) -> str:
    m_start = re.search(start_pat, md, flags=re.M)
    if not m_start:
        return ""
    rest = md[m_start.start():]
    end_idx = len(rest)
    for ep in end_pats:
        m_end = re.search(ep, rest[1:], flags=re.M)
        if m_end:
            end_idx = min(end_idx, m_end.start() + 1)
    return rest[:end_idx].strip()


def split_news_scan_output(raw_md: str) -> dict[str, Any]:
    """Separate accepted cards from excluded old news and deep-research briefs.

    Keeping ``三、旧闻/已报排除`` out of the saved ``.md`` report guarantees that
    downstream ``source_card_request`` and ``core/events.py`` only see accepted
    current sources (never excluded old-news links).
    """
    sec1 = _section_slice(raw_md, r"^#{1,2}\s*一[、.\s].*", (r"^#{1,2}\s*二[、.\s]", r"^#{1,2}\s*三[、.\s]", r"^#{1,2}\s*四[、.\s]"))
    sec2 = _section_slice(raw_md, r"^#{1,2}\s*二[、.\s].*", (r"^#{1,2}\s*三[、.\s]", r"^#{1,2}\s*四[、.\s]", r"^#{1,2}\s*五[、.\s]"))
    sec3 = _section_slice(raw_md, r"^#{1,2}\s*三[、.\s].*", (r"^#{1,2}\s*四[、.\s]", r"^#{1,2}\s*五[、.\s]"))
    sec4 = _section_slice(raw_md, r"^#{1,2}\s*四[、.\s].*", (r"^#{1,2}\s*五[、.\s]",))

    body = sec2 or raw_md
    has_cards = bool(re.search(r"^###\s+\S", body, flags=re.M))
    quiet = bool(re.search(rf"^\s*{re.escape(NO_MATERIAL_MARKER)}\s*$", body, flags=re.M)) or (
        NO_MATERIAL_MARKER in body and not has_cards
    )
    candidates = parse_deep_candidates(sec4)

    parts = [p for p in (sec1, sec2) if p]
    clean_report = "\n\n---\n\n".join(parts).strip() if parts else raw_md.strip()
    return {
        "quiet": quiet,
        "clean_report": clean_report,
        "overview_section": sec1,
        "cards_section": sec2,
        "excluded_section": sec3,
        "deep_section": sec4,
        "deep_candidates": candidates,
    }


def parse_deep_candidates(sec4_md: str) -> list[dict[str, str]]:
    """Extract ``### 选题 1：...`` briefs from Section 4 of a Step 1 scan."""
    if not (sec4_md or "").strip():
        return []
    if re.search(r"无新增深度研究推荐|本窗口无", sec4_md) and "###" not in sec4_md:
        return []
    matches = list(re.finditer(r"^###\s+(.+)$", sec4_md, flags=re.M))
    out: list[dict[str, str]] = []
    for idx, m in enumerate(matches):
        start = m.start()
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(sec4_md)
        title = re.sub(r"^(?:选题\s*[0-9一二三]+\s*[：:.\s]*|[0-9]+\.\s*)", "", m.group(1).strip()).strip()
        body = sec4_md[start:end].strip()
        if title and len(body) > 40:
            out.append({"index": idx + 1, "title": title, "brief": body})
    return out


def parse_review_verdict(review_md: str) -> tuple[str, str]:
    verdict = "PATCH"
    m_v = re.search(r"VERDICT\s*[:：]\s*(PASS|PATCH|DROP)", review_md, flags=re.I)
    if m_v:
        verdict = m_v.group(1).upper()
    summary = ""
    m_s = re.search(r"SUMMARY\s*[:：]\s*(.+)", review_md)
    if m_s:
        summary = m_s.group(1).strip()
    return verdict, summary


def _window_label(job: dict, today: str, *, default_days: int) -> str:
    explicit = str(job.get("window_label") or "").strip()
    if explicit:
        return explicit
    days = int(job.get("collection_days") or default_days)
    if days <= 2:
        return f"最近 {days * 24} 小时（截至 {today}）"
    return f"最近 {days} 天（截至 {today}）"


def _topic_of(job: dict) -> str:
    for key in ("topic", "domain", "name", "description"):
        val = str(job.get(key) or "").strip()
        if val:
            return val
    return str(job.get("_file") or "科技与商业动态")


def _candidates_pointer(state_root: str, job_key: str) -> Path:
    slug = re.sub(r"[^a-zA-Z0-9._-]+", "_", job_key.strip("/"))
    base = Path(state_root)
    if base.name == "state":
        return base / "research_v2" / f"{slug}_latest_candidates.json"
    return base / "state" / "research_v2" / f"{slug}_latest_candidates.json"


def _engine_state_root(engine: Any) -> str:
    return str(getattr(engine, "state_dir", None) or Path(getattr(engine, "workspace_dir", ".")) / "state")


def _save_receipt(path: Path, payload: dict) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write(str(path), json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
    return str(path)


DEFAULT_REPORTED_EVENTS_LIMIT = 100


def _read_reported_events(engine: Any, job_key: str) -> str:
    fn = getattr(engine, "_reported_events", None)
    if not callable(fn):
        return ""
    try:
        return str(fn(job_key, limit=DEFAULT_REPORTED_EVENTS_LIMIT) or "")
    except TypeError:
        return str(fn(job_key) or "")


def _load_upstream_briefs(
    state_root: str,
    upstream_job: str,
    *,
    today: str | None = None,
    mark_consumed: bool = True,
) -> tuple[bool, list[dict[str, str]]]:
    """Load ALL unconsumed deep-research candidates from today's upstream scan.

    Returns ``(ran_today, picked_candidates)``.
    - Only same-day candidates (``data["date"] == today``) are eligible so time-sensitive
      topics are never carried over into stale days.
    - When today's upstream scan already ran with zero new candidates (or all were
      already consumed), returns ``(True, [])`` so the deep-research job respects
      today's scan instead of running a redundant self-scan.
    - By default does NOT mark titles consumed yet; callers commit consumption via
      :func:`_mark_upstream_consumed` only after each topic finishes so crashes/cancellations
      do not permanently lose today's candidates.
    """
    from core.fileio import file_lock

    ptr = _candidates_pointer(state_root, upstream_job)
    if not ptr.is_file():
        return False, []
    with file_lock(str(ptr)):
        if not ptr.is_file():
            return False, []
        try:
            data = json.loads(ptr.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return False, []
        if today and str(data.get("date") or "") != today:
            return False, []
        consumed = {str(t).strip() for t in (data.get("consumed_titles") or []) if str(t).strip()}
        cands = data.get("candidates") or []
        picked: list[dict[str, str]] = []
        new_titles: list[str] = []
        for cand in cands:
            if not isinstance(cand, dict) or not str(cand.get("brief") or "").strip():
                continue
            title = str(cand.get("title") or "").strip()
            if title and title in consumed:
                continue
            picked.append(cand)
            if title:
                consumed.add(title)
                new_titles.append(title)
        if mark_consumed and new_titles:
            updated_consumed = [*list(data.get("consumed_titles") or []), *new_titles][-60:]
            _save_receipt(ptr, {**data, "consumed_titles": updated_consumed})
    return True, picked


def _mark_upstream_consumed(state_root: str, upstream_job: str, titles: list[str], *, today: str | None = None) -> None:
    """Atomically append completed/dropped topic titles to the upstream candidates pointer."""
    from core.fileio import file_lock

    clean = [str(t).strip() for t in titles if str(t).strip()]
    if not clean:
        return
    ptr = _candidates_pointer(state_root, upstream_job)
    if not ptr.is_file():
        return
    with file_lock(str(ptr)):
        if not ptr.is_file():
            return
        try:
            data = json.loads(ptr.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        if today and str(data.get("date") or "") != today:
            return
        existing = list(data.get("consumed_titles") or [])
        seen = {str(t).strip() for t in existing if str(t).strip()}
        added = [t for t in clean if t not in seen]
        if added:
            _save_receipt(ptr, {**data, "consumed_titles": [*existing, *added][-60:]})


# ---------------------------------------------------------------------------
# Entry points called by core/engine.py
# ---------------------------------------------------------------------------

def run(
    engine: Any,
    job: dict,
    gather_cfg: dict,
    *,
    output_path: str,
) -> tuple[str, str, dict]:
    """Run ``news_scan_v1`` or ``deep_research_v1`` and return ``(report_md, material_md, receipt)``."""
    mode = mode_of(job)
    if mode == NEWS_SCAN_MODE:
        return _run_news_scan(engine, job, gather_cfg, output_path=output_path)
    if mode == DEEP_RESEARCH_MODE:
        return _run_deep_research(engine, job, gather_cfg, output_path=output_path)
    raise ValueError(f"Unsupported research_v2 mode: {mode}")


def _run_news_scan(
    engine: Any,
    job: dict,
    gather_cfg: dict,
    *,
    output_path: str,
) -> tuple[str, str, dict]:
    t0 = time.time()
    today = engine._now().strftime("%Y-%m-%d") if hasattr(engine, "_now") else datetime.now().strftime("%Y-%m-%d")
    job_key = str(job.get("_file") or job.get("name") or "news_scan")
    reported = _read_reported_events(engine, job_key)
    reported_text = reported.strip() or "（近期无已报记录）"

    prompt = (
        NEWS_SCAN_PROMPT
        .replace("{date}", today)
        .replace("{topic}", _topic_of(job))
        .replace("{window}", _window_label(job, today, default_days=2))
        .replace("{reported_events}", reported_text)
    )
    model = _model_for(job, gather_cfg)
    timeout = _timeout_for(job, gather_cfg, "v2_scan_timeout_seconds", DEFAULT_SCAN_TIMEOUT)
    if hasattr(engine, "_progress"):
        engine._progress({"type": "phase", "phase": "news_scan_v1"})

    raw_md, meta = _run_opencode_with_retry(
        prompt,
        gather_cfg=gather_cfg,
        model=model,
        timeout=timeout,
        cancel_token=getattr(engine, "_cancel", None),
        attempts=2,
        min_chars=120,
        stage="news_scan_v1",
    )
    parsed = split_news_scan_output(raw_md)
    usage: dict[str, Any] = {}
    _merge_usage(usage, meta)

    receipt_path = Path(output_path).with_suffix(".scan-receipt.json")
    receipt_payload = {
        "mode": NEWS_SCAN_MODE,
        "version": VERSION,
        "date": today,
        "job": job_key,
        "status": "no_material_updates" if parsed["quiet"] else "ok",
        "model": meta.get("model"),
        "elapsed_seconds": round(time.time() - t0, 2),
        "deep_candidates": parsed["deep_candidates"],
        "excluded_section": parsed["excluded_section"],
        "raw_output": raw_md,
        "usage": usage,
    }
    saved_receipt = _save_receipt(receipt_path, receipt_payload)

    # Always refresh the latest deep-research candidates pointer so quiet/empty scans
    # clear stale candidates from earlier days while preserving consumed-title history.
    from core.fileio import file_lock

    ptr = _candidates_pointer(_engine_state_root(engine), job_key)
    with file_lock(str(ptr)):
        prev_consumed: list[str] = []
        if ptr.is_file():
            try:
                prev_consumed = list((json.loads(ptr.read_text(encoding="utf-8")) or {}).get("consumed_titles") or [])[-30:]
            except (OSError, json.JSONDecodeError):
                prev_consumed = []
        _save_receipt(ptr, {
            "job": job_key,
            "date": today,
            "source_receipt": saved_receipt,
            "candidates": [] if parsed["quiet"] else parsed["deep_candidates"],
            "consumed_titles": prev_consumed,
        })

    clean_report = "" if parsed["quiet"] else parsed["clean_report"]
    urls = sorted(extract_urls(clean_report)) if clean_report else []
    receipt = {
        "mode": NEWS_SCAN_MODE,
        "version": VERSION,
        "status": receipt_payload["status"],
        "topic_count": len(parsed["deep_candidates"]),
        "artifact_path": saved_receipt,
        "urls": urls,
        "usage": usage,
        "elapsed_seconds": receipt_payload["elapsed_seconds"],
    }
    return clean_report, "", receipt


def _dive_one_topic(
    *,
    brief: str,
    title: str,
    today: str,
    gather_cfg: dict,
    model: str | None,
    deep_timeout: int,
    review_timeout: int,
    cancel_token=None,
    progress_cb=None,
) -> dict[str, Any]:
    """Run isolated Stages 2 -> 3 -> 4 for a single deep-research brief."""
    topic_usage: dict[str, Any] = {}
    topic_stages: dict[str, Any] = {}

    # Stage 2: Unbudgeted single-topic deep dive
    if callable(progress_cb):
        progress_cb({"type": "phase", "phase": "deep_research_step2_dive"})
    p2 = DEEP_DIVE_PROMPT.replace("{date}", today).replace("{brief}", brief)
    draft_report, s2_meta = _run_opencode_with_retry(
        p2, gather_cfg=gather_cfg, model=model, timeout=deep_timeout,
        cancel_token=cancel_token, attempts=2, min_chars=600, stage="step2_deep_dive",
    )
    _merge_usage(topic_usage, s2_meta)
    topic_stages["step2_deep_dive"] = {"meta": s2_meta, "chars": len(draft_report)}

    # Stage 3: Clean-context independent review
    if callable(progress_cb):
        progress_cb({"type": "phase", "phase": "deep_research_step3_review"})
    p3 = REVIEW_PROMPT.replace("{date}", today).replace("{draft_report}", draft_report)
    review_text, s3_meta = _run_opencode_with_retry(
        p3, gather_cfg=gather_cfg, model=model, timeout=review_timeout,
        cancel_token=cancel_token, attempts=2, min_chars=80, stage="step3_review",
    )
    _merge_usage(topic_usage, s3_meta)
    verdict, summary = parse_review_verdict(review_text)
    topic_stages["step3_review"] = {"meta": s3_meta, "verdict": verdict, "summary": summary, "text": review_text}

    final_report = draft_report
    status = "ok"
    if verdict == "DROP":
        status = "dropped"
        final_report = ""
    elif verdict == "PATCH":
        # Stage 4: Author verification & single-round patch
        if callable(progress_cb):
            progress_cb({"type": "phase", "phase": "deep_research_step4_patch"})
        p4 = (
            PATCH_PROMPT
            .replace("{date}", today)
            .replace("{draft_report}", draft_report)
            .replace("{review_text}", review_text)
        )
        final_report, s4_meta = _run_opencode_with_retry(
            p4, gather_cfg=gather_cfg, model=model, timeout=deep_timeout,
            cancel_token=cancel_token, attempts=2, min_chars=600, stage="step4_patch",
        )
        _merge_usage(topic_usage, s4_meta)
        topic_stages["step4_patch"] = {"meta": s4_meta, "chars": len(final_report)}

    return {
        "title": title,
        "brief": brief,
        "status": status,
        "verdict": verdict,
        "review_summary": summary,
        "report": final_report,
        "urls": sorted(extract_urls(final_report)) if final_report else [],
        "stages": topic_stages,
        "usage": topic_usage,
    }


def _run_deep_research(
    engine: Any,
    job: dict,
    gather_cfg: dict,
    *,
    output_path: str,
) -> tuple[str, str, dict]:
    t0 = time.time()
    today = engine._now().strftime("%Y-%m-%d") if hasattr(engine, "_now") else datetime.now().strftime("%Y-%m-%d")
    job_key = str(job.get("_file") or job.get("name") or "deep_research")
    model = _model_for(job, gather_cfg)
    scan_timeout = _timeout_for(job, gather_cfg, "v2_scan_timeout_seconds", DEFAULT_SCAN_TIMEOUT)
    deep_timeout = _timeout_for(job, gather_cfg, "v2_deep_timeout_seconds", DEFAULT_DEEP_TIMEOUT)
    review_timeout = _timeout_for(job, gather_cfg, "v2_review_timeout_seconds", DEFAULT_REVIEW_TIMEOUT)
    cancel_token = getattr(engine, "_cancel", None)
    progress_cb = getattr(engine, "_progress", None)

    usage: dict[str, Any] = {}
    stages: dict[str, Any] = {}

    # Stage 1: Resolve ALL briefs for today (explicit -> today's upstream scan -> fresh scan)
    briefs: list[dict[str, str]] = []
    brief_source = ""
    explicit_brief = str(job.get("topic_brief") or "").strip()
    upstream_job = str(job.get("upstream_scan_job") or "").strip()
    state_root = _engine_state_root(engine)
    if explicit_brief:
        briefs = [{"title": str(job.get("name") or "指定选题"), "brief": explicit_brief}]
        brief_source = "job_topic_brief"
    elif upstream_job:
        ran_today, picked = _load_upstream_briefs(
            state_root,
            upstream_job,
            today=today,
            mark_consumed=False,
        )
        if ran_today:
            briefs = picked
            brief_source = f"upstream:{upstream_job}"
            if not briefs:
                receipt_path = Path(output_path).with_suffix(".research-receipt.json")
                saved = _save_receipt(receipt_path, {
                    "mode": DEEP_RESEARCH_MODE, "version": VERSION, "date": today,
                    "job": job_key, "status": "no_material_updates",
                    "brief_source": brief_source, "stages": stages, "usage": usage,
                })
                return "", "", {
                    "mode": DEEP_RESEARCH_MODE, "version": VERSION, "status": "no_material_updates",
                    "topic_count": 0, "artifact_path": saved, "urls": [], "usage": usage,
                    "elapsed_seconds": round(time.time() - t0, 2),
                }

    if not briefs:
        if callable(progress_cb):
            progress_cb({"type": "phase", "phase": "deep_research_step1_scan"})
        reported = _read_reported_events(engine, job_key)
        p1 = (
            NEWS_SCAN_PROMPT
            .replace("{date}", today)
            .replace("{topic}", _topic_of(job))
            .replace("{window}", _window_label(job, today, default_days=7))
            .replace("{reported_events}", reported.strip() or "（近期无已报记录）")
        )
        s1_raw, s1_meta = _run_opencode_with_retry(
            p1, gather_cfg=gather_cfg, model=model, timeout=scan_timeout,
            cancel_token=cancel_token, attempts=2, min_chars=200, stage="step1_scan",
        )
        _merge_usage(usage, s1_meta)
        parsed = split_news_scan_output(s1_raw)
        stages["step1_scan"] = {"meta": s1_meta, "candidate_count": len(parsed["deep_candidates"]), "raw": s1_raw}
        if parsed["quiet"] or not parsed["deep_candidates"]:
            receipt_path = Path(output_path).with_suffix(".research-receipt.json")
            saved = _save_receipt(receipt_path, {
                "mode": DEEP_RESEARCH_MODE, "version": VERSION, "date": today,
                "job": job_key, "status": "no_material_updates", "stages": stages, "usage": usage,
            })
            return "", "", {
                "mode": DEEP_RESEARCH_MODE, "version": VERSION, "status": "no_material_updates",
                "topic_count": 0, "artifact_path": saved, "urls": [], "usage": usage,
                "elapsed_seconds": round(time.time() - t0, 2),
            }
        briefs = parsed["deep_candidates"]
        brief_source = "step1_all"

    # Run Stages 2 -> 3 -> 4 independently for EVERY selected brief (no artificial 1/day cap).
    def _run_one(item: dict[str, str]) -> dict[str, Any]:
        return _dive_one_topic(
            brief=str(item.get("brief") or ""),
            title=str(item.get("title") or ""),
            today=today,
            gather_cfg=gather_cfg,
            model=model,
            deep_timeout=deep_timeout,
            review_timeout=review_timeout,
            cancel_token=cancel_token,
            progress_cb=progress_cb,
        )

    topic_results: list[dict[str, Any]] = []
    if len(briefs) == 1:
        topic_results.append(_run_one(briefs[0]))
    else:
        max_workers = min(2, len(briefs))
        with ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="v2-deep") as pool:
            futs = [(item, pool.submit(_run_one, item)) for item in briefs]
            for item, fut in futs:
                try:
                    topic_results.append(fut.result())
                except CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001 - one failed topic must not drop sibling topics
                    logger.warning("research_v2 deep topic '%s' failed: %s", item.get("title"), exc)
                    topic_results.append({
                        "title": str(item.get("title") or ""),
                        "brief": str(item.get("brief") or ""),
                        "status": "failed",
                        "verdict": "FAILED",
                        "review_summary": str(exc),
                        "report": "",
                        "urls": [],
                        "stages": {},
                        "usage": {},
                    })

    for tr in topic_results:
        _merge_usage(usage, {"usage": tr.get("usage") or {}})

    # Commit consumption ONLY for topics that actually completed (ok or deliberate DROP).
    # Failed/crashed topics stay unconsumed so the next retry picks them up.
    if upstream_job and brief_source.startswith("upstream:"):
        settled_titles = [
            tr["title"] for tr in topic_results
            if tr.get("status") in ("ok", "dropped") and tr.get("title")
        ]
        if settled_titles:
            _mark_upstream_consumed(state_root, upstream_job, settled_titles, today=today)

    passed = [tr for tr in topic_results if tr["status"] == "ok" and tr.get("report")]
    all_urls = sorted({u for tr in passed for u in (tr.get("urls") or [])})

    if passed:
        status = "ok"
        primary = passed[0]
        final_report = primary["report"]
        verdict = primary["verdict"]
        summary = primary["review_summary"]
        extra_reports = [
            {
                "title": tr["title"],
                "brief": tr["brief"],
                "verdict": tr["verdict"],
                "review_summary": tr["review_summary"],
                "report": tr["report"],
                "urls": tr["urls"],
            }
            for tr in passed[1:]
        ]
    else:
        failed = [tr for tr in topic_results if tr["status"] == "failed"]
        if failed:
            raise RuntimeError("; ".join(tr["review_summary"] for tr in failed))
        status = "dropped"
        final_report = ""
        verdict = "DROP"
        summary = "；".join(tr["review_summary"] for tr in topic_results if tr.get("review_summary"))
        extra_reports = []

    stages["topics"] = [
        {k: v for k, v in tr.items() if k != "report"}
        for tr in topic_results
    ]
    receipt_path = Path(output_path).with_suffix(".research-receipt.json")
    saved = _save_receipt(receipt_path, {
        "mode": DEEP_RESEARCH_MODE,
        "version": VERSION,
        "date": today,
        "job": job_key,
        "status": status,
        "brief_source": brief_source,
        "candidate_count": len(briefs),
        "passed_count": len(passed),
        "brief": briefs[0].get("brief", "") if briefs else "",
        "verdict": verdict,
        "review_summary": summary,
        "elapsed_seconds": round(time.time() - t0, 2),
        "stages": stages,
        "usage": usage,
    })

    receipt = {
        "mode": DEEP_RESEARCH_MODE,
        "version": VERSION,
        "status": status,
        "verdict": verdict,
        "review_summary": summary,
        "topic_count": len(passed),
        "artifact_path": saved,
        "urls": all_urls,
        "usage": usage,
        "elapsed_seconds": round(time.time() - t0, 2),
        "extra_reports": extra_reports,
    }
    return final_report, "", receipt
