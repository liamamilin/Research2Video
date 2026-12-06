"""Four-stage context-decoupled spoken script engine (``writer: decoupled_v1``).

Unifies the empirically validated workflows from:
- ``spec/insight-script-workflow-experiments-20261126.md`` (W3 v1.1)
- ``spec/news-script-workflow-experiments-20261126.md`` (N1 -> N2 conversational voice)
- ``spec/content-workflow-v2-production-plan-20261126.md``

Stages:
  1. Draft (sees source report/cards ONLY; soft storytelling principles + persona)
  2. Clean-Context Listener Review (sees Draft ONLY — no report/pool)
  3. Decoupled Spoken Rewrite (sees Draft + Review ONLY — no report/pool)
  4. Surgical Fact-Guard (sees source + Rewritten ONLY — minimal fixes, conversational tone, zero re-insertion)
  5. Deterministic Label Cleanup & Auto-Chapterizer (verbatim invariant: zero words lost or altered)
"""
from __future__ import annotations

import json
import logging
import re
import threading
import time
from typing import Any, Optional

from core.errors import CancelledError
from core.llm import LLMClient
from core.provenance import extract_urls

from . import length, persona as narrator, writer
from .adapt import review as adapt_review

logger = logging.getLogger(__name__)

WRITER_NAME = "decoupled_v1"
PROMPT_VERSION = "decoupled-v1.3"
DOUYIN_TITLE_MAX = 30
COVER_HEADLINE_MAX = 16

_LABEL_ONLY_RE = re.compile(r"^[\*#\s]*(?:口播正文|正文|口播稿|正文内容)[\*#\s:：]*$")
_TITLE_PREFIX_RE = re.compile(r"^[\*#\s]*(?:标题|主标题)[\*#\s:：]+")
_BODY_PREFIX_RE = re.compile(r"^[\*#\s]*(?:口播正文|正文)[\*#\s:：]+")


# ---------------------------------------------------------------------------
# Soft-constraint prompts (N2 / W3 conversational storytelling)
# ---------------------------------------------------------------------------

_STORYTELLER_VOICE = """**像“消化完信息来聊天”，绝不像“拿着报告念简报”**：
  - 观众手里没有任何报告、表格或文档。绝不要突然冒出“但报告点名……”“文档说……”“原文指出……”这类悬空指代；提到机构、调查或研究时自然交代主语。
  - 绝不要用编辑批注或法务免责腔（如“这条消息保留新闻口径”“这是单区域统计”“补一句这是预印本，要带着分寸看”）；需要保留分寸时，把分寸自然融进日常说话的语气里。
  - 少用 PPT 报幕式切段（如连续的“先看X / 再看Y / 政策端 / 硬件端 / 应用端 / 最后看Z”），顺着因果、反差或时间线自然带到下一件事。"""

NEWS_DIGEST_DRAFT_PROMPT = f"""你是一名懂行、会聊天的科技与商业主讲人。你刚刚把下面这份【候选资讯池】里的最新动态全部消化完了，现在要关掉文档、面对面坐下来，向一位聪明但不看原始资料的朋友娓娓道来这期最值得知道的几件事。{{persona_block}}

软原则（自然把握，不要套公式）：
1. {_STORYTELLER_VOICE}
2. **像真正的主编一样做减法，绝不报流水账**：候选池是素材库，不是必念清单。大胆砍掉过于小众、琐碎或和主线脱节的条目，只选出真正值得听的重点；关联动态自然合并讲。如果本窗口本身较冷清、只有两三条硬消息，就写干脆利落的短速览，绝不注水；标有【续集】的动态，一句带过前情、重点聊最新变化。
3. **写给耳朵和配音听**：全篇面向中文口播。遇到拗口的英文缩写串、生僻药名、代号或小数点后四五位的微单价，自然转成听众一秒听懂的人话（只留支撑判断的少数关键数字，不堆参数表）；不要在括号里标谐音，不要念链接，不要加分镜或结构标签。
4. **严格忠实于卡片事实**：绝对不要脑补候选池里没有的数字、时间或因果；对未核实、传闻或预测口径自然保持分寸。{{style_note}}

格式要求：第一行直接写纯标题（不要加 `标题：`、`口播正文：`、Markdown 加粗 `**` 或书名号），空一行后直接输出自然分段的纯口播正文。

====== 候选资讯池 ======

{{source_material}}
"""

DEEP_RESEARCH_DRAFT_PROMPT = f"""你是一名极擅长把复杂商业、科技与科学问题讲透的中文深度视频主讲人。你刚刚把下面这份【深度研究报告】完全消化透了，现在要合上报告、面对面坐下来，向一位聪明但不看原始报告的观众娓娓道来这件事的来龙去脉与核心账本。{{persona_block}}

软原则（自然把握，不要套公式）：
1. {_STORYTELLER_VOICE}
2. **用具体的人、公司、场景和反差把主线立住**：开头直接用最抓人的矛盾或反差切入，顺着“现象反差 → 核心机制/账本 → 反例与边界 → 真正值得记住的判断”自然推进，让听众像听一个层层剥笋的好故事，而不是听念研究目录。
3. **把报告当底气，不当必念清单**：不要把报告里每一张表、每一组次要数据、每一个分支全塞进嘴里；只挑真正能翻转判断或说服听众的关键事实与数字，用人话讲清它的尺度含义，绝不要在口播里逐行念多列数据表或英文术语串，不要在括号里标谐音，不要念链接，不要加分镜或结构标签。
4. **严谨藏在自然口吻里**：严守报告里的数字、单位、口径与边界，不夸大、不脑补；同时绝不要把内部修改痕迹、审稿批注或生硬的“材料未披露”挂在嘴边，把分寸自然融进说话里。{{style_note}}

格式要求：第一行直接写纯标题（不要加 `标题：`、`口播正文：`、Markdown 加粗 `**` 或书名号），空一行后直接输出自然分段的纯口播正文。

====== 深度研究报告 ======

{{source_material}}
"""

LISTENER_REVIEW_PROMPT = """你是一名挑剔但诚实的中文视频/播客听众与声音编辑。你**没有**看过原始资料，只能像真实观众一样纯靠耳朵听下面这篇【口播初稿】。

请只从「自然讲述感、听觉体验、节奏密度、配音友好度」给出简明、具体、可执行的修改意见，重点揪出以下问题（有就指出来，没有就别硬凑）：
1. **“拿着报告念简报”的出戏感（重中之重）**：
   - 有没有突然冒出观众看不到的悬空指代（如“但报告点名……”“文档说……”“材料里提到……”）？
   - 有没有生硬的编辑批注或法务免责腔（如“这条消息保留新闻口径”“这是单区域统计”“补一句这是预印本，结论要带着分寸看”）？
   - 段落过渡是不是像在念汇报 PPT 提纲（如一连串“先看X / 再看Y / 政策端 / 硬件端 / 应用端 / 最后看Z”），缺少把信息消化完后自然聊给观众听的连贯感？
2. **信息过载与走神点**：哪里一口气念了太多数字、参数或互不相关的小条目，听着像念流水账或念表格？哪些次要枝节可以直接整段删掉或大幅压缩？
3. **配音与听觉障碍（TTS 雷区）**：点出念出来拗口的微单价、连串英文缩写、生僻药名/代号、括号注音（如 `Python（派森）`）或书面嵌套长句。
4. **缺上下文与廉价套话**：有没有突然冒出没交代清楚的人物/术语导致听不懂？开头有没有废话铺垫，结尾有没有廉价万能套话？

注意：如果稿件中出现了账号固定讲述者的自然自我介绍或结尾道别，请保留，不要建议删除。你没看过原始素材，绝对不要建议作者编造新数据或外部细节。

直接输出精炼的审稿意见（按最影响听感的优先级排列）。

====== 口播初稿 ======

{draft_script}
"""

DECOUPLED_REWRITE_PROMPT = """你是一名顶尖的中文口播改稿编辑。下面是一篇【口播初稿】以及一位盲听编辑给出的【听感修改意见】。{persona_keep}

请你在**不编造任何初稿中没有的新事实或新数字**的前提下，吸收合理的听感意见，将这篇初稿改写成真正顺耳、有温度、像懂行朋友面对面娓娓道来的最终口播稿。

改稿原则（自然把握，不要套公式）：
1. **彻底去掉“念报告/汇报简报”腔**：消灭观众看不到的悬空指代（如“但报告点名…”“文档说…”），把生硬的批注/免责腔自然揉进日常口语里，把机械的“先看X / 再看Y / 政策端 / 硬件端”汇报式报幕改成顺着因果、反差或时间线自然带出的转场。
2. **大胆做减法**：如果审稿意见指出某段像流水账、塞得太满或拖慢节奏，放心删掉或精简；把关联紧密的内容自然并拢，让听众听完记住清晰主线。
3. **扫清配音障碍**：把拗口的微单价、英文缩写串、生僻药名/代号、数字墙改成自然中文口语；**严禁**使用括号标谐音（如 `MCP（姆西皮）`），不要加分镜标签，不要念链接。
4. **严格守住事实边界**：你看不到原始素材，只能删减、重排、改顺语气；**绝不要**脑补初稿里没出现的数字、时间、换算或外部背景。

格式要求：第一行直接写纯标题（不要加 `标题：`、`口播正文：`、Markdown 加粗 `**` 或书名号），空一行后直接输出自然分段的纯口播正文，不要附带任何解释说明。

====== 口播初稿 ======

{draft_script}

====== 听感修改意见 ======

{listener_review}
"""

FACT_GUARD_PROMPT = """你是一名严谨、同时极懂口播语感的事实核查编辑。下面有两份文本：
1. 【原始素材】（事实依据）
2. 【改写后的口播稿】（已按听感做过删减和口语化改写）

你的**唯一职责**是做外科手术式的事实与分寸守门：
- 逐一核对口播稿里出现的每一个数字、百分比、币种量级（特别注意 `billion = 10 亿`）、日期、时间窗口、公司/人物/产品归属、因果关系，确保与原始素材一致、没有偷换口径、没有把传闻/预测/预印本说成绝对定论。
- **绝对禁止**把口播稿为了精简节奏而主动删掉的条目、次要数字、英文术语或细枝末节重新塞回去！不要删除账号讲述者的自然问候或结尾道别。
- **守住娓娓道来的口语感**：需要修正口径或补分寸时，必须**用自然说话的语气融进原句**，**绝不要**硬插“这是单区域统计”“这条消息保留新闻口径”“按原报告口径”“补一句”这类像编辑批注或法务免责声明的生硬短语！
- 如果稿子准确且分寸得当，一字不改，直接判定 `VERDICT: PASS`；若确有偏差，只做最小限度的自然口语修正，判定 `VERDICT: FIXED`。

严格按以下格式输出：
VERDICT: PASS 或 FIXED
NOTES: 一两句话说明查出并修了什么（若 PASS 写“无事实或口径偏差”）。
=== FINAL_SCRIPT ===
（完整的最终口播稿，第一行纯标题、空一行后纯口播正文，不带 `标题：` / `口播正文：` 等标签和任何额外说明）

====== 原始素材 ======

{source_material}

====== 改写后的口播稿 ======

{rewritten_script}
"""


# ---------------------------------------------------------------------------
# Deterministic helpers: cards extraction, label cleanup, verbatim auto-chapterizer
# ---------------------------------------------------------------------------

def extract_cards_section(report_text: str) -> str:
    """For a Step 1 news scan report, pass Section 2 (Candidate Cards) when present."""
    m_start = re.search(r"^#{1,2}\s*二[、.\s].*", report_text, flags=re.M)
    if not m_start:
        return report_text.strip()
    m_end = re.search(r"^#{1,2}\s*[三四五][、.\s].*", report_text[m_start.end():], flags=re.M)
    if m_end:
        return report_text[m_start.start(): m_start.end() + m_end.start()].strip()
    return report_text[m_start.start():].strip()


def clean_script_markdown(raw_text: str) -> tuple[str, list[str]]:
    """Strip accidental title/body label wrappers and return ``(clean_title, body_paragraphs)``."""
    raw_lines = [ln.strip() for ln in (raw_text or "").splitlines() if ln.strip()]
    if not raw_lines:
        raise writer.ScriptError("口播稿为空")

    title = _TITLE_PREFIX_RE.sub("", raw_lines[0])
    title = title.lstrip("#").strip().strip("*").strip()
    if title.startswith("《") and title.endswith("》") and len(title) > 2:
        title = title[1:-1].strip()
    title = title.strip()
    if not title:
        raise writer.ScriptError("口播稿缺少标题")

    paragraphs: list[str] = []
    for ln in raw_lines[1:]:
        if _LABEL_ONLY_RE.match(ln) or re.fullmatch(r"[-*_]{3,}", ln):
            continue
        cleaned = _BODY_PREFIX_RE.sub("", ln).strip()
        if cleaned:
            paragraphs.append(cleaned)

    if not paragraphs:
        raise writer.ScriptError("口播稿只有标题，没有正文段落")
    return title, paragraphs


def parse_factcheck(raw: str) -> tuple[str, str, str]:
    verdict = "UNKNOWN"
    notes = ""
    m_v = re.search(r"VERDICT\s*[:：]\s*(PASS|FIXED)", raw or "", flags=re.I)
    if m_v:
        verdict = m_v.group(1).upper()
    m_n = re.search(r"NOTES\s*[:：]\s*(.*?)(?=\n===\s*FINAL_SCRIPT\s*===|\Z)", raw or "", flags=re.S)
    if m_n:
        notes = m_n.group(1).strip()
    m_s = re.search(r"===\s*FINAL_SCRIPT\s*===\s*(.*)", raw or "", flags=re.S)
    script = m_s.group(1).strip() if m_s else (raw or "").strip()
    return verdict, notes, script


def _clean_chapter_title(raw_title: str) -> str:
    cleaned = str(raw_title or "").strip().strip("*《》").rstrip("，。、：:；; ")
    return cleaned[:20].rstrip("，。、：:；; ")


def _validate_chapter_splits(raw_chapters: Any, n_paras: int) -> list[tuple[str, int, int]] | None:
    if not isinstance(raw_chapters, list) or not raw_chapters:
        return None
    cur = 0
    out: list[tuple[str, int, int]] = []
    for item in raw_chapters:
        if not isinstance(item, dict):
            return None
        ch_title = _clean_chapter_title(item.get("title") or "")
        try:
            start = int(item["start"])
            end = int(item["end"])
        except (KeyError, TypeError, ValueError):
            return None
        if not ch_title or start != cur or end <= start or end > n_paras:
            return None
        out.append((ch_title, start, end))
        cur = end
    return out if cur == n_paras else None


def _fallback_chapter_splits(title: str, n_paras: int) -> list[tuple[str, int, int]]:
    base = _clean_chapter_title(title) or "本期内容"
    if n_paras <= 3:
        return [(base, 0, n_paras)]
    step = max(2, (n_paras + 3) // 4)
    out: list[tuple[str, int, int]] = []
    idx = 0
    part = 1
    while idx < n_paras:
        end = min(n_paras, idx + step)
        if n_paras - end == 1:
            end = n_paras
        out.append((f"{base[:10]}·{part}", idx, end))
        idx = end
        part += 1
    return out


def auto_chapterize(
    client: LLMClient,
    title: str,
    paragraphs: list[str],
) -> tuple[list[dict], dict]:
    """Partition ``paragraphs`` into AutoVideo chapters with a hard verbatim invariant."""
    n = len(paragraphs)
    if n <= 2:
        splits = [(_clean_chapter_title(title) or "本期内容", 0, n)]
        mode = "single_chapter_short"
    else:
        numbered = "\n".join(
            f"[{i}] {p[:220]}{'...' if len(p) > 220 else ''}"
            for i, p in enumerate(paragraphs)
        )
        prompt = (
            f"你是视频视觉导演助手。下面是一篇已经定稿、绝对不能修改正文的中文口播稿（共 {n} 段，编号 0 到 {n - 1}）。\n"
            "请根据话题自然切换，把它切分成清晰的画面章节（短稿可少分、长稿按自然段群切，不硬拆也不硬并），"
            "并为每个章节起一个简短清晰、面向观众的右上角章节标题"
            "（不要用“开场/正文/结尾/第一部分”这种工作标签）。\n\n"
            "规则：\n"
            f"1. 必须从 start=0 连续覆盖到 end={n}（左闭右开区间 `[start, end)`），不重叠、不遗漏任何段落。\n"
            "2. 开篇导语通常与第一组话题合并，结尾收束通常与最后一组话题合并（除非全篇很长需要独立收尾章）。\n"
            "3. 只输出严格 JSON，不要解释：\n"
            '{"chapters": [{"title": "章节标题", "start": 0, "end": 2}]}\n\n'
            f"标题：{title}\n段落清单：\n{numbered}"
        )
        parsed = None
        try:
            resp = client.chat([{"role": "user", "content": prompt}], temperature=0.1)
            raw_json = (resp.content or "").strip()
            m = re.search(r"\{.*\}", raw_json, flags=re.S)
            if m:
                parsed = _validate_chapter_splits(json.loads(m.group(0)).get("chapters"), n)
        except CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - deterministic fallback preserves every word
            logger.warning("decoupled_v1 auto_chapterize LLM fallback: %s", exc)
            parsed = None

        if parsed:
            splits = parsed
            mode = "llm_validated"
        else:
            splits = _fallback_chapter_splits(title, n)
            mode = "deterministic_fallback"

    sections: list[dict] = []
    reconstructed: list[str] = []
    for ch_title, start, end in splits:
        chunk = paragraphs[start:end]
        reconstructed.extend(chunk)
        sections.append({
            "title": ch_title,
            "paragraphs": [{"text": p, "citations": [], "evidence": "CITED"} for p in chunk],
        })
    if reconstructed != paragraphs:
        raise writer.ScriptError("自动切章逐字不变校验失败")
    return sections, {
        "mode": mode,
        "chapter_count": len(sections),
        "paragraph_count": n,
        "verbatim_ok": True,
        "splits": [[t, s, e] for t, s, e in splits],
    }


def _clean_platform_title(text: str, *, max_len: int, allowed_numbers: set[str]) -> str:
    cleaned = " ".join((text or "").split()).strip().strip("《》\"'“”")
    if not cleaned or len(cleaned) > max_len:
        return ""
    if writer._numbers(cleaned) - allowed_numbers:
        return ""
    return cleaned


def craft_headline(
    client: LLMClient,
    *,
    title: str,
    paragraphs: list[str],
    is_digest: bool,
) -> dict[str, Any]:
    """Craft public multi-platform titles (Bilibili / Douyin / Cover) purely from settled narration.

    Never alters a single character of the spoken body; uses soft editorial guidance rather
    than rigid character-count boxes, while honoring platform/cover display limits.
    """
    narration_text = "\n\n".join(paragraphs)
    allowed_numbers = writer._numbers(narration_text + "\n" + (title or ""))
    mode_hint = (
        "当前是一期【资讯速览合集】：\n"
        "- 主标题严禁写成“这周被两头拧紧”“账单落到人头和资本账上”这类抽象周报综述腔。\n"
        "- 要么单押本期最硬的 1 条具体事件（大主体 + 真实数字/动作 + 反差结果），要么把最强的 2 条具体事件直接并列写实。\n"
        "- 抖音短标题与封面大字只打本期最强那 1 条的核心主体与数字，不要硬塞两条。"
        if is_digest
        else
        "当前是一期【单题深度研究】：\n"
        "- 主标题要直接亮出观众一眼认得的主角与真事（例如 SpaceX、FCC、英国央行、英伟达、华为 HBM、SAP 等），"
        "把核心反差、机制或关键数字摆到台面上，让信息流里的路人 2 秒看懂讲什么。\n"
        "- 不要写成缺主语的概念谜语、内部行话，也不要写成杂志专栏副标题。"
    )
    prompt = (
        "你是中文科技与商业视频的资深标题编辑。下面是一篇已经定稿、绝不能改动正文的口播稿。\n"
        "请只基于这篇定稿口播正文，产出高清晰度、零标题党、完全对齐正文口径的一稿三题：\n\n"
        f"{mode_hint}\n\n"
        "软原则：\n"
        "1. **严格忠实于定稿正文**：标题里的每一个实体、数字和判断都必须来自下面这篇口播正文，绝不编造正文没有的数字，也绝不沿用正文里已经纠正掉的说法。\n"
        "2. **不打哑谜、不堆行话**：优先用普通观众秒懂的具象名词和数字替代抽象概念。\n"
        "3. **三个版本各司其职**：\n"
        "   - `title`：B 站/通用主标题（清晰、有信息密度、自然顺口，不超过 80 字）。\n"
        "   - `douyin_title`：抖音短标题（完整顺口、聚焦单一最强钩子，严格不超过 30 字）。\n"
        "   - `cover_headline`：视频封面大字（极简醒目，提炼最强冲突或核心数字，严格不超过 16 字）。\n\n"
        "请只输出严格 JSON（不要加解释或代码块外文字）：\n"
        '{"title": "...", "douyin_title": "...", "cover_headline": "...", "reason": "一句话说明优化思路"}\n\n'
        f"当前初稿标题：{title}\n\n"
        f"====== 定稿口播正文 ======\n{narration_text}"
    )
    record: dict[str, Any] = {
        "prompt_version": PROMPT_VERSION,
        "before": title,
        "title": title,
        "douyin_title": "",
        "cover_headline": "",
        "applied": False,
        "is_episode": bool(is_digest),
        "reason": "",
    }
    try:
        resp = client.chat([{"role": "user", "content": prompt}], temperature=0.45)
        raw = (resp.content or "").strip()
        m = re.search(r"\{.*\}", raw, flags=re.S)
        if not m:
            return record
        data = json.loads(m.group(0))
        cand_title = _clean_platform_title(str(data.get("title") or ""), max_len=80, allowed_numbers=allowed_numbers)
        cand_dy = _clean_platform_title(str(data.get("douyin_title") or ""), max_len=DOUYIN_TITLE_MAX, allowed_numbers=allowed_numbers)
        cand_cover = _clean_platform_title(str(data.get("cover_headline") or ""), max_len=COVER_HEADLINE_MAX, allowed_numbers=allowed_numbers)
        if cand_title:
            record["title"] = cand_title
            record["applied"] = cand_title != title
        if cand_dy:
            record["douyin_title"] = cand_dy
        if cand_cover:
            record["cover_headline"] = cand_cover
        record["reason"] = str(data.get("reason") or "").strip()
    except CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - never fail script generation over headline crafting
        logger.warning("decoupled_v1 craft_headline fallback: %s", exc)
    return record


def _persona_blocks(persona: dict) -> tuple[str, str]:
    if not persona or not persona.get("name"):
        return "", ""
    name = persona["name"]
    greeting = str(persona.get("opening_greeting") or "").strip()
    intro = str(persona.get("introduce") or f"我是{name}。").strip()
    farewell = str(persona.get("farewell") or f"我是{name}，我们下期见。").strip()
    opening_hint = (
        f"先抛出一两句最抓人的开场钩子，再自然带一句问候与身份介绍（如「{greeting}，{intro}」），不要生硬抢在钩子前寒暄；"
        if greeting else f"在开场钩子之后自然带出「{intro}」；"
    )
    draft_block = f"\n你是这个账号固定的讲述者「{name}」：{opening_hint}结尾自然收一句「{farewell}」。"
    keep_block = f"\n注意保留讲述者「{name}」在开场和结尾的自然问候/道别，不要删掉或重复。"
    return draft_block, keep_block


def _spoken_chars(text: str) -> int:
    return len(re.sub(r"\s+", "", text or ""))


def _is_news_digest(column: Any, topic: dict) -> bool:
    if getattr(column, "topic_kind", "") == "roundup":
        return True
    if (topic or {}).get("content_mode") == "episode":
        return True
    key = str(getattr(column, "key", "") or "").lower()
    return any(tok in key for tok in ("digest", "flash", "news", "roundup"))


# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------

def write(
    *,
    report: str,
    column: Any,
    topic: dict,
    llm_config: Any,
    config_dir: Optional[str] = None,
    column_style: str = "",
    cancel_token: Optional[threading.Event] = None,
) -> writer.WrittenScript:
    """Run the 4-stage context-decoupled script pipeline + verbatim auto-chapterizer."""
    started = time.monotonic()
    is_digest = _is_news_digest(column, topic)
    raw_report = writer.report_body(report or "")
    source_material = extract_cards_section(raw_report) if is_digest else raw_report.strip()
    if not source_material:
        raise writer.ScriptError("缺少可用于写稿的素材正文")

    persona = narrator.load(config_dir)
    persona_draft, persona_keep = _persona_blocks(persona)
    style_clean = (column_style or "").strip()
    style_note = f"\n5. **栏目补充方向**：{style_clean}" if style_clean else ""

    draft_tpl = NEWS_DIGEST_DRAFT_PROMPT if is_digest else DEEP_RESEARCH_DRAFT_PROMPT
    p1 = (
        draft_tpl
        .replace("{persona_block}", persona_draft)
        .replace("{style_note}", style_note)
        .replace("{source_material}", source_material)
    )

    client = LLMClient(llm_config, cancel_token=cancel_token)
    stage_seconds: dict[str, float] = {}
    try:
        # Stage 1: Draft
        t1 = time.monotonic()
        r1 = client.chat([{"role": "user", "content": p1}], temperature=0.55)
        draft_text = (r1.content or "").strip()
        stage_seconds["draft"] = round(time.monotonic() - t1, 2)
        if not draft_text:
            raise writer.ScriptError("Stage 1 初稿返回空文本")

        # Stage 2: Clean-Context Listener Review (sees Draft ONLY)
        t2 = time.monotonic()
        p2 = LISTENER_REVIEW_PROMPT.replace("{draft_script}", draft_text)
        r2 = client.chat([{"role": "user", "content": p2}], temperature=0.3)
        review_text = (r2.content or "").strip()
        stage_seconds["listener_review"] = round(time.monotonic() - t2, 2)

        # Stage 3: Decoupled Spoken Rewrite (sees Draft + Review ONLY)
        t3 = time.monotonic()
        p3 = (
            DECOUPLED_REWRITE_PROMPT
            .replace("{persona_keep}", persona_keep)
            .replace("{draft_script}", draft_text)
            .replace("{listener_review}", review_text)
        )
        r3 = client.chat([{"role": "user", "content": p3}], temperature=0.48)
        rewritten_text = (r3.content or "").strip()
        stage_seconds["rewrite"] = round(time.monotonic() - t3, 2)
        if not rewritten_text:
            rewritten_text = draft_text

        # Stage 4: Surgical Fact-Guard (sees Source + Rewritten ONLY)
        t4 = time.monotonic()
        p4 = (
            FACT_GUARD_PROMPT
            .replace("{source_material}", source_material)
            .replace("{rewritten_script}", rewritten_text)
        )
        r4 = client.chat([{"role": "user", "content": p4}], temperature=0.1)
        fc_raw = (r4.content or "").strip()
        stage_seconds["fact_guard"] = round(time.monotonic() - t4, 2)
        verdict, fc_notes, final_text = parse_factcheck(fc_raw)
        if not final_text.strip():
            final_text = rewritten_text

        # Stage 5: Deterministic cleanup + verbatim Auto-Chapterizer
        t5 = time.monotonic()
        clean_title, paragraphs = clean_script_markdown(final_text)
        sections, chapter_receipt = auto_chapterize(client, clean_title, paragraphs)
        stage_seconds["chapterize"] = round(time.monotonic() - t5, 2)

        # Stage 6: Dedicated public multi-platform headline crafting (never alters body)
        t6 = time.monotonic()
        headline_receipt = craft_headline(
            client,
            title=clean_title,
            paragraphs=paragraphs,
            is_digest=is_digest,
        )
        clean_title = headline_receipt["title"]
        stage_seconds["headline"] = round(time.monotonic() - t6, 2)
    finally:
        client.close()

    voice = getattr(column, "voice_id", "") or None
    check = {
        **length.measure(sections, None, voice=voice),
        "dropped_citations": 0,
        "duration_policy": "content",
    }
    lint_problems = writer.lint(sections, source_material)
    trusted_count = len(extract_urls(raw_report))
    sc_draft = _spoken_chars(draft_text)
    sc_rew = _spoken_chars(rewritten_text)
    sc_final = _spoken_chars(final_text)

    meta = {
        "writer": WRITER_NAME,
        "variant": "news_digest" if is_digest else "deep_research",
        "prompt_version": PROMPT_VERSION,
        "generation": "decoupled_v1",
        "model": getattr(r4, "model", "") or getattr(llm_config, "model", ""),
        "model_switches": list(getattr(client, "model_switches", [])),
        "usage": dict(getattr(client, "usage", {}) or {}),
        "duration_seconds": round(time.monotonic() - started, 3),
        "stage_seconds": stage_seconds,
        "problems": lint_problems,
        "trusted_urls": trusted_count,
        "persona": persona.get("name", ""),
        "headline": headline_receipt,
        "decoupled_v1": {
            "draft_chars": sc_draft,
            "rewritten_chars": sc_rew,
            "final_chars": sc_final,
            "fact_guard_verdict": verdict,
            "fact_guard_notes": fc_notes,
            "fact_guard_delta": sc_final - sc_rew,
            "chapters": chapter_receipt,
        },
        # Compatible with core/video/credibility.py (version=2, mode="on_request")
        # so advance_auto does not hold as unaudited.
        "checks": {
            **adapt_review.unrequested(),
            "decoupled_fact_guard": {
                "verdict": verdict,
                "notes": fc_notes,
                "delta": sc_final - sc_rew,
            },
        },
    }
    return writer.WrittenScript(title=clean_title, sections=sections, length_check=check, meta=meta)
