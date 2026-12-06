# AI Research System

Automated AI research report generation via LLM API + web search API + Web UI console.
Single YAML job file = everything.

## Quick Start

```bash
pip install -r requirements.txt   # Python dependencies
cp .env.example .env              # then set LLM_API_KEY / PARALLEL_API_KEY
python run.py --list              # See available jobs
python run.py daily_ai_agents     # Run one
python run.py --validate          # Check configs

# Web UI
python run_web.py create-admin <username> <password>
python run_web.py serve           # cold start / dev; production local stack uses gateway :8775 → app :8766 + isolated worker
python run_web.py worker          # standalone background worker (auto-spawned by `serve` unless `--in-process-workers` / `AREC_EXTERNAL_WORKER=0`)

# Restart running local services (preferred; idle-safe)
bash scripts/restart_service.sh                      # Research app only
bash ../../scripts/restart_local_services.sh         # AutoVideo + Research
bash ../../scripts/restart_local_services.sh --research-only
```

Need to load new code or recycle the app process: always use `scripts/restart_service.sh` (or the repo-root combined script). Do not hand-roll `kill`/`run_web.py`. With the gateway up, the script restarts the app on `:8766` and leaves `:8775` alone.


## How It Works (CLI)

```
Job YAML → render prompt → ResearchAgent → final Markdown report
                              ├── LLMClient.chat()       (OpenAI-compatible API)
                              ├── SearchClient.search()  (Parallel / DuckDuckGo)
                              └── tools: search_web, read_file, list_files
```

The research agent runs a multi-round tool-calling loop: the model searches the
web (often several times with different angles), reads prior reports from the
workspace when the task references them (e.g. synthesis stages), then writes
the complete report as its final reply. The engine saves that reply to the
job's `output` path — no CLI agent, no guard instructions.

When the endpoint/model does not support tool calling, `research.mode: auto`
falls back to pipeline mode: plan queries → batched search → single-shot
generation.

## Configuration

| File | Contents |
|------|----------|
| `config/system.yaml` | `ai` (LLM endpoint), `search` (provider + limits), `research` (loop limits), optional `extraction` cleanup, `network.proxy` (Clash port or headless mihomo) |
| `.env` | `LLM_API_KEY`, `PARALLEL_API_KEY` (env vars referenced by system.yaml) |
| `jobs/*.yaml` | Per-job prompt, keywords, output path, `runtime.timeout_seconds` |

The LLM endpoint must be OpenAI-compatible (`/chat/completions`). Works with
opencode zen, OpenAI, DeepSeek, local Ollama (`http://localhost:11434/v1`,
empty `api_key_env`), etc.

## How It Works (Web UI)

```
React SPA → FastAPI → core/engine.py (with cancel_token + progress_cb)
  SSE stream → real-time log display
  FTS5 index → full-text report search
  JWT auth → role-based access (viewer / editor / admin)
```

With `gateway.enabled` (config/web.yaml) a stdlib-only front door owns the public
port (`:8775`) and starts the app on demand, so a bookmarked URL revives the app and the LAN
switch can expose it to a phone. The app then always listens on
`gateway.app_port` (`:8766`), loopback only, and automatically supervises an isolated
`run_web.py worker` child process (`web/worker.py`) for periodic platform/autopilot/archive
loops so background CPU/SQLite work does not contend with the web event loop. See `spec/gateway.md`.

### Authoritative Docs Index

- End-to-end production chain: [`spec/end-to-end-production-chain.md`](spec/end-to-end-production-chain.md)
- Gateway & process topology: [`spec/gateway.md`](spec/gateway.md)
- Console performance & stability: [`spec/console-performance.md`](spec/console-performance.md)
- Archived legacy docs & historical audits: [`spec/archive/`](spec/archive/)

## Conventions

- **Python 3.10+**, type annotations, docstrings on public methods
- **Logging** via `utils/logger.py` → setup_logger()
- **Error handling**: catch, log, return None (never crash)
- **Config**: YAML only, no Python config files
- **LLM access**: OpenAI-compatible HTTP API only — never shell out to CLI agents
- **Frontend**: React 18 + Vite + TypeScript + TailwindCSS
- **Console performance**: after changing list reads, SQL, polling, shared page data or route loading, run
  `python scripts/check_console_performance.py` (also part of `scripts/check.sh`). See
  [spec/console-performance.md](spec/console-performance.md) for the fixed workload, evidence and baseline updates.
  Keep list responses to summaries; load detail/editing data on demand. Batch per-row database reads and share
  common page context. Initialize schemas outside normal reads. Bound initial DOM rows while searching all records.
  Hidden pages pause polling and overlapping reads coalesce. Cache changes must cover save/reload, account and filter
  changes, cancellation and late responses; a pre-save read must not replace saved state or return to the cache.
  Attach before/after measurements for relevant changes. Do not refresh the baseline merely to make a regression pass;
  an intentional increase needs its page, cause and tradeoff recorded with the change.
- **Model output is untrusted**: sanitize HTML before serving it
  (`core/render.py`), and validate a report before saving it
  (`core/research.py:report_problem`) — a refusal or an error string must fail
  the job, not become the day's report
- **The agent's file tools stay inside the research material**:
  `core/research.py:is_sensitive_path` refuses `.env`, `*.db` and `config/`
  even though they sit inside the workspace

## Scheduling

New recurring plans use `core/schedule_store.py` (SQLite) and the standalone
`core/schedule_runner.py`, supervised by launchd on macOS. Register a plan through
Web "周期调度" or the explicit `recurrence` field when creating a job. Run
`python scripts/install_scheduler.py` to install/verify the dispatcher.
Do not register new ordinary jobs via cron. Existing cron remains a compatibility
path. The matrix's two LaunchAgents (`com.arec.pipeline.daily` /
`.catchup`) are editable from the same page via `web/services/launchd_agents.py`
(edit / pause / restorable delete); see `spec/scheduling.md`.
Tests must isolate state and mock installation; never touch real user cron/agents.

### After a round: check the artifacts

```bash
python scripts/check_round_quality.py            # newest round
python scripts/check_round_quality.py 2026-09-28 # a specific one
```

A round can report 10/10 and still be wrong in ways nothing else notices: the
synthesis stages ran with no upstream documents, the watchlist parsed to
nothing, a citation figure was measured with a broken extractor. This reads the
finished round and fails loudly on each of those. Exit code 1 means problems.
Run it after a round, and before believing a number on the rounds page.

Note that a recorded citation count is written once, at run time. If the URL
extractor changes later, past rounds keep the old figure -- the checker reports
that as stale rather than pretending the number is current.

## After changing retrieval: measure it

Retrieval quality is not reviewable by reading the diff, and asking the model
whether it got what it needed costs an LLM call per sample and answers a
different question. `scripts/eval_retrieval.py` is the cheap objective version:
a question, a phrase that only appears in the passage that should answer it,
and the round that passage belongs to.

```bash
python scripts/eval_retrieval.py            # 15 questions against the newest round
python scripts/eval_retrieval.py --verbose  # also print what was recalled
```

It scores two things, and the second is the one that catches the real failure:
the answering passage may be absent, or it may be present while the results are
padded with older rounds discussing the same subject. Before trusting a score,
read the marker check -- it refuses to report if a gold phrase is not in the
index, because a marker the reports do not contain measures nothing.

This measures retrieval only, and strictly: it wants the exact section, so a
neighbouring passage that would have answered the question still counts as a
miss. When changing ranking, read the difference in this number and, for a
handful of questions, the answer the model actually produces.

## Adding a Job

Create a YAML file in the appropriate `jobs/` subdirectory (or copy from `jobs/_templates/`):

```yaml
name: "My Research"
description: "My custom research"
enabled: true
keywords: [topic1, topic2]
language: "zh"
runtime:
  timeout_seconds: 3600
prompt: |
  Research {name} with keywords: {keywords}.
  Generate a report in Markdown. Cite source URLs for every finding.
output: "output/my_job_{date}.md"
```

### Job categories

| Directory | Purpose | Example |
|-----------|---------|---------|
| `monitoring/` | Daily monitoring, quick checks | `daily_ai_agents` |
| `research/` | Deep surveys, literature reviews | `ai_survey` |
| `practice/` | Real-world applications, case studies | `ai_agents_practice` |
| `analysis/` | Trend analysis, gap/opportunity detection | `ai_trends` |
| `actionable/` | Research-to-action plans | `ai_agents_actionable` |
| `_templates/` | Reusable job templates (ignored by engine) | `_daily.yaml` |

Jobs can be referenced by basename (`daily_ai_agents`) or full path (`monitoring/daily_ai_agents`).

## Web UI Roles

| Role | Permissions |
|------|------------|
| `viewer` | Browse jobs, reports, logs. Read-only. |
| `editor` | Viewer + trigger/cancel runs, edit job YAML |
| `admin` | Editor + system config, user management, audit log |

## 端到端生产链路

从信源、Job、报告、选题、文稿到 AutoVideo 成片与平台投稿的总览见 [end-to-end-production-chain.md](spec/end-to-end-production-chain.md)。三段细挖：[chain-research.md](spec/chain-research.md)、[chain-video-production.md](spec/chain-video-production.md)、[chain-autovideo.md](spec/chain-autovideo.md)。按 Job / 生产绑定细查见 [job-generation-pipelines.md](spec/job-generation-pipelines.md)。配置减负计划见 [config-simplification.md](spec/config-simplification.md)。

## 文稿质量优化偏好

文稿优先讲观众愿意听的发现和作者的判断。来源随内容自然带出，条件在会改变理解或用法时再讲。写稿和核验过程留在制作侧，普通口播可以有不影响理解的小瑕疵。

质量不稳定时，优先检查并改善交给写稿 Agent 的输入：选题价值、具体材料、解释过程、上下文及材料之间的关系。写稿提示保持简短，以内容目标和软建议为主；不要用新增固定句式、段落顺序、角度/步骤/例子数量或必备结论补救不稳定。自然写出几条或条件句不等于八股，重点看是否被提示词强迫，以及是否有助于理解。

作者请求白名单、输入清洗与成稿收口的边界见 [manuscript-input-gates.md](spec/manuscript-input-gates.md)。新口播毛病优先改输入或记入该文档的收口清单，不要另开净化旁路。

在用 job 的提示词调整要检查研究、栏目/配方、共用作者、材料交接和启用的改稿提示，避免约束在另一层被加回来。未归档矩阵即使未开周期任务也在范围内；归档任务不作本地修改或生成验证。保留数据接口与实际业务所需格式，不把技术格式扩成内容模板。
