# otter RAG 生产级重构与双基准评测报告

更新日期：2026-12-25 · 覆盖范围：公开中文基准 `C-MTEB/CmedqaRetrieval`（60 查） + 私有 Personal Agent 知识库（58 篇多格式文档 / 50 题 SHA-256 冻结：`20 Dev + 30 Blind Holdout`）。

---

## 一、核心工程改动（`otter/rag.py` + `otter/memory.py`）

保留单 SQLite 嵌入式架构、零外部服务、优雅降级与依赖注入优势，重点修复 4 类根因问题：

1. **零依赖中文词法救活**：将原空白切词（中文整句精确短语失明）重构为“英文/编号/IP/路径整词拆分 + 中文去虚词 2/3-gram + FTS5 引号转义 + 短词命中计数排序”。
2. **结构感知分片**：补全中文标点断句正则；Markdown 按标题层级切分并在块头注入路径与章节标题链；CSV/TSV 逐片保留首行表头；块间启用真实滑动 `overlap=60`；工具返回截断放宽至 `800` 字。
3. **索引生命周期与健壮性加固**：`meta` 同时持久化 `dim + embed_model + schema_ver`（同维换模型自动重建防混表）；`stale(require_vec=True)` 双检 `rag_vec` 消除降级半入库死锁；`prune()` 同步清理已删除/改短文件僵尸分片；消除每次查询多余的远程 `probe` 请求；忽略构建目录替代硬编码 `[:60]` 截断；先 `resolve()` 根路径防止软链接崩溃；降级路径补充 `logger.warning` 可观测告警。
4. **指令型 Embedding 与加权融合**：`EmbeddingClient` 拆分 `embed_documents` / `embed_queries`（自动适配 `qwen3-embedding` 等指令型模型前缀）并增加批级指数退避重试；`rrf_fuse` 支持加权融合（原查询 1.0，改写变体 0.5）；`memory.py` 修复 `recall_query` 无分隔符粘连与 FTS5 引号转义。

单测与探针验证：`tests/test_rag.py` + `tests/test_kb.py` **32 passed**；5 项工程健壮性红线探针由 **`0/5 BLOCKED` → `5/5 APPROVED`**（产物见 `evals/personal_rag/experiments/probes_before.json` 与 `probes_after.json`）。

---

## 二、公开基准：`C-MTEB/CmedqaRetrieval`（60 查，纯检索确定性 `qrels`）

历史基线已归档至 `tests/eval_data/cmedqa/before_archive/`，全部同口径复测：

| 版本 | 模型 | Recall@5 | MRR | 零命中数 | 相对旧版增益 |
|---|---|---:|---:|---:|---|
| Before 纯词法 | 无 | 3.06% | 4.17% | 57 / 60 | 基线 |
| **After 纯词法（V1）** | 无 | **44.61%** | **48.17%** | **26 / 60** | **+41.55 pp** |
| Before 混合（旧管线） | `bge-m3` | 52.94% | 58.06% | 18 / 60 | 基线（10-28 首轮 47.0%） |
| **V1 混合（仅重构管线）** | `bge-m3` | **63.89%** | **62.94%** | **13 / 60** | **+10.95 pp** |
| **V2 混合（重构 + 选型）** | **`qwen3-embedding:0.6b`** | **68.53%** | **64.33%** | **11 / 60** | **+15.59 pp**（vs V1 +4.64 pp） |

---

## 三、私有基准：Personal Agent 知识库（58 篇文档 / 63k 字 / 50 题冻结）

- 冻结清单：`evals/personal_rag/FREEZE_MANIFEST.md`（SHA-256 锁定，5 类 × 10 题：`zh_colloquial`、`long_doc_section`、`exact_code_version`、`bilingual_code`、`structured_table`）。
- **防外网污染门禁**：闭卷裸考（`deepseek-flash`，无 RAG）`Dev 20` = **`0.0% (0/20)`**、`Holdout 30` = **`0.0% (0/30)`**，合计 **0/50（PASS）**。

### 3.1 Dev 20 调优与消融（全同口径）

| 实验组 | 配置 | Anchor Rec@5 | Anchor MRR | 端到端 QA | 稳态 P50 | 决策 |
|---|---|---:|---:|---:|---:|---|
| `closed_book` | 无 RAG 裸考 | — | — | 0.0% (0/20) | — | 门禁 PASS |
| `before_lexical` | 旧纯词法 | 30.0% | 19.6% | — | 6.3 ms | 基线 |
| `v1_lexical` | 新纯词法 | **90.0%** | **84.2%** | — | 9.2 ms | 保留（+60.0 pp） |
| `before_hybrid_bgem3` | 旧管线 + `bge-m3` | 85.0% | 65.6% | 85.0% (17/20) | 166.9 ms | 基线 |
| `v1_hybrid_bgem3` | 重构 + `bge-m3` | 90.0% | **86.3%** | 90.0% (18/20) | **75.1 ms** | 对比组 |
| **`v2_hybrid_qwen3`** | **重构 + `qwen3-embedding:0.6b`** | **90.0%** | 85.0% | **90.0% (18/20)** | 89.9 ms | **终版默认**（公开集胜 +4.64 pp） |
| `v2_qwen3_rewrite` | V2 + 加权 Query Rewrite | 90.0% | 78.8% (-6.2 pp) | 90.0% (18/20) | 2,671.5 ms (30×) | **关闭**（负收益+高时延） |
| `v2_qwen3_rerank` | V2 + 本地 CPU `bge-reranker-v2-m3` top-10 | *(前 8 题 8/8)* | *(均 1.00)* | — | ~39,000 ms (430×) | **关闭**（CPU 无 MPS 不可用，已中止） |

### 3.2 Blind Holdout 30 锁死盲测终考（12 轮运行已四方对账 `OK`）

| 指标（`Holdout 30`，未见题） | Before（旧版 + `bge-m3`） | After（V2 + `qwen3-embedding:0.6b`） | 变化 |
|---|---:|---:|---|
| 闭卷裸考防污染 | 0.0% (0/30) | — | PASS |
| 纯词法 `Anchor Recall@5` | 40.0% (12/30) | **90.0% (27/30)** | **+50.0 pp**（15↑ / 0↓, McNemar `p=6e-5`） |
| 纯词法 `Anchor MRR` | 30.3% | **81.8%** | **+51.5 pp** |
| 混合检索 `Anchor Recall@5` | 90.0% (27/30) | 90.0% (27/30) | 持平（2↑ / 2↓, `p=1.0`） |
| 混合检索 `Anchor MRR` | 73.6% | **76.5%** | **+2.9 pp** |
| 端到端 QA 准确率 | 83.3% (25/30) | **90.0% (27/30)** | **+6.7 pp**（4↑ / 2↓, `p=0.6875`） |
| `structured_table` QA（长 CSV） | 33.3% (2/6) | **100.0% (6/6)** | **+66.7 pp** |
| 稳态检索延迟 P50 / P95 | 167.7 ms / 179.6 ms | **92.2 ms / 108.8 ms** | **P50 -45.0% / P95 -39.4%** |
| 端到端 QA 总 Token | 37,855 | **30,266** | **-20.0%** |

### 3.3 Badcase 驱动进阶：单轮 V2 vs `otter` 真 Agentic RAG（`AgentLoop` 四工具协同）

基于 Dev 20 顽固 Badcase 解剖（[badcase_analysis.md](personal_rag/badcase_analysis.md)：`PKB-34` 跨语言纯英文 YAML、`PKB-48` 80 行长 CSV 状态过滤），直接复用生产 `otter.loop.AgentLoop`（挂载 `doc_search + grep + read_file + glob` 四件只读工具，零核心代码改动）完成端到端对比：

| 架构阶段（Holdout 30 盲测） | 端到端 QA | `bilingual_code` | `structured_table` | `zh_colloquial` | 均步数 / 均工具 | 延迟 P50 | 总 Token | 成本 |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| 闭卷裸考（No-RAG） | 0.0% (0/30) | 0.0% | 0.0% | 0.0% | — | — | 6,653 | ¥0.01 |
| Before（旧单轮 + `bge-m3`） | 83.3% (25/30) | 83.3% | 33.3% | 100.0% | 1 步 | 检索 167.7ms | 37,855 | ¥0.096 |
| **V2（重构单轮 + `qwen3-0.6b`）** | **90.0% (27/30)** | 66.7% | **100.0%** | 100.0% | 1 步 | 检索 **92.2ms** | **30,266** | **¥0.079** |
| **V3（`otter` 真 Agentic RAG）** | **93.3% (28/30)** | **100.0%** (+33.3pp) | **100.0%** | **100.0%** | 3.7 步 / 4.23 次 | 端到端 2.80s | 343,421 (11.3×) | ¥0.762 |

- **Dev 20 顽固 Badcase 100% 救回**：单轮 `V2` 失败的 `PKB-34`（跨语言 YAML）与 `PKB-48`（长 CSV 过滤未还书）在 Agentic RAG 下全部精准答对；
- **Holdout 30 回归账本（已四方对账 `OK`）**：相对 `Before` **`5↑ / 2↓`（`25/30 → 28/30`，`+10.0 pp`）**；相对单轮 `V2` 救回 **`PKB-19 / PKB-32 / PKB-37`**（把单轮 V2 的 2 条回退题全部救回 + 跨语言类拉满 100%），工具分布为 `doc_search(34) + grep(56) + read_file(25) + glob(12)`；
- **核心工程权衡（快慢双轨结论）**：Agentic RAG 拉高了复杂跨语言/长表过滤上限，但模型在 96.7% 的题目里都会习惯性多步验证，导致 **Token 消耗是单轮的 11.3×（343k vs 30k）**。因此最优产品架构是**快慢双轨协同**：80%+ 常规查询靠单轮 `V2`（92ms、低成本）直接回答，低置信度/跨语言/长表难例再走 Agentic 多轮工具补查。

---

## 四、可视化图表与对账工件

- 图 1（公开集消融）：`evals/personal_rag/figures/fig1_cmedqa_ablation.png`
- 图 2（盲测 30 题 Before vs After）：`evals/personal_rag/figures/fig2_holdout30_before_after.png`
- 对账与 McNemar 汇总：`evals/personal_rag/audit_summary.json`（12/12 实验目录 `results.csv ↔ summary.json` 100% 一致）
