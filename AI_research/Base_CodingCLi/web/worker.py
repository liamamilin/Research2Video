"""Standalone background worker process for Research2Video.

Runs the periodic platform, autopilot, archive, hot-trigger, theme, analytics,
and experiment loops in an isolated OS process so their CPU/SQLite work never
contends with the web server's Python GIL or asyncio event loop.
"""
from __future__ import annotations

import logging
import os
import signal
import threading
import time
from pathlib import Path

logger = logging.getLogger("web.worker")


def _exc_brief(exc: Exception) -> str:
    tb = exc.__traceback__
    while tb and tb.tb_next:
        tb = tb.tb_next
    where = f" at {os.path.basename(tb.tb_frame.f_code.co_filename)}:{tb.tb_lineno}" if tb else ""
    return f"{type(exc).__name__}{where}"


def _run_timed(label: str, fn, *args) -> None:
    started = time.monotonic()
    fn(*args)
    elapsed_ms = (time.monotonic() - started) * 1000
    if elapsed_ms >= 3000:
        logger.warning("Slow background tick: %s duration_ms=%.1f", label, elapsed_ms)


def start_worker_threads(stop_event: threading.Event) -> list[threading.Thread]:
    """Start all process-independent background worker loops."""
    from core.video import archive as video_archive, cleanup as video_cleanup, store as video_store
    from web.services import video_autopilot
    from web.settings import get_settings

    settings = get_settings()
    video_store.use_state_dir(settings.paths.state_dir)
    video_store.init_db()
    threads: list[threading.Thread] = []

    def _spawn(target, name: str, args: tuple = ()) -> None:
        t = threading.Thread(target=target, args=args, name=name, daemon=True)
        t.start()
        threads.append(t)

    def autopilot_loop() -> None:
        while not stop_event.wait(30):
            try:
                from web.services import video_storage
                if video_storage.migration_pending():
                    continue
            except Exception:  # noqa: BLE001
                logger.exception("video storage migration check failed")
                continue
            from web.services import chain_runner
            for label, fn in (("chain_runner", chain_runner.tick),
                              ("video_autopilot", video_autopilot.tick),
                              ("chain_runner", chain_runner.tick)):
                try:
                    _run_timed(label, fn)
                except Exception:  # noqa: BLE001
                    logger.exception("%s tick failed", label)

    def archive_loop() -> None:
        paths = get_settings().paths
        while not stop_event.wait(600):
            try:
                if video_archive.due(paths.state_dir):
                    result = video_archive.run(paths.config_dir, paths.state_dir, video_store.list_all_renders())
                    logger.info("video archive pass: %s", result)
                if video_cleanup.due(paths.config_dir, paths.state_dir):
                    result = video_cleanup.run(paths.config_dir, paths.state_dir, video_store.list_all_renders())
                    logger.info("video cleanup pass: %s", result)
            except Exception:  # noqa: BLE001
                logger.exception("video archive/cleanup pass failed")

    def hot_trigger_loop() -> None:
        from web.services import hot_trigger
        while not stop_event.wait(300):
            try:
                note = hot_trigger.tick()
                if note:
                    logger.info("hot trigger: %s", note)
            except Exception:  # noqa: BLE001
                logger.exception("hot trigger pass failed")

    def platform_loop() -> None:
        from web.services import platform_manager
        while not stop_event.wait(30):
            try:
                _run_timed("platform-worker", platform_manager.tick)
            except Exception as exc:
                logger.warning("platform worker pass failed (%s); will check again next pass", _exc_brief(exc))

    def theme_loop() -> None:
        from web.services import theme_workbench
        while not stop_event.wait(20):
            try:
                _run_timed("theme-production", theme_workbench.tick)
            except Exception:
                logger.exception("theme production pass failed")

    def douyin_loop() -> None:
        from web.services import douyin
        while not stop_event.wait(15):
            try:
                _run_timed("douyin-worker", douyin.tick)
            except Exception as exc:
                logger.warning("douyin worker pass failed (%s); will check again next pass", _exc_brief(exc))

    def social_loop(platform: str) -> None:
        from web.services import social_publishing
        while not stop_event.wait(15):
            try:
                _run_timed(f"publisher-{platform}", social_publishing.tick, platform)
            except Exception as exc:
                logger.warning("social publisher pass failed for %s (%s); will retry next pass", platform, _exc_brief(exc))

    def analytics_manual_loop() -> None:
        from web.services import platform_analytics
        while not stop_event.wait(30):
            try:
                _run_timed("analytics-manual", platform_analytics.manual_tick)
            except Exception as exc:
                logger.warning("video analytics manual pass failed (%s); will check again next pass", _exc_brief(exc))

    _spawn(archive_loop, "video-archive")
    _spawn(hot_trigger_loop, "hot-trigger")
    _spawn(autopilot_loop, "video-autopilot")
    _spawn(platform_loop, "platform-worker")
    _spawn(theme_loop, "theme-production")
    _spawn(douyin_loop, "douyin-worker")
    from core.social.registry import active_platforms
    for platform in active_platforms():
        _spawn(social_loop, f"publisher-{platform}", args=(platform,))
    _spawn(analytics_manual_loop, "analytics-manual")
    try:
        from core.experiments import background as experiments_background
        experiments_background.start_background(settings.paths.state_dir, stop_event)
    except Exception:  # noqa: BLE001
        logger.exception("experiments module did not start")

    return threads


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def run_forever(*, parent_pid: int | None = None) -> None:
    """Run the standalone worker process until SIGTERM/SIGINT or parent exit."""
    from utils.logger import attach_file_logging
    from web.settings import get_settings

    settings = get_settings()
    log_cfg = {}
    try:
        from core.config import load_system_config
        log_cfg = (load_system_config(settings.paths.config_dir).get("logging") or {})
    except Exception:
        pass
    attach_file_logging(
        log_cfg.get("file") or os.path.join(settings.paths.logs_dir, "ai_research.log"),
        level=log_cfg.get("level", "INFO"),
    )
    stop_event = threading.Event()

    def _handle_signal(signum, _frame) -> None:
        logger.info("Worker received signal %s; shutting down", signum)
        stop_event.set()

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    pid_path = Path(settings.paths.state_dir).resolve() / "worker.pid"
    try:
        pid_path.parent.mkdir(parents=True, exist_ok=True)
        pid_path.write_text(str(os.getpid()), encoding="utf-8")
    except OSError:
        pass

    logger.info("Background worker started (pid=%s, parent_pid=%s)", os.getpid(), parent_pid)
    threads = start_worker_threads(stop_event)
    try:
        while not stop_event.wait(2.0):
            if parent_pid and not _pid_alive(parent_pid):
                logger.info("Parent process %s exited; stopping worker", parent_pid)
                stop_event.set()
                break
    finally:
        for t in threads:
            t.join(timeout=2.0)
        try:
            if pid_path.is_file() and pid_path.read_text(encoding="utf-8").strip() == str(os.getpid()):
                pid_path.unlink(missing_ok=True)
        except OSError:
            pass
        logger.info("Background worker stopped")
