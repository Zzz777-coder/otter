# 工作周报(2026-11-02 ~ 2026-11-03)

> 项目:otter(本地 AI 助手,含 GUI/CLI/MCP 三个入口)
> 本周期重点:①把「技能提炼」在 GUI 上从"只进不出"打通为人审闭环;②按上周期消融结论落地检索侧 query 改写

## 一、本周完成

### 1. 技能挖掘门槛热切换(默认 20 → 3)
- 新增 `set_batch_size(n)`:改进程内 `OTTER_SKILL_BATCH`,下一批挖掘即生效,不落盘(重启回落 `.env`)。
- 默认门槛由 20 个 Completed Task 降到 3 个,提炼反馈速度提升一个数量级。
- CLI 新增 `/skill batch <N>`(N≥2,无参显示当前值);GUI 没有命令层,在 `submit` 前拦截同名斜杠命令并复用同一函数,避免被当普通消息发给模型。
- 涉及:`otter/skill_learning.py`、`otter/repl.py`、`otter/gui.py`

### 2. GUI 人审闭环:挖掘提示卡 + 就地转正
- 根因:`SKILL_DISTILLED` 事件此前只推纯文本 note,前端没有对应分支,提示 **静默丢失**,用户必须主动敲 `/skill cand` 才能看到候选。
- 后端事件 payload 补结构化候选清单(id/name/action/description/source_count);前端新增 `skillDistillCard()`,在对话流插入"监测到重复任务模式,是否形成 skill?"卡片(默认展开、两按钮、rail 技能键亮标)。
- 新增 API `review_skill_candidate(cand_id, accept)`,直调 `skill_learning.review()` 同一个 Human Gate,不另造第二套审批;技能页候选区改为按钮化就地审阅,不再要求走 CLI。
- 涉及:`otter/gui.py`、`otter/web/app.js`、`otter/web/index.html`(缓存号 `?v=20261103a`)

### 3. 修技能页候选区恒空 bug
- 读路径误指向 `root/candidates/`,候选实际落在 `.otter/skill-learning/candidates/`(兄弟目录),旧路径恒空;字段也按真实簇挖掘形态对齐(`proposed_name`、`procedure` 数组等),不再引用已不存在的 `run_id`。
- 属"空对空"缺陷:直到真机蒸馏出第一个候选才暴露。

### 4. 检索链路:query 改写(multi-query)落地 + 修向量索引静默失效
- **数字依据**(10-28 入库,非本周新增;本轮据此做产品化落地):CmedqaRetrieval 60 查询/600 段,走生产 `doc_hybrid_search` 全链路,Recall@5 词法 3.1% → 混合 47.0% → 加本地精排 48.7%,MRR 0.567 → 0.572,本地 CPU 耗时 23s → 567s。19 条正例本就不在 3×limit 候选池 → **瓶颈在召回侧,精排救不了**,故精排默认关、钱花在召回。
- **检索前 LLM 改写**:新增 `build_rewrite_fn_from_env()`(`OTTER_QUERY_REWRITE_*`,base/key 缺省回退主模型配置,未配即直通)与 `REWRITE_PROMPT`(2~4 个变体:近义、中英互补、补隐含限定词;禁改意图、禁编造实体)。原查询 + 变体各成一路 FTS/KNN,RRF 融合;变体**批量一次 embed**,远程请求数不随变体数增长;rerank 仍用原查询——变体只扩召回面,不污染精排。doc_search 与 memory_search 双入口同时接入,共用一套配置。
- **顺带修一处静默降级**:`EmbeddingClient.embed` 改分批(32)+ timeout 60→120s。此前整批一次请求,几百片的文档在本地 Ollama bge-m3 上 60s 内算不完必超时,异常又被上层降级吞掉 → 向量列零写入、检索悄悄退回纯词法,生产上几乎无法察觉。
- **退化保证**:未配置或改写抛错 → 变体表退化为 `[原查询]`,测试断言新旧结果**逐位一致**。
- 涉及:`otter/rag.py`、`otter/prompts.py`、`otter/memory_runtime.py`、`.env.example`;`tests/test_rag.py` 新增 151 行(变体去重与硬上限、词法召回的"不改写就召不回"对照、批量单调用、失败退化逐位一致、env 回退口径)。

### 5. 测试
- 技能学习/技能注入/MCP/prompt/RAG 五组复跑 **47 passed**(其中 RAG 18 项,含上述改写新增用例)。
- 覆盖缺口已识别:①`review_skill_candidate` 无 Python 单测;②前端按钮点击 → pywebview API 这一环不进桩,目前靠真机 e2e。

## 二、下步计划

1. 补 `review_skill_candidate` 后端单测(接受/拒绝/非法 id 三条路径),前端点击链路补桩或明确真机回归清单。
2. 本周改动尚未提交(工作区 16 个文件、约 543 行),按发布流程拆 commit 推送 GitHub。
3. 查询改写默认开关待定:现有三轮消融只覆盖"混合"与"混合+精排",变体的**增量收益**尚无数字,需在真实查询样本上补一轮对照后再决定默认开;精排维持默认关(召回侧瓶颈 + 567s 换 1.7 个百分点)。

## 三、问题与风险

- **真机反馈迭代成本高**:技能页样式问题连续三轮真机才收敛(缺 grid 定位、缺列方向、缺容器滚动)。已沉淀"新页面接入四件套"清单并写入 CSS 注释防复发。
- **前端缓存陷阱**:改动生效依赖 `?v=` 缓存号 bump,已形成习惯但仍是易漏点。
- **自动化边界**:GUI 交互层(点击→API)仍是测试盲区,月度补测计划中优先处理。
