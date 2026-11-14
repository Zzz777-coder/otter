#!/usr/bin/env python3
"""RAG 检索质量评测(2026-10-28 新增):C-MTEB/CmedqaRetrieval 采样集上
量化 otter 混合检索(向量+FTS5+RRF)相对纯词法的增益。

背景:检索质量此前只有功能测试(tests/test_rag.py,注入假向量),缺客观
数字;本脚本用公开中文检索基准采样出 60 query + 600 段(100 正例/500 干扰)
小评测集,直接走生产入口 doc_hybrid_search 端到端打分。

指标口径对齐 RAGAS:Recall@K = Context Recall(该召回的召回了没),
MRR ≈ Context Precision(排序质量);消融 = embed 开/关(OTTER_EMBED_MODEL)。

用法(在 otter venv 下,两轮各自进程跑,避免索引重建开销):
  python tests/eval_rag.py --prepare           # 首次:jsonl 落盘为 60 个 txt
  python tests/eval_rag.py --mode lexical      # 纯词法基线(FTS5 trigram)
  python tests/eval_rag.py --mode hybrid       # 混合检索(向量+词法+RRF)
  python tests/eval_rag.py --mode hybrid_rerank  # 消融:混合+本地CrossEncoder精排
"""
import argparse
import asyncio
import json
import os
import re
import sys
import time
from pathlib import Path

DATA = Path(__file__).parent / "eval_data" / "cmedqa"
DOCS = DATA / "docs"  # doc_hybrid_search 以目录为检索根(扫描上限 60 文件→恰好铺满)


def _load_env() -> None:
    """把 ~/.otter/.env 的键读进环境(2026-10-28:评测脚本复用全局 RAG 配置,
    与主程序一致的查找顺序:环境变量 > 项目 .env > 全局 .env)。"""
    for line in Path.home().joinpath(".otter/.env").read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip())


def prepare() -> None:
    """采样 jsonl → 60 个 txt(每文件 10 段,段落空行分隔)。

    为什么落成文件而不是直接喂索引:走 doc_hybrid_search 生产路径才有
    分片(chunk_text 400字/60重叠)、增量索引、按文档去重、融合、(可选)
    rerank 全链路,评测才是端到端的。
    """
    import json

    corpus = [json.loads(l) for l in (DATA / "corpus.jsonl").read_text().splitlines()]
    DOCS.mkdir(parents=True, exist_ok=True)
    manifest = {}
    for i in range(0, len(corpus), 10):
        batch = corpus[i:i + 10]
        name = f"doc_{i // 10:02d}.txt"
        DOCS.joinpath(name).write_text("\n\n".join(r["text"] for r in batch))
        for r in batch:
            manifest[r["id"]] = r["text"]
    (DATA / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False))
    print(f"prepare 完成:{len(corpus)} 段 → {len(list(DOCS.glob('*.txt')))} 文件")


def _norm(s: str) -> str:
    """命中判定前统一空白(分片 overlap 与段落聚合会产生换行差异)。"""
    return re.sub(r"\s+", "", s)


def _hit_pid(hit_text: str, positives: dict[str, str]) -> str | None:
    """hit 片段归属哪条 positive 段落:段落去空白前 80 字出现在片段里即命中
    (聚合型 chunk 必含其组成段落全文,长段落被切时至少首片可判)。"""
    t = _norm(hit_text)
    for pid, ptext in positives.items():
        if _norm(ptext)[:80] and _norm(ptext)[:80] in t:
            return pid
    return None


async def run(mode: str, limit: int) -> dict:
    sys.path.insert(0, str(Path(__file__).parent.parent))
    from otter.rag import doc_hybrid_search, build_embed_client_from_env

    queries = [json.loads(l) for l in (DATA / "queries.jsonl").read_text().splitlines()]
    qrels = [json.loads(l) for l in (DATA / "qrels.jsonl").read_text().splitlines()]
    manifest: dict = json.loads((DATA / "manifest.json").read_text())
    pos_by_qid: dict[str, set[str]] = {}
    for r in qrels:
        pos_by_qid.setdefault(r["qid"], set()).add(r["pid"])

    # 消融开关:lexical 轮不注入 embed → doc_hybrid_search 走纯 FTS5;
    # hybrid 轮按环境构造 Ollama bge-m3 客户端(与生产 doc_search 同路径)
    embed = build_embed_client_from_env() if mode in ("hybrid", "hybrid_rerank", "hybrid_rewrite") else None

    # 2026-11-14 查询改写消融新增:注入生产 build_rewrite_fn_from_env(读
    # OTTER_QUERY_REWRITE_MODEL/BASE_URL/API_KEY,未配或失败退原查询)——
    # 走同一 rewrite_query 管线量化"检索前 LLM 变体扩召回"的净贡献
    rewrite_fn = None
    if mode == "hybrid_rewrite":
        from otter.rag import build_rewrite_fn_from_env

        rewrite_fn = build_rewrite_fn_from_env()
        if rewrite_fn is None:
            raise SystemExit("hybrid_rewrite 需要 OTTER_QUERY_REWRITE_MODEL(及 BASE_URL/API_KEY)")

    # 2026-10-28 rerank 消融新增:本地 CrossEncoder(bge-reranker-v2-m3,与
    # 生产规划的硅基流动 bge-reranker 同款)注入为 rerank_fn,走生产 rerank_hits
    # 管线量化精排净贡献——不配 OTTER_RERANK_* 也能测,产品代码零改动。
    # 本机无代理网络,HuggingFace 走 hf-mirror 镜像拉模型。
    rerank_fn = None
    if mode == "hybrid_rerank":
        os.environ.setdefault("HF_ENDPOINT", "https://hf-mirror.com")
        from sentence_transformers import CrossEncoder

        ce = CrossEncoder("BAAI/bge-reranker-v2-m3", max_length=512)

        async def _rerank(query: str, documents: list[str]) -> list[int]:
            # CrossEncoder.rank 已按分值降序;返回 corpus_id 序列即 rerank_fn 约定
            ranked = ce.rank(query, documents, return_documents=False)
            return [int(r["corpus_id"]) for r in ranked]

        rerank_fn = _rerank

    recalls, mrrs, details = [], [], []
    t0 = time.time()
    for i, q in enumerate(queries):
        qid, text = q["id"], q["text"]
        positives = {pid: manifest[pid] for pid in pos_by_qid.get(qid, set())
                     if pid in manifest}
        # 2026-10-28 rerank 消融:rerank_fn 注入(未注入轮传 None,行为与之前一致)
        # 2026-11-14 改写消融:rewrite_fn 同口径注入
        hits = await doc_hybrid_search(DOCS, text, limit=limit,
                                       embed_client=embed, rerank_fn=rerank_fn,
                                       rewrite_fn=rewrite_fn)
        rank = None  # 首个命中 positive 的名次(1-based)
        hit_pids = set()
        for pos, h in enumerate(hits, 1):
            pid = _hit_pid(h.text, positives)
            if pid:
                hit_pids.add(pid)
                rank = rank or pos
        n_pos = len(positives)
        recalls.append(len(hit_pids) / n_pos if n_pos else 0.0)
        mrrs.append(1.0 / rank if rank else 0.0)
        details.append({"qid": qid, "q": text[:50], "recall": recalls[-1],
                        "mrr": mrrs[-1], "rank": rank, "n_pos": n_pos})
        if (i + 1) % 10 == 0:
            print(f"  {i + 1}/{len(queries)}…")

    result = {
        "mode": mode, "limit": limit, "n": len(queries),
        "recall_at_k": sum(recalls) / len(recalls),   # Context Recall 口径
        "mrr": sum(mrrs) / len(mrrs),                 # ≈ Context Precision 口径
        "elapsed_s": round(time.time() - t0, 1),
        "zero_hit_queries": sum(1 for r in recalls if r == 0),
        "details": details,
    }
    out = DATA / f"results_{mode}.json"
    out.write_text(json.dumps(result, ensure_ascii=False, indent=2))
    print(json.dumps({k: v for k, v in result.items() if k != "details"},
                     ensure_ascii=False, indent=2))
    print(f"已写 {out}")
    return result


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--prepare", action="store_true")
    ap.add_argument("--mode", choices=["lexical", "hybrid", "hybrid_rerank", "hybrid_rewrite"])
    ap.add_argument("--limit", type=int, default=5)
    a = ap.parse_args()
    if a.prepare:
        prepare()
    if a.mode:
        import os
        _load_env()
        asyncio.run(run(a.mode, a.limit))


if __name__ == "__main__":
    main()
