"""
Unified configuration loading.
Loads system.yaml and job YAML files (flat or nested).
"""

import os
import logging
import threading
import yaml
from typing import Optional

from core.yaml_cache import load_yaml

logger = logging.getLogger(__name__)

# Directories to skip during job discovery
_SKIP_DIRS = {"_templates", "__pycache__", ".git", "node_modules"}

_JOB_INDEX_LOCK = threading.Lock()
# jobs_root -> (file_sig_tuple, exact_set, basename_map, name_lower_map)
_JOB_INDEX_CACHE: dict[str, tuple[tuple, set[str], dict[str, str], dict[str, str]]] = {}
# file_path -> ((mtime_ns, size), lower_name)
_JOB_NAME_CACHE: dict[str, tuple[tuple[int, int], str]] = {}


def _job_file_lower_name(file_path: str, mtime_ns: int, size: int) -> str:
    sig = (mtime_ns, size)
    cached = _JOB_NAME_CACHE.get(file_path)
    if cached is not None and cached[0] == sig:
        return cached[1]
    lower_name = ""
    try:
        with open(file_path, "r", encoding="utf-8") as fh:
            data = load_yaml(fh) or {}
        if isinstance(data, dict):
            file_job_name = data.get("name", "")
            if isinstance(file_job_name, str):
                lower_name = file_job_name.lower()
    except Exception:
        pass
    _JOB_NAME_CACHE[file_path] = (sig, lower_name)
    return lower_name


def _job_index(jobs_root: str) -> tuple[set[str], dict[str, str], dict[str, str]]:
    if not os.path.isdir(jobs_root):
        return set(), {}, {}
    sig_entries: list[tuple[str, int, int]] = []
    discovered: list[tuple[str, str, str, int, int]] = []
    for root, dirs, files in os.walk(jobs_root):
        dirs[:] = [d for d in dirs if d not in _SKIP_DIRS and not d.startswith("_")]
        for fn in files:
            if not fn.endswith((".yaml", ".yml")):
                continue
            file_path = os.path.join(root, fn)
            try:
                st = os.stat(file_path)
            except OSError:
                continue
            rel = os.path.relpath(file_path, jobs_root)
            rel_no_ext = rel.rsplit(".", 1)[0]
            base = fn.rsplit(".", 1)[0]
            sig_entries.append((rel, st.st_mtime_ns, st.st_size))
            discovered.append((file_path, rel_no_ext, base, st.st_mtime_ns, st.st_size))
    sig_entries.sort()
    sig = tuple(sig_entries)
    with _JOB_INDEX_LOCK:
        cached = _JOB_INDEX_CACHE.get(jobs_root)
        if cached is not None and cached[0] == sig:
            return cached[1], cached[2], cached[3]
    exact: set[str] = set()
    by_base: dict[str, str] = {}
    by_name: dict[str, str] = {}
    for file_path, rel_no_ext, base, mtime_ns, size in discovered:
        exact.add(rel_no_ext)
        by_base.setdefault(base, rel_no_ext)
        lower_name = _job_file_lower_name(file_path, mtime_ns, size)
        if lower_name:
            by_name.setdefault(lower_name, rel_no_ext)
    with _JOB_INDEX_LOCK:
        _JOB_INDEX_CACHE[jobs_root] = (sig, exact, by_base, by_name)
    return exact, by_base, by_name


def load_system_config(config_dir: str = "config") -> dict:
    """Load system.yaml configuration."""
    path = os.path.join(config_dir, "system.yaml")
    if not os.path.exists(path):
        logger.warning("system.yaml not found at %s, using defaults", path)
        return {}
    with open(path, "r", encoding="utf-8") as f:
        cfg = load_yaml(f) or {}
    logger.debug("Loaded system config from %s", path)
    return cfg


def _is_safe_job_name(job_name: str) -> bool:
    """Reject names that could escape the jobs directory."""
    if not job_name or job_name.startswith(("/", "\\")):
        return False
    if os.path.isabs(job_name):
        return False
    normalized = os.path.normpath(job_name)
    if normalized.startswith("..") or normalized.startswith("/"):
        return False
    parts = normalized.replace("\\", "/").split("/")
    return ".." not in parts


def _find_job_path(jobs_dir: str, job_name: str) -> Optional[str]:
    """Resolve a job name to its file path, searching recursively.

    Supports flat names ("simple_test") and nested names ("monitoring/ai_monitoring").
    Also tries matching against the YAML 'name' field (case-insensitive).
    Returns the file path relative to jobs_dir (without extension) if found.

    Names that would escape ``jobs_dir`` (absolute paths, ``..`` segments) are
    rejected so a crafted job name cannot read or write files elsewhere.
    """
    if not _is_safe_job_name(job_name):
        logger.warning("Rejected unsafe job name: %r", job_name)
        return None

    jobs_root = os.path.abspath(jobs_dir)

    def _within(path: str) -> bool:
        return os.path.abspath(path).startswith(jobs_root + os.sep)

    # Direct lookup: try exact path
    candidate = os.path.join(jobs_dir, f"{job_name}.yaml")
    if os.path.isfile(candidate) and _within(candidate):
        return job_name

    candidate_yml = os.path.join(jobs_dir, f"{job_name}.yml")
    if os.path.isfile(candidate_yml) and _within(candidate_yml):
        return job_name

    # Recursive lookup via mtime-validated index (for backward compat: "ai_monitoring" → find anywhere)
    # Also match against the 'name' field inside YAML files.
    exact, by_base, by_name = _job_index(jobs_root)
    if job_name in exact:
        return job_name
    if job_name in by_base:
        return by_base[job_name]
    lower = job_name.lower()
    if lower in by_name:
        return by_name[lower]

    return None


def load_job(jobs_dir: str, job_name: str) -> Optional[dict]:
    """Load a single job YAML file by name or path. Returns None if not found."""
    resolved = _find_job_path(jobs_dir, job_name)
    if resolved is None:
        logger.debug("Job not found: %s", job_name)
        return None

    path = os.path.join(jobs_dir, f"{resolved}.yaml")
    # Try .yml extension if .yaml doesn't exist
    if not os.path.isfile(path):
        path_yml = os.path.join(jobs_dir, f"{resolved}.yml")
        if os.path.isfile(path_yml):
            path = path_yml

    with open(path, "r", encoding="utf-8") as f:
        job = load_yaml(f) or {}
    job["_file"] = resolved
    try:
        job["_mtime"] = os.path.getmtime(path)
    except OSError:
        job["_mtime"] = 0.0
    return job


def list_jobs(jobs_dir: str, enabled_only: bool = False) -> list:
    """List all job names (relative paths without extension) in the jobs directory.

    Skips directories starting with '_' (e.g., _templates) and special dirs, and the top-level ``archive/`` folder
    (jobs put away: still loadable by their path, but not part of the list, the matrices or the schedule).
    """
    if not os.path.isdir(jobs_dir):
        return []

    jobs = []
    for root, dirs, files in os.walk(jobs_dir):
        dirs[:] = [d for d in dirs if d not in _SKIP_DIRS and not d.startswith("_")
                   and not (root == jobs_dir and d == "archive")]
        for fn in sorted(files):
            if not fn.endswith((".yaml", ".yml")):
                continue
            if fn.startswith("."):
                continue
            file_path = os.path.join(root, fn)
            rel = os.path.relpath(file_path, jobs_dir)
            name = rel.rsplit(".", 1)[0]

            if enabled_only:
                try:
                    with open(file_path, "r", encoding="utf-8") as f:
                        job = load_yaml(f) or {}
                    if not job.get("enabled", True):
                        continue
                except Exception:
                    continue

            jobs.append(name)

    return jobs
