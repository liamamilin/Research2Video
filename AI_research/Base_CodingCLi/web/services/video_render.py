"""Hand an approved script to AutoVideo and keep the result.

One background thread per render: submit, poll AutoVideo until its job ends,
then download and verify the files into ``<state_dir>/video_renders/<id>/``
(not under output/, which the report index scans).

A render resumes from whatever its row records, so a restart loses nothing:

  SUBMITTING, never sent      → submit now
  SUBMITTING, sent, no answer → reconcile against AutoVideo's job list by
                                submission key (legacy: material hash); never
                                guess among multiple matching jobs
  QUEUED / RUNNING            → keep polling the saved job id
  DOWNLOADING                 → verify saved files and fetch only missing/changed files
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable, Optional

from core.config import load_system_config
from core.fileio import file_lock
from core.telemetry import ingest
from core.video import archive as video_archive
from core.video import columns as video_columns
from core.video import sources as video_sources
from core.video import store
from core.video.audience_copy import submission_problem
from core.video.autovideo import ARTIFACT_NAME, AutoVideoClient, AutoVideoError, AutoVideoUnreachable
from core.video.screenshots import CHAPTER_TITLE_MAX, chapters as authored_chapters, spoken_sections as authored_sections
from web.services import video_workflow
from web.settings import get_settings

logger = logging.getLogger("ai_research.web.video")

DEFAULT_BASE_URL = "http://127.0.0.1:8011"
DEFAULT_POLL_SECONDS = 5.0
MAX_BACKOFF_SECONDS = 60.0
DOWNLOAD_ATTEMPTS = 3
RECONCILE_ATTEMPTS = 5
RECONCILE_UNREACHABLE_CAP = 12
RECONCILE_SLACK = timedelta(minutes=2)
DEFAULT_POLL_MAX_UNREACHABLE_SECONDS = 3600.0
DEFAULT_POLL_MAX_SECONDS = 6 * 3600.0

_running: set[str] = set()
_running_lock = threading.Lock()
_shutdown_event = threading.Event()


def request_shutdown() -> None:
    """Signal active render pollers to yield promptly during process shutdown."""
    _shutdown_event.set()


class RenderError(RuntimeError):
    pass


def _video_config() -> dict:
    try:
        return load_system_config(get_settings().paths.config_dir).get("video") or {}
    except Exception:  # noqa: BLE001 - defaults are fine
        return {}


def offline_mounts() -> list[str]:
    """The mount points ``video.require_mounts`` names that are not mounted now.

    The big video folders live on an external disk (a link at the old place). Unplugged, nothing is mounted at the
    disk's path, and a program that creates folders along the way would quietly write the videos to the laptop
    under /Volumes. So a render is not started while a disk it needs is missing.
    """
    required = list(_video_config().get("require_mounts") or [])
    from web.services.video_storage import paths, volume
    for folder in (paths()[0] / "video_renders", paths()[1] / "jobs"):
        mount = volume(folder)
        if mount and str(mount) not in required:
            required.append(str(mount))
    return [str(m) for m in required if not os.path.ismount(str(m))]


def get_client() -> AutoVideoClient:
    return AutoVideoClient(str(_video_config().get("autovideo_base_url") or DEFAULT_BASE_URL))


def poll_seconds() -> float:
    return float(_video_config().get("poll_seconds", DEFAULT_POLL_SECONDS))


def files_dir(render_id: str) -> Path:
    return Path(get_settings().paths.state_dir) / "video_renders" / render_id


def chapters(version: dict) -> list[dict]:
    """The approved script as AutoVideo narration chapters.

    Only spoken text goes over: citations and review notes are production
    metadata. Titles are shown as chapter labels, not read aloud.
    """
    return authored_chapters(version)


def narration_source(chapter_list: list[dict]) -> tuple[str, str]:
    """The source text AutoVideo stores for a narration job, and its SHA-256.

    Same rule as AutoVideo (UPSTREAM_INTEGRATION.md, narration mode): a
    chapter's paragraphs joined by newlines, chapters by a blank line. The
    hash is how an unanswered submit is found again in its job list.
    """
    text = "\n\n".join("\n".join(p.strip() for p in c["paragraphs"]) for c in chapter_list).strip()
    return text, hashlib.sha256(text.encode("utf-8")).hexdigest()


_DATE = re.compile(r"(\d{4})-(\d{2})-(\d{2})")


def topic_date(topic: dict) -> str:
    """The date a topic is about, as 「10月19日」: its item's release date, else its report's date; empty when unknown."""
    fields = topic.get("fields") or {}
    for raw in (fields.get("发布日期"), topic.get("round")):
        match = _DATE.search(str(raw or ""))
        if match:
            return f"{int(match.group(2))}月{int(match.group(3))}日"
    return ""


def package_request(column: video_columns.Column, topic: dict) -> dict:
    """The column's package block for the render request, with ``{date}`` filled from the topic.

    A part whose text needs a date the topic does not have loses that text rather than say a wrong day: the render
    date would be wrong for a topic from last week."""
    date = topic_date(topic)
    package: dict = {}
    for name, value in column.package.items():
        if not isinstance(value, dict):
            package[name] = value
            continue
        part = dict(value)
        subtitle = part.get("subtitle")
        if subtitle and "{date}" in subtitle:
            if date:
                part["subtitle"] = subtitle.replace("{date}", date)
            else:
                del part["subtitle"]
        package[name] = part
    return package


def packaging_request(column: video_columns.Column, topic: dict) -> dict:
    """Recipe overrides on the engine's common defaults, with a topic date when available."""
    from core.video.packaging import merge
    value = merge({"preset": "common", "label": column.name[:12]}, column.packaging or {})
    value["recipe"] = column.key
    intro = value.get("intro", {})
    if "{date}" in intro.get("subtitle", ""):
        date = topic_date(topic)
        if date:
            intro["subtitle"] = intro["subtitle"].replace("{date}", date)
        else:
            intro.pop("subtitle")
    return value


def source_card_request(script: dict, version: dict) -> list[dict]:
    """The script's ``sources`` for the closing source card; empty when the report cannot be read or cites none."""
    if script.get("topic", {}).get("article"):
        from web.services.video_articles import source_of
        source = source_of(script)
        return ([{"title": source["title"][:40], "url": source["source_url"], "date": source["published_on"]}]
                if source.get("source_url") and source.get("published_on") else [])
    try:
        report = (video_workflow.report_of(script, version=version) if script.get('topic', {}).get('user_materials')
                  else video_workflow.report_of(script))
    except (OSError, KeyError, TypeError, ValueError):
        logger.warning("script %s: no readable report, so no source card", script.get("id"))
        report = ""
    from core import report_material

    meta = version.get("meta") or {}
    original = report_material.read(meta.get("material") or {}, meta.get("report_path") or "")
    return video_sources.source_cards(version, report, material=original)


def publish_pack(script: dict, version: dict, column, *, render_id: str | None = None) -> dict:
    """The publish pack of ``version``; chapter times come from its newest completed render, if there is one."""
    if (script.get('topic') or {}).get('local_video'):
        from web.services.local_video import publish_pack as local_pack
        return {**local_pack(script, version), "render_id": render_id}
    from core.video import publish

    report = ""
    try:
        report = (video_workflow.report_of(script, version=version) if script.get('topic', {}).get('user_materials')
                  else video_workflow.report_of(script))
    except (OSError, KeyError, TypeError, ValueError):
        pass
    timeline = None
    used = None  # the render whose chapters the pack carries, echoed so a page can tell which video it describes
    for render in store.list_renders(script["id"]):
        if render_id is not None and render["id"] != render_id:
            continue
        if render["version"] != version["version"] or render["status"] != "COMPLETED":
            continue
        timeline = {}  # there is a video: with no chapters file it has no chapters, which is not "not rendered yet"
        used = render["id"]
        path = safe_file(render, "chapters.json")
        if path is not None:
            try:
                timeline = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                timeline = {}
        break
    checks = video_workflow.rule_checks(version, column)
    from web.services import video_recheck

    fresh = video_recheck.freshness(script, version, column, store.list_rechecks(script["id"]))
    return {**publish.build(script, {**version, "checks": checks}, column, report, timeline, fresh), "render_id": used}


def create(script: dict, *, voice_id: Optional[str] = None, recover_download: bool = False, production_mode: Optional[str] = None,
           record: Optional[Callable[..., dict]] = None) -> dict:
    """Record a render of the script's approved version. Does not contact AutoVideo.

    ``record`` replaces ``store.create_render`` for a caller that needs the request without a render row: the A/B
    preview (core/experiments/preview.py), whose output must never become a publishable render.
    """
    if (script.get('topic') or {}).get('local_video'):
        raise RenderError('这是本地导入成片，可直接发布；替换视频请提供新文件路径。')
    version_no = script.get("approved_version")
    if not version_no:
        raise RenderError("文稿还没有定稿，不能出片")
    version = store.get_version(script["id"], version_no)
    if version is None:
        raise RenderError("找不到定稿版本，请重新选择文稿版本")
    from core.video.article_writer import readiness
    if problem := readiness(version):
        raise RenderError(problem)
    from core.video.narration_stance import narration_problem
    if problem := narration_problem(version, rendering=True):
        raise RenderError(problem)
    if script.get("topic", {}).get("article"):
        from core.video.articles import ArticleError
        from web.services.video_articles import source_of
        try:
            source_of(script)
        except ArticleError as exc:
            raise RenderError(str(exc)) from exc
    column = video_columns.get(get_settings().paths.config_dir, script["column_key"])
    spoken_sections = authored_sections(version)
    chapter_list = chapters(version)
    text, sha = narration_source(chapter_list)
    title = version["title"][:80]
    version_meta = version.get('meta') or {}
    programme = ((version_meta.get('episode') or {}).get('mode') == 'episode'
                 if version_meta.get('input_kind') == 'user_materials'
                 else script.get('topic', {}).get('content_mode') == 'episode')
    # Narration mode: the approved words are voiced verbatim; AutoVideo only
    # plans the visuals and fails the job rather than change a word.
    form = script["topic"].get("video_form") or column.video_form
    if form not in (column.allowed_forms or (column.video_form,)):
        raise RenderError(f"这个栏目不能用视频形式 {form}")
    request: dict[str, Any] = {
        "input_mode": "narration",
        **({"episode": {"items": [{"title": chapter_list[i]["title"], "chapter_indexes": [i]}
            for i, s in enumerate(spoken_sections) if s.get("episode_role", "item") == "item"]}}
            if programme else {}),
        "chapters": chapter_list,
        "video_form": form,
        "duration_mode": "content",
        "creative_intent": {**(column.creative_intent or {"purpose": "知识讲解"}),
                            "focus": (script["topic"].get("fields") or {}).get("核心角度", "")[:300]},
    }
    if (version.get("meta", {}).get("checks") or {}).get("mode") == "on_request":
        direction = version.get("meta", {}).get("creative_direction", "")
        request["creative_intent"] = {
            "purpose": "根据素材，产出目标观众愿意看、听得懂、想继续看的视频。" + ("\n" + direction if direction else ""),
            "audience": (script["topic"].get("fields") or {}).get("目标受众") or column.audience or "普通观众",
            "focus": version["title"],
        }
    if len(title) >= 2:
        request["title"] = title
    modern = column.packaging is not None or not column.package
    if modern:
        request["packaging"] = packaging_request(column, script["topic"])
        # Use the episode's own short heading when no recipe title was chosen.
        # A longer heading keeps the configured label instead of cutting a name.
        heading = re.split(r"[，。！？：,!:?]", title, maxsplit=1)[0].strip()
        if 1 <= len(heading) <= 12 and "title" not in request["packaging"].get("intro", {}):
            request["packaging"].setdefault("intro", {})["title"] = heading
    else:
        request["package"] = package_request(column, script["topic"])
    card_enabled = ((request["packaging"].get("enabled", True) and request["packaging"].get("source_card", {}).get("enabled", True))
                    if modern else column.source_card and form in ("auto", "information_motion"))
    if card_enabled:
        cards = source_card_request(script, version)
        if cards:
            request["sources"] = cards
    # The column's voice is the one its length estimate assumes, so it is also what the render asks for.
    voice_override = voice_id
    voice_id = voice_id or column.voice_id
    if voice_id:
        request["voice_id"] = voice_id
    notices = [{"chapter_index": i, "message": "本章节有内容待核实"}
               for i, section in enumerate(spoken_sections)
               if any(p.get("evidence") == "NEEDS_REVIEW" for p in section.get("paragraphs", []))]
    if notices:
        request["content_notices"] = notices
    from core.video import production
    paths = get_settings().paths
    config = production.get(paths.config_dir, paths.jobs_dir, script["production"]) if script.get("production") else None
    from core import matrices
    job = getattr(config, "job", "") if config else ""
    if script.get("source_matrix_id"):
        matrix = matrices.load_all(paths.config_dir).get(script["source_matrix_id"])
    elif job:
        matrix = matrices.of_job(job, paths.config_dir)
    else:
        # Older scripts have no production key. Resolve their source Job using
        # the same attribution as the board, never the recipe's subject tags.
        from core.video import outputs
        related = [script]
        seen = {script["id"]}
        while len(related) <= 5:
            parent_id = (related[-1].get("topic") or {}).get("parent_script")
            if not parent_id or parent_id in seen:
                break
            parent = store.get_script(parent_id)
            if not parent:
                break
            related.append(parent)
            seen.add(parent_id)
        owners, _ = outputs.script_owners(paths.config_dir, paths.jobs_dir, related)
        owner = owners.get(script["id"], {})
        matrix = matrices.load_all(paths.config_dir).get(owner.get("matrix", ""))
    from core.video import content_columns
    matrix_settings = content_columns.render_settings(paths.config_dir, matrix, script.get("content_context") or {},
                                                      config.render if config and config.usable else {})
    recipe_ref = (matrix_settings.get("production_recipe") or column.production_recipe
                  or ("mixed_tutorial" if (script.get("content_context") or {}).get("type") == "tutorial" else ""))
    if column.production_settings or matrix_settings or production_mode is not None or recipe_ref:
        if production_mode not in (None, "standard", "fast"):
            raise RenderError("未知制作档位")
        content_settings = {k: v for k, v in column.production_settings.items() if k != "production_recipe"}
        # Old recipe values are explicit only when no new production reference was selected.
        if not recipe_ref:
            content_settings.update({k: request[k] for k in ("video_form", "creative_intent", "packaging", "voice_id", "brand") if k in request})
        else:
            # A visual recipe replaces the executor, not the narrator selected
            # by the App's writing/output recipe. Matrix and per-render voice
            # choices still override this lower-priority content layer.
            if column.voice_id:
                content_settings.setdefault("voice_id", column.voice_id)
            for key in ("creative_intent", "packaging"):
                if key in content_settings and key in request:
                    content_settings[key] = request[key]
        if recipe_ref:
            request["production_recipe"] = recipe_ref
        for key in ("video_form", "creative_intent", "packaging", "voice_id", "brand"):
            request.pop(key, None)
        request["production_context"] = {"content_recipe": {"id": "research:" + column.key, "settings": content_settings}}
        if matrix_settings:
            settings_id = ("research-production:" + config.key if config else
                           "research-matrix:" + matrix.key if matrix else
                           "research-column:" + script.get("content_column_id", "unassigned"))
            request["production_context"]["matrix"] = {"id": settings_id,
                "settings": {k: v for k, v in matrix_settings.items() if k != "production_recipe"}}
        if script["topic"].get("video_form"):
            request["video_form"] = script["topic"]["video_form"]
        if voice_override:
            request["voice_id"] = voice_override
        if production_mode is not None:
            request["production_mode"] = production_mode
            if production_mode == "fast":
                request.update(video_form="information_cards", visual_style="editorial_light")
    if script["topic"].get("article"):
        from copy import deepcopy
        article = script["topic"]["article"]
        source = article["source"]
        context = request.get("production_context") or {}
        settings = (context.get("content_recipe") or {}).get("settings") or {}
        matrix_values = (context.get("matrix") or {}).get("settings") or {}
        creative = {**settings.get("creative_intent", {}), **matrix_values.get("creative_intent", {}),
                    **request.get("creative_intent", {})}
        creative["purpose"] = ("文学朗读：画面使用主题、意象或短引句，保留原文情绪与叙事视角，不改成事实清单，不新增人物或经历。"
                               if article["kind"] == "literary" else
                               "文章讲解：画面提炼原文重点，保留数字、否定、条件和不确定性；上传文章未经外部事实核验，不强化结论。"
                               "每张画面上的数字都要同时带上对象和成立条件，不从其他段落借数字却省略限定，也不补造对比项。")
        creative["focus"] = version["title"]
        request["creative_intent"] = creative
        from core.video.packaging import merge
        packaging = merge(merge(settings.get("packaging", {}), matrix_values.get("packaging", {})),
                          request.get("packaging", {}))
        packaging = deepcopy(packaging)
        if not script.get("production"):
            packaging["label"] = "文章朗读" if article["mode"] == "read" else "文章解读"
        if not source.get("source_url") and packaging.get("outro", {}).get("lines"):
            packaging["outro"]["lines"] = [("感谢收听" if article["mode"] == "read" else "感谢观看")
                                            if line == "主要来源见简介" else line
                                            for line in packaging["outro"]["lines"]]
        if "package" in request:
            legacy = deepcopy(request["package"])
            if not source.get("source_url") and legacy.get("outro", {}).get("lines"):
                legacy["outro"]["lines"] = [("感谢收听" if article["mode"] == "read" else "感谢观看")
                                              if line == "主要来源见简介" else line
                                              for line in legacy["outro"]["lines"]]
            request["package"] = legacy
        else:
            request["packaging"] = packaging
    request["visual_storytelling"] = not (script["topic"].get("article", {}).get("kind") == "literary")
    from core.video import material_context
    user_context = material_context.get(script, version)
    if goal := user_context.get('goal'):
        intent = request.setdefault('creative_intent', {})
        intent['purpose'] = (intent.get('purpose', '') + '\n用户要求：' + goal).strip()
    if direction := content_columns.render_direction(script.get("content_context") or {}):
        intent = request.setdefault("creative_intent", {})
        intent["purpose"] = (intent.get("purpose", "") + "\n" + direction).strip()
        intent.setdefault("audience", (script.get("content_context") or {}).get("audience", "普通观众"))
    from core.video import screenshots
    try:
        materials = screenshots.render_materials(script["id"], version, get_client().base_url)
        if materials:
            from core.video.visual_materials import attach
            attach(request, materials)
        if recover_download:
            previous = store.list_renders(script["id"])
            latest = previous[0] if previous else None
            if (latest and latest["version"] == version_no and latest["status"] == "FAILED"
                    and latest["error_code"] == "DOWNLOAD_FAILED"
                    and {k: v for k, v in latest["request"].items() if k != "idempotency_key"} == request):
                resumed = store.resume_render_download(latest["id"])
                if resumed:
                    return resumed
        problem = submission_problem(version)
        if problem:
            raise RenderError(problem)
        from core.video import visual_materials
        listed = []
        try:
            article = script.get("topic", {}).get("article")
            if user_context:
                from web.services.assistant_materials import source_of
                listed = video_sources.visual_sources(source_of(script, user_context, prepare_inputs=False))
            else:
                listed = video_sources.visual_sources(video_workflow.report_of(script)) if script.get('report_path') or article else []
            if article and article.get("source", {}).get("source_url"):
                listed.append({"url": article["source"]["source_url"], "title": version["title"], "kind": ""})
            from core import report_material
            original = report_material.read((version.get("meta") or {}).get("material") or {}, script.get("report_path") or "")
            known_urls = {visual_materials.url_key(s["url"]) for s in listed}
            listed.extend(s for s in video_sources.visual_sources(original)
                          if visual_materials.url_key(s["url"]) not in known_urls)
        except (OSError, ValueError, KeyError, TypeError):
            pass
        visuals = visual_materials.intent(script, version, request, _video_config().get("visual_materials"), listed)
        from core import user_materials
        supplied_images = user_context and any(user_materials.load(get_settings().paths.state_dir, key, user_context['owner'])['kind'] == 'image'
                                               for key in user_context['ids'])
        if supplied_images and not materials:
            visuals = {'state': 'pending', 'reason': '准备用户材料画面', 'input_kind': 'user_materials',
                       'material_context': user_context, 'decisions': []}
        return (record or store.create_render)(script["id"], version_no, title=title, source_text=text,
                                               source_sha256=sha, request=request, visuals=visuals)
    except store.ActiveRenderError as exc:
        raise RenderError(str(exc)) from exc
    except screenshots.ScreenshotError as exc:
        raise RenderError(str(exc)) from exc


def start(render_id: str, *, client: Optional[AutoVideoClient] = None) -> None:
    """Run (or resume) a render in a background thread, once per process."""
    with _running_lock:
        if render_id in _running:
            return
        _running.add(render_id)

    def _target() -> None:
        try:
            while True:
                try:
                    process(render_id, client=client)
                    break
                except sqlite3.OperationalError as exc:
                    if not _database_busy(exc):raise
                    logger.warning('Render %s waits for local database; preserving the existing remote task',render_id)
                    time.sleep(2)
        finally:
            with _running_lock:
                _running.discard(render_id)

    threading.Thread(target=_target, name=f"video-render-{render_id[:8]}", daemon=True).start()


def resume_active() -> int:
    """Probe active work; the process lock leaves a live follower untouched."""
    # The process lock is authoritative. Probe even recent heartbeats after a
    # restart rather than waiting 120 seconds for an already-dead follower.
    with _running_lock:
        local = set(_running)
    ids = [identity for identity in store.orphaned_render_ids(stale_after=0) if identity not in local]
    for render_id in ids:
        start(render_id)
    return len(ids)


def _database_busy(exc: Exception) -> bool:
    return isinstance(exc,sqlite3.OperationalError) and any(word in str(exc).lower() for word in ('locked','busy'))


def process(render_id: str, *, client: Optional[AutoVideoClient] = None) -> str:
    """Drive one render to a terminal status and return that status."""
    client = client or get_client()
    # Heartbeats decide which work to recover, but cannot prevent two app
    # processes from seeing the same stale row. Hold a crash-released lock for
    # the entire submit/poll/download lifecycle, outside the media mount.
    lock_key = Path(get_settings().paths.state_dir) / "video_render_locks" / hashlib.sha256(render_id.encode()).hexdigest()
    try:
        with file_lock(str(lock_key), timeout=0):
            try:
                with store.beating(store.touch_render, render_id):
                    started = time.monotonic()
                    previous = (store.get_render(render_id) or {}).get("timings") or {}
                    _timing(render_id, process_runs=previous.get("process_runs", 0) + 1,
                            last_process_started_at=datetime.now(timezone.utc).isoformat())
                    try:
                        with client.session():
                            return _advance(render_id, client)
                    finally:
                        _timing(render_id, process_seconds=round(previous.get("process_seconds", 0)
                                                                 + time.monotonic() - started, 3))
            except Exception as exc:  # noqa: BLE001 - a crashed render must not look in-flight
                if _database_busy(exc):raise
                logger.exception("video render %s crashed", render_id)
                return _fail(render_id, "INTERNAL_ERROR", f"{type(exc).__name__}: {exc}")
    except TimeoutError:
        current = store.get_render(render_id)
        return current["status"] if current else "MISSING"


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")


def _timing(render_id: str, **values) -> None:
    current = (store.get_render(render_id) or {}).get("timings") or {}
    store.update_render(render_id, timings={**current, **values})


def _fail(render_id: str, code: str, message: str) -> str:
    store.update_render(render_id, status="FAILED", error_code=code, error_message=message, completed_at=_now())
    return "FAILED"


def _advance(render_id: str, client: AutoVideoClient) -> str:
    render = store.get_render(render_id)
    if render is None:
        return "MISSING"
    if render["status"] not in store.ACTIVE_RENDER_STATUSES:
        return render["status"]
    job_id = render["autovideo_job_id"]
    if job_id is None:
        if not render["submit_started_at"]:
            if not render.get("submission_request") and (render.get('visuals') or {}).get('input_kind') == 'user_materials':
                from web.services.assistant_materials import prepare_render, MaterialPreparationError
                try:
                    render = prepare_render(render, client)
                except MaterialPreparationError as exc:
                    return _fail(render_id, 'MATERIAL_PREPARATION_FAILED', str(exc))
            from web.services import video_visuals
            render = video_visuals.freeze(render, client)
        job_id = _reconcile(render, client) if render["submit_started_at"] else _submit(render, client)
        if job_id is None:
            return "FAILED"
    if store.get_render(render_id)["status"] != "DOWNLOADING":
        outcome = _poll(render_id, job_id, client)
        if outcome != "COMPLETED":
            return outcome
    return _download(render_id, job_id, client)


WAITING_DRAW_THINGS = "WAITING_DRAW_THINGS"
DRAW_THINGS_RETRY_SECONDS = 300
DRAW_THINGS_WAIT_SECONDS = 6 * 3600


def _sleep(seconds: float) -> None:
    if seconds <= 0:
        return
    if _shutdown_event.is_set():
        return
    _shutdown_event.wait(seconds)


def _submit(render: dict, client: AutoVideoClient) -> Optional[str]:
    timer = time.monotonic()
    from web.services.video_storage import unavailable_reason
    reason = unavailable_reason()
    if reason:
        _fail(render["id"], "STORAGE_UNAVAILABLE", reason)
        return None
    offline = offline_mounts()
    if offline:
        _fail(render["id"], "DISK_OFFLINE", f"外接盘没有挂载：{'、'.join(offline)}。接上后再重试，这次没有出片")
        return None
    from web.services.video_visuals import submission
    payload = submission(render)
    if payload.get("input_mode") != "narration":
        payload["source_text"] = render["source_text"]
    waited = 0.0
    while True:
        started = datetime.now(timezone.utc)
        store.update_render(render["id"], submit_started_at=started.isoformat())
        try:
            created = client.create_job(payload)
            break
        except AutoVideoUnreachable as exc:
            if getattr(exc, "not_sent", False):
                logger.warning("render %s: AutoVideo unreachable before send (%s)", render["id"], exc)
                store.update_render(render["id"], submit_started_at=None)
                _fail(render["id"], "AUTOVIDEO_UNREACHABLE",
                      f"连不上 AutoVideo（{client.base_url}），请先启动它后再重试。")
                return None
            logger.warning("render %s: create got no answer (%s); reconciling", render["id"], exc)
            return _reconcile({**render, "submit_started_at": started.isoformat()}, client)
        except AutoVideoError as exc:
            # Illustrated videos need the local Draw Things app, which is opened by hand. AutoVideo refused before
            # creating anything, so clear submit_started_at while waiting so a restart retries _submit cleanly.
            if exc.code == "DRAW_THINGS_NOT_READY" and waited < DRAW_THINGS_WAIT_SECONDS:
                if not waited:
                    logger.info("render %s: waiting for Draw Things (%s)", render["id"], exc.message)
                store.update_render(render["id"], submit_started_at=None, active_stage=WAITING_DRAW_THINGS)
                _sleep(DRAW_THINGS_RETRY_SECONDS)
                if _shutdown_event.is_set():
                    return None
                waited += DRAW_THINGS_RETRY_SECONDS
                continue
            store.update_render(render["id"], submit_started_at=None)
            if exc.code == "DRAW_THINGS_NOT_READY":
                _fail(render["id"], exc.code, f"等了 {int(waited // 3600)} 小时 Draw Things 仍未打开：{exc.message}"
                      "。打开 Draw Things 并开启 HTTP API 后重新出片。")
            else:
                _fail(render["id"], exc.code, exc.message or str(exc))
            return None
    job_id = str(created["job_id"])
    _timing(render["id"], submit_seconds=round(time.monotonic() - timer, 3))
    store.update_render(render["id"], autovideo_job_id=job_id, status=_active(created.get("status")),
                        submitted_at=_now())
    return job_id


def _reconcile(render: dict, client: AutoVideoClient) -> Optional[str]:
    """Find a job an unanswered create may have made, without creating another."""
    started = _parse(render["submit_started_at"]) or datetime.now(timezone.utc)
    owned = store.owned_autovideo_job_ids()
    delay = poll_seconds()
    key = render["request"].get("idempotency_key")
    answered_attempts = 0
    unreachable_attempts = 0
    while answered_attempts < RECONCILE_ATTEMPTS and unreachable_attempts < RECONCILE_UNREACHABLE_CAP:
        if _shutdown_event.is_set():
            return None
        try:
            items = client.find_jobs(render["title"] or "", idempotency_key=key)
            answered_attempts += 1
        except AutoVideoUnreachable as exc:
            logger.warning("render %s: reconcile lookup unreachable (%s)", render["id"], exc)
            unreachable_attempts += 1
            if unreachable_attempts < RECONCILE_UNREACHABLE_CAP:
                delay = _backoff(delay)
                _sleep(delay)
            continue
        except AutoVideoError as exc:
            logger.warning("render %s: reconcile lookup failed (%s)", render["id"], exc)
            answered_attempts += 1
            items = []
        matches = [
            item for item in items
            if item.get("source_sha256") == render["source_sha256"]
            and (not key or item.get("idempotency_key") == key)
            and item.get("job_id") not in owned
            and (key or (_parse(item.get("created_at")) or started) >= started - RECONCILE_SLACK)
        ]
        if len(matches) == 1:
            job_id = str(matches[0]["job_id"])
            store.update_render(render["id"], autovideo_job_id=job_id, status=_active(matches[0].get("status")),
                                submitted_at=_now())
            return job_id
        if len(matches) > 1:
            break
        if answered_attempts < RECONCILE_ATTEMPTS:
            delay = _backoff(delay)
            _sleep(delay)
    _fail(render["id"], "SUBMIT_UNCONFIRMED",
          "无法唯一确认这次提交对应的 AutoVideo 任务，请先在作品库核对后再重试。")
    return None


def _poll(render_id: str, job_id: str, client: AutoVideoClient) -> str:
    timer = time.monotonic()
    polls = 0
    failures = 0
    unreachable_since: Optional[float] = None
    interval = poll_seconds()
    delay = interval
    last: Optional[dict] = None
    cfg = _video_config()
    max_unreachable = float(cfg.get("poll_max_unreachable_seconds", DEFAULT_POLL_MAX_UNREACHABLE_SECONDS))
    max_poll = float(cfg.get("poll_max_seconds", DEFAULT_POLL_MAX_SECONDS))
    while True:
        if _shutdown_event.is_set():
            return "RUNNING"
        polls += 1
        try:
            job = client.get_job(job_id)
        except AutoVideoError as exc:
            if exc.status_code == 404:
                return _fail(render_id, "JOB_NOT_FOUND", f"AutoVideo 里找不到任务 {job_id}")
            job, note = None, f"暂时无法读取 AutoVideo 任务状态：{exc}"
        except AutoVideoUnreachable as exc:
            job, note = None, f"暂时连不上 AutoVideo，稍后自动重试：{exc}"
        if job is None:
            failures += 1
            now_mono = time.monotonic()
            if unreachable_since is None:
                unreachable_since = now_mono
            if max_unreachable > 0 and (now_mono - unreachable_since) >= max_unreachable:
                return _fail(render_id, "AUTOVIDEO_UNREACHABLE",
                             f"连续 {int((now_mono - unreachable_since) // 60)} 分钟无法读取 AutoVideo 任务状态：{note}")
            store.update_render(render_id, error_message=note)
            last = None
            delay = _backoff(delay)
            _sleep(delay)
            continue
        unreachable_since = None
        delay = interval
        status = str(job.get("status") or "")
        mirror = {
            "active_stage": job.get("active_stage"),
            "attempt_count": int(job.get("attempt_count") or 0),
            "resolved_video_form": job.get("resolved_video_form"),
            "error_code": job.get("error_code"),
            "error_message": job.get("error_message"),
        }
        if status == "COMPLETED":
            _timing(render_id, poll_seconds=round(time.monotonic() - timer, 3), poll_count=polls,
                    poll_failures=failures, remote_completed_at=job.get("updated_at"),
                    completion_observed_at=datetime.now(timezone.utc).isoformat())
            store.update_render(render_id, status="DOWNLOADING", **mirror)
            return "COMPLETED"
        if status in ("FAILED", "CANCELLED"):
            store.update_render(render_id, status=status, completed_at=_now(), **mirror)
            return status
        if max_poll > 0 and (time.monotonic() - timer) >= max_poll:
            return _fail(render_id, "RENDER_POLL_TIMEOUT",
                         f"等待 AutoVideo 任务 {job_id} 超过 {int(max_poll // 3600)} 小时仍未结束")
        current = {"status": _active(status), **mirror}
        if current != last:
            store.update_render(render_id, **current)
            last = current
        _sleep(interval)


def _download(render_id: str, job_id: str, client: AutoVideoClient) -> str:
    timer = time.monotonic()
    dest = files_dir(render_id)
    delay = poll_seconds()
    last_error: Optional[Exception] = None
    for attempt in range(1, DOWNLOAD_ATTEMPTS + 1):
        offline = offline_mounts()
        if offline:
            return _fail(render_id, "DOWNLOAD_FAILED", f"成片已生成，但外接盘没有挂载：{'、'.join(offline)}。接上后重跑可继续复制。")
        try:
            listed = time.monotonic()
            items = [item for item in client.list_artifacts(job_id)
                     if ARTIFACT_NAME.fullmatch(str(item.get("name") or ""))]
            if len({item["name"] for item in items}) != len(items):
                raise AutoVideoError(502, "BAD_ARTIFACT_METADATA", "制品清单有重复文件名，不能并发回传")
            listing_seconds = time.monotonic() - listed
            def copy_one(item):
                started = time.monotonic()
                result = client.download(item, dest / item["name"]) or {}
                return ({"name": item["name"], "content_type": item.get("content_type") or "application/octet-stream",
                         "bytes": item.get("bytes"), "sha256": item.get("sha256")},
                        {"name": item["name"], "seconds": round(time.monotonic() - started, 3), **result})
            # Every submitted future finishes before leaving this scope, even
            # on failure; no writer can race a retry's .part file.
            with ThreadPoolExecutor(max_workers=4, thread_name_prefix="video-copy") as pool:
                results = list(pool.map(copy_one, items))
            saved = [item for item, _ in results]
        except (AutoVideoUnreachable, AutoVideoError, OSError) as exc:
            last_error = exc
            delay = _backoff(delay)
            if attempt < DOWNLOAD_ATTEMPTS:
                time.sleep(delay)
            continue
        if not any(a["name"] == "video.mp4" for a in saved):
            return _fail(render_id, "VIDEO_MISSING", "AutoVideo 任务已完成，但没有提供 video.mp4")
        diagnostics = extract_diagnostics(dest)
        _timing(render_id, download_seconds=round(time.monotonic() - timer, 3),
                artifact_list_seconds=round(listing_seconds, 3), download_attempts=attempt,
                download_workers=4, artifacts=[row for _, row in results],
                **({"diagnostics": diagnostics} if diagnostics else {}))
        store.update_render(render_id, status="COMPLETED", artifacts=saved, error_code=None,
                            error_message=None, completed_at=_now())
        ingest.sweep_async()  # the render's model calls and step timings, read while its files are fresh
        return "COMPLETED"
    return _fail(render_id, "DOWNLOAD_FAILED", f"成片已在 AutoVideo 生成，但复制到本地失败：{last_error}")


def _backoff(delay: float) -> float:
    return min(max(delay * 2, 1.0), MAX_BACKOFF_SECONDS) if delay > 0 else 0.0


def _active(status: Any) -> str:
    return "QUEUED" if status == "QUEUED" else "RUNNING"


def _parse(value: Any) -> Optional[datetime]:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value))
    except ValueError:
        try:
            parsed = datetime.strptime(str(value), "%Y-%m-%dT%H:%M:%S%z")
        except ValueError:
            return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


_STEP_LOG_RE = re.compile(r"^STEP ([a-z0-9-]+): (PASS|FAIL)(?:\s+in\s+([\d.]+)s|:\s*(.*))?$", re.M)
_STEP_LABELS = {
    "prepare-input": "输入准备",
    "narration-plan": "旁白规划",
    "tts-and-align": "配音与对齐",
    "storyboard-plan": "分镜规划",
    "draw-things-backgrounds": "插画生成",
    "compile-ir": "编译与字幕",
    "render": "视频渲染",
    "verify-media": "质量验收",
    "package": "片头片尾封装",
    "mix-background-music": "背景混音",
    "brand": "品牌包装",
}


def extract_diagnostics(folder: Path) -> dict:
    """Read compact observability summary from a finished render's local artifacts; never raises."""
    out: dict[str, Any] = {}
    try:
        if not folder.is_dir():
            return out
    except OSError:
        return out
    try:
        log_path = folder / "execution-log.txt"
        if log_path.is_file():
            steps = []
            for name, outcome, secs, _detail in _STEP_LOG_RE.findall(log_path.read_text(encoding="utf-8", errors="replace")):
                steps.append({"name": name, "label": _STEP_LABELS.get(name, name),
                              "seconds": round(float(secs), 2) if secs else None,
                              "status": "ok" if outcome == "PASS" else "failed"})
            if steps:
                out["steps"] = steps
    except (OSError, ValueError):
        pass
    try:
        qa_path = folder / "qa.json"
        if qa_path.is_file():
            qa = json.loads(qa_path.read_text(encoding="utf-8"))
            if isinstance(qa.get("video"), dict) and qa["video"].get("duration_seconds") is not None:
                out["duration_seconds"] = round(float(qa["video"]["duration_seconds"]), 2)
            if isinstance(qa.get("timeline"), dict) and qa["timeline"].get("scene_count") is not None:
                out["scene_count"] = int(qa["timeline"]["scene_count"])
            if isinstance(qa.get("captions"), dict):
                out["captions"] = {
                    "method": qa["captions"].get("method") or qa["captions"].get("alignment"),
                    "cue_count": qa["captions"].get("cue_count"),
                    "fallback_segments": int(qa["captions"].get("fallback_segments") or 0),
                }
    except (OSError, ValueError, TypeError):
        pass
    try:
        for candidate in ("video-ir.json", "storyboard.json"):
            path = folder / candidate
            if not path.is_file():
                continue
            doc = json.loads(path.read_text(encoding="utf-8"))
            scenes = doc.get("scenes") if isinstance(doc, dict) else None
            if isinstance(scenes, list) and scenes:
                counts: dict[str, int] = {}
                for scene in scenes:
                    comp = str(scene.get("component") or "unknown")
                    counts[comp] = counts.get(comp, 0) + 1
                out["components"] = dict(sorted(counts.items(), key=lambda kv: (-kv[1], kv[0])))
                text_cards = counts.get("concept_reveal", 0) + counts.get("title_card", 0)
                out["text_card_ratio"] = round(text_cards / len(scenes), 2)
                break
    except (OSError, ValueError, TypeError):
        pass
    try:
        cost_path = folder / "model-cost.json"
        if cost_path.is_file():
            cost = json.loads(cost_path.read_text(encoding="utf-8"))
            out["llm"] = {
                "model": cost.get("model"),
                "calls": len(cost.get("calls") or []),
                "cost_usd": round(float(cost.get("peak_uncached_cost_upper_bound_usd") or 0), 4),
            }
    except (OSError, ValueError, TypeError):
        pass
    try:
        exec_path = folder / "production-execution.json"
        if exec_path.is_file():
            pe = json.loads(exec_path.read_text(encoding="utf-8"))
            out["executor"] = pe.get("executor")
            if pe.get("encoder"):
                out["encoder"] = pe.get("encoder")
    except (OSError, ValueError, TypeError):
        pass
    return out


def render_timings(render: dict) -> dict:
    """Expose measured phase times, cached diagnostics, plus wall-clock creation-to-copy duration."""
    result = dict(render.get("timings") or {})
    started, finished = _parse(render.get("created_at")), _parse(render.get("completed_at"))
    if started and finished:
        result["elapsed_seconds"] = round(max(0, (finished - started).total_seconds()), 3)
    if "diagnostics" not in result and render.get("status") in ("COMPLETED", "FAILED"):
        diag = extract_diagnostics(files_dir(render["id"]))
        if diag:
            result["diagnostics"] = diag
    return result


def reveal(render: dict, name: str = "video.mp4") -> dict:
    """Show a finished render's file in the host's file manager (Finder on a Mac): ``{path, opened}``.

    The path is built from the render's own folder and a recorded artifact name, never from the request. Only a Mac
    can be asked to open it; elsewhere (or when ``open`` fails) the path alone comes back, for the page to show.
    """
    import subprocess
    import sys

    path = safe_file(render, name)
    if path is None:
        raise FileNotFoundError(name)
    opened = False
    if sys.platform == "darwin":
        try:
            opened = subprocess.run(["open", "-R", str(path)], timeout=10, check=False,
                                    capture_output=True).returncode == 0
        except (OSError, subprocess.SubprocessError):
            opened = False
    return {"path": str(path), "folder": str(path.parent), "opened": opened}


def safe_file(render: dict, name: str) -> Optional[Path]:
    """Path of a recorded, downloaded artifact, or None."""
    if not ARTIFACT_NAME.match(name):
        return None
    if not any(a.get("name") == name for a in render.get("artifacts") or []):
        return None
    path = files_dir(render["id"]) / name
    if path.is_file():
        return path
    # a week after it finished the folder moves to the archive disk (core/video/archive.py)
    archived = video_archive.archived_dir(get_settings().paths.config_dir, render["id"])
    path = archived / name if archived else None
    return path if path is not None and path.is_file() else None


def file_checker(name: str = "video.mp4") -> Callable[[dict], bool]:
    """Batch existence check for catalog scans: resolves storage roots once instead of per-row."""
    if not ARTIFACT_NAME.match(name):
        return lambda _render: False
    local_root = Path(get_settings().paths.state_dir) / "video_renders"
    try:
        local_ids = set(os.listdir(local_root))
    except OSError:
        local_ids = set()
    conf = video_archive.settings(get_settings().paths.config_dir)
    archive_root: Optional[Path] = None
    archive_ids: set[str] = set()
    if conf is not None and video_archive.mounted(conf["dir"]):
        archive_root = video_archive.renders_archive(conf["dir"])
        try:
            archive_ids = set(os.listdir(archive_root))
        except OSError:
            archive_ids = set()

    def _has_file(render: dict) -> bool:
        if not any(a.get("name") == name for a in render.get("artifacts") or []):
            return False
        rid = render["id"]
        if rid in local_ids and (local_root / rid / name).is_file():
            return True
        if archive_root is not None and rid in archive_ids and (archive_root / rid / name).is_file():
            return True
        return False

    return _has_file
