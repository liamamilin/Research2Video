# 洞见报告 Workflow 实验进展与规格定型（v1.1）

> **日期**：2026-11-26  
> **当前阶段定性**：**表达/研究实验（未改动任何生产代码；生产入口与下游文稿转换尚未端到端验证）**  
> **结论摘要**：仅使用 `opencode-go/deepseek-v4.1-flash`，通过冻结的 4 段式通用流程（广度扫描 → 不限预算单点深挖 → 独立回一手源审查 → 作者核实补挖），在 **4 类证据结构完全不同的领域**（安全治理、软件工程迁移、商业 IPO 财报、生物医药临床试验）上全部稳定产出高质量研究报告（4/4，其中 2 个非编程领域为全自动无人值守运行）。

---

## 一、背景与核心原则

本次实验针对的核心问题是：**现有生产链路中加了大量 prompt 形式约束，但视频内容实质增量不足。** 经代码与线上产物审计，根因不在模型弱，而在源头调研与文稿架构：

- 现有 [opencode_pipeline.py](../core/opencode_pipeline.py) 的 `PER_TOPIC_GATHER_PROMPT` 对所有筛选条目平权跑单轮固定 4 节百科模板（且 [opencode_models.py](../core/opencode_models.py) 默认先探免费 `beam-free`），产出平铺大报告，且上游报告阶段缺少独立的实质审查与补挖闭环。
- 下游 [manuscript_workflow.py](../core/video/manuscript_workflow.py) 在 `PANORAMIC_PLAN`（「不遗漏核心小节」）与大量负向防错规则下，只能把平铺报告改写成合规八股文。

本轮实验确立并坚持了 5 条原则：

1. **选题类别与质量正交**：任何领域都可以做高质量洞见，限制数量只是为了集中资源做深，而不是把选题当质量差的借口。
2. **资讯与洞见是同一条漏斗的上下游**：由主题出发做一次广度扫描，产出结构化「资讯候选池」（直接供资讯线复用），再从中挑出最值得深挖的单点立项进入洞见深挖。
3. **模型结论**：`opencode-go/deepseek-v4.1-flash` 已经足够，不靠换贵模型，靠 workflow 结构设计提升上限。
4. **质量优先**：耗时、token、工具调用次数、字数等约束不得以牺牲报告质量为代价。
5. **区分「稳定」与「完美」**：目标是**高概率产出质量有保障（主线硬、一手证据扎实、无致命硬伤）的报告**，而不是靠多轮循环追求 100% 完美。

---

## 二、渐进式单变量实验总表

固定条件：模型统一为 `opencode-go/deepseek-v4.1-flash`，不改项目代码；原始产物、prompt 与工具轨迹全部存于外接盘试验目录 [`state/validation/opencode-workflow-exp/`](../state/validation/opencode-workflow-exp/EXPERIMENT_LOG.md)。

### 2.1 阶段一 & 阶段二：拆解流程与验证单变量（AI 编程与 Agent 生态）

| 实验 | 变化变量 | 耗时 | 工具调用 | 总 Token（含缓存读） | 结果与关键发现 |
|---|---|---:|---:|---:|---|
| **E0** 单次交互基线 | 5 句话极简 prompt，自选主题自挖 | 334s | 45 | 1.74M | 1.48 万字周度大综述；远强于现有线上报告，但把 3 个独立猛料硬揉一锅，贴近 360s 超时线，个别数字仅来自搜索摘要未读原文 |
| **E1-A Step1 v1** | 拆出广度扫描，无预算，自设超时 240s | 240s 超时 | 24 | 0.69M | **失败（0 字）**：被自设 240s 超时中断（`ECONNRESET`） |
| **E1-A Step1 v2** | 广度扫描，硬限 6–8 次 search | 120s | 10 | 0.09M | 10 张资讯卡 + 3 个推荐；暴露**两处短板**：6/10 张全是 GitHub Copilot（信源偏科），且把 4 月旧案误当 11 月新事件 |
| **E1-A Step2 v1** | 单点深挖（Comment and Control），无预算，自设超时 300s | 300s 超时 | 36 | 1.30M | **失败（0 字）**：已查到 `main` 源码、NVD API、Google GHSA、CNA PDF，但在自设 300s 超时处被中断 |
| **E1-A Step2 v2** | 单点深挖，硬限 12–16 次工具 | 161s | 5（批量 `execute`） | 0.17M | 1.17 万字；**证伪了硬预算**：为省步数漏掉 Google GHSA 与 `main` 源码现状，多处断言过头 |
| **E1-C** | Step2 同 v1 prompt，**取消工具预算，超时放宽到 900s** | 224s | 24 | 0.86M | 8.8k 字；读了 `main` 源码、GHSA、CNA Rules PDF，推翻 v2「规则装不下提示注入」的说法 |
| **E2** | 干净上下文独立审查 Step2 v2 | 356s | 22 | 0.33M | **PATCH**：抓出漏掉 CCS 2026 论文（4,714 workflows）、Google GHSA 反证、「CVE 体系拒绝」无申请证据 |
| **E2b** | 干净上下文独立审查 E1-C | 341s | 28 | 1.12M | **PATCH**：抓出 CamoLeak 与 `CVE-2025-59145` 张冠李戴、「开个 PR 就够」缺 fork 无 secret 前提、「三家无公告」说死 |
| **E3** | 作者核实 E2b 意见 + 补挖重写 | 301s | 40 | 2.12M | 2.2 万字；改写核心判断，新挖出 Anthropic 成为 CNA、PoC 系属主自测，并**反纠审查员** 1 处数字误读 |
| **E4 Step1 v3** | 改写 Step1：多切面覆盖 + 日期读原页 + 隔离旧闻 + 3 个不同结构题，无预算（900s） | 497s | 56 | 5.40M | 1.41 万字；13 张多厂商卡 + 明确缺口表 + 12 条旧闻隔离表 + 3 个不同结构深挖题，**彻底治好偏科与旧闻漂移** |
| **E5 Step2** | 换结构不同题（Anthropic Messages API 迁 Rust），无预算（900s） | 263s | 8 | 0.15M | 1.23 万字初稿；主动校准 3 个统计口径，但单源依赖较重 |
| **E5 Review** | 干净上下文独立审查 E5 初稿 | 214s | 12 | 0.33M | **PATCH**：抓出 10/27 Latent Space 播客早期披露（40–50% CPU）、98/24 因果跳跃、二手媒体稻草人、成本账与 Bun 过度推论 |
| **E5 Patch** | 作者核实审查意见 + 补挖重写 | 281s | 13 | 0.47M | 2.35 万字（正文 1.84 万字 + 修订说明）；拆开两条因果链，并**反纠审查员**两处推断 |
| **E6 Review R2** | 去掉修订说明，对 E5 最终版做**第 2 轮复审** | 637s | 12（39.7k reasoning） | 0.37M | **PATCH**：主体 11/12 事实全绿，抓出第 1 轮补挖新引入的 1 处 P1 错（把播客发布日 Oct 27 当说话日，实际 6:00 写明录于 Opus 5.5 发布时即 9 月下旬），其余均为措辞收紧 |

### 2.2 阶段三：冻结通用 4 段模板，跨非编程领域全自动无人值守稳定性验证

使用同一套与领域无关的 4 段模板及自动脚本（零人工改 prompt、零人工接棒、单段超时 900s + 自动重试 1 次），并行跑 2 个完全非编程的新领域：

| 测试领域 | 自动选中 #1 选题 | Step 1 | Step 2 | Step 3 审查 | Step 4 补挖 | 总耗时 | 状态 |
|---|---|---|---|---|---|---:|---|
| **商业 / IPO 财报类** (`stab_biz_economy`) | Anthropic 85% 毛利率与 9,009 亿算力承诺 | 489s / 59 tools | 639s / 67 tools | 783s / 35 tools / **PATCH** | 735s / 76 tools / 24.5k 字 | 44.2 min | `COMPLETED_PATCHED`（全一次通过） |
| **前沿科学 / 生物医药类** (`stab_science_hardtech`) | FDA 批准乳腺癌新药 Wilserdly（30% 相对 vs 2.8pp 绝对） | 689s / 82 tools | 604s / 34 tools | 第 1 次 900s 超时 → **自动重试** 645s / 65 tools / **PATCH** | 515s / 49 tools / 19.2k 字 | 56.0 min（含重试） | `COMPLETED_PATCHED`（自动恢复通过） |

---

## 三、未成功尝试与核心取舍依据

1. **放弃「工具次数硬预算」，改为「不限工具次数 + 放宽超时 + 1 次重试」**
   - 早期把 Step 1 v1 / Step 2 v1 超时归因于「没设工具预算」，实测 E1-C 推翻了该结论：限步版 v2 漏掉了 Google GHSA 与 `main` 源码，而取消预算、放宽超时到 900s 后 E1-C 224 秒就跑出更扎实的报告。
   - 生物医药题 `step3_review` 第 1 次在 900s 超时、自动重试 645s 成功，证明生产规格应设单段超时 **`1200s` + 自动重试 1 次**。
2. **保留「Step 1 多角度覆盖 + 日期读原页 + 隔离旧闻」**
   - Step 1 v2 仅靠少量搜索抓单一 changelog，导致 60% 候选卡被 GitHub Copilot 垄断，并把 4 月旧案误标为 11 月新事件；Step 1 v3 与跨领域两轮测试均未再出现偏科或旧闻混入。
3. **采用「1 轮审查 + 1 轮作者核实补挖」，常规不跑第 2 轮复审**
   - 第 1 轮审查在全部 4 个跨领域题上都抓出了会直接翻车的硬伤（CamoLeak CVE 张冠李戴、98/24 因果跳跃、SEC 财报 10 倍净亏损错误与现金流双扣、欧洲监管要求更成熟 OS 导致罗氏推迟申报）。
   - 第 2 轮复审（E6）耗时高达 637 秒，主要收益已收敛到措辞收紧；其唯一抓出的大坑（补挖引入播客时混淆发布日与录制日）可以直接写进 Step 4 的防坑自查条目，性价比远高于常规跑第 2 轮。
4. **必须保留「作者独立核实、不盲从审查员」机制**
   - 4 次补挖里有 3 次作者凭一手源反纠了审查员的错误：
     - 安全题：修正审查员对 13 起属主账号 / 11 起同一账号 bait 的混写；
     - Rust 题：指出播客转录稿无说话人标签、未说明「服务整体」口径；
     - 财报题：全文检索 `4,812` 仅 1 处命中，证伪审查员称「MD&A p.151 也印了功能表」，并发现审查员给的替代 FCF 公式同样双扣算力；
     - 医药题：修正审查员把 Medscape 间接引语误判为逐字原话。
5. **v1.1 针对实测残余瑕疵补上的 1 条硬纪律：中英文量级换算必须 Python 验算**
   - 财报题全流程质量极高，但 Step 2（`104 亿` vs 实际 `1,040 亿`，被审查抓出）与 Step 4 表格第 246 行（`$251.4B` 写成 `期初 251 亿`，正文为 `1,466 + 1,048 = 2,514 亿`）都出现了同一种 `billion → 亿美元` 掉 0 错误。
   - 对策：不新增阶段，在 Step 2 与 Step 4 模板加入硬要求——凡涉及 `million / billion / trillion` 换算为中文 `万 / 亿 / 万亿` 或表格余额/合计运算，**必须用 Python 脚本验算并核对单位（`1 billion = 10 亿`）**。

---

## 四、独立一手源抽查记录

为防止「模型自说自话」，每轮均由 Agent 独立直连原始页面/API 抽查核心数字与引文：

| 选题 | 抽查的一手源 | 抽查结果 |
|---|---|---|
| 安全治理 | CVE 官方 `CNAsList.json`、`0dd/Claude-review-poc` PR #68、`run-gemini-cli` `gemini-dispatch.yml`、arXiv `2611.28763` | Anthropic `CNA-2026-0052`（scope 含 Claude Code）、PoC `GITHUB_TRIGGERING_ACTOR=0dd` 同仓分支、`fork == false` 与 `OWNER/MEMBER/COLLABORATOR` 门槛、arXiv 摘要数字 —— **全部属实** |
| 软件工程迁移 | `anthropic.com/research/migrating-api-to-rust`、`latent.space/p/opus55` | `partly from cases`、`six misleading days`、`CPU is one region`、`Replies were compared separately`、`output check`、`The migration covered both the input and output paths`、播客 `6:00` 录于 Opus 5.5 发布时、`57:45` 输出检查原话、`40 to 50 percent` / `Ballpark` —— **全部属实** |
| 商业 / IPO 财报 | SEC EDGAR `424B4`（`14,400,541 bytes`，accession `0001628280-26-074944`） | 营收 `33,242M`、算力 `18,808M`、销货成本 `4,812M`（全文确仅 1 次）、净亏损 `104,039M`、总承诺 `900.9B`、前五客户 `25%`、`gross margin` 0 命中 —— **全部属实**（另肉眼检出表格第 246 行 `251 亿` 掉 0） |
| 生物医药临床 | FDA 2026-11-23 官方批准稿、ClinicalTrials.gov v2 API (`NCT04961996`) | `4,170` 例、`masking: NONE`、`primaryCompletion: 2025-08-08 (ACTUAL)`、`92.4% vs 89.6%`、`28 more patients out of every 1,000`、`30%`、`140 vs 196` —— **全部属实** |

---

## 五、定型规格：洞见报告 Workflow v1.1

```
[主题 + 7 天时间窗]
        │
        ▼  Step 1：广度扫描与选题（不限预算，timeout=1200s，失败重试 1 次）
[8~14 张资讯候选卡 + 旧闻隔离表 + 3 个不同证据结构的单点深挖任务书]
        ├──► 资讯线直接消费候选卡
        │
        ▼  自动提取推荐优先级 #1 任务书（或按需并行取 Top 1~3）
        ▼  Step 2：单点深挖（不限预算，timeout=1200s，失败重试 1 次）
[单点研究初稿（含一手核验纪律 + 证据等级标签 + Python 数值/量级验算）]
        │
        ▼  Step 3：干净上下文独立审查（不限预算，timeout=1200s，失败重试 1 次）
        ├── PASS ──► 直接输出为最终研究报告
        ├── DROP ──► 放弃该题（保留原因日志，不勉强出片）
        └── PATCH ─► Step 4：作者回原页核实补挖重写（不盲从 + 新信源日期自查 + Python 量级验算，1 轮收口）
                        │
                        ▼
               [最终研究报告（含修订说明与一手资料清单）]
```

### 各阶段核心契约（v1.1 冻结要点）

- **执行模型**：全部 4 阶段均使用 `opencode-go/deepseek-v4.1-flash`（绕过免费 `beam-free` 探测）；允许 OpenCode 自由使用 `websearch`、`webfetch`、`shell` / `execute`（用于解析大型 SEC PDF/HTML、调公开 API、跑 Python 验算）。
- **Step 1（广度扫描）契约**：
  - 覆盖多切面（头部动作、数据/财报/论文、争议/反面事件、商业/政策/协议），缺口明说不硬凑；
  - 发生日期必须读原页，严格区分事件日与报道/发布日，窗口外旧事单列「旧闻/背景」；
  - 推荐 3 个**证据结构不同**的单点题，每题含「可挖性检查（至少 2 个已确认可读的一手源）」+「一句话核心张力」+「3 个硬问题（至少 1 个反例/成本/边界）」。
- **Step 2（单点深挖）契约**：
  - 严格只啃优先级 #1 单题，主线单一，不写成多事件综述；
  - 关键数字、原话、日期必须来自本轮亲读页面/API/代码，抓不到明说不采用；
  - 统一证据等级标签：`[一手直读]`、`[一手直读·单一自述]`、`[转引]`、`[推断]`、`[无法核实]`；
  - **v1.1 新增数值纪律**：涉及 `million / billion / trillion` 换算为中文 `万 / 亿 / 万亿` 或表格加减/余额计算时，必须用 Python 验算并核对单位（`1 billion = 10 亿`）；
  - 输出固定章节：`一句话核心判断`、`一句话主问题`、`时间线与口径校准`、`完整拆解`、`刻意不展开的清单`、`已亲读的一手资料清单`。
- **Step 3（独立审查）契约**：
  - 独立干净上下文，只输入 Step 2 报告全文，不看调研过程；
  - 只审 5 项实质内容：8–12 条核心事实回一手源核对表、时间口径（区分发生/录制/发布日与更早披露）、推理与证据咬合、遗漏事实与反面证据、选题新增量；
  - 首行输出 `## 总判定：PASS / PATCH / DROP`，判 `PATCH` 时最多给 3 条具体补挖指令，并附本轮实际打开的一手页面列表。
- **Step 4（核实补挖）契约**：
  - 仅在 `PATCH` 时运行 1 轮即收口；
  - 逐条回一手源独立复核审查员 P0/P1 意见，可采纳、部分采纳或驳回，并在文末「修订说明」记账；
  - **防坑自查**：新引入的任何播客、采访、公告或报道必须核对真实发生/录制日，防止把页面发布日当事件日；同样执行 Python 单位/量级验算；
  - 有新证据改变结论时直接改结论，不硬保原标题。

---

## 六、外接盘实验资产索引

全部隔离实验脚本、原始输出、工具调用轨迹与日志均保留在：

- 试验总日志：[`state/validation/opencode-workflow-exp/EXPERIMENT_LOG.md`](../state/validation/opencode-workflow-exp/EXPERIMENT_LOG.md)
- 安全治理类终稿：[`e3_patched_final_output.md`](../state/validation/opencode-workflow-exp/e3_patched_final_output.md)
- 软件工程迁移类终稿：[`e5_patched_final_output.md`](../state/validation/opencode-workflow-exp/e5_patched_final_output.md)（及第 2 轮复审 [`e6_review_round2_output.md`](../state/validation/opencode-workflow-exp/e6_review_round2_output.md)）
- 商业/IPO 财报全自动测试：[`stab_biz_economy/final_report.md`](../state/validation/opencode-workflow-exp/stab_biz_economy/final_report.md)（[`pipeline_summary.json`](../state/validation/opencode-workflow-exp/stab_biz_economy/pipeline_summary.json)）
- 生物医药/临床试验全自动测试：[`stab_science_hardtech/final_report.md`](../state/validation/opencode-workflow-exp/stab_science_hardtech/final_report.md)（[`pipeline_summary.json`](../state/validation/opencode-workflow-exp/stab_science_hardtech/pipeline_summary.json)）

---

## 七、已知局限与下一阶段计划

### 当前尚未验证/尚未接入的部分
1. **未接入生产代码与调度**：跨天选题去重、与现有 `jobs/` / `theme_workbench` 的接口对接、并发与成本监控尚未实现。
2. **报告体量偏大（1.8 万–2.5 万字）**：非常适合作为权威研究底稿，但不能直接照搬念成 4–6 分钟口播视频。

### 下一步路线（继续按单变量实验推进）
1. **实验阶段 B：报告 → 视频文稿（已完成 6 领域验证，详见 [`insight-script-workflow-experiments-20261126.md`](./insight-script-workflow-experiments-20261126.md)）**
   - 已完成 W0 → W3 渐进实验与 3 个盲测新题（含 2 条「报告 v1.1 → 文稿 W3」全自动 7 段端到端验证），定型为 4 段式解耦口播文稿 Workflow v1.1。
2. **整链接入生产 + AutoVideo 真成片验收**：待确定是否直接接入仓库代码并试跑 AutoVideo 渲染成片验收（含队列优先级与跨天去重）。
