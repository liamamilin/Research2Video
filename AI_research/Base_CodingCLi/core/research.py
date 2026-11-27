"""
Research agent - replaces the external coding-CLI agent.

Two execution modes:

- ``agent``:    multi-round tool-calling loop. The model calls ``search_web``,
                ``read_file`` and ``list_files`` until it is ready to write
                the final report.
- ``pipeline``: query planning -> batched web search -> single-shot report
                generation. Used as a fallback when the model/endpoint does
                not support tool calling.

``auto`` (default) tries agent mode first and falls back to pipeline mode.

Configured via ``system.yaml``::

    research:
      mode: "auto"                 # auto | agent | pipeline
      max_rounds: 12
      max_searches: 12
      context_char_budget: 120000
"""

from __future__ import annotations

import fnmatch
import glob
import json
import logging
import os
import re
import threading
import time
from dataclasses import dataclass
from typing import Optional

# Files the agent's read_file / list_files tools must never reach, even though
# they sit inside the workspace. The workspace is the project root, so it also
# holds .env (the JWT signing key), the user database, and the session store.
#
# This matters because the model's inputs are attacker-influenced: search
# results are fed into its context verbatim, so a poisoned page can try to talk
# it into reading these. An editor-level job plus one share link is otherwise
# enough to walk away with the signing key.
_SENSITIVE_NAMES = (
    ".env", ".env.*",
    "*.db", "*.db-wal", "*.db-shm", "*.sqlite", "*.sqlite3",
    "*.pem", "*.key", "*.p12", "*.pfx", "*.keystore",
    "id_rsa", "id_ed25519", ".netrc", ".htpasswd",
)
_SENSITIVE_DIRS = (
    ".git", "state", "config", "secrets", ".ssh", ".aws", ".config",
)


# Replies that mean the model did not do the task. Without this check any
# non-empty string became "the report": an apology, a rate-limit notice, or a
# leaked system prompt would be written to output/ and indexed as research.
_REFUSAL_PREFIXES = (
    "i'm sorry", "i am sorry", "sorry,", "i cannot", "i can't", "i can not",
    "i'm unable", "i am unable", "unable to", "as an ai", "i apologize",
    "抱歉", "对不起", "我无法", "我不能", "无法完成", "作为ai",
)
_REFUSAL_MARKERS = (
    "rate limit", "rate_limit", "too many requests", "http 429",
    "invalid api key", "unauthorized", "quota exceeded",
    "context length", "maximum context", "prompt is too long",
    "internal server error", "service unavailable",
    "upstream connect error", "bad gateway", "gateway timeout",
    "traceback (most recent call last)",
)
_HTTP_ERROR_CODE_RE = re.compile(r"\b(?:http|error|status)\s*[:/]?\s*(?:502|503|504)\b", re.IGNORECASE)


def report_problem(content: str, tools_used: int = 0,
                   min_chars: int = 400) -> Optional[str]:
    """Why ``content`` cannot be saved as a report, or None if it looks like one.

    Deliberately conservative: it only rejects shapes that are unambiguously not
    a research report, because a false positive costs a whole run.
    """
    text = (content or "").strip()
    if not text:
        return "内容为空"
    lowered = text[:400].lower()
    for prefix in _REFUSAL_PREFIXES:
        if lowered.startswith(prefix):
            return f"以拒绝/致歉语开头（{prefix!r}）"
    for marker in _REFUSAL_MARKERS:
        if marker in lowered:
            return f"看起来是错误信息（含 {marker!r}）"
    http_err = _HTTP_ERROR_CODE_RE.search(lowered)
    if http_err:
        return f"看起来是错误信息（含 {http_err.group(0)!r}）"
    return None


def is_sensitive_path(path: str, workspace: str) -> bool:
    """Whether ``path`` holds credentials rather than research material.

    Checked on the resolved real path, so ``output/../.env`` and a symlink into
    ``state/`` are both caught.
    """
    try:
        relative = os.path.relpath(os.path.realpath(path), os.path.realpath(workspace))
    except ValueError:
        return False  # different drive on Windows; the caller already refused
    if relative.startswith(".."):
        return False  # outside the workspace; containment handles that
    parts = relative.split(os.sep)
    for index, part in enumerate(parts):
        if part in _SENSITIVE_DIRS:
            return True
        if index == len(parts) - 1 and any(
            fnmatch.fnmatch(part, pattern) for pattern in _SENSITIVE_NAMES
        ):
            return True
    return False


# Kept as a module-level alias so the tool methods read cleanly.
_is_sensitive_path = is_sensitive_path

from . import provenance
from .errors import CancelledError, LLMError, LLMUnsupportedError, SearchUnavailableError
from .llm import LLMClient, LLMConfig
from .search import SearchClient, SearchConfig, SearchResult

# One URL pattern, shared with the citation check. Two copies had drifted: the
# research one excluded "。" but not "（", and the provenance one excluded "）"
# but not "（", so a citation written the natural Chinese way --
#   https://host/path（2026-09-22 发布）
# was extracted with its own annotation glued on and could never match anything
# the run had retrieved. On the 2026-09-28 round that swallowed 24 of P6's 54
# citations, which is why the infrastructure radar measured 56% while every
# stage that did not use that style measured 86-100%.
_URL_RE = provenance.URL_RE

logger = logging.getLogger(__name__)


_SEARCH_RETRY_DELAY = 3.0  # seconds before the one retry when every provider failed


@dataclass
class ResearchConfig:
    """Research loop configuration."""

    mode: str = "auto"
    max_rounds: int = 12
    max_searches: int = 12
    max_chars_per_call: int = 40000
    max_file_chars: int = 60000
    context_char_budget: int = 150000

    @classmethod
    def from_system(cls, sys_config: dict) -> "ResearchConfig":
        cfg = sys_config.get("research", {}) or {}
        return cls(
            mode=str(cfg.get("mode", "auto")).lower(),
            max_rounds=int(cfg.get("max_rounds", 12)),
            max_searches=int(cfg.get("max_searches", 12)),
            max_chars_per_call=int(cfg.get("max_chars_per_call", 40000)),
            max_file_chars=int(cfg.get("max_file_chars", 60000)),
            context_char_budget=int(cfg.get("context_char_budget", 150000)),
        )


_AGENT_SYSTEM_PROMPT = """根据素材，产出目标观众愿意看、听得懂、想继续看的视频。
当前步骤：研究事情本身，为后续讲述提供具体资料。日期：{date}。
找到值得讲的事情，保留能把它讲生动、讲明白的具体材料和原始链接，供后续作者展开讲述。
工具：search_web(objective, queries) 检索资料；read_file/list_files 读取工作区资料。报告使用任务给定的语言和数据格式。"""

_PIPELINE_SYSTEM_PROMPT = """根据素材，产出目标观众愿意看、听得懂、想继续看的视频。
当前步骤：研究事情本身，把有意思的发现、它的来龙去脉和具体细节写明白，原始资料链接随内容保留。
报告使用任务给定的语言和数据格式。"""

_PLANNER_PROMPT = """\
You plan web research. Given the task below, output ONLY a JSON array of focused search queries covering its key information needs. \
Choose the number and wording for the task rather than filling a fixed quota. \
Write the queries in the task's language (or English for technical topics). \
No commentary, no code fences.

TASK:
{task}
"""

_FINALIZE_PROMPT = """根据已收集的素材完成报告，使用任务给定的语言和数据格式。"""


class _NoSearch:
    """Stands in for the search client of a fetch-only run: any attempt to search is a bug, not a quiet no-op."""

    calls = 0
    errors: dict = {}

    def search(self, *args, **kwargs):
        raise RuntimeError("this Job reads only its declared sources; web search is switched off for it")


_FETCH_SYSTEM_PROMPT = """根据素材写研究报告，把有意思的发现、它的来龙去脉和具体细节写明白，原始资料链接随内容保留。
报告使用任务给定的语言和数据格式。"""


class ResearchAgent:
    """Runs the research workflow for a single job."""

    def __init__(
        self,
        llm_config: LLMConfig,
        search_config: SearchConfig,
        research_config: Optional[ResearchConfig] = None,
        workspace_dir: str = ".",
        cancel_token: Optional[threading.Event] = None,
        progress_cb=None,
        timeout_seconds: int = 0,
    ):
        self.llm = LLMClient(
            llm_config, cancel_token=cancel_token, progress_cb=progress_cb
        )
        self.search = SearchClient(
            search_config, cancel_token=cancel_token, progress_cb=progress_cb
        )
        self.config = research_config or ResearchConfig()
        #: source spec -> item count (or "失败：…") of a fetch-only run, for the usage record
        self.fetched: dict = {}
        self.workspace = os.path.realpath(workspace_dir)
        self._cancel = cancel_token or threading.Event()
        self._progress = progress_cb or (lambda _: None)
        self._search_calls = 0
        self._tools_used = 0
        # Every URL this run actually retrieved, for citation provenance checks.
        self.retrieved_urls: set[str] = set()
        # Original text shown by the search/file tools, for downstream authors.
        self.materials: list[str] = []
        self.batches = 1
        self._timeout_seconds = int(timeout_seconds or 0)
        self._deadline = (
            time.time() + self._timeout_seconds if self._timeout_seconds else 0.0
        )

    def _remember(self, results) -> None:
        """Record retrieved URLs so the report's citations can be verified."""
        for item in results or []:
            url = getattr(item, "url", "") or ""
            if url:
                self.retrieved_urls.add(url)

    def _remember_urls_in(self, text: str) -> None:
        """Count URLs the model *read* as traceable too.

        A synthesis stage legitimately cites URLs it found in the upstream radar
        documents rather than in its own search results. Only counting searches
        made those look like fabrications: one round's P7 was flagged at 0%
        coverage with 124 "unmatched" URLs, all of them real citations inherited
        from P1-P6.
        """
        for url in _URL_RE.findall(text or ""):
            self.retrieved_urls.add(url.rstrip(".,;)]}'\""))

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def run(
        self,
        task_prompt: str,
        objective: str = "",
        fallback_queries: Optional[list[str]] = None,
    ) -> str:
        """Execute the research workflow and return the final report."""
        mode = self.config.mode
        if mode in ("agent", "auto"):
            try:
                return self._run_agent(task_prompt)
            except LLMUnsupportedError as exc:
                if mode == "agent":
                    raise
                logger.warning(
                    "Tool calling unsupported by model/endpoint (%s); "
                    "falling back to pipeline mode",
                    exc,
                )
                self._progress({"type": "phase", "phase": "pipeline_fallback"})
        return self._run_pipeline(
            task_prompt,
            objective=objective,
            fallback_queries=fallback_queries or [],
        )

    def run_fetch_only(self, task_prompt: str, fetched_urls=(), stats: Optional[dict] = None, *,
                       sources: str = "") -> str:
        """Write the report from the fetched sources: no tools, no web search and no query planning. ``sources`` is
        the source block (it may also arrive already inside ``task_prompt``); one too large for the model is
        researched in batches and merged. ``fetched_urls`` count as retrieved for the citation check."""
        self.search = _NoSearch()
        self.fetched = dict(stats or {})
        for url in fetched_urls:
            if url:
                self.retrieved_urls.add(url)
        self._remember_urls_in(task_prompt + "\n" + sources)
        self._progress({"type": "phase", "phase": "writing_report"})
        self._check_cancel()
        return self.write_from(task_prompt, sources)

    def write_from(self, task_prompt: str, sources: str) -> str:
        """One call when the sources fit the model's window, else item-boundary batches and a merge. The provider's
        context-length refusal resizes the batches; any other model failure stops the run."""
        from . import research_batches as rb
        full = task_prompt + ("\n\n" + sources if sources else "")
        if not sources or len(full) <= rb.MAX_PROMPT_CHARS:
            try:
                return self._fetch_call(full, complete=bool(sources))
            except rb.Truncated:
                # The report outgrew the model's output in one go: the same material, written in two batches.
                logger.warning("Report reached the model's output limit; researching in batches")
                limit = max(1, len(full) // 2)
            except LLMError as exc:
                seen = rb.overflow(exc)
                if not seen or not sources:
                    raise
                logger.warning("Sources exceed the model window (%d > %d tokens); researching in batches", seen[1], seen[0])
                limit = rb.resized(seen[1], seen[0], len(full))
        else:
            limit = rb.BATCH_CHARS
        parts = rb.batches_for(sources, len(task_prompt) + 2, limit=limit)
        if len(parts) < 2:
            raise LLMError("采集材料超过模型上下文上限，但无法再按条目拆分")
        drafts, done = [], 0
        while parts:
            self._check_cancel()
            part = parts.pop(0)
            self._progress({"type": "phase", "phase": "writing_report_batch", "batch": done + 1,
                            "batches": done + 1 + len(parts)})
            try:
                drafts.append(self._fetch_call(task_prompt + "\n\n" + part + rb.BATCH_NOTE, complete=True))
                done += 1
            except rb.Truncated:
                # A batch whose candidate list outgrew the model's output is redone as two smaller batches.
                header, items = rb.split(part)
                if len(items) < 2:
                    raise
                middle = len(items) // 2
                parts[:0] = [header + "".join(items[:middle]), header + "".join(items[middle:])]
        self.batches = len(drafts)
        return self._merge(task_prompt, drafts)

    def _merge(self, task_prompt: str, drafts: list[str]) -> str:
        from . import research_batches as rb
        prompt = rb.merge_prompt(task_prompt, drafts)
        if len(prompt) > rb.MAX_PROMPT_CHARS and len(drafts) > 2:
            middle = len(drafts) // 2
            drafts = [self._merge(task_prompt, drafts[:middle]), self._merge(task_prompt, drafts[middle:])]
            prompt = rb.merge_prompt(task_prompt, drafts)
        self._progress({"type": "phase", "phase": "merging_report_batches", "batches": len(drafts)})
        merged = self._fetch_call(prompt, complete=True)
        return rb.strip_receipts(merged)[0] + "\n\n" + rb.joined_receipt(drafts)

    def _fetch_call(self, prompt: str, *, complete: bool = False) -> str:
        response = self.llm.chat([
            {"role": "system", "content": _FETCH_SYSTEM_PROMPT},
            {"role": "user", "content": prompt},
        ], tools=None)
        self._log_usage()
        if complete and getattr(response, "finish_reason", None) == "length":
            from .research_batches import Truncated
            raise Truncated("分批研究稿被模型输出长度截断，结果不完整")
        content = response.content.strip()
        problem = report_problem(content, self._tools_used)
        if problem:
            raise LLMError(f"模型输出不是可用报告：{problem}")
        return content

    def close(self) -> None:
        """Release HTTP resources."""
        self.llm.close()

    def expand_dossier(self, task_prompt: str, report: str, material: str, *, sources: str = "") -> str:
        """Use newly read body sections in the same researcher's final dossier. The collected ``sources`` go along
        when they fit the model's window; otherwise the report already distilled from them stands in for them."""
        from .research_batches import MAX_PROMPT_CHARS
        self.materials.append(material)
        self._remember_urls_in(material)
        self._check_cancel()
        self._progress({"type": "phase", "phase": "expanding_research_dossier"})
        if sources and len(task_prompt) + len(sources) + len(report) + len(material) < MAX_PROMPT_CHARS:
            task_prompt += "\n\n" + sources
        response = self.llm.chat([
            {"role": "system", "content": _FETCH_SYSTEM_PROMPT},
            {"role": "user", "content": (
                task_prompt + "\n\n## 已整理的研究底稿\n" + report
                + "\n\n## 本轮补充读取的原始正文\n" + material
                + "\n\n结合补充正文完善研究底稿，保留原有有用资料，把具体例子、操作过程与机制解释展开。"
                  "输出完整底稿，沿用任务指定的条目与来源格式，供作者和原始素材共同使用。"
            )},
        ], tools=None)
        if response.finish_reason in {"length", "content_filter"} or report_problem(response.content):
            raise RuntimeError("补充底稿未返回完整正文，沿用原研究结果")
        return response.content.strip()

    def get_usage(self) -> dict:
        """Return LLM/search consumption accumulated by this run."""
        usage = dict(self.llm.usage)
        usage["model"] = self.llm._active_model()  # the one that answered: a fallback when the configured one failed
        switches = getattr(self.llm, "model_switches", None)
        if switches:
            usage["model_switches"] = list(switches)
        usage["searches"] = self.search.calls
        if self.fetched:
            usage["fetched"] = dict(self.fetched)
        return usage

    # ------------------------------------------------------------------
    # Agent mode
    # ------------------------------------------------------------------

    def _run_agent(self, task_prompt: str) -> str:
        self._progress({"type": "phase", "phase": "researching"})
        messages: list[dict] = [
            {"role": "system", "content": self._system_prompt()},
            {"role": "user", "content": task_prompt},
        ]

        for round_no in range(1, self.config.max_rounds + 1):
            self._check_cancel()
            self._progress(
                {
                    "type": "round",
                    "round": round_no,
                    "max_rounds": self.config.max_rounds,
                }
            )
            logger.info(
                "Research round %d/%d (searches so far: %d)",
                round_no,
                self.config.max_rounds,
                self._search_calls,
            )

            response = self.llm.chat(messages, tools=_tool_definitions())

            if not response.tool_calls:
                content = response.content.strip()
                # A run that stopped on the output token limit produced half a
                # document. Saving that as the day's report is worse than
                # failing, so it is caught here rather than downstream.
                if response.finish_reason == "length":
                    raise LLMError(
                        f"模型输出在 {self.llm.config.max_tokens} tokens 处被截断，"
                        "报告不完整；请提高 ai.max_tokens 或缩小任务范围"
                    )
                problem = report_problem(content, self._tools_used)
                if problem:
                    raise LLMError(f"模型输出不是可用报告：{problem}")
                self._log_usage()
                return content

            messages.append(response.assistant_message)
            for tool_call in response.tool_calls:
                self._check_cancel()
                self._tools_used += 1
                self._progress({"type": "tool", "tool": tool_call.name})
                logger.info("Tool call: %s", tool_call.name)
                result = self._execute_tool(tool_call.name, tool_call.arguments)
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": tool_call.id,
                        "content": result,
                    }
                )
            self._compact_history(messages)

        logger.info("Research round limit reached; requesting final report")
        messages.append({"role": "user", "content": _FINALIZE_PROMPT})
        response = self.llm.chat(messages, tools=None)
        self._log_usage()
        return self._validate_report_response(response)

    def _validate_report_response(self, response) -> str:
        content = response.content.strip()
        if response.finish_reason == "length":
            raise LLMError(
                f"模型输出在 {self.llm.config.max_tokens} tokens 处被截断，"
                "报告不完整；请提高 ai.max_tokens 或缩小任务范围"
            )
        problem = report_problem(content, self._tools_used)
        if problem:
            raise LLMError(f"模型输出不是可用报告：{problem}")
        return content

    def _execute_tool(self, name: str, arguments: dict) -> str:
        try:
            if name == "search_web":
                return self._tool_search_web(arguments)
            if name == "read_webpage":
                url = str(arguments.get("url") or "")
                from urllib.parse import urlsplit
                parsed = urlsplit(url)
                if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password:
                    return "Error: provide a public HTTP or HTTPS URL without credentials"
                from . import source_pages
                cached = source_pages.get_cached_page(url)
                if cached:
                    self._remember(cached)
                    rendered = self._truncate(SearchClient.format_results(cached), self.config.max_chars_per_call)
                    self.materials.append(rendered)
                    return rendered
                result = self.search.read_page(url)
                source_pages.store_cached_page(url, [result])
                self._remember([result])
                rendered = self._truncate(SearchClient.format_results([result]), self.config.max_chars_per_call)
                self.materials.append(rendered)
                return rendered
            if name == "read_file":
                return self._tool_read_file(arguments)
            if name == "list_files":
                return self._tool_list_files(arguments)
            return f"Error: unknown tool '{name}'"
        except (CancelledError, SearchUnavailableError):
            raise
        except Exception as exc:  # noqa: BLE001 - fed back to the model
            logger.warning("Tool '%s' failed: %s", name, exc)
            return f"Error: {exc}"

    def _search_or_abort(self, queries: list[str], objective: str) -> list[SearchResult]:
        """Search; if no provider can answer, retry once, then end the run.

        Writing on without sources is the worse outcome: the report reads as
        researched and the run is recorded as a success.
        """
        from core import search_health

        try:
            return self.search.search(queries, objective=objective)
        except SearchUnavailableError as exc:
            if exc.reasons and all(search_health.classify(why) for why in exc.reasons.values()):
                raise  # out of credits, bad keys or rate limits: a retry seconds later meets the same answers
            logger.warning("Web search unavailable, retrying once: %s", exc)
        self._check_cancel()
        time.sleep(_SEARCH_RETRY_DELAY)
        # a second SearchUnavailableError propagates and fails the run
        return self.search.search(queries, objective=objective)

    def _tool_search_web(self, arguments: dict) -> str:
        if self._search_calls >= self.config.max_searches:
            return (
                "Search budget exhausted. Write the final report now using "
                "the evidence already gathered."
            )
        queries = arguments.get("queries") or []
        if isinstance(queries, str):
            queries = [queries]
        objective = arguments.get("objective") or ""
        self._search_calls += 1

        results = self._search_or_abort(queries, objective)
        self._remember(results)
        if not results:
            return (
                "Error: web search returned no results. Try different queries."
            )
        logger.info(
            "Search tool returned %d sources for: %s",
            len(results),
            "; ".join(queries)[:120],
        )
        rendered = self._truncate(
            SearchClient.format_results(results), self.config.max_chars_per_call
        )
        # Credit every URL the model was actually shown, not just each result's
        # own link. format_results() renders the excerpts too, and a news
        # snippet routinely carries an outbound link the model then cites.
        # Recording only item.url made those look fabricated: the 2026-09-26
        # research/ai run was flagged at 53% coverage with 42 "unmatched" URLs
        # that were all real sources the model had read in a snippet.
        self._remember_urls_in(rendered)
        self.materials.append(rendered)
        return rendered

    def _tool_read_file(self, arguments: dict) -> str:
        path = str(arguments.get("path") or "").strip()
        if not path:
            return "Error: 'path' is required"
        resolved = self._resolve_workspace_path(path)
        if resolved is None:
            return f"Error: path escapes the workspace: {path}"
        if not os.path.isfile(resolved):
            return f"Error: file not found: {path}"
        try:
            with open(resolved, "r", encoding="utf-8", errors="replace") as fh:
                content = fh.read()
        except OSError as exc:
            return f"Error: cannot read {path}: {exc}"
        logger.info("Tool read_file: %s (%d chars)", path, len(content))
        self._remember_urls_in(content)
        rendered = self._truncate(
            f"# {path}\n\n{content}", self.config.max_file_chars
        )
        self.materials.append(rendered)
        return rendered

    def _tool_list_files(self, arguments: dict) -> str:
        directory = str(arguments.get("directory") or ".").strip() or "."
        pattern = str(arguments.get("pattern") or "**/*.md").strip() or "**/*.md"
        base = self._resolve_workspace_path(directory)
        if base is None:
            return f"Error: path escapes the workspace: {directory}"
        matches = glob.glob(os.path.join(base, pattern), recursive=True)
        files = []
        for match in matches:
            if not os.path.isfile(match):
                continue
            resolved = self._resolve_workspace_path(match)
            if resolved is None or is_sensitive_path(resolved, self.workspace):
                continue
            files.append(os.path.relpath(resolved, self.workspace))
        files = sorted(set(files))
        if not files:
            return f"(no files matching {pattern} under {directory})"
        return "\n".join(files[:200])

    # ------------------------------------------------------------------
    # Pipeline mode (fallback)
    # ------------------------------------------------------------------

    def _run_pipeline(
        self,
        task_prompt: str,
        objective: str = "",
        fallback_queries: Optional[list[str]] = None,
    ) -> str:
        self._progress({"type": "phase", "phase": "researching"})
        self._check_cancel()
        queries = self._plan_queries(task_prompt)
        if not queries:
            queries = list(fallback_queries or [])
        logger.info("Pipeline search queries: %s", "; ".join(queries) or "(none)")

        results: list[SearchResult] = []
        if queries:
            self._search_calls += 1
            results = self._search_or_abort(queries, objective)
            self._remember(results)

        if results:
            sources = self._truncate(
                SearchClient.format_results(results),
                self.config.context_char_budget // 2,
            )
            self.materials.append(sources)
        else:
            sources = (
                "(No web search results were supplied.)"
            )

        self._progress({"type": "phase", "phase": "writing_report"})
        self._check_cancel()
        messages = [
            {"role": "system", "content": _PIPELINE_SYSTEM_PROMPT},
            {
                "role": "user",
                "content": (
                    f"{task_prompt}\n\n"
                    f"=== WEB RESEARCH RESULTS ===\n\n{sources}\n\n"
                    "=== END OF RESEARCH RESULTS ===\n\n"
                    "Write the complete final report now."
                ),
            },
        ]
        response = self.llm.chat(messages, tools=None)
        self._log_usage()
        return self._validate_report_response(response)

    def _plan_queries(self, task_prompt: str) -> list[str]:
        try:
            response = self.llm.chat(
                [
                    {
                        "role": "user",
                        "content": _PLANNER_PROMPT.format(
                            task=task_prompt[:4000]
                        ),
                    }
                ],
                tools=None,
                temperature=0.2,
                max_tokens=500,
            )
        except CancelledError:
            raise
        except LLMError as exc:
            logger.warning("Query planning failed: %s", exc)
            return []

        match = re.search(r"\[.*\]", response.content, re.DOTALL)
        if not match:
            logger.warning("Planner did not return a JSON array")
            return []
        try:
            queries = json.loads(match.group(0))
        except json.JSONDecodeError:
            logger.warning("Planner returned malformed JSON")
            return []
        if not isinstance(queries, list):
            return []
        return [str(q) for q in queries if str(q).strip()][:8]

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _system_prompt(self) -> str:
        from datetime import datetime

        return _AGENT_SYSTEM_PROMPT.format(
            date=datetime.now().strftime("%Y-%m-%d")
        )

    def _resolve_workspace_path(self, path: str) -> Optional[str]:
        candidate = path if os.path.isabs(path) else os.path.join(
            self.workspace, path
        )
        resolved = os.path.realpath(candidate)
        if resolved != self.workspace and not resolved.startswith(
            self.workspace + os.sep
        ):
            return None
        if _is_sensitive_path(resolved, self.workspace):
            logger.warning("Tool read refused for sensitive path: %s", path)
            return None
        return resolved

    def _compact_history(self, messages: list[dict]) -> None:
        """Shrink old tool results when the conversation grows too large.

        Keeps the most recent exchanges intact and truncates older tool
        outputs, which are the bulk of the transcript.
        """

        # Only what the agent read along the way counts. The task's own material can exceed the
        # budget by itself; counting it would shrink every page the agent reads to 800 characters.
        def total_chars() -> int:
            return sum(len(str(m.get("content") or "")) for m in messages if m.get("role") == "tool")

        if total_chars() <= self.config.context_char_budget:
            return

        keep_recent = 6
        for msg in messages[:-keep_recent]:
            if msg.get("role") != "tool":
                continue
            content = str(msg.get("content") or "")
            if len(content) <= 800:
                continue
            msg["content"] = (
                content[:800]
                + "\n\n[... older search results truncated to save context ...]"
            )
            if total_chars() <= self.config.context_char_budget:
                return
        logger.debug(
            "Context compaction did not reach budget (now %d chars)",
            total_chars(),
        )

    def _check_cancel(self) -> None:
        if self._cancel.is_set():
            raise CancelledError("Cancelled during research")
        if self._deadline and time.time() > self._deadline:
            raise TimeoutError(
                f"Research exceeded the job timeout of "
                f"{self._timeout_seconds}s. Increase runtime.timeout_seconds "
                f"in the job YAML or ai.timeout in config/system.yaml."
            )

    @staticmethod
    def _truncate(text: str, limit: int) -> str:
        if len(text) <= limit:
            return text
        return text[:limit] + "\n\n[... truncated ...]"

    def _log_usage(self) -> None:
        usage = self.llm.usage
        if usage.get("requests"):
            logger.info(
                "LLM usage: %d requests, %d prompt + %d completion tokens",
                usage["requests"],
                usage["prompt_tokens"],
                usage["completion_tokens"],
            )


def _tool_definitions() -> list[dict]:
    """OpenAI-style tool schemas exposed to the model."""
    return [
        {"type": "function", "function": {
            "name": "read_webpage",
            "description": "Read the body of a known public webpage to expand a search excerpt or answer a topic's missing question.",
            "parameters": {"type": "object", "properties": {"url": {"type": "string"}}, "required": ["url"]},
        }},
        {
            "type": "function",
            "function": {
                "name": "search_web",
                "description": (
                    "Search the live web for recent information. Returns "
                    "ranked sources with excerpts. Use 1-5 concise keyword "
                    "queries (3-6 words each) and call it multiple times "
                    "with different angles before writing the report."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "objective": {
                            "type": "string",
                            "description": (
                                "Natural-language description of the research "
                                "goal driving this search."
                            ),
                        },
                        "queries": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "1-5 concise keyword queries.",
                        },
                    },
                    "required": ["queries"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "read_file",
                "description": (
                    "Read a text or Markdown file from the project workspace. "
                    "Use relative paths, e.g. "
                    "'output/practical_ai_intelligence/2026-06-27/01_report.md'."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "path": {
                            "type": "string",
                            "description": "Workspace-relative file path.",
                        }
                    },
                    "required": ["path"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "list_files",
                "description": "List files in the project workspace.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "directory": {
                            "type": "string",
                            "description": "Workspace-relative directory.",
                        },
                        "pattern": {
                            "type": "string",
                            "description": "Glob pattern, e.g. '**/*.md'.",
                        },
                    },
                    "required": [],
                },
            },
        },
    ]
