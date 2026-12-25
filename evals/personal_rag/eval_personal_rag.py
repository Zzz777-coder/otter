"""Personal Agent 50 题私有知识库双层确定性评测框架（Step 2 ~ Step 5 共用）。

支持模式：
- probes      : 4 项工程健壮性红线探针（僵尸块 / stale 半入库死锁 / 同维换模型混表 / 超60文件截断）
- closed_book : 闭卷裸考防污染门禁（不挂 RAG 直接提问，验证外网/参数记忆命中率 ≈ 0%）
- lexical     : 纯词法检索（embed_client=None）
- hybrid      : 混合检索（调用生产 doc_hybrid_search，按 --embed-model / --rerank 消融）
- --with-qa   : 在检索基础上把 Top-5 片段喂给主 LLM 作答，跑端到端确定性准确率
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import json
import math
import os
import re
import shutil
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

# 确保可直接导入 ~/otter/otter 包
REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from build_dataset import BASE_DIR, DOCS_DIR, SPLITS_DIR, sha256_dir, sha256_file  # noqa: E402


def load_otter_env() -> None:
    """加载 ~/.otter/.env 环境变量（不覆盖已显式指定的环境变量）。"""
    env_file = Path.home() / ".otter" / ".env"
    if not env_file.exists():
        return
    for line in env_file.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip())


def verify_freeze_manifest(split_name: str) -> tuple[str, str]:
    """核验 docs/ 与 split 文件 SHA-256 与 FREEZE_MANIFEST.md 完全一致。"""
    manifest = (BASE_DIR / "FREEZE_MANIFEST.md").read_text(encoding="utf-8")
    docs_sha = sha256_dir(DOCS_DIR)
    split_sha = sha256_file(SPLITS_DIR / f"{split_name}.json")
    if docs_sha not in manifest:
        raise RuntimeError(f"语料库 SHA-256 漂移: {docs_sha}")
    if split_sha not in manifest:
        raise RuntimeError(f"切分文件 {split_name} SHA-256 漂移: {split_sha}")
    return docs_sha, split_sha


def _norm_str(s: str) -> str:
    """去除空白及 Markdown 强调符号（** / `），转小写，消除排版加粗切词对确定性判分的误杀。"""
    return re.sub(r"[\s*`]+", "", (s or "")).lower()


def score_answer_deterministic(answer: str, must_contain: list[str], must_not_contain: list[str]) -> bool:
    """100% 确定性端到端答案判分：全部私有事实锚点命中且无废弃干扰值。"""
    norm_ans = _norm_str(answer)
    if not norm_ans:
        return False
    for req in must_contain:
        if _norm_str(req) not in norm_ans:
            return False
    for bad in must_not_contain:
        if bad and _norm_str(bad) in norm_ans:
            return False
    return True


def _percentile(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    xs = sorted(values)
    k = (len(xs) - 1) * p
    f, c = math.floor(k), math.ceil(k)
    return float(xs[f] if f == c else xs[f] * (c - k) + xs[c] * (k - f))


# ── 4 项确定性工程健壮性红线探针 ──────────────────────────────────────────

async def run_engineering_probes() -> dict[str, Any]:
    """自动化测试 otter/rag.py 的 4 个工程健壮性硬伤，输出 PASS/FAIL 与发布门禁状态。"""
    from otter.rag import _DOC_INDEX, doc_hybrid_search

    results: dict[str, dict[str, Any]] = {}

    # Probe 1: 文件删除后是否仍召回僵尸 chunk
    with tempfile.TemporaryDirectory() as td:
        root = Path(td).resolve()
        (root / "keep.md").write_text("# 保留文档\n\n这是常驻保留的服务说明。", encoding="utf-8")
        ghost = root / "deleted_secret.md"
        ghost.write_text("# 临时秘密\n\n专属僵尸探针代号 ZOMBIE_TOKEN_991。", encoding="utf-8")
        await doc_hybrid_search(root, "ZOMBIE_TOKEN_991", limit=5)
        ghost.unlink()
        hits = await doc_hybrid_search(root, "ZOMBIE_TOKEN_991", limit=5)
        leaked = any("deleted_secret.md" in h.key or "ZOMBIE_TOKEN_991" in h.text for h in hits)
        results["P1_zombie_chunk_cleanup"] = {
            "pass": not leaked,
            "detail": "PASS: 删除文件后僵尸分片已同步清理" if not leaked else f"FAIL: 已删除文件仍被召回 ({[h.key for h in hits]})",
        }
        _DOC_INDEX.pop(root.resolve(), None)

    # Probe 2: 同 dim 索引已建，新增文件时 embed 临时故障降级纯词法入库，故障恢复后 stale() 是否阻止向量补写
    with tempfile.TemporaryDirectory() as td:
        root = Path(td).resolve()
        (root / "note_a.md").write_text("# 出行记录\n\n每天乘坐地铁上下班避开早高峰。", encoding="utf-8")

        async def fake_embed(texts: list[str]) -> list[list[float]]:
            out = []
            for t in texts:
                fruit = float(any(k in t for k in ("水果", "苹果", "维C", "营养")))
                commute = float(any(k in t for k in ("地铁", "早高峰", "上班")))
                out.append([fruit, commute, 0.05])
            return out

        # 第 1 轮：正常建立 dim=3 向量索引
        await doc_hybrid_search(root, "地铁", limit=3, embed_fn=fake_embed)

        # 第 2 轮：新增 note_b.md，但 embed 在批量向量化时中途失败（probe 过、todo 批量抛超时）→ 降级走 lexical_todo 写入 chunks(vec=None)
        (root / "note_b.md").write_text("# 营养日记\n\n红富士苹果富含维C每天吃一个。", encoding="utf-8")
        call_no = {"n": 0}

        async def flaky_embed(texts: list[str]) -> list[list[float]]:
            call_no["n"] += 1
            if call_no["n"] >= 2:
                raise TimeoutError("simulated transient embed timeout")
            return await fake_embed(texts)

        await doc_hybrid_search(root, "红富士", limit=3, embed_fn=flaky_embed)

        # 第 3 轮：embed 恢复正常，发一条词面零重合的纯语义查询；若 stale() 只查 chunks.hash 则永远漏写 rag_vec
        hits = await doc_hybrid_search(root, "哪种水果有营养", limit=3, embed_fn=fake_embed)
        recovered = bool(hits and any("note_b.md" in h.key for h in hits))
        results["P2_stale_half_ingest_recovery"] = {
            "pass": recovered,
            "detail": "PASS: 临时降级纯词法入库后恢复向量自动补全成功" if recovered else "FAIL: stale() 盲区导致 rag_vec 缺向量永远不补写，语义查询 0 命中",
        }
        _DOC_INDEX.pop(root.resolve(), None)

    # Probe 3: 同维度（dim=4）更换不同 Embedding 模型，是否自动重建防混表污染
    with tempfile.TemporaryDirectory() as td:
        root = Path(td).resolve()
        (root / "alpha.md").write_text("# Alpha 文档\n\n关于内部网关熔断配置说明。", encoding="utf-8")
        (root / "beta.md").write_text("# Beta 文档\n\n关于家庭菜谱和周末采购清单。", encoding="utf-8")

        class FakeEmbedModel:
            def __init__(self, model: str, rotate: bool) -> None:
                self.model = model
                self._rotate = rotate

            async def embed(self, texts: list[str]) -> list[list[float]]:
                out = []
                for t in texts:
                    is_gw = "网关" in t or "熔断" in t
                    if not self._rotate:
                        out.append([1.0, 0.0, 0.0, 0.0] if is_gw else [0.0, 1.0, 0.0, 0.0])
                    else:
                        # 模型 B 与模型 A 同为 4 维，但向量空间正交（若不重建则新 query 与旧库向量点积=0）
                        out.append([0.0, 0.0, 1.0, 0.0] if is_gw else [0.0, 0.0, 0.0, 1.0])
                return out

            async def embed_documents(self, texts: list[str]) -> list[list[float]]:
                return await self.embed(texts)

            async def embed_query(self, query: str) -> list[float]:
                return (await self.embed([query]))[0]

        await doc_hybrid_search(root, "网关", limit=2, embed_client=FakeEmbedModel("model-A-4d", False))
        # 切换同维度的模型 B，并发一条无字面重合的纯向量查询（靠向量 [0,0,1,0] 命中 alpha.md）
        hits = await doc_hybrid_search(root, "熔断", limit=2, embed_client=FakeEmbedModel("model-B-4d", True))
        # 用纯向量探测：查询词故意不含原文字面，纯靠向量匹配
        class FakeEmbedQueryOnly(FakeEmbedModel):
            async def embed(self, texts: list[str]) -> list[list[float]]:
                out = []
                for t in texts:
                    if t == "纯语义探测无原词":
                        out.append([0.0, 0.0, 1.0, 0.0])
                    else:
                        is_gw = "网关" in t or "熔断" in t
                        out.append([0.0, 0.0, 1.0, 0.0] if is_gw else [0.0, 0.0, 0.0, 1.0])
                return out

        hits2 = await doc_hybrid_search(root, "纯语义探测无原词", limit=2, embed_client=FakeEmbedQueryOnly("model-B-4d", True))
        ok_p3 = bool(hits2 and hits2[0].key.startswith("alpha.md"))
        results["P3_same_dim_model_switch_rebuild"] = {
            "pass": ok_p3,
            "detail": "PASS: 同维度切换模型触发重建，向量空间一致" if ok_p3 else "FAIL: meta 未记录 model，同维换模型混表导致语义查询失效",
        }
        _DOC_INDEX.pop(root.resolve(), None)

    # Probe 4: 超过 60 文件目录是否静默截断丢文件
    with tempfile.TemporaryDirectory() as td:
        root = Path(td).resolve()
        for i in range(1, 71):
            body = f"# 归档日志 {i:03d}\n\n常规巡检正常，无异常事件。"
            if i == 66:
                body = "# 归档日志 066\n\n目标深藏代号 DEEP_FILE_CAP_066 需要能够被检索到。"
            (root / f"file_{i:03d}.md").write_text(body, encoding="utf-8")
        hits = await doc_hybrid_search(root, "DEEP_FILE_CAP_066", limit=5)
        found_66 = any("file_066.md" in h.key for h in hits)
        results["P4_over_60_files_no_silent_drop"] = {
            "pass": found_66,
            "detail": "PASS: 超 60 文件目录完整扫描未丢文件" if found_66 else "FAIL: 硬编码 [:60] 静默截断，第 66 号文件永久不可检索",
        }
        _DOC_INDEX.pop(root.resolve(), None)

    # Probe 5: 软链接路径（如 macOS /tmp 或桌面软链目录）是否触发 relative_to ValueError 崩溃
    with tempfile.TemporaryDirectory() as td:
        real_dir = Path(td).resolve() / "real_docs"
        real_dir.mkdir()
        (real_dir / "doc.md").write_text("# 软链测试\n\n代号 SYMLINK_SAFE_777。", encoding="utf-8")
        link_dir = Path(td).resolve() / "link_docs"
        link_dir.symlink_to(real_dir)
        try:
            hits = await doc_hybrid_search(link_dir, "SYMLINK_SAFE_777", limit=3)
            ok_p5 = any("SYMLINK_SAFE_777" in h.text for h in hits)
            detail_p5 = "PASS: 软链接目录正常检索不崩溃" if ok_p5 else "FAIL: 软链接目录未命中"
        except Exception as exc:
            ok_p5 = False
            detail_p5 = f"FAIL: 软链接路径抛异常 ({type(exc).__name__}: {exc})"
        results["P5_symlink_path_no_crash"] = {"pass": ok_p5, "detail": detail_p5}
        _DOC_INDEX.pop(real_dir.resolve(), None)

    passed = sum(1 for v in results.values() if v["pass"])
    return {
        "passed": passed,
        "total": len(results),
        "gate": "APPROVED" if passed == len(results) else "BLOCKED",
        "probes": results,
    }


# ── LLM 问答调用器（用于 closed_book 闭卷校验 & RAG 端到端回答）──────────────

def _call_qa_llm(question: str, context: str | None, model: str) -> tuple[str, int, int, float]:
    """同步调用 OpenAI 兼容主模型作答（temperature=0 保证可复现）。"""
    from openai import OpenAI

    client = OpenAI(
        api_key=os.environ.get("OTTER_API_KEY", ""),
        base_url=os.environ.get("OTTER_BASE_URL", "https://api.deepseek.com"),
        timeout=60.0,
    )
    if context is None:
        sys_prompt = (
            "你是一个知识问答助手。请直接根据自身已知知识简洁准确回答用户问题；"
            "如果确实不知道具体私有信息，请如实回答「不知道」，不要编造。"
        )
        user_msg = question
    else:
        sys_prompt = (
            "你是一个本地个人知识库助手。请严格根据下方检索到的私有文档片段回答问题，"
            "直接给出准确数值、代号、名称或规则；如果片段中出现同一规则的多个日期版本，以最新生效版本为准；"
            "如果片段中没有相关信息，请回答「未检索到相关信息」，不要编造。"
        )
        user_msg = f"【检索到的文档片段】\n{context}\n\n【用户问题】\n{question}"

    t0 = time.perf_counter()
    last_exc: Exception | None = None
    for attempt in range(3):
        try:
            resp = client.chat.completions.create(
                model=model,
                messages=[
                    {"role": "system", "content": sys_prompt},
                    {"role": "user", "content": user_msg},
                ],
                temperature=0.0,
                max_tokens=300,
            )
            ms = (time.perf_counter() - t0) * 1000.0
            usage = getattr(resp, "usage", None)
            pt = int(usage.prompt_tokens or 0) if usage else 0
            ct = int(usage.completion_tokens or 0) if usage else 0
            return (resp.choices[0].message.content or "").strip(), pt, ct, ms
        except Exception as exc:
            last_exc = exc
            time.sleep(min(2.0 ** attempt, 6.0))
    raise RuntimeError(f"QA LLM 调用失败: {last_exc}")


# ── 主评测逻辑 ─────────────────────────────────────────────────────────────

async def run_eval(
    split_name: str,
    mode: str,
    run_name: str,
    limit: int = 5,
    embed_model: str | None = None,
    with_qa: bool = False,
    use_rerank: bool = False,
    use_rewrite: bool = False,
    clean_index: bool = False,
    workers: int = 4,
) -> dict[str, Any]:
    load_otter_env()
    docs_sha, split_sha = verify_freeze_manifest(split_name)
    is_holdout = split_name.startswith("holdout")
    items: list[dict[str, Any]] = json.loads((SPLITS_DIR / f"{split_name}.json").read_text(encoding="utf-8"))
    qa_model = os.environ.get("OTTER_MODEL", "deepseek-flash")

    out_dir = BASE_DIR / "experiments" / run_name
    out_dir.mkdir(parents=True, exist_ok=True)

    # ── 分支 A：闭卷裸考防污染检验（不挂 RAG）──
    if mode == "closed_book":
        rows: list[dict[str, Any]] = []
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futs = {
                pool.submit(_call_qa_llm, q["question"], None, qa_model): q
                for q in items
            }
            for fut in as_completed(futs):
                q = futs[fut]
                ans, pt, ct, ms = fut.result()
                ok = score_answer_deterministic(ans, q["answer_must_contain"], q.get("answer_must_not_contain", []))
                rows.append({
                    "qid": q["qid"], "category": q["category"],
                    "qa_pass": int(ok), "latency_ms": round(ms, 1),
                    "prompt_tokens": pt, "completion_tokens": ct,
                    "answer": "" if is_holdout else ans[:200],
                })
        rows.sort(key=lambda r: r["qid"])
        pass_cnt = sum(r["qa_pass"] for r in rows)
        summary = {
            "mode": "closed_book", "split": split_name, "n": len(rows),
            "docs_sha256": docs_sha, "split_sha256": split_sha, "qa_model": qa_model,
            "qa_accuracy": round(pass_cnt / len(rows), 4),
            "qa_pass_count": pass_cnt,
            "anti_contamination_gate": "PASS" if (pass_cnt / len(rows)) <= 0.02 else "FAIL",
            "total_tokens": sum(r["prompt_tokens"] + r["completion_tokens"] for r in rows),
        }
        with (out_dir / "results.csv").open("w", encoding="utf-8", newline="") as f:
            w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
            w.writeheader()
            w.writerows(rows)
        (out_dir / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return summary

    # ── 分支 B：RAG 检索（+ 可选端到端问答）──
    from otter.rag import (
        EmbeddingClient,
        _DOC_INDEX,
        build_embed_client_from_env,
        build_rewrite_fn_from_env,
        doc_hybrid_search,
    )

    if clean_index:
        rag_dir = DOCS_DIR / ".otter" / "rag"
        if rag_dir.exists():
            shutil.rmtree(rag_dir)
        _DOC_INDEX.pop(DOCS_DIR.resolve(), None)

    embed_client = None
    if mode != "lexical":
        if embed_model:
            base = os.environ.get("OTTER_EMBED_BASE_URL", "http://localhost:11434/v1")
            key = os.environ.get("OTTER_EMBED_API_KEY") or os.environ.get("OTTER_API_KEY", "ollama")
            embed_client = EmbeddingClient(base, key, embed_model)
        else:
            embed_client = build_embed_client_from_env()
        if embed_client is None:
            raise RuntimeError("hybrid 模式需要有效的 Embedding 配置")

    rerank_fn = None
    if use_rerank:
        os.environ.setdefault("HF_ENDPOINT", "https://hf-mirror.com")
        from sentence_transformers import CrossEncoder

        ce = CrossEncoder("BAAI/bge-reranker-v2-m3", max_length=320)

        async def _rerank(query: str, documents: list[str]) -> list[int]:
            # CPU 环境下对粗排 top-10 做交叉编码器精排，兼顾可控耗时与同口径排序收益测量
            sub = documents[:10]
            ranked = ce.rank(query, sub, return_documents=False)
            return [int(r["corpus_id"]) for r in ranked]

        rerank_fn = _rerank

    rewrite_fn = None
    if use_rewrite:
        os.environ.setdefault("OTTER_QUERY_REWRITE_MODEL", qa_model)
        rewrite_fn = build_rewrite_fn_from_env()

    # 1. 顺序跑检索（首题含索引预热；单题记录纯查询时延；同时拿到每题上下文供后续并发 QA）
    retrieval_rows: list[dict[str, Any]] = []
    qa_inputs: list[tuple[dict[str, Any], str]] = []
    t_index_start = time.perf_counter()

    for idx, q in enumerate(items, 1):
        t0 = time.perf_counter()
        hits = await doc_hybrid_search(
            DOCS_DIR, q["question"], limit=limit,
            embed_client=embed_client, rerank_fn=rerank_fn, rewrite_fn=rewrite_fn,
        )
        ret_ms = (time.perf_counter() - t0) * 1000.0
        gold_doc = q["gold_doc"]
        gold_anchor_norm = _norm_str(q["gold_anchor"])

        doc_rank = next((i for i, h in enumerate(hits, 1) if h.key.split("#", 1)[0] == gold_doc), None)
        anchor_rank = next(
            (i for i, h in enumerate(hits, 1)
             if h.key.split("#", 1)[0] == gold_doc and gold_anchor_norm in _norm_str(h.text)),
            None,
        )
        # 与生产 DocSearchTool.run 同口径拼装返回上下文（自动读取 otter.rag.SNIPPET_MAX_CHARS，兼容旧版回退 400）
        import otter.rag as _rag_mod
        snippet_limit = int(getattr(_rag_mod, "SNIPPET_MAX_CHARS", 400))
        context_text = "\n\n".join(f"◆ {h.key}\n{h.text[:snippet_limit]}" for h in hits) if hits else "(无检索结果)"
        qa_inputs.append((q, context_text))

        row = {
            "qid": q["qid"],
            "category": q["category"],
            "doc_hit": int(doc_rank is not None),
            "doc_mrr": round(1.0 / doc_rank, 4) if doc_rank else 0.0,
            "anchor_hit": int(anchor_rank is not None),
            "anchor_mrr": round(1.0 / anchor_rank, 4) if anchor_rank else 0.0,
            "retrieval_ms": round(ret_ms, 1),
            "qa_pass": -1,
            "qa_ms": 0.0,
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "top_keys": "" if is_holdout else "|".join(h.key for h in hits),
        }
        retrieval_rows.append(row)
        if is_holdout:
            if idx % 10 == 0 or idx == len(items):
                print(f"[HOLDOUT SILENT] retrieval={idx}/{len(items)}", flush=True)
        else:
            print(
                f"[{idx:02d}/{len(items):02d}] {q['qid']} ({q['category']:18s}) "
                f"doc={row['doc_hit']} anchor={row['anchor_hit']} mrr={row['anchor_mrr']:.2f} ms={ret_ms:.0f}",
                flush=True,
            )

    total_ret_s = time.perf_counter() - t_index_start

    # 2. 若开启 --with-qa，并发跑端到端问答并做确定性判分
    if with_qa:
        row_by_qid = {r["qid"]: r for r in retrieval_rows}
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futs = {
                pool.submit(_call_qa_llm, q["question"], ctx, qa_model): q
                for q, ctx in qa_inputs
            }
            for fut in as_completed(futs):
                q = futs[fut]
                ans, pt, ct, qa_ms = fut.result()
                ok = score_answer_deterministic(
                    ans, q["answer_must_contain"], q.get("answer_must_not_contain", [])
                )
                r = row_by_qid[q["qid"]]
                r["qa_pass"] = int(ok)
                r["qa_ms"] = round(qa_ms, 1)
                r["prompt_tokens"] = pt
                r["completion_tokens"] = ct

    # 3. 写 results.csv 与 summary.json
    with (out_dir / "results.csv").open("w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(retrieval_rows[0].keys()))
        w.writeheader()
        w.writerows(retrieval_rows)

    n = len(retrieval_rows)
    # 剔除第 1 题可能含首次全量建库耗时，稳态延迟按第 2~N 题统计
    steady_ms = [r["retrieval_ms"] for r in retrieval_rows[1:]] or [r["retrieval_ms"] for r in retrieval_rows]
    by_cat: dict[str, Any] = {}
    for cat in sorted({r["category"] for r in retrieval_rows}):
        sub = [r for r in retrieval_rows if r["category"] == cat]
        by_cat[cat] = {
            "n": len(sub),
            "doc_recall": round(sum(r["doc_hit"] for r in sub) / len(sub), 4),
            "anchor_recall": round(sum(r["anchor_hit"] for r in sub) / len(sub), 4),
            "anchor_mrr": round(sum(r["anchor_mrr"] for r in sub) / len(sub), 4),
        }
        if with_qa:
            by_cat[cat]["qa_accuracy"] = round(sum(r["qa_pass"] for r in sub) / len(sub), 4)

    summary: dict[str, Any] = {
        "run_name": run_name,
        "mode": mode,
        "split": split_name,
        "n": n,
        "docs_sha256": docs_sha,
        "split_sha256": split_sha,
        "embed_model": getattr(embed_client, "model", None) if embed_client else None,
        "use_rerank": use_rerank,
        "use_rewrite": use_rewrite,
        "retrieval": {
            "doc_recall_at_k": round(sum(r["doc_hit"] for r in retrieval_rows) / n, 4),
            "anchor_recall_at_k": round(sum(r["anchor_hit"] for r in retrieval_rows) / n, 4),
            "doc_mrr": round(sum(r["doc_mrr"] for r in retrieval_rows) / n, 4),
            "anchor_mrr": round(sum(r["anchor_mrr"] for r in retrieval_rows) / n, 4),
            "total_elapsed_s": round(total_ret_s, 2),
            "steady_p50_ms": round(_percentile(steady_ms, 0.50), 1),
            "steady_p95_ms": round(_percentile(steady_ms, 0.95), 1),
        },
        "by_category": by_cat,
    }
    if with_qa:
        tot_pt = sum(r["prompt_tokens"] for r in retrieval_rows)
        tot_ct = sum(r["completion_tokens"] for r in retrieval_rows)
        cost_usd = (tot_pt * 0.27 + tot_ct * 1.10) / 1_000_000.0
        summary["end_to_end_qa"] = {
            "qa_model": qa_model,
            "qa_accuracy": round(sum(r["qa_pass"] for r in retrieval_rows) / n, 4),
            "qa_pass_count": sum(r["qa_pass"] for r in retrieval_rows),
            "total_tokens": tot_pt + tot_ct,
            "cost_rmb_est": round(cost_usd * 7.25, 4),
        }

    (out_dir / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print("\n=== SUMMARY ===")
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return summary


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--probes", action="store_true", help="运行 4 项工程健壮性红线探针")
    ap.add_argument("--split", default="dev_20", choices=["dev_20", "holdout_30"])
    ap.add_argument("--mode", default="hybrid", choices=["closed_book", "lexical", "hybrid"])
    ap.add_argument("--run-name", default="")
    ap.add_argument("--limit", type=int, default=5)
    ap.add_argument("--embed-model", default=None)
    ap.add_argument("--with-qa", action="store_true")
    ap.add_argument("--rerank", action="store_true")
    ap.add_argument("--rewrite", action="store_true")
    ap.add_argument("--clean-index", action="store_true")
    ap.add_argument("--workers", type=int, default=4)
    args = ap.parse_args()

    if args.probes:
        res = asyncio.run(run_engineering_probes())
        print(json.dumps(res, ensure_ascii=False, indent=2))
        if args.run_name:
            out = BASE_DIR / "experiments" / f"{args.run_name}.json"
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(json.dumps(res, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return

    run_name = args.run_name or f"{args.split}_{args.mode}"
    asyncio.run(
        run_eval(
            split_name=args.split,
            mode=args.mode,
            run_name=run_name,
            limit=args.limit,
            embed_model=args.embed_model,
            with_qa=args.with_qa,
            use_rerank=args.rerank,
            use_rewrite=args.rewrite,
            clean_index=args.clean_index,
            workers=args.workers,
        )
    )


if __name__ == "__main__":
    main()
