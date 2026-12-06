# 新一代内容生产链路（资讯合集 + 深度研究）生产落地架构与审查记录（2026-11-26）

> **当前状态**：`生产入口已验证（双轨灰度两条线均已通过真实生产入口跑通完整带品牌 MP4，旧排期零改动）`。
> 关联实验文档：
> - 深度研究报告（v1.1，6/6 跨领域）：[`insight-report-workflow-experiments-20261126.md`](insight-report-workflow-experiments-20261126.md)
> - 深度研究口播（W3 v1.1，6/6 跨领域）：[`insight-script-workflow-experiments-20261126.md`](insight-script-workflow-experiments-20261126.md)
> - 资讯合集（N0→N1→N2 + 48h 避重 + 自动切章 + 3 支真机 MP4）：[`news-script-workflow-experiments-20261126.md`](news-script-workflow-experiments-20261126.md)

---

## 一、定型后的产品形态与统一漏斗

经实测与讨论，新链路收敛为**两条定位清晰、互不冲突的产品线**（不再维护高频单条快讯拆条）：

1. **资讯合集（标签：`资讯速览`）**：看面。从短窗口或周窗口候选池中做主编级减法、分组与串联，3–4.5 分钟讲清本领域真正发生了哪几条主线（冷清窗口自然缩短或直接跳过不出片，绝不注水）。
2. **深度研究（标签：`深度研究`，原“洞见”改名，单条）**：看点。挑出最硬的一个反常识问题，走无工具预算的一手深挖 + 洁净审稿 + 作者复核与单位验算，7–10 分钟把账算透。

```text
主题配置 + 近期已报清单 (core/events.py reported_events)
  └─► Step 1 统一广度扫描（news_scan_v1：原页校验日期 + 避重与【续集】识别）
        ├─► 候选资讯卡（主报告） ──► 资讯合集（decoupled_v1 · news_digest + 自动切章）──► AutoVideo (~3–4m)
        └─► 深度研究选题简报（旁路 JSON）
              └─► 按低频排期/手动触发 ──► Step 2–4 深度研究（deep_research_v1）
                    └─► 深度研究口播（decoupled_v1 · deep_research + 自动切章）──► AutoVideo (~7–10m)
```

> **超级大事件兜底**：全网级大事件在资讯合集里可作绝对头条给足篇幅；真正有料可拆的直接进「深度研究」单条（全自动 ~1 小时可成片），无需为低频特例维持脆弱的日常快讯拆条系统。

---

## 二、核心口播语感定版（N2 / W3 融合原则）

全套口播统一采用 **4 步上下文解耦引擎（`decoupled_v1`）**，仅用软原则、不设硬字数/硬条数/硬数字配额：

1. **Stage 1 主编初稿（Draft）**：仅看素材（候选卡池或深度报告）。
2. **Stage 2 盲听声音编辑（Clean-Context Listener Review）**：**仅看初稿，不看原始素材**。
3. **Stage 3 脱敏口播改写（Decoupled Spoken Rewrite）**：**仅看初稿 + 审稿意见，不看原始素材**（彻底切断回填冲动）。
4. **Stage 4 外科手术事实守门（Surgical Fact-Guard）**：看原始素材 + 改写稿，最小修正事实/数字/口径，禁止回填已删条目。
5. **Stage 5 自动清洗与逐字不变切章（Auto-Chapterize）**：确定性剥离 `标题：` / `口播正文：` / `**` / `《》` 标签，生成观众向章节标题与段落区间 `[start, end)`，Python 硬校验 `concat(chapters) == clean_paragraphs`（`verbatim_ok: true`）。

**经真实观看成片后补齐的 `N2` 讲述感软原则（同步用于资讯合集与深度研究）**：
- **“消化完信息来聊天”，绝不“拿着报告念简报”**：消灭观众看不到的悬空指代（如“但报告点名…”“文档说…”），交代自然主语。
- **消灭编辑批注与法务免责腔**：不在稿中硬插“这条消息保留新闻口径”“这是单区域统计”“补一句这是预印本”；Stage 4 事实守门在补分寸时也必须用自然口语融进原句。
- **去掉 PPT 报幕式转场**：少用“先看X / 再看Y / 政策端 / 硬件端 / 应用端”，顺着因果、反差或时间线自然带到下一件事。
- **保留账号人设（`config/persona.yaml`）**：自然融入固定讲述者身份（`洛洛`：钩子后自然问候/介绍，结尾自然道别），且审稿与改写阶段保留人设问候不误删。

---

## 三、旧逻辑 vs 新逻辑：精确保留与替换边界

核心迁移策略：**旧逻辑原封不动，新逻辑独立 opt-in 并行上线灰度；等新逻辑在真实业务入口稳定跑通后，再逐个切换流量并下线旧逻辑。**

| 层级 | 涉及模块与配置 | 处理方式 | 关键原因 |
|---|---|---|---|
| **品牌与视觉包装** | `web/routes/video_brands.py`（Logo/品牌音/active brand）、`core/video/packaging.py`（`intro`/`outro`/`badge`/`label`/`accent`/`sound`）、`web/services/video_render.py`（`brand`/`packaging`/`voice_id`/`video_speed`/`video_form`/`source_card` 继承链） | **100% 原样保留复用** | 与内容生成内核完全解耦；新栏目仅配置 `packaging.label` 为 `资讯速览` / `深度研究`。 |
| **账号人设** | `config/persona.yaml`（`洛洛`）、`core/video/persona.py` | **保留并接入新口播内核** | 隔离实验未接人设，生产 `decoupled_v1` 必须读取 `persona.load()`。 |
| **调度、存储、UI 与发布基建** | `schedules.db`、`LockManager`、预算/矩阵上限、`core/events.py`、报告索引与检索、文稿五步 UI、`video.db`、`offline_mounts()`、AutoVideo 幂等提交与断点续传、封面生成（`bilibili_covers` / `douyin_cover`）、多平台自动投稿与数据回流（`bilibili` / `douyin` / `core/social/*` / `telemetry`） | **100% 原样保留复用** | 新引擎产出标准 Markdown 报告与 `WrittenScript(title, sections)`，全套上下游自动接管。 |
| **非资讯/非深度栏目** | `chatgpt_acquisition/t01–t09`（教程/实测/对比/排障）、`economy/science_illustrated`（图解知识）及现有 22 条活跃排期 | **100% 维持旧逻辑不动** | 本轮未验证教程/排障/图解知识题材，禁止连带改动。 |
| **核心内容引擎（研究 + 口播）** | 研究：`core/opencode_pipeline.py`（旧 `opencode_topic_v1`）<br>写稿：`core/video/manuscript_workflow.py` + `polish.py` + `narration_stance.py` | **双轨 opt-in 并行，稳后按线替换** | • Job YAML 显式声明 `research_mode: news_scan_v1` 或 `deep_research_v1` 才走新研究引擎。<br>• Recipe YAML 显式声明 `writer: decoupled_v1`（+ 模式 `news_digest` / `deep_research`）才走新口播引擎，并旁路旧 `polish` 二次改写。 |
| **未来下线瘦身清单** | `joint_planning.yaml`、`flash_each.yaml`、`heat.py`、`angles.py`、旧快讯/深度 `JOB_PROMPTS`、`audience_strategy` / `question_material`（资讯/深度线） | **暂不动；新线稳跑后再下线** | 等新线在生产入口替代旧快讯与旧深度线后统一退役，一行 YAML 可随时回滚。 |

---

## 四、代码级审查抓出的 6 个衔接风险与落地对策

开工前逐文件核查了 `core/engine.py`、`core/video/credibility.py`、`core/video/narration_stance.py`、`core/system_schema.py`、`core/video/columns.py`、`web/services/video_executor.py`、`web/services/video_autopilot.py`、`web/services/video_render.py`，锁定以下 6 个必须显式处理的衔接缝：

| # | 衔接风险 | 代码位置 | 落地对策 |
|---|---|---|---|
| 1 | **自动定稿闸门 `credibility` 误标 `unaudited` 卡死在 `HELD`** | `core/video/credibility.py#L58-L63` | `decoupled_v1` 落库 `meta.checks` 显式写入 `mode: "on_request"` 及 Stage 4 事实守门回执（`verdict` / `notes` / `delta`），不触发旧审计误拦。 |
| 2 | **`narration_stance.auto_approval_hold` 仍会对新稿跑 `spoken_defects` 正则** | `web/services/video_executor.py#L346-L348`、`core/video/narration_stance.py#L403-L412` | 编写单测用 `N2` / `W3` 真实终稿过一遍 `spoken_defects()`；保留合理底线，避免自然口语被误拦。 |
| 3 | **配置严格白名单 + `research_mode` 同名不同义** | `core/system_schema.py#L114`、`core/video/columns.py#L21-L24` | • Job YAML 侧扩展 `news_scan_v1` / `deep_research_v1`（并按模式隔离 `1200s` 超时与重试配置，补进 `system_schema.py`）。<br>• Recipe YAML 侧在 `columns.WRITERS` 新增 `decoupled_v1`（不碰 Recipe 的 `research_mode: job|none` 语义）。 |
| 4 | **冷清日 `NO_MATERIAL_UPDATES` 若照旧落 `.md` 会被 `auto.py` 误拍垃圾片** | `core/engine.py#L545` | `news_scan_v1` 返回 `NO_MATERIAL_UPDATES` 时，在 `engine.py` 走干净的 `skipped (no_material_updates)` 分支：记录回执与日志，**不落 `.md` 报告、不触发视频批次**。 |
| 5 | **排除区旧闻 URL 会污染片尾来源卡 `source_card` 与跨日事件库 `events.py`** | `core/engine.py#L576`、`web/services/video_render.py#L167` | 排除表、审稿意见、修补记录与深度选题推荐均落同目录旁路 JSON 回执（`*.scan-receipt.json` / `*.research-receipt.json`）；最终 `.md` 报告仅保留**本期真实采纳的一手来源链接**。 |
| 6 | **单机渲染队列无优先级（长深度研究堵死日常合集）** | `web/services/video_autopilot.py#L49`（`MAX_RENDERS = 1` FIFO） | **不改 AutoVideo 代码**；仅在 `video_autopilot.py` 选择下一条待提交渲染的 `APPROVED` 条目时增加轻量排序：资讯合集（短、高时效）优先于深度研究（长、后台慢炖）。 |

---

## 五、分步实施与生产入口验收计划（待启动）

1. **阶段 A：新研究内核（双轨 opt-in）**
   - 新增独立模块 `core/research_v2.py`（封装 `news_scan_v1` 与 `deep_research_v1`：Step 1 避重/续集扫描、Step 2 无预算深挖 1200s + 1 次重试、Step 3 洁净审稿、Step 4 作者独立复核与 Python 单位验算、旁路 JSON 回执、`NO_MATERIAL_UPDATES` 处理）。
   - 在 `core/engine.py` 增加 opt-in 分发、`core/system_schema.py` 注册新超时/模式白名单，补齐离线单元测试。
2. **阶段 B：新口播内核（双轨 opt-in）**
   - 新增独立模块 `core/video/decoupled_writer.py`（封装 `decoupled_v1`：4 步上下文解耦 + `N2` 去读报告腔 + `persona.load()` 人设融合 + 自动清洗与逐字不变切章），支持 `news_digest` / `deep_research` 两套模板。
   - 在 `core/video/columns.py` / `web/services/video_workflow.py` 接入 `writer: decoupled_v1`（旁路旧 `polish`，写入兼容 `WrittenScript` 与 `meta.checks`），并在 `video_autopilot.py` 加资讯优先渲染排序，补齐单元测试。
3. **阶段 C：灰度配置与生产入口端到端验收**
   - 新增 2 套独立灰度 Job + Recipe + Production 配置（`auto_upload: false`，不动任何现网旧排期），通过 `bash scripts/check.sh` 与 `restart_service.sh` 加载。
   - 从**真实生产入口（Web/CLI + Autopilot + 本机 AutoVideo 服务）**各跑通 1 支未参与调试的真实选题「资讯合集」和「深度研究」，检查整片 MP4、品牌/人设/片尾来源卡、`qa.json` 与运行日志，验收通过后再标记 `生产入口已验证`，随后按节奏逐个切流量并下线旧逻辑。


---

## 六、生产入口端到端验收记录（2026-11-27 凌晨）

通过真实生产入口（`run.py` + 线上 Research 服务 `8766/8775` + Autopilot 自动定稿 + 本机 AutoVideo `8011`，均已排除 B站/抖音自动投稿）完成了双线端到端验收，并在首轮试跑中当场拦截并修复了 3 个生产边界问题（`# / ##` 标题兼容、禁写 `scratchpad/`、`video_workflow.py` 中 `column.writer != "decoupled_v1"` 旁路旧 `story_pool` 截断）：

| 产线 | 灰度配置 | 成品报告 | 线上成片 MP4 | 规格与 QA | 抽帧实看 |
|---|---|---|---|---|---|
| **资讯合集（多条）** | `v2_gray/ai_news_digest_v2` → `v2_ai_news_digest`（`news_digest_v2`） | `output/v2_gray/2026-11-27_ai_news_digest_v2.md`（19/19 引用 100%） | `state/video_renders/d6f389c3e5a34744bdd45c3364929545/video.mp4` | `6 分 47 秒` / `23.14 MB` / 4 自动切章 / 人设 `洛洛` / `qa` + `brand-qa`（LINTHESIS）+ `package-qa` 全 `PASS` | `news_t_20s / 180s / 390s` 流程图、对比卡、品牌角标与字幕清晰同步 |
| **深度研究（单条）** | `v2_gray/ai_deep_research_v2` → `v2_ai_deep_research`（`deep_research_v2`） | `output/v2_gray/2026-11-27_ai_deep_research_v2.md`（25/25 引用 100%，4 步 `PATCH` 修完） | `state/video_renders/fe946d7412e84cbf9b2cc8e815b9420c/video.mp4` | `6 分 10 秒` / `21.05 MB` / 5 自动切章 / 人设 `洛洛` / `qa` + `brand-qa`（LINTHESIS）+ `package-qa` 全 `PASS` | `deep_t_20s / 175s / 355s` 对比卡、三时间点传导图、品牌角标与字幕清晰同步 |

**验收结论**：两条新链路在真实生产入口下从搜索/研究、口播（含 `N2` 去读报告腔 + 人设「洛洛」+ 自动逐字切章）、自动定稿、AutoVideo 品牌包装成片到自动投稿排除全部无人值守跑通；现网所有旧排期、教程/图解栏目与品牌体系零受影响。

## 8. 两天灰度观察排期（2026-11-27 02:22 已上线）

保持当前 `decoupled_v1` 提示词与成片节奏不变，已通过托管调度器（`state/schedules.db`，`Asia/Shanghai`，`missed_policy=skip`，`max_retries=1`）挂入两条灰度排期，避开现有早晚高峰（07:20–08:50、10:30、18:30–20:00）：

| Job | 托管计划 ID | Cron | 未来两天触发时间 | 自动出片 | 自动发布 |
| --- | --- | --- | --- | --- | --- |
| `v2_gray/ai_news_digest_v2` | `314afdf243be49e4b470f694ca118d26` | `0 13 * * *` | 11-27 13:00、11-28 13:00 | 是（`auto: 1`，含 LINTHESIS 品牌包装） | **否**（B站/抖音 `excluded_jobs` 已命中，其它平台无自动投稿循环） |
| `v2_gray/ai_deep_research_v2` | `27ca1d919c2e40b599eb2ebfcd954030` | `30 13 * * *` | 11-27 13:30、11-28 13:30 | 是（`auto: 1`，含 LINTHESIS 品牌包装） | **否**（同上） |

- 同时补齐 `core/schedule_runner.py` 对 `news_scan_v1`/`deep_research_v1` 返回 `skipped`（静默日 `NO_MATERIAL_UPDATES` 或三审 `DROP`）的状态识别，避免误判失败触发无意义重试。
- **2026-11-27 11:42 去硬约束更新**：
  1. 去掉 `deep_research_v1` 每次只取 Top-1 的硬截断，改为消费当天上游扫描出的**全部**未研究深度候选（每题完全隔离跑 4 步深挖+审稿+修补，同日多份报告自动落成 `_1.md` / `_2.md` 并分别触发独立出片，仅认当天新鲜候选不隔夜硬顺延）。
  2. 去掉 `NEWS_SCAN_PROMPT`、`DEEP_DIVE_PROMPT`、`auto_chapterize` 和 `news_digest_v2.yaml` 描述中的数量/句数/分钟/章节数硬区间（`1–3 个`、`7–10 分钟`、`2–4 句`、`2–6 章`、`3–4 分钟` 等）。
  3. 放宽 `research_v2` 读取跨日避重记录的 `limit` 到 `100`（不再受全局 `limit=15` 硬截断）。
  4. 深度研究排期提前到 `13:30`（紧随 `13:00` 扫描之后，缩短当天时效延迟）；修正 `config/matrices/v2_gray.yaml` 的 `content.role` 为 `domain`。
