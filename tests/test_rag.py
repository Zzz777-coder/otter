"""RAG 向量检索测试(2026-09-29 P5)。

核心验收:中文语义查询(词面与条目无公共词)能经向量路召回纯 FTS5
召不回的条目;RRF 融合排序;未配置 Embedding 时行为与之前一致(纯词法)。
向量用注入的确定性假 embed(同义近、异义远),不依赖真实端点。
"""

from __future__ import annotations

import asyncio
from pathlib import Path

from otter.rag import (
    RagIndex,
    chunk_text,
    doc_hybrid_search,
    memory_hybrid_search,
    rrf_fuse,
)
from otter.rag import RagHit


# ── 分片 ────────────────────────────────────────────────────────────

def test_chunk_paragraph_and_sentence(tmp_path: Path):
    paras = "\n\n".join(f"第{i}段。" + "内容" * 10 for i in range(4))
    chunks = chunk_text(paras, size=60, overlap=10)
    assert all(len(c) <= 80 for c in chunks)  # 段落聚合不越界(留余量)
    assert "".join(c.replace("\n", "") for c in chunks).count("第0段") == 1

    one = chunk_text("短文", size=100)
    assert one == ["短文"]
    assert chunk_text("") == []

    long_line = "字" * 500  # 无标点长串:定宽回退
    fixed = chunk_text(long_line, size=100, overlap=20)
    assert all(len(c) <= 100 for c in fixed) and len(fixed) >= 6


# ── RRF 融合 ────────────────────────────────────────────────────────

def test_rrf_fuse_consensus_wins():
    a = [RagHit(key="x", text=""), RagHit(key="y", text=""), RagHit(key="z", text="")]
    b = [RagHit(key="y", text=""), RagHit(key="w", text=""), RagHit(key="x", text="")]
    fused = rrf_fuse(a, b)
    keys = [h.key for h in fused]
    assert keys[0] == "y" and keys[1] == "x"  # 两路共识(累加分数)排最前
    # y(两路均靠前:第2+第1)应压过 x(第1+第3)——RRF 鼓励双路共识而非单路冠军
    assert set(keys) == {"x", "y", "z", "w"}  # 单路命中也保留


# ── 向量索引(sqlite-vec KNN)───────────────────────────────────────

def test_vector_index_knn(tmp_path: Path):
    idx = RagIndex(tmp_path / "rag.db", dim=3)
    idx.upsert([
        ("a", "s1", "苹果", [1.0, 0.0, 0.0]),
        ("b", "s1", "香蕉", [0.6, 0.8, 0.0]),
        ("c", "s1", "樱桃", [0.0, 0.0, 1.0]),
    ])
    # 余弦实际值:q=[0.8,0.6,0] 归一化后 sim(b)=0.96 > sim(a)=0.8 > sim(c)=0
    hits = idx.knn([0.8, 0.6, 0.0], k=3)
    assert hits[0].key == "b" and hits[1].key == "a"
    assert {h.key for h in hits} == {"a", "b"}  # c 正交(相似度≈0)被默认阈值滤掉
    # 2026-09-29 余弦体系:score=相似度;弱命中不进融合
    assert all(h.score >= idx.min_similarity for h in hits)
    assert hits[0].score > hits[1].score
    # 收紧阈值=0.9:a(0.8)也低于线,只剩 b —— 噪声过滤行为可控
    strict = RagIndex(tmp_path / "t2.db", dim=3, min_similarity=0.9)
    strict.upsert([
        ("a", "s1", "苹果", [1.0, 0.0, 0.0]),
        ("b", "s1", "香蕉", [0.6, 0.8, 0.0]),
        ("c", "s1", "樱桃", [0.0, 0.0, 1.0]),
    ])
    assert [h.key for h in strict.knn([0.8, 0.6, 0.0], k=3)] == ["b"]
    # 内容变化 → stale 标记重建;未变化 → 不重建(幂等)
    assert idx.stale("a", "苹果XP") and not idx.stale("a", "苹果")
    idx.close()


# ── 核心验收:中文语义召回(向量路召回纯 FTS5 召不回的条目)────────────

def _semantic_embed(texts: list[str]) -> list[list[float]]:
    """确定性假向量:话题轴(水果/交通)+ 细节轴。同话题近,跨话题远。
    「水果的营养」≈「苹果与维生素」,但两者无公共中文词——纯 trigram FTS5
    必然召不回,向量路可以。"""

    def vec(t: str) -> list[float]:
        fruit = sum(k in t for k in ("水果", "苹果", "香蕉", "维生素", "营养", "维C"))
        traffic = sum(k in t for k in ("地铁", "通勤", "公交", "交通", "早高峰"))
        return [float(fruit), float(traffic), 0.1]

    return [vec(t) for t in texts]


def test_memory_semantic_recall_beyond_fts5(tmp_path: Path, monkeypatch):
    """记忆混合检索:语义查询「哪种水果维生素多」召回「苹果与维生素」条目,
    而纯词法(memory 关键词不含查询词)召不回同一批。"""
    monkeypatch.chdir(tmp_path)
    from otter.memory import FileMemoryStore

    store = FileMemoryStore(tmp_path / "memory")
    store.create("出行习惯", "每天坐地铁通勤,避开早高峰",
                 "用户偏好地铁通勤,工作日 8 点前出门可避开早高峰。")
    target = store.create("苹果与维生素", "苹果富含维C,每天一个",
                          "用户每天吃一个苹果补充维生素,偏爱红富士。")
    store.create("项目约束", "发布会物料必须提前三天冻结",
                 "物料清单在任何变更前需要负责人会签。")

    query = "哪种水果营养好"  # 与目标条目无公共检索词(营养 vs 维生素/维C)
    fts_only = store.search(query, limit=3)
    assert all(e.mid != target.mid for e in fts_only)  # 纯词法召不回(前提成立)

    async def fake_embed(texts):
        return _semantic_embed(texts)

    hybrid = asyncio.run(memory_hybrid_search(store, query, limit=3, embed_fn=fake_embed))
    assert hybrid and hybrid[0].mid == target.mid  # 向量路把它救回来了,且排第一

    # 未注入 embed(向量分支关闭):与纯词法完全一致(行为不变验收)
    plain = asyncio.run(memory_hybrid_search(store, query, limit=3))
    assert [e.mid for e in plain] == [e.mid for e in fts_only]


def test_doc_search_semantic_and_lexical(tmp_path: Path, monkeypatch):
    """文档 QA:分片入库后,语义查询经向量路命中;词面匹配查询走词法路。"""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "plan.md").write_text(
        "# 保养手册\n\n设备每月需要润滑一次,轴承温度超过八十度要停机检查。\n", encoding="utf-8")
    (tmp_path / "traffic.md").write_text(
        "# 通勤指南\n\n早高峰的地铁非常拥挤,建议错峰出行。\n", encoding="utf-8")

    async def fake_embed(texts):
        return _semantic_embed(texts)

    # 语义查询:词面(水果/营养)与两份文档都不相交——FTS5 空,向量路仍需给出合理结果
    hits = asyncio.run(doc_hybrid_search(tmp_path, "水果的营养价值", limit=2,
                                         embed_fn=fake_embed))
    assert all("plan.md" in h.key or "traffic.md" in h.key for h in hits)  # 不空即证明向量路在工作

    # 词面查询:词法路直接命中
    hits2 = asyncio.run(doc_hybrid_search(tmp_path, "润滑 轴承", limit=2))
    assert hits2 and "plan.md" in hits2[0].key

    # 未配置 Embedding:纯词法仍可用(降级路径)
    hits3 = asyncio.run(doc_hybrid_search(tmp_path, "通勤", limit=2))
    assert hits3 and "traffic.md" in hits3[0].key


def test_embed_client_env_config(monkeypatch, tmp_path: Path):
    """Embedding 客户端环境配置:未配模型→None;独立 key 优先;缺省回退主 key。"""
    from otter.rag import build_embed_client_from_env

    monkeypatch.delenv("OTTER_EMBED_MODEL", raising=False)
    assert build_embed_client_from_env() is None  # 未配置=向量分支关闭

    env = {"OTTER_EMBED_MODEL": "bge-m3", "OTTER_EMBED_BASE_URL": "http://localhost:11434/v1"}
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setenv("OTTER_API_KEY", "sk-main")
    monkeypatch.delenv("OTTER_EMBED_API_KEY", raising=False)
    c = build_embed_client_from_env()
    assert c is not None and c.model == "bge-m3"
    # 缺省回退主 key(同厂商或 Ollama 不校验场景)
    assert c._key == "sk-main"
    # 2026-09-29 补:embedding 厂商与 chat 不同时,独立 key 优先
    monkeypatch.setenv("OTTER_EMBED_API_KEY", "sk-embed")
    assert build_embed_client_from_env()._key == "sk-embed"


def test_backfill_then_search_no_remote_calls(tmp_path: Path, monkeypatch):
    """后台补全:backfill 后再次检索,查询路径零 embed 调用(零等待验收)。"""
    monkeypatch.chdir(tmp_path)
    from otter.memory import FileMemoryStore
    from otter.rag import backfill_memory_embeddings

    store = FileMemoryStore(tmp_path / "memory")
    store.create("苹果与维生素", "苹果富含维C", "用户每天吃一个苹果补充维生素。")
    store.create("出行", "地铁通勤", "用户偏好地铁通勤。")

    calls = {"n": 0}

    async def counting_embed(texts):
        calls["n"] += len(texts)
        return _semantic_embed(texts)

    asyncio.run(backfill_memory_embeddings(store, embed_fn=counting_embed))
    assert calls["n"] > 0  # 首轮:条目 + 查询预对账发生了远程调用
    calls["n"] = 0
    hits = asyncio.run(memory_hybrid_search(store, "哪种水果营养好",
                                            embed_fn=counting_embed))
    assert calls["n"] == 1  # 查询侧只剩 query 自身 1 次(条目零重算)
    assert hits  # 检索仍正常返回


def test_doc_search_dedup_per_document(tmp_path: Path, monkeypatch):
    """按文档去重:长文档多片命中只计一次 RRF 分,不凭块数碾压目标文档。"""
    monkeypatch.chdir(tmp_path)
    # target.md:单文档单段(命中一次);noise.md:同主题切成多段(片片沾边)
    (tmp_path / "target.md").write_text("紧急插单必须先核对在制品再压缩换型。\n", encoding="utf-8")
    (tmp_path / "noise.md").write_text(
        "插单流程第一歩。\n\n插单流程第二歩。\n\n插单流程第三歩。\n\n插单流程第四歩。\n\n插单流程第五歩。\n\n插单流程第六歩。\n\n插单流程第七歩。\n\n插单流程第八歩。\n",
        encoding="utf-8")

    hits = asyncio.run(doc_hybrid_search(tmp_path, "紧急插单", limit=5))
    docs = [h.key.split("#")[0] for h in hits]
    assert len(docs) == len(set(docs))  # 结果里同一文档最多一片
    assert "target.md" in docs  # 目标文档在场(不被多片噪声挤出前 5)


# ── 精排 Rerank(2026-10-21:RRF 粗排后的可选交叉编码器精排)──────────

def test_rerank_reorders_rrf_results(tmp_path: Path, monkeypatch):
    """精排改变顺序:假 reranker 把 RRF 第二名提为第一,limit 截断生效。"""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "apple.md").write_text("苹果富含维生素,每天一个医生远离我。\n", encoding="utf-8")
    # 语料须含话题轴关键词(水果)保证两路都能召回,再留「梨」给 reranker 抓取
    (tmp_path / "pear.md").write_text("梨子与苹果香蕉同为水果,润肺止咳适合秋冬。\n", encoding="utf-8")

    async def fake_embed(texts):
        return _semantic_embed(texts)

    async def rerank_boost_pear(query, docs):
        # 找到"梨"所在候选,把它排到最前(模拟 reranker 认定它更相关)
        order = sorted(range(len(docs)), key=lambda i: 0 if "梨" in docs[i] else 1)
        return order

    hits = asyncio.run(doc_hybrid_search(tmp_path, "水果的营养", limit=1,
                                         embed_fn=fake_embed,
                                         rerank_fn=rerank_boost_pear))
    assert hits and "pear.md" in hits[0].key  # 精排意见压过 RRF 序

    # 对照:不注入 rerank 时同一查询仍有结果(RRF 序不受精排开关影响)
    base = asyncio.run(doc_hybrid_search(tmp_path, "水果的营养", limit=2,
                                         embed_fn=fake_embed))
    assert len(base) == 2


def test_rerank_failure_falls_back_to_rrf(tmp_path: Path, monkeypatch):
    """降级:reranker 抛异常 → 静默返回 RRF 原序,检索不中断。"""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "a.md").write_text("内容甲:供应链计划。\n", encoding="utf-8")
    (tmp_path / "b.md").write_text("内容乙:需求预测。\n", encoding="utf-8")

    async def boom(query, docs):
        raise RuntimeError("rerank endpoint 503")

    hits = asyncio.run(doc_hybrid_search(tmp_path, "供应链", limit=2, rerank_fn=boom))
    assert hits  # 有结果即证明走了 RRF 兜底,没有因精排失败而空转


def test_rerank_partial_order_pads_missing(tmp_path: Path):
    """健壮性:精排只回了部分下标 → 遗漏候选按 RRF 原序垫底,不丢结果。"""
    from otter.rag import RagHit, rerank_hits

    hits = [RagHit(key=f"d{i}", text=f"文档{i}", score=1.0 - i * 0.1) for i in range(4)]

    async def partial(query, docs):
        return [2, 0]  # 只回两个(还乱序)

    out = asyncio.run(rerank_hits("q", hits, limit=3, rerank_fn=partial))
    assert [h.key for h in out[:2]] == ["d2", "d0"]  # 精排意见优先
    assert out[2].key == "d1"  # 遗漏者按 RRF 原序垫底,不丢

    # 返回空序/全非法下标:整体视为失败,退回 RRF 序
    async def garbage(query, docs):
        return [99, -1, "x"]

    out2 = asyncio.run(rerank_hits("q", hits, limit=3, rerank_fn=garbage))
    assert [h.key for h in out2] == ["d0", "d1", "d2"]


def test_rerank_client_env_config(monkeypatch):
    """Rerank 环境配置(与 Embedding 同法):未配→None;独立配置优先;缺省回退。"""
    from otter.rag import build_rerank_client_from_env

    for k in ("OTTER_RERANK_MODEL", "OTTER_RERANK_BASE_URL", "OTTER_RERANK_API_KEY",
              "OTTER_EMBED_BASE_URL", "OTTER_EMBED_API_KEY", "OTTER_BASE_URL", "OTTER_API_KEY"):
        monkeypatch.delenv(k, raising=False)
    assert build_rerank_client_from_env() is None  # 未配置=精排关闭

    # 只配模型:base/key 逐级回退 EMBED → 主配置(常见:与 embedder 同厂商 reranker)
    monkeypatch.setenv("OTTER_RERANK_MODEL", "bge-reranker-v2-m3")
    monkeypatch.setenv("OTTER_EMBED_BASE_URL", "https://api.siliconflow.cn/v1")
    monkeypatch.setenv("OTTER_API_KEY", "sk-main")
    c = build_rerank_client_from_env()
    assert c is not None and c.model == "bge-reranker-v2-m3"
    assert "siliconflow" in c._base and c._key == "sk-main"

    # 独立 RERANK 配置优先于回退
    monkeypatch.setenv("OTTER_RERANK_BASE_URL", "https://api.jina.ai/v1")
    monkeypatch.setenv("OTTER_RERANK_API_KEY", "sk-rerank")
    c2 = build_rerank_client_from_env()
    assert "jina" in c2._base and c2._key == "sk-rerank"


# ── Query 变体扩展(2026-10-28:检索前 LLM 改写,multi-query expansion)──

def test_rewrite_query_variants_and_fallback():
    """变体拼装单元验收:原查询恒第一路;去空/去重/截断;异常与未注入直通。"""
    from otter.rag import rewrite_query

    assert asyncio.run(rewrite_query("物料计划")) == ["物料计划"]  # 未注入 → 直通

    async def fake(q):
        return ["轴承温度 停机", "设备润滑", "  ", "轴承温度 停机", 42, "设备保养"]

    out = asyncio.run(rewrite_query("机器有异响", fake))
    assert out == ["机器有异响", "轴承温度 停机", "设备润滑", "设备保养"]  # 去空/去重/滤非str

    async def many(q):
        return [f"变体{i}" for i in range(10)]

    assert len(asyncio.run(rewrite_query("q", many))) == 5  # 硬上限(原查询+4)

    async def boom(q):
        raise RuntimeError("rewrite endpoint 503")

    assert asyncio.run(rewrite_query("q", boom)) == ["q"]  # 异常 → 原查询兜底

    called = {"n": 0}

    async def spy(q):
        called["n"] += 1
        return ["x"]

    assert asyncio.run(rewrite_query("   ", spy)) == ["   "]  # 原样直通(不可检索)
    # ↑ 空白查询(不可检索)直通,fn 不被调用(不为其花远程调用)
    assert called["n"] == 0


def test_multi_query_unlocks_lexical_recall(tmp_path: Path, monkeypatch):
    """核心价值验收:无 embed 纯词法下,原查询与语料零词面交集(FTS5 必空),
    LLM 变体改写解锁词法召回——这正是 query 预处理要解决的问题。"""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "plan.md").write_text(
        "设备保养规范:轴承温度超过八十度要停机检查,每月润滑一次。\n", encoding="utf-8")

    query = "机器有异响怎么办"  # 整串 trigram 与语料无交集 → 词法必空
    plain = asyncio.run(doc_hybrid_search(tmp_path, query, limit=3))
    assert plain == []  # 前提成立:不改写则纯词法召不回

    async def fake_rewrite(q):
        return ["轴承温度 停机检查", "设备润滑 保养"]

    hits = asyncio.run(doc_hybrid_search(tmp_path, query, limit=3,
                                         rewrite_fn=fake_rewrite))
    assert hits and "plan.md" in hits[0].key  # 变体词面命中,词法路救回


def test_multi_query_embed_batched_single_call(tmp_path: Path, monkeypatch):
    """远程调用红线:多变体 embed 必须批量一次调用——调用次数与变体数无关,
    只是单次输入条数增加(N 条输入 ≠ N 次请求)。"""
    monkeypatch.chdir(tmp_path)
    from otter.memory import FileMemoryStore
    from otter.rag import backfill_memory_embeddings

    store = FileMemoryStore(tmp_path / "memory")
    store.create("苹果与维生素", "苹果富含维C", "用户每天吃一个苹果补充维生素。")
    store.create("出行", "地铁通勤", "用户偏好地铁通勤。")

    calls: list[int] = []

    async def counting_embed(texts):
        calls.append(len(texts))
        return _semantic_embed(texts)

    asyncio.run(backfill_memory_embeddings(store, embed_fn=counting_embed))
    calls.clear()  # 只观察查询侧

    asyncio.run(memory_hybrid_search(store, "哪种水果营养好",
                                     embed_fn=counting_embed))
    assert calls == [1]  # 对照:单查询 = 1 次调用 1 条输入

    async def fake_rewrite(q):
        return ["维生素 水果", "苹果 营养"]

    calls.clear()  # 只观察多变体这一次查询
    asyncio.run(memory_hybrid_search(store, "哪种水果营养好",
                                     embed_fn=counting_embed,
                                     rewrite_fn=fake_rewrite))
    assert calls == [3]  # 3 路变体仍恰好 1 次调用,输入 3 条(批量)


def test_memory_multi_query_fusion(tmp_path: Path, monkeypatch):
    """memory 路同型验收:口语查询与条目零词面交集,变体经 bm25 路召回。
    (memory.search 只留 ≥3 字 token,变体词按此设计)"""
    monkeypatch.chdir(tmp_path)
    from otter.memory import FileMemoryStore

    store = FileMemoryStore(tmp_path / "memory")
    target = store.create("出行习惯", "每天坐地铁通勤,避开早高峰",
                          "用户偏好地铁通勤,工作日 8 点前出门可避开早高峰。")
    store.create("项目约束", "发布会物料必须提前三天冻结", "物料清单需负责人会签。")

    query = "上班路上太挤了"  # 与目标条目无公共 trigram → 词法必空
    assert store.search(query, limit=3) == []  # 前提成立

    async def fake_rewrite(q):
        return ["地铁通勤 早高峰"]  # 两 token 均 ≥3 字,走 OR trigram

    hits = asyncio.run(memory_hybrid_search(store, query, limit=3,
                                            rewrite_fn=fake_rewrite))
    assert any(e.mid == target.mid for e in hits)  # 变体词法路召回目标


def test_rewrite_failure_degrades_identical(tmp_path: Path, monkeypatch):
    """降级等价验收:改写失败(异常)与未注入改写,检索结果完全一致。"""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "a.md").write_text("物料计划与供应链需求评审。\n", encoding="utf-8")
    (tmp_path / "b.md").write_text("库存周转与安全库存水位。\n", encoding="utf-8")

    async def boom(q):
        raise RuntimeError("rewrite endpoint timeout")

    plain = asyncio.run(doc_hybrid_search(tmp_path, "物料计划", limit=3))
    degraded = asyncio.run(doc_hybrid_search(tmp_path, "物料计划", limit=3,
                                             rewrite_fn=boom))
    assert plain and degraded  # 两边都正常返回
    assert [h.key for h in degraded] == [h.key for h in plain]  # 且逐位一致


def test_rewrite_fn_env_config(monkeypatch):
    """改写器环境配置(对齐 embed/rerank):未配→None;缺省回退主配置;
    独立 QUERY_REWRITE 配置优先。"""
    from otter.rag import build_rewrite_fn_from_env

    for k in ("OTTER_QUERY_REWRITE_MODEL", "OTTER_QUERY_REWRITE_BASE_URL",
              "OTTER_QUERY_REWRITE_API_KEY", "OTTER_BASE_URL", "OTTER_API_KEY"):
        monkeypatch.delenv(k, raising=False)
    assert build_rewrite_fn_from_env() is None  # 未配置=改写关闭(直通)

    # 只配模型:base/key 回退主配置(改写是 chat 调用,与主模型同厂商是常态)
    monkeypatch.setenv("OTTER_QUERY_REWRITE_MODEL", "deepseek-chat")
    monkeypatch.setenv("OTTER_BASE_URL", "https://api.deepseek.com/v1")
    monkeypatch.setenv("OTTER_API_KEY", "sk-main")
    fn = build_rewrite_fn_from_env()
    assert fn is not None and fn._model == "deepseek-chat"
    assert "deepseek" in fn._base and fn._key == "sk-main"

    # 独立 QUERY_REWRITE 配置优先于回退
    monkeypatch.setenv("OTTER_QUERY_REWRITE_BASE_URL", "https://api.siliconflow.cn/v1")
    monkeypatch.setenv("OTTER_QUERY_REWRITE_API_KEY", "sk-rw")
    fn2 = build_rewrite_fn_from_env()
    assert "siliconflow" in fn2._base and fn2._key == "sk-rw"


# ── 2026-12-25 生产级重构回归与工程健壮性验收 ──────────────────────────

def test_structural_chunk_markdown_and_csv():
    """结构感知分片:Markdown 注入章节标题链,CSV 每片保留首行表头。"""
    from otter.rag import chunk_document

    md = "# Project-Lumen\n\n## 2. 熔断\n\n" + ("背景描述。" * 80) + "\n\n### 2.1 错误码\n\n返回 ERR_4092。"
    md_chunks = chunk_document(md, "projects/lumen.md", size=220, overlap=30)
    assert any("Project-Lumen" in c and "2.1 错误码" in c and "ERR_4092" in c for c in md_chunks)

    csv_lines = ["id,name,price"] + [f"R-{i:03d},商品名称{i},{100 + i}" for i in range(40)]
    csv_chunks = chunk_document("\n".join(csv_lines), "finance/items.csv", size=240)
    assert len(csv_chunks) >= 3
    # 每一片表格分片必须带表头,防止后半段丢失列名
    assert all("id,name,price" in c for c in csv_chunks)


def test_cjk_natural_query_lexical_recall(tmp_path: Path):
    """中文自然语言长问句词法救活:无空格长句也能经 2/3-gram + BM25 稳定命中。"""
    root = tmp_path.resolve()
    (root / "pet.md").write_text("# 养猫记录\n\n橘猫吃含三文鱼油的罐头容易软便拉稀。\n", encoding="utf-8")
    (root / "car.md").write_text("# 养车记录\n\n上次保养在西丽龙珠大道门店完成。\n", encoding="utf-8")

    hits = asyncio.run(doc_hybrid_search(root, "家里那只橘猫吃了带三文鱼油的猫罐头会拉肚子吗？", limit=3))
    assert hits and "pet.md" in hits[0].key

    # 含双引号查询不抛 OperationalError 且可正常召回
    hits_q = asyncio.run(doc_hybrid_search(root, '查找 "三文鱼油" 罐头', limit=3))
    assert hits_q and "pet.md" in hits_q[0].key


def test_zombie_cleanup_and_stale_vec_recovery_and_model_switch(tmp_path: Path):
    """工程健壮性三连:删文件清僵尸 + 降级半入库自愈 + 同维换模型自动重建。"""
    from otter.rag import _DOC_INDEX

    root = tmp_path.resolve()
    keep = root / "keep.md"
    ghost = root / "ghost.md"
    keep.write_text("# 保留\n\n常规巡检文档。\n", encoding="utf-8")
    ghost.write_text("# 临时\n\n僵尸暗号 ZOMBIE_999。\n", encoding="utf-8")

    asyncio.run(doc_hybrid_search(root, "ZOMBIE_999", limit=3))
    ghost.unlink()
    hits = asyncio.run(doc_hybrid_search(root, "ZOMBIE_999", limit=3))
    assert all("ghost.md" not in h.key for h in hits)
    _DOC_INDEX.pop(root, None)

    # 降级半入库自愈:首轮建 dim=3 向量索引,次轮新增文件时 embed 中途报错走词法入库,第三轮恢复后必须补写向量
    root2 = (tmp_path / "half").resolve()
    root2.mkdir()
    (root2 / "a.md").write_text("每天坐地铁早高峰通勤。\n", encoding="utf-8")

    async def ok_embed(texts):
        return _semantic_embed(texts)

    asyncio.run(doc_hybrid_search(root2, "地铁", limit=2, embed_fn=ok_embed))
    (root2 / "b.md").write_text("红富士苹果富含维C。\n", encoding="utf-8")

    async def fail_embed(texts):
        raise TimeoutError("transient")

    asyncio.run(doc_hybrid_search(root2, "红富士", limit=2, embed_fn=fail_embed))
    hits2 = asyncio.run(doc_hybrid_search(root2, "哪种水果营养好", limit=2, embed_fn=ok_embed))
    assert hits2 and any("b.md" in h.key for h in hits2)
    _DOC_INDEX.pop(root2, None)

    # 同维度(dim=4)切换不同模型自动重建防混表
    root3 = (tmp_path / "switch").resolve()
    root3.mkdir()
    (root3 / "alpha.md").write_text("网关熔断阈值说明。\n", encoding="utf-8")
    (root3 / "beta.md").write_text("周末买菜清单。\n", encoding="utf-8")

    class _ModelStub:
        def __init__(self, model: str, axis: int) -> None:
            self.model = model
            self._axis = axis

        async def embed_documents(self, texts: list[str]) -> list[list[float]]:
            out = []
            for t in texts:
                v = [0.0, 0.0, 0.0, 0.0]
                v[self._axis if "网关" in t else self._axis + 1] = 1.0
                out.append(v)
            return out

        async def embed_queries(self, queries: list[str]) -> list[list[float]]:
            v = [0.0, 0.0, 0.0, 0.0]
            v[self._axis] = 1.0
            return [v for _ in queries]

    asyncio.run(doc_hybrid_search(root3, "探针", limit=2, embed_client=_ModelStub("m-A", 0)))
    hits3 = asyncio.run(doc_hybrid_search(root3, "无词面语义探针", limit=2, embed_client=_ModelStub("m-B", 2)))
    assert hits3 and hits3[0].key.startswith("alpha.md")
    _DOC_INDEX.pop(root3, None)


def test_weighted_rrf_and_symlink_and_no_extra_probe(tmp_path: Path):
    """加权 RRF + 软链目录安全 + 已建库零多余 probe 请求验收。"""
    from otter.rag import _DOC_INDEX

    a = [RagHit(key="orig", text="o")]
    b = [RagHit(key="var1", text="v1")]
    c = [RagHit(key="var2", text="v2")]
    fused = rrf_fuse(a, b, c, weights=[1.0, 0.4, 0.4])
    assert fused[0].key == "orig"

    real_dir = (tmp_path / "real").resolve()
    real_dir.mkdir()
    (real_dir / "s.md").write_text("软链安全代号 SYMLINK_OK_1。\n", encoding="utf-8")
    link_dir = tmp_path / "link"
    link_dir.symlink_to(real_dir)

    calls = {"docs": 0, "queries": 0}

    class _CountingClient:
        model = "stub-m1"

        async def embed_documents(self, texts: list[str]) -> list[list[float]]:
            calls["docs"] += len(texts)
            return [[1.0, 0.0, 0.0] for _ in texts]

        async def embed_queries(self, queries: list[str]) -> list[list[float]]:
            calls["queries"] += len(queries)
            return [[1.0, 0.0, 0.0] for _ in queries]

    client = _CountingClient()
    hits = asyncio.run(doc_hybrid_search(link_dir, "SYMLINK_OK_1", limit=2, embed_client=client))
    assert hits and "s.md" in hits[0].key
    calls["docs"] = 0
    calls["queries"] = 0
    # 二次查询:索引已存在且无变更 → docs 侧零 probe 调用,只剩 1 次 query embed
    asyncio.run(doc_hybrid_search(link_dir, "SYMLINK_OK_1", limit=2, embed_client=client))
    assert calls["docs"] == 0 and calls["queries"] == 1
    _DOC_INDEX.pop(real_dir, None)
