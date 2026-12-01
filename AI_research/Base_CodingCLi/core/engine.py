"""
Research Engine - core workflow orchestrator.

Loads job config, renders the prompt, runs the research agent
(LLM API + web search API), and saves the report.
"""

import logging
import os
import re
import time
import threading
from datetime import datetime, timedelta
from typing import Optional

from . import telemetry
from .config import load_system_config, load_job, list_jobs
from .errors import CancelledError, LLMError
from .extractor import extract_report
from .fileio import atomic_write
from .llm import LLMConfig
from .lock import LockManager, LockAcquireError
from .research import ResearchAgent, ResearchConfig
from .search import SearchConfig
from .state import StateManager

logger = logging.getLogger(__name__)

__all__ = ["ResearchEngine", "CancelledError"]


class ResearchEngine:
    """Core engine for running research jobs."""

    def __init__(self, config_dir: str = "config", jobs_dir: str = "jobs",
                 cancel_token: Optional[threading.Event] = None,
                 progress_cb=None, workspace_dir: Optional[str] = None,
                 date_override: Optional[str] = None,
                 user: Optional[str] = None,
                 prompt_vars: Optional[dict] = None,
                 timeout_override: Optional[int] = None,
                 state_dir: Optional[str] = None):
        self.config_dir = config_dir
        self.jobs_dir = jobs_dir
        self.sys = load_system_config(config_dir)
        self._cancel = cancel_token or threading.Event()
        self._progress = progress_cb or (lambda _: None)
        self.workspace_dir = os.path.abspath(workspace_dir or os.getcwd())
        self.state_dir = os.path.abspath(state_dir or os.path.join(self.workspace_dir, 'state'))
        try:
            from . import search_health
            if search_health._path() is None:
                search_health.use_state_dir(self.state_dir)
        except Exception:
            pass
        self._date_override = date_override
        # An explicit limit from the caller (run.py --timeout) outranks both
        # the job's runtime.timeout_seconds and system.yaml. Mutating self.sys
        # instead did nothing at all: the config was already loaded above, and
        # 25 of 37 jobs carry their own timeout_seconds, so the flag was
        # ignored twice over while appearing to be accepted.
        self._timeout_override = (
            int(timeout_override) if timeout_override else None)
        self.user = user or ""
        # Extra {placeholder} values supplied by the caller. The synthesis
        # stages use this to receive the upstream reports they are meant to
        # read, instead of hoping the model guesses the right path and spends
        # its whole context budget rediscovering them through read_file.
        self.prompt_vars = dict(prompt_vars or {})

    def _now(self) -> datetime:
        """Current time, with the date replaced by date_override when set.

        Used to backfill a past pipeline round: prompts and output paths
        resolve {date} to that round's date instead of today.
        """
        now = datetime.now()
        if self._date_override:
            try:
                target = datetime.strptime(self._date_override, "%Y-%m-%d")
                return now.replace(year=target.year, month=target.month,
                                   day=target.day)
            except ValueError:
                logger.warning("Invalid date_override: %s", self._date_override)
        return now

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def _notify(self, event: str, title: str, message: str,
                fields: Optional[dict] = None) -> None:
        """Best-effort webhook notification (never raises)."""
        try:
            from .notify import send

            send(event, title, message, fields=fields, sys_config=self.sys)
        except Exception:  # noqa: BLE001 - notifications are optional
            logger.debug("Notification skipped for %s", title)

    def run_job(self, job_name: str, verbose: bool = False) -> Optional[str]:
        """Run a single job. Returns output path on success, None on failure."""
        with telemetry.track("research", **self._telemetry_attrs(job_name)) as span:
            result = self._run_job(job_name, verbose)
            if result is None:
                span["status"] = "cancelled" if self._cancel.is_set() else "failed"
            return result

    def _telemetry_attrs(self, job_name: str) -> dict:
        """Which Job, which run, and (when the Job belongs to one) which matrix its research is billed to."""
        attrs = {"job": job_name, "run_ts": self._now().strftime("%Y-%m-%dT%H:%M:%S%z")}
        try:
            from . import matrices
            matrix = matrices.of_job(job_name, self.config_dir)
            if matrix is not None:
                attrs["matrix"] = matrix.key
        except Exception:  # noqa: BLE001 - attribution is optional
            pass
        return attrs

    def _run_job(self, job_name: str, verbose: bool = False) -> Optional[str]:
        context=getattr(self,'run_context',{})
        self.run_context = {}  # One execution context must not leak into the next Job of a reused engine.
        job = context.get('job') or load_job(self.jobs_dir, job_name)
        if not job:
            logger.info("Job not found: %s", job_name)
            print(f"  [{job_name}] NOT FOUND: no matching job file")
            return None

        if not job.get("enabled", True):
            logger.info("Job '%s' is disabled, skipping.", job_name)
            print(f"  [{job_name}] SKIPPED: job is disabled (enabled: false)")
            return None

        if job.get('source_collection'):
            from .material_collection import run as collect_materials
            return collect_materials(self, job)

        if job.get("source_discovery"):
            from .source_discovery import run as discover_sources
            return discover_sources(self, job)

        if job.get("topic_ideas"):
            from .theme_ideas import run as generate_themes
            return generate_themes(self, job)

        if job.get("topic_discovery"):
            from .theme_discovery import run as discover_themes
            return discover_themes(self, job)

        # Mark matrix membership / event isolation (spec/matrices.md). Domain and keywords stay on the Job file.
        from . import matrices
        if not context.get('job'):
            job = matrices.for_run(job, self.config_dir)
        from .research_window import freeze
        if not context.get('legacy'):
            from .production_policy import issue
            context=issue(self.config_dir,self.state_dir,job,self._now(),context)
        if context.get('research_window'):
            job={**job,'_collection_window':context['research_window'],'_issue_id':context['issue_id'],
                 '_production_policy':context.get('policy', {})}
        else:
            job = freeze(job, self._now())
        self._current_job_key = job.get("_file", job_name)
        self._events_exclude = matrices.jobs_of_other_matrices(self._current_job_key, self.config_dir)

        logger.info("Running job: %s", job_name)
        desc = job.get("description", "")
        print(f"  [{job_name}] {desc}")

        # --- Lock: prevent concurrent execution ---
        runtime_cfg = job.get("runtime", {})
        if self._timeout_override:
            timeout = self._timeout_override
        else:
            timeout = runtime_cfg.get("timeout_seconds",
                                      self.sys.get("ai", {}).get("timeout", 1800))
        stale_after = timeout + 300  # 5 min buffer for crash recovery

        start_time = time.time()
        output_path = None
        agent: Optional[ResearchAgent] = None
        usage: Optional[dict] = None
        self._source_pending = None
        self._source_search_client = None
        self._supply_pending = None
        self._supply_receipt = None

        from . import source_pages
        try:
            with LockManager(job.get("_file", job_name), stale_after=stale_after), source_pages.page_cache_scope() as page_cache:

                if self._cancel.is_set():
                    raise CancelledError("Job cancelled before start")

                self._progress({"type": "phase", "phase": "building_prompt"})
                print(f"  [{job_name}] Building prompt...")
                output_path = self._resolve_output_path(job)
                prompt = base_prompt = self._build_prompt(job)
                fetch_only = job.get("search") is False  # Initial research reads declared sources; optional enrichment runs later.
                fetched = None
                source_block = ""
                from . import knowledge_job, opencode_gather, opencode_cli, opencode_pipeline, research_v2

                gather_cfg = opencode_cli.gather_settings(self.config_dir)
                use_research_v2 = (
                    research_v2.enabled(job, gather_cfg)
                    and opencode_cli.available({**gather_cfg, "enabled": True})
                )
                use_topic_pipeline = (not use_research_v2) and opencode_pipeline.enabled(job, gather_cfg)
                use_single_topic_pipeline = (
                    not use_research_v2
                    and not use_topic_pipeline
                    and opencode_pipeline.single_topic_enabled(job, gather_cfg)
                    and opencode_cli.available({**gather_cfg, "enabled": True})
                )
                use_any_opencode_pipeline = use_research_v2 or use_topic_pipeline or use_single_topic_pipeline

                def _load_sources(*, skip_teaser_details: bool = False):
                    """Always ``(source_block, fetched_or_None)``."""
                    if knowledge_job.enabled(job):
                        # Declared knowledge Job: no sources by design; it sees only what it already covered.
                        if issue := knowledge_job.problem(job):
                            raise ValueError(issue)
                        block = knowledge_job.block(knowledge_job.past_titles(job, self.workspace_dir))
                        if job.get("sources"):
                            from .sources import fetch_all, resolve
                            specs = resolve(list(job["sources"]), self.config_dir)
                            ideas = fetch_all(specs, limit_per_source=int(job.get("sources_limit", 8)))
                            logger.info("Knowledge job topic ideas: %d items from %d source(s)", len(ideas), len(specs))
                            block += "\n\n" + knowledge_job.topic_block(ideas)
                        return block, ([], {})
                    target_job = {**job, "source_detail_pages": 0} if skip_teaser_details else job
                    if fetch_only:
                        return self._fetch_sources_strict(target_job)
                    return self._fetch_sources_block(target_job), None

                self._opencode_gather_receipt = {}
                self._source_fallback_error = ""
                if use_single_topic_pipeline or use_research_v2:
                    # Single-topic theme research and v2 OpenCode workflows do live primary research;
                    # do not pre-fetch legacy column RSS/leaderboard feeds that pollute seed URLs or report_material.
                    source_block, fetched = "", None
                elif use_topic_pipeline:
                    # Four-stage OpenCode pipeline: fetch lightweight source index first,
                    # skip full-page teaser expansion (Stage 3 reads deep pages per selected topic).
                    try:
                        source_block, fetched = _load_sources(skip_teaser_details=True)
                    except CancelledError:
                        raise
                    except Exception as exc:  # noqa: BLE001 - OpenCode can still research via websearch
                        self._source_fallback_error = str(exc)[:300]
                        logger.warning("Declared sources unavailable; continuing with OpenCode pipeline: %s",
                                       self._source_fallback_error)
                        source_block = ""
                        fetched = ([], {"declared_sources": "跳过：" + self._source_fallback_error[:160]})
                else:
                    # Declared sources and OpenCode gather run in parallel; both feed the report agent.
                    try:
                        run_gather = opencode_gather.wanted(job, gather_cfg)
                    except Exception:
                        run_gather = False
                    if run_gather:
                        from concurrent.futures import ThreadPoolExecutor
                        def _load_sources_scoped():
                            with source_pages.page_cache_scope(page_cache):
                                return _load_sources()
                        with ThreadPoolExecutor(max_workers=2, thread_name_prefix="research-gather") as pool:
                            src_fut = pool.submit(_load_sources_scoped)
                            gather_fut = pool.submit(opencode_gather.gather, self, job)
                            src_error: BaseException | None = None
                            gather_block = ""
                            try:
                                source_block, fetched = src_fut.result()
                            except BaseException as exc:  # noqa: BLE001 - always wait for gather below
                                src_error = exc
                            try:
                                gather_block, self._opencode_gather_receipt = gather_fut.result()
                            except CancelledError:
                                raise
                            except Exception as exc:  # noqa: BLE001 - gather is additive
                                logger.warning("OpenCode gather skipped: %s", exc)
                                self._opencode_gather_receipt = {"error": str(exc)[:300]}
                            if isinstance(src_error, CancelledError):
                                raise src_error
                            if src_error is not None:
                                if gather_block:
                                    self._source_fallback_error = str(src_error)[:300]
                                    logger.warning("Declared sources unavailable; continuing with OpenCode gather only: %s",
                                                   self._source_fallback_error)
                                    source_block = gather_block
                                    fetched = ([], {"declared_sources": "跳过：" + self._source_fallback_error[:160]})
                                else:
                                    raise src_error
                            elif gather_block:
                                source_block = (source_block + "\n\n---\n\n" + gather_block) if source_block else gather_block
                                logger.info("OpenCode gather attached: %s", self._opencode_gather_receipt)
                    else:
                        source_block, fetched = _load_sources()
                if source_block and not use_any_opencode_pipeline:
                    prompt = f"{prompt}\n\n{source_block}"
                logger.debug("Prompt built: %d chars", len(prompt))
                if verbose:
                    logger.debug("Prompt preview:\n%s", prompt[:500])

                if self._cancel.is_set():
                    raise CancelledError("Job cancelled before research")

                from .video import audience_strategy, question_material
                audience_direct = (
                    not use_any_opencode_pipeline
                    and fetch_only
                    and bool(source_block)
                    and audience_strategy.direct_from_materials(job, self.sys)
                )

                def _run_fetch_agent() -> tuple[str, dict]:
                    nonlocal agent
                    research_cfg = ResearchConfig.from_system(self.sys)
                    if job.get("max_searches") is not None:  # a Job may cap its own searches below the system default
                        research_cfg.max_searches = int(job["max_searches"])
                    agent = ResearchAgent(
                        llm_config=LLMConfig.from_system(self.sys, "ai"),
                        search_config=SearchConfig.from_system(self.sys),
                        research_config=research_cfg,
                        workspace_dir=self.workspace_dir,
                        cancel_token=self._cancel,
                        progress_cb=self._progress,
                        timeout_seconds=timeout,
                    )
                    gather_urls = [u for u in (self._opencode_gather_receipt or {}).get("urls") or [] if u]
                    source_urls = [r.url for r in (fetched[0] if fetched else []) if getattr(r, "url", None)]
                    stats = dict((fetched[1] if fetched else {}) or {})
                    for url in gather_urls:
                        stats.setdefault("opencode_gather:" + url, 1)
                    text = agent.run_fetch_only(
                        base_prompt, fetched_urls=source_urls + gather_urls, stats=stats,
                        sources=source_block or "")
                    return text, agent.get_usage()

                dossier_detail = {}
                pipeline_material = ""
                pipeline_receipt = {}
                if use_any_opencode_pipeline:
                    if use_research_v2:
                        v2_mode = research_v2.mode_of(job)
                        logger.info("Job '%s' using research_v2 pipeline (%s)", job_name, v2_mode)
                        print(f"  [{job_name}] Running research_v2 ({v2_mode})...")
                        raw_content, pipeline_material, pipeline_receipt = research_v2.run(
                            self, job, gather_cfg, output_path=output_path
                        )
                    elif use_single_topic_pipeline:
                        logger.info("Job '%s' using single-topic OpenCode pipeline (%s)", job_name, opencode_pipeline.SINGLE_MODE_NAME)
                        print(f"  [{job_name}] Running single-topic OpenCode deep research...")
                        raw_content, pipeline_material, pipeline_receipt = opencode_pipeline.run_single_topic(
                            self, job, source_block
                        )
                    else:
                        logger.info("Job '%s' using 4-stage OpenCode topic pipeline (%s)", job_name, opencode_pipeline.MODE_NAME)
                        print(f"  [{job_name}] Running 4-stage OpenCode topic pipeline...")
                        raw_content, pipeline_material, pipeline_receipt = opencode_pipeline.run(
                            self, job, source_block, knowledge=knowledge_job.enabled(job)
                        )
                    self._prompt_urls.update(_urls_in(source_block))
                    for item in (fetched[0] if fetched else []):
                        if getattr(item, "url", None):
                            self._prompt_urls.add(item.url)
                    for url in pipeline_receipt.get("urls") or []:
                        if url:
                            self._prompt_urls.add(url)
                    usage = {
                        "searches": 0,
                        "opencode_pipeline": {
                            k: v for k, v in pipeline_receipt.items() if k != "urls"
                        },
                    }
                    for src_usage in (
                        pipeline_receipt.get("usage") or {},
                        (pipeline_receipt.get("soft_filter") or {}).get("usage") or {},
                        (pipeline_receipt.get("discovery") or {}).get("fallback_usage") or {},
                    ):
                        for name, value in src_usage.items():
                            if isinstance(value, (int, float)) and not isinstance(value, bool):
                                usage[name] = usage.get(name, 0) + value
                elif audience_direct:
                    logger.info("Job '%s' using audience-direct mode (skipping redundant R7/R8 drafting)", job_name)
                    self._prompt_urls.update(_urls_in(source_block))
                    for item in (fetched[0] if fetched else []):
                        if getattr(item, "url", None):
                            self._prompt_urls.add(item.url)
                    for url in (self._opencode_gather_receipt or {}).get("urls") or []:
                        if url:
                            self._prompt_urls.add(url)
                    raw_content = ""
                    usage = {"searches": 0, "audience_direct": True}
                else:
                    print(f"  [{job_name}] Researching (LLM + web search)...")
                    if fetch_only:
                        raw_content, usage = _run_fetch_agent()
                    else:
                        research_cfg = ResearchConfig.from_system(self.sys)
                        if job.get("max_searches") is not None:  # a Job may cap its own searches below the system default
                            research_cfg.max_searches = int(job["max_searches"])
                        agent = ResearchAgent(
                            llm_config=LLMConfig.from_system(self.sys, "ai"),
                            search_config=SearchConfig.from_system(self.sys),
                            research_config=research_cfg,
                            workspace_dir=self.workspace_dir,
                            cancel_token=self._cancel,
                            progress_cb=self._progress,
                            timeout_seconds=timeout,
                        )
                        objective = " - ".join(
                            part for part in (job.get("name", ""), desc) if part
                        )
                        from .research_window import instruction
                        objective += instruction(job.get('_collection_window'))
                        from .research_batches import MAX_PROMPT_CHARS
                        if source_block and len(prompt) > MAX_PROMPT_CHARS:
                            # The searching agent keeps its first message for the whole run: collected material too large
                            # for the window is first researched in batches, and the agent continues from that draft.
                            agent._remember_urls_in(source_block)
                            digest = agent.write_from(base_prompt, source_block)
                            prompt = (f"{base_prompt}\n\n## 本期采集材料的分批整理稿\n本期采集材料超过单次处理上限，"
                                      f"已分 {agent.batches} 批整理如下，原始链接保留在条目中。\n\n{digest}")
                        raw_content = agent.run(
                            prompt,
                            objective=objective,
                            fallback_queries=job.get("keywords", []),
                        )
                        usage = agent.get_usage()
                    # Migrated columns deepen the researcher's chosen candidates by
                    # reading existing links, before the ordinary report is saved.
                    from .ai_dossier_sources import enrich, wanted
                    if wanted(job) and raw_content:
                        from .search import SearchClient
                        reader = SearchClient(SearchConfig.from_system(self.sys), cancel_token=self._cancel,
                                              progress_cb=self._progress)
                        extra, dossier_detail = enrich(
                            job, raw_content, "\n\n".join([source_block, *agent.materials]),
                            search_client=reader, cancel_token=self._cancel, progress_cb=self._progress)
                        if extra:
                            import hashlib
                            import json
                            initial = output_path + ".dossier-initial-" + hashlib.sha256(raw_content.encode()).hexdigest()[:16] + ".json"
                            atomic_write(initial, json.dumps({"version": 1, "report": raw_content}, ensure_ascii=False) + "\n")
                            dossier_detail["initial_report"] = initial
                            try:
                                from .research_batches import joined_receipt, strip_receipts
                                initial_report = raw_content
                                raw_content = agent.expand_dossier(base_prompt, raw_content, extra,
                                                                   sources=source_block or "")
                                # The rewrite may drop the material receipt; the supply commit reads it, so carry it over.
                                if strip_receipts(initial_report)[1] != strip_receipts("")[1] and "material-use" not in raw_content:
                                    raw_content = raw_content.rstrip() + "\n\n" + joined_receipt([initial_report])
                                dossier_detail["expanded"] = True
                            except (CancelledError, LLMError):
                                raise  # the model API is out or refused: stop the run rather than keep a thinner report
                            except Exception as exc:
                                dossier_detail.update(expanded=False, expansion_error=str(exc)[:300])
                                logger.warning("Dossier expansion kept the initial report: %s", exc)
                            usage = agent.get_usage()
                if job.get('_collection_window'):
                    usage['collection_window'] = job['_collection_window']
                if context.get('issue_id'):
                    usage['production_issue'] = {k:context[k] for k in ('issue_id','policy_revision','research_window')}
                if self._supply_receipt is not None:
                    usage["source_supply"] = self._supply_receipt
                if self._source_fallback_error:
                    usage["declared_sources_skipped"] = self._source_fallback_error
                if self._source_search_client is not None:
                    usage["searches"] = int(usage.get("searches") or 0) + self._source_search_client.calls
                cache_stats = page_cache.stats()
                if cache_stats["entries"] or cache_stats["hits"] or cache_stats["negative_hits"] or cache_stats["host_fast_fails"]:
                    usage["page_cache"] = cache_stats

                if self._cancel.is_set():
                    raise CancelledError("Job cancelled after research")

                self._progress({"type": "phase", "phase": "saving_output"})
                print(f"  [{job_name}] Saving output...")

                if use_research_v2 and (pipeline_receipt or {}).get("status") in {"no_material_updates", "dropped"}:
                    skip_status = str(pipeline_receipt.get("status"))
                    skip_msg = ("本窗口无足够分量的新增资讯，已跳过出稿" if skip_status == "no_material_updates"
                                else f"独立审稿判定 DROP，未落盘报告：{pipeline_receipt.get('review_summary') or ''}")
                    elapsed = round(time.time() - start_time, 1)
                    logger.info("Job '%s' skipped by research_v2 (%s)", job_name, skip_status)
                    print(f"  [{job_name}] SKIPPED ({skip_status})")
                    self._progress({"type": "status", "status": "skipped", "duration_seconds": elapsed})
                    StateManager.update(job_name, "skipped", error=skip_msg, usage=usage,
                                        user=self.user, duration_seconds=elapsed)
                    return None

                if not audience_direct and (not raw_content or not raw_content.strip()):
                    logger.error("No output content for job '%s'", job_name)
                    print(f"  [{job_name}] FAILED: model returned no content")
                    StateManager.update(job_name, "failed",
                                        error="Model returned no content",
                                        usage=usage,
                                        user=self.user,
                                        duration_seconds=round(
                                            time.time() - start_time, 1))
                    self._notify("failed", f"Job 失败: {job_name}",
                                 "模型未返回内容",
                                 fields={"job": job_name, "status": "failed"})
                    return None

                cleaned = (raw_content if use_any_opencode_pipeline
                           else "" if audience_direct
                           else extract_report(raw_content, self.sys, cancel_token=self._cancel))
                if use_any_opencode_pipeline and self._supply_pending:
                    cleaned = cleaned.rstrip() + "\n" + audience_strategy.supply_receipt(cleaned, self._supply_pending) + "\n"
                audience_detail = {}
                supplement_material = ""
                if not use_any_opencode_pipeline and audience_strategy.job_channel(job):
                    self._progress({"type": "phase", "phase": "organizing_topics"})
                    initial_report = cleaned
                    import hashlib
                    import json
                    initial_path = output_path + ".audience-initial-" + hashlib.sha256(cleaned.encode()).hexdigest()[:16] + ".json"
                    atomic_write(initial_path, json.dumps({"report": initial_report}, ensure_ascii=False) + "\n")
                    covered_history = self._covered_videos_block(job_name)
                    extra_kwargs = {"covered_history": covered_history} if covered_history else {}
                    cleaned, audience_detail = audience_strategy.prepare_report(
                        job, cleaned, "\n\n".join([source_block or "", *getattr(agent, "materials", [])]),
                        LLMConfig.from_system(self.sys, "ai"), cancel_token=self._cancel, **extra_kwargs)
                    if audience_direct and (audience_detail.get("status") == "kept_original" or not cleaned.strip()):
                        logger.warning("Audience-direct failed for '%s'; falling back to ResearchAgent", job_name)
                        raw_content, fallback_usage = _run_fetch_agent()
                        usage.update(fallback_usage)
                        usage["audience_direct_fallback"] = True
                        cleaned = extract_report(raw_content, self.sys, cancel_token=self._cancel)
                    opencode_gathered = bool((self._opencode_gather_receipt or {}).get("packet_count"))
                    cleaned, supplement_material, supplement_detail = question_material.enhance(
                        job, cleaned, "\n\n".join([source_block or "", *getattr(agent, "materials", [])]),
                        {**audience_detail, "initial_report": initial_report}, self.sys,
                        cancel_token=self._cancel, progress_cb=self._progress,
                        opencode_gathered=opencode_gathered)
                    if supplement_detail:
                        audience_detail["question_material"] = supplement_detail
                        # These URLs were actually read by the supplemental stage.
                        # Keep the existing citation display consistent with its inputs.
                        self._prompt_urls.update(
                            source["url"] for topic in supplement_detail.get("topics", [])
                            for source in topic.get("retrieved_sources", []) if source.get("text"))
                        for name, value in supplement_detail.get("usage", {}).items():
                            if isinstance(value, (int, float)) and not isinstance(value, bool):
                                usage[name] = usage.get(name, 0) + value
                    if self._supply_pending:
                        cleaned += "\n" + audience_strategy.supply_receipt(cleaned, self._supply_pending) + "\n"
                    if self._cancel.is_set():
                        raise CancelledError("Job cancelled after topic organization")
                    audience_detail["initial_report_path"] = initial_path
                    receipt_path = output_path + ".audience-" + hashlib.sha256(cleaned.encode()).hexdigest()[:16] + ".json"
                    atomic_write(receipt_path, json.dumps({"initial_report": initial_report, **audience_detail}, ensure_ascii=False) + "\n")
                    usage["audience_strategy"] = {
                        **{key: audience_detail[key] for key in
                           ("strategy", "version", "channel", "status", "candidate_count", "selection_mode", "error")
                           if key in audience_detail},
                        "receipt": receipt_path,
                        **({"question_material_status": audience_detail["question_material"].get("status")}
                           if audience_detail.get("question_material") else {}),
                    }
                    for name, value in audience_detail.get("usage", {}).items():
                        if isinstance(value, (int, float)) and not isinstance(value, bool):
                            usage[name] = usage.get(name, 0) + value
                    cache_stats = page_cache.stats()
                    if cache_stats["entries"] or cache_stats["hits"] or cache_stats["negative_hits"] or cache_stats["host_fast_fails"]:
                        usage["page_cache"] = cache_stats
                actual_path = self._save_output(cleaned, output_path)
                from .report_identity import publish
                publish(os.path.abspath(actual_path), self.workspace_dir)
                if self._supply_pending:
                    from .source_supply import save_receipt
                    from .source_supply_store import SupplyStore
                    try:
                        SupplyStore(self.state_dir, self._supply_pending["profile"]).commit(
                            self._supply_pending, cleaned, self._output_reference(actual_path))
                        save_receipt(actual_path, self._supply_receipt)
                    except OSError as exc:
                        logger.warning("Source delivery receipt was not advanced: %s", exc)
                if self._source_pending:
                    from .source_history import commit
                    try:
                        commit(self._source_pending)
                    except OSError as exc:
                        logger.warning("Source history baseline was not advanced: %s", exc)
                report_path = self._output_reference(actual_path)

                material = {}
                try:
                    from .report_material import save as save_material

                    material = save_material(actual_path, cleaned,
                                             [source_block, *getattr(agent, "materials", []), supplement_material, pipeline_material])
                except OSError as exc:
                    logger.warning("Original material snapshot skipped: %s", exc)

                citation = self._check_citations(cleaned, agent)
                # by file path, the name the matrix filter compares (a run may be started by a shorter name)
                self._register_events(job.get("_file", job_name), report_path, cleaned)
                try:
                    from .report_meta import append_record

                    append_record(report_path, job_name, usage=usage,
                                  duration_seconds=round(time.time() - start_time, 1),
                                  extra={"citation_check": citation, "material": material,
                                         **({"chain_run_id": context["chain_run_id"]} if context.get("chain_run_id") else {}),
                                         **({"opencode_pipeline": {"mode": pipeline_receipt.get("mode"), "version": pipeline_receipt.get("version"), "topic_count": pipeline_receipt.get("topic_count"), "artifact_path": pipeline_receipt.get("artifact_path")}} if pipeline_receipt else {}),
                                         **({"audience_strategy": {"strategy": audience_detail["strategy"], "channel": audience_detail["channel"], "candidate_count": audience_detail.get("candidate_count"), "receipt": receipt_path, **({"question_material": question_material.MARKER} if audience_detail.get("question_material", {}).get("status") == "enriched" else {})}} if audience_detail and audience_detail.get("status") != "kept_original" else {}),
                                         **({'production_issue':usage['production_issue']} if (usage or {}).get('production_issue') else {}),
                                         **({"research_dossier": dossier_detail} if dossier_detail else {})})
                except Exception as exc:  # noqa: BLE001 - metadata is optional
                    logger.debug("report metadata skipped: %s", exc)
                logger.info(
                    "Job '%s' completed → %s (%d bytes)",
                    job_name, report_path, len(cleaned),
                )
                print(f"  [{job_name}] Done → {report_path}")
                for extra in (pipeline_receipt or {}).get("extra_reports") or []:
                    extra_body = (extra.get("report") or "").strip()
                    if not extra_body:
                        continue
                    extra_actual = self._save_output(extra_body, output_path)
                    publish(os.path.abspath(extra_actual), self.workspace_dir)
                    extra_rel = self._output_reference(extra_actual)
                    extra_citation = self._check_citations(extra_body, agent)
                    self._register_events(job.get("_file", job_name), extra_rel, extra_body)
                    try:
                        from .report_meta import append_record as _append_extra_record

                        _append_extra_record(
                            extra_rel,
                            job_name,
                            usage={},
                            duration_seconds=round(time.time() - start_time, 1),
                            extra={
                                "citation_check": extra_citation,
                                "opencode_pipeline": {
                                    "mode": pipeline_receipt.get("mode"),
                                    "version": pipeline_receipt.get("version"),
                                    "topic_count": pipeline_receipt.get("topic_count"),
                                    "artifact_path": pipeline_receipt.get("artifact_path"),
                                },
                            },
                        )
                    except Exception as exc:  # noqa: BLE001 - metadata is optional
                        logger.debug("extra report metadata skipped: %s", exc)
                    logger.info("Job '%s' extra report → %s (%d bytes)", job_name, extra_rel, len(extra_body))
                    print(f"  [{job_name}] Done (extra) → {extra_rel}")
                output_path = actual_path  # use actual path for state

                elapsed = time.time() - start_time
                self._progress({"type": "status", "status": "success",
                                "output_path": report_path,
                                "duration_seconds": round(elapsed, 1)})
                StateManager.update(job_name, "success",
                                    output_path=report_path,
                                    usage=usage,
                                    user=self.user,
                                    duration_seconds=round(elapsed, 1))
                tokens = (usage or {}).get("total_tokens")
                self._notify(
                    "success", f"Job 完成: {job_name}",
                    f"{round(elapsed, 1)}s"
                    + (f" · {tokens:,} tokens" if tokens else "")
                    + (f" · {report_path}" if report_path else ""),
                    fields={"job": job_name, "status": "success",
                            "output": report_path, "duration_seconds": round(elapsed, 1),
                            "usage": usage},
                )
                return report_path
        except LockAcquireError:
            print(f"  [{job_name}] SKIPPED: already running (lock held)")
            StateManager.update(job_name, "skipped",
                                error="Already running (lock held)")
            return None
        except CancelledError:
            usage = usage or (agent.get_usage() if agent else None)
            elapsed = time.time() - start_time
            logger.info("Job '%s' cancelled after %.1fs", job_name, elapsed)
            print(f"  [{job_name}] CANCELLED")
            self._progress({"type": "status", "status": "cancelled",
                            "duration_seconds": round(elapsed, 1)})
            StateManager.update(job_name, "cancelled",
                                output_path=self._output_reference(output_path),
                                error="Cancelled by user",
                                usage=usage,
                                user=self.user,
                                duration_seconds=round(elapsed, 1))
            self._notify("cancelled", f"Job 取消: {job_name}",
                         f"运行 {round(elapsed, 1)}s 后被取消",
                         fields={"job": job_name, "status": "cancelled"})
            return None
        except TimeoutError as e:
            usage = usage or (agent.get_usage() if agent else None)
            elapsed = time.time() - start_time
            logger.error("Job '%s' timed out after %.1fs: %s",
                         job_name, elapsed, e)
            print(f"  [{job_name}] FAILED: {e}")
            StateManager.update(job_name, "failed",
                                output_path=self._output_reference(output_path),
                                error=str(e),
                                usage=usage,
                                duration_seconds=round(elapsed, 1))
            self._notify("failed", f"Job 失败: {job_name}", str(e)[:300],
                         fields={"job": job_name, "status": "failed"})
            return None
        except Exception as e:
            usage = usage or (agent.get_usage() if agent else None)
            elapsed = time.time() - start_time
            logger.error("Job '%s' failed: %s", job_name, e)
            print(f"  [{job_name}] FAILED: {e}")
            if verbose:
                logger.exception("Details:")
            StateManager.update(job_name, "failed",
                                output_path=self._output_reference(output_path),
                                error=str(e),
                                usage=usage,
                                duration_seconds=round(elapsed, 1))
            self._notify("failed", f"Job 失败: {job_name}", str(e)[:300],
                         fields={"job": job_name, "status": "failed"})
            return None
        finally:
            if agent is not None:
                agent.close()

    def run_all(self, verbose: bool = False) -> dict:
        """Run all enabled jobs. Returns {job_name: output_path or None}."""
        jobs = list_jobs(self.jobs_dir, enabled_only=True)
        results = {}
        for i, name in enumerate(jobs):
            if i > 0:
                print()  # blank line between jobs
            results[name] = self.run_job(name, verbose=verbose)
        return results

    # ------------------------------------------------------------------
    # Prompt building
    # ------------------------------------------------------------------

    def _fetch_sources_strict(self, job: dict):
        """The source block of a Job that has no web search: every source fetched, or the run fails.

        Returns ``(block, (items, stats))``. Raises ``SourcesUnavailableError`` when nothing came back, so the model
        is never asked to write from memory; sources that failed while others answered are named in the block, so the
        report states what it did not cover."""
        enhanced = self._fetch_supply(job)
        if enhanced is not None:
            return enhanced
        from .sources import fetch_all_strict, resolve

        specs = resolve(list(job.get("sources") or []), self.config_dir)
        options = self._source_options(specs)
        if job.get('_collection_window'):
            options['collection_window'] = job['_collection_window']
        items, stats = fetch_all_strict(specs, limit_per_source=int(job.get("sources_limit", 8)),
                                        **options)
        items, detail_note = self._follow_teaser_details(job, items, options.get("search_client"))
        failed = [f"- {spec}: {state}" for spec, state in stats.items() if not isinstance(state, int)]
        header = ("## Fetched sources\n\n" + "\n".join(
            f"- {spec}: {state if not isinstance(state, int) else f'{state} items'}" for spec, state in stats.items()))
        note = ("\n\n本次未取得内容的来源：\n" + "\n".join(failed)) if failed else ""
        logger.info("Sources fetched: %s", stats)
        return f"{header}{note}{detail_note}\n\n{self._source_material(job, items)}", (items, stats)

    def _fetch_supply(self, job: dict):
        from .source_supply import collect, for_job, material_block
        profile = for_job(self.config_dir, job)
        if profile is None:
            return None
        items, stats, self._supply_pending, self._supply_receipt = collect(self, job, profile)
        return material_block(items, self._supply_receipt), (items, stats)

    def _source_search(self):
        if getattr(self, "_source_search_client", None) is None:
            from .search import SearchClient
            self._source_search_client = SearchClient(SearchConfig.from_system(self.sys),
                                                      cancel_token=self._cancel, progress_cb=self._progress)
        return self._source_search_client

    def _source_options(self, specs: list[str]) -> dict:
        if not any(spec.startswith(("page:", "catalog:", "search:", "bili_hot:")) for spec in specs):
            return {}
        return {"search_client": self._source_search()}

    def _follow_teaser_details(self, job: dict, items: list, search_client) -> tuple[list, str]:
        """Fetch-only Jobs without source_supply: turn RSS/catalog teasers into article bodies."""
        if job.get("search") is not False or not items:
            return items, ""
        from .source_pages import DEFAULT_DETAIL_PAGES, follow_teaser_articles

        pages = int(job.get("source_detail_pages", DEFAULT_DETAIL_PAGES) or 0)
        if pages <= 0:
            return items, ""
        client = search_client
        if client is None and any(getattr(item, "provider", "") in
                                  {"rss", "catalog", "tldr", "hn", "gh_new", "github", "arxiv", "hf_papers"}
                                  for item in items):
            try:
                client = self._source_search()
            except Exception as exc:  # noqa: BLE001 - detail follow can proceed with browser only
                logger.warning("Source detail paid reader unavailable: %s", str(exc)[:160])
                client = None
        extended, receipt = follow_teaser_articles(
            items, search_client=client, cancel_token=self._cancel, progress_cb=self._progress,
            detail_pages=pages)
        if not receipt.get("attempted"):
            return items, ""
        lines = [f"- {row['url']}: {row['status']}"
                 + (f"（{row['error']}）" if row.get("error") else "")
                 for row in receipt.get("details") or []]
        note = (f"\n\n正文补读：成功 {receipt.get('successful', 0)} / 尝试 {receipt.get('attempted', 0)}\n"
                + "\n".join(lines))
        if receipt.get("paid_error"):
            note += f"\n付费读页已跳过：{receipt['paid_error']}"
        logger.info("Source detail follow: %s", receipt)
        return extended, note

    def _source_material(self, job: dict, items: list) -> str:
        from .search import SearchClient
        from .research_window import select
        items = select(items, job.get('_collection_window'))
        if not job.get("source_history"):
            return SearchClient.format_results(items)
        from pathlib import Path
        from .source_history import prepare
        block, self._source_pending = prepare(
            Path(self.workspace_dir) / "state/source_history", job.get("_file") or job["name"], items,
            include_current=job["source_history"] == "context",
        )
        return block

    def _fetch_sources_block(self, job: dict) -> str:
        """Pre-fetch job ``sources`` (RSS/GitHub/arXiv/HN) into prompt context."""
        specs = job.get("sources") or []
        if not specs:
            return ""
        try:
            enhanced = self._fetch_supply(job)
            if enhanced is not None:
                return enhanced[0]
            from .sources import fetch_all, resolve

            limit = int(job.get("sources_limit", 8))
            resolved = resolve(list(specs), self.config_dir)
            options = self._source_options(resolved)
            if job.get('_collection_window'):
                options['collection_window'] = job['_collection_window']
            results = fetch_all(resolved, limit_per_source=limit, **options)
            if not results:
                return ""
            logger.info("Sources pre-fetched: %d items from %d spec(s)",
                        len(results), len(specs))
            return ("## Pre-fetched subscription sources\n\n"
                    + self._source_material(job, results))
        except Exception as exc:  # noqa: BLE001 - sources are optional context
            from .sources import RegistryError

            if isinstance(exc, (RegistryError, CancelledError)):
                raise  # a name the registry does not have is a mistake in the Job, not a source that was down
            logger.warning("Sources pre-fetch skipped: %s", exc)
            return ""

    def _build_prompt(self, job: dict) -> str:
        """Render the prompt template with job variables."""
        template = job.get("prompt", "")
        if not template:
            raise ValueError(f"Job '{job.get('name', job.get('_file'))}' has no prompt.")

        keywords = job.get("keywords", [])
        keyword_str = ", ".join(keywords) if keywords else ""

        now = self._now()
        variables = {
            "name": job.get("name", job.get("_file", "")),
            # Job domain (or matrix fallback via for_run); otherwise {domain} reads as the Job name
            "domain": job.get("_domain") or job.get("domain") or job.get("name", job.get("_file", "")),
            "keywords": keyword_str,
            "language": job.get("language", "zh"),
            "date": now.strftime("%Y-%m-%d"),
            "date_7d_ago": (now - timedelta(days=7)).strftime("%Y-%m-%d"),
            "date_1d_ago": (now - timedelta(days=1)).strftime("%Y-%m-%d"),
            "time": now.strftime("%H-%M-%S"),
            "datetime": now.strftime("%Y-%m-%d_%H-%M-%S"),
            "recent_outcomes": self._outcomes_block(),
            "reported_events": self._reported_events(job.get("_file")),
        }
        # Caller-supplied values win, so a pipeline can override e.g. {date}.
        # getattr because a few callers build the engine via __new__ to exercise
        # a single method, and a missing attribute should not crash a prompt build.
        variables.update(getattr(self, "prompt_vars", None) or {})

        # Simple {var} substitution
        result = template
        for key, val in variables.items():
            result = result.replace("{" + key + "}", str(val))

        # Whatever the prompt was handed is something the model was shown, so a
        # citation of it is grounded rather than invented. Recorded for the
        # provenance check, which otherwise measures coverage against the URLs
        # this stage's own tool calls returned -- empty for a synthesis stage.
        # P7, P8 and P9 run no searches of their own and cite from the upstream
        # documents, so on the 2026-09-29 round P9 was measured at 0% coverage
        # against 78 citations that are 97% traceable to P1-P8. The gate would
        # have fired on every synthesis round, and pointed at the wrong thing.
        self._prompt_urls = _urls_in(str(variables.get("upstream_reports") or ""))

        from .research_window import instruction
        return result + instruction(job.get('_collection_window'))

    def _known_urls(self, agent) -> set:
        """URLs this report may legitimately cite.

        The ones its own searches returned, plus the ones its prompt was given.
        """
        urls = set(getattr(agent, "retrieved_urls", ()) or ())
        urls |= set(getattr(self, "_prompt_urls", ()) or ())
        return urls


    def _covered_videos_block(self, job_name: Optional[str] = None, *, days: int = 45, limit: int = 40) -> str:
        """Recent produced video titles for this job from video.db, so evergreen jobs skip already-made topics upfront."""
        target_job = job_name or getattr(self, "_current_job_key", None)
        if not target_job:
            return ""
        workspace = getattr(self, "workspace_dir", ".")
        vdb = os.path.join(workspace, "state", "video.db")
        if not os.path.isfile(vdb):
            return ""
        try:
            from . import sqlite_util
            from .video import production as video_production

            config_dir = getattr(self, "config_dir", None) or os.path.join(workspace, "config")
            jobs_dir = getattr(self, "jobs_dir", None) or os.path.join(workspace, "jobs")
            prod_ids: list[str] = []
            try:
                prod_ids = [
                    key for key, cfg in video_production.load_all(config_dir, jobs_dir).items()
                    if cfg.job == target_job
                ]
            except Exception:
                prod_ids = []

            now = self._now() if hasattr(self, "_date_override") else datetime.now()
            cutoff = (now - timedelta(days=days)).strftime("%Y-%m-%d")
            clauses = ["s.research_job = ?"]
            params: list = [target_job]
            if prod_ids:
                clauses.append(f"s.production IN ({','.join('?' for _ in prod_ids)})")
                params.extend(prod_ids)
            where_job = "(" + " OR ".join(clauses) + ")"
            params.extend([cutoff, limit * 2])

            with sqlite_util.connect_readonly(vdb) as conn:
                rows = conn.execute(
                    "SELECT substr(s.created_at, 1, 10) AS day,"
                    " COALESCE(NULLIF(json_extract(s.topic, '$.story.title'), ''),"
                    "          NULLIF(v.title, ''),"
                    "          NULLIF(json_extract(s.topic, '$.title'), '')) AS title"
                    " FROM scripts s"
                    " LEFT JOIN script_versions v ON v.script_id = s.id AND v.version = s.current_version"
                    f" WHERE {where_job}"
                    " AND s.archived = 0"
                    " AND s.status NOT IN ('FAILED', 'SKIPPED')"
                    " AND substr(s.created_at, 1, 10) >= ?"
                    " ORDER BY s.created_at DESC LIMIT ?",
                    params,
                ).fetchall()
            seen: set[str] = set()
            items: list[str] = []
            for row in rows:
                title = str(row["title"] or "").strip()
                if not title or title in seen:
                    continue
                seen.add(title)
                items.append(f"- {row['day']} | {title}")
                if len(items) >= limit:
                    break
            if not items:
                return ""
            return (
                f"以下为本栏目近 {days} 天已制作的视频选题（共 {len(items)} 条，严格避重——"
                "请勿换个标题或示例重做同一操作、同一功能或同一横向对比；仅当官方发布实质新版本、新机制或价格变化时才可按「更新」另立新题；"
                "若本次素材均已覆盖，请直接返回空候选 / 本次暂无新题材，不要凑数重复）：\n"
                + "\n".join(items)
            )
        except Exception as exc:  # noqa: BLE001 - never break a run over video.db lookup
            logger.debug("Covered videos memory skipped for %s: %s", target_job, exc)
            return ""

    def _reported_events(self, job_name: Optional[str] = None, *, limit: Optional[int] = None) -> str:
        """Sources already reported in recent rounds (suppress duplicates)."""
        parts: list[str] = []
        try:
            sys_cfg = getattr(self, "sys", None) or {}
            cfg = (sys_cfg.get("research") or {}).get("event_memory") or {}
            if cfg.get("enabled", True) is False:
                return ""
            from . import events

            events.use_state_dir(
                os.path.join(getattr(self, "workspace_dir", "."), "state"))
            block = events.reported_block(
                days=int(cfg.get("days", 7)),
                limit=int(limit if limit is not None else cfg.get("limit", 15)),
                # other matrices' sources: a medical round must not make AI skip its news, nor the other way round
                exclude_jobs=getattr(self, "_events_exclude", None),
                prefer_job=job_name or getattr(self, "_current_job_key", None),
            )
            if block:
                parts.append(block)
        except Exception as exc:  # noqa: BLE001 - never break a run over memory
            # Degrading to no memory is the right behaviour, but it is silent:
            # the run proceeds and simply re-reports what earlier rounds already
            # covered, with nothing in the log to explain why.
            logger.warning("Event memory unavailable, continuing without it: %s",
                           str(exc)[:200])
        covered = self._covered_videos_block(job_name)
        if covered:
            parts.append(covered)
        return "\n\n".join(parts)

    @staticmethod
    def _outcomes_block() -> str:
        """Recent done/dropped action outcomes, for prompt feedback loops."""
        try:
            from core import tracking

            return tracking.format_outcomes()
        except Exception:  # noqa: BLE001 - never break a run over tracking
            return ""

    @staticmethod
    def _round_date_from_path(path: str) -> Optional[str]:
        """Round date encoded in an output path (…/practical_ai_intelligence/YYYY-MM-DD/…)."""
        m = re.search(r"(\d{4}-\d{2}-\d{2})", str(path or ""))
        return m.group(1) if m else None

    def _register_events(self, job_name: str, output_path: str, content: str) -> Optional[dict]:
        """Record the report's sources in the cross-round event memory."""
        try:
            from . import events

            events.use_state_dir(os.path.join(self.workspace_dir, "state"))
            counts = events.register_report(
                job_name, self._now().strftime("%Y-%m-%d"), content,
                round_date=self._round_date_from_path(output_path),
            )
            if counts.get("clustered"):
                logger.info(
                    "event memory: %s new source(s), %s folded into known events",
                    counts.get("new", 0), counts["clustered"],
                )
            return counts
        except Exception as exc:  # noqa: BLE001 - bookkeeping must not break runs
            logger.debug("event registration skipped: %s", exc)
            return None

    def _check_citations(self, content: str, agent) -> Optional[dict]:
        """Verify the report's URLs against what this run actually retrieved.

        Configured via ``research.citation_check`` in system.yaml; failures are
        logged and recorded in report metadata, never fatal to the run.
        """
        cfg = (self.sys.get("research") or {}).get("citation_check") or {}
        if cfg.get("enabled", True) is False:
            return None
        try:
            from .provenance import check as provenance_check
            from .provenance import summarize

            result = provenance_check(
                content,
                self._known_urls(agent),
                verify_unreachable=bool(cfg.get("verify_unreachable", False)),
                max_checks=int(cfg.get("max_checks", 10)),
                timeout=float(cfg.get("timeout", 5.0)),
            )
            line = summarize(result)
            # Quality gate: flag reports whose citations are mostly untraceable.
            min_coverage = cfg.get("min_coverage")
            if min_coverage is not None and result.get("coverage") is not None:
                result["below_threshold"] = result["coverage"] < float(min_coverage)
                if result["below_threshold"]:
                    line += f"（低于阈值 {float(min_coverage):.0%}，请人工复核）"
            if result.get("unmatched"):
                logger.warning("%s | 未匹配示例: %s", line,
                               ", ".join(result["unmatched_examples"][:3]))
                if self._progress:
                    self._progress({"type": "log", "level": "warning",
                                    "message": line})
                    for url in result["unmatched_examples"][:3]:
                        self._progress({"type": "log", "level": "warning",
                                        "message": f"  未在检索结果中的引用: {url}"})
            else:
                logger.info("%s", line)
                if self._progress:
                    self._progress({"type": "log", "level": "info", "message": line})
            return result
        except Exception as exc:  # noqa: BLE001 - provenance must never break a run
            logger.debug("citation check skipped: %s", exc)
            return None

    # ------------------------------------------------------------------
    # Output path resolution
    # ------------------------------------------------------------------

    def _resolve_output_path(self, job: dict) -> str:
        """Determine the output file path from job config.

        Reports may only be written inside the workspace ``output/`` directory
        (or an explicit ``runtime.output_root``). Without this an editor-level
        job YAML could point ``output`` at source files or config.
        """
        raw = job.get("output", "")
        runtime = job.get("runtime") or {}
        configured = (
            runtime.get("output_root")
            or self.sys.get("defaults", {}).get("output_dir", "output")
        )
        allowed_root = (
            os.path.realpath(configured)
            if os.path.isabs(configured)
            else os.path.realpath(os.path.join(self.workspace_dir, configured))
        )
        if not raw:
            name = job.get("name", job.get("_file", "report"))
            ext = ".md"
            filename = f"{{date}}_{name}{ext}"
            raw = filename if runtime.get('output_root') else os.path.join(configured, filename)

        path = self._render_path(raw, job)

        # If path is a directory, auto-derive filename from job name
        custom_root = runtime.get("output_root")
        base_dir = allowed_root if custom_root else self.workspace_dir
        resolved = os.path.realpath(os.path.join(base_dir, path))
        if path.endswith(os.sep) or os.path.isdir(resolved):
            name = job.get("name", job.get("_file", "report"))
            safe = re.sub(r'[<>:"/\\|?*]', "_", name)
            resolved = os.path.join(resolved, f"{safe}_{self._now():%Y-%m-%d}.md")

        # Resolve relative targets against the workspace (not the process CWD)
        # so validation and the actual write always agree. When an explicit
        # output_root is configured, relative outputs live under that root.
        if resolved != allowed_root and not resolved.startswith(allowed_root + os.sep):
            raise ValueError(
                f"Output path escapes the allowed root '{allowed_root}': {raw!r}. "
                "Set runtime.output_root explicitly if this is intended."
            )

        os.makedirs(os.path.dirname(resolved) or ".", exist_ok=True)
        return resolved

    def _output_reference(self, path: Optional[str]) -> Optional[str]:
        """Keep display/state references portable without using them for I/O."""
        if not path:
            return None
        workspace = os.path.realpath(self.workspace_dir)
        resolved = os.path.realpath(path)
        if resolved.startswith(workspace + os.sep):
            return os.path.relpath(resolved, workspace)
        return resolved

    def _render_path(self, template: str, job: dict) -> str:
        """Substitute {var} placeholders in the output path."""
        name = job.get("name", job.get("_file", ""))
        safe_name = re.sub(r'[<>:"/\\|?*]', "_", name)
        now = self._now()
        return (
            template.replace("{name}", safe_name)
            .replace("{date}", now.strftime("%Y-%m-%d"))
            .replace("{time}", now.strftime("%H-%M-%S"))
            .replace("{datetime}", now.strftime("%Y-%m-%d_%H-%M-%S"))
        )

    # ------------------------------------------------------------------
    # File I/O
    # ------------------------------------------------------------------

    def _save_output(self, content: str, path: str) -> str:
        """Write content to file, creating directories as needed.

        If the file already exists, appends a numeric suffix (``_1``, ``_2``,
        etc.) before the extension to avoid overwriting.

        The write is atomic (temp file + rename). A plain ``open(path, "w")``
        truncates before the first byte lands, so a crash or a full disk
        mid-write left a partial report that ``run_job``'s cleanup then treated
        as success -- deleting the stashed previous one.
        """
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)

        final_path = path
        counter = 1
        while os.path.exists(final_path):
            root, ext = os.path.splitext(path)
            final_path = f"{root}_{counter}{ext}"
            counter += 1

        atomic_write(final_path, content)
        logger.debug("Saved output to %s", final_path)
        return final_path


def _urls_in(text: str) -> set:
    """URLs appearing in a block of text, normalised like provenance does.

    Defined at module level at the *end* on purpose: placing it between methods
    silently ends the class body, and every method after it becomes a module
    function. Nothing fails at import -- `ResearchEngine` still constructs, and
    the failure only shows up as `AttributeError` on whichever method a test
    happens to call first.
    """
    from .provenance import URL_RE, normalize_url

    found = set()
    for raw in URL_RE.findall(text or ""):
        url = normalize_url(raw)
        if url:
            found.add(url)
    return found
