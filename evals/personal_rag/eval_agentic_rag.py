"""方案 1：真 Agentic RAG 端到端闭环评测脚本（零改动复用 otter.loop.AgentLoop）。

对比目标：
- 单轮固定 RAG（eval_personal_rag.py，固定搜一次 Top-5 直接回答）
- vs `otter` 真 Agentic RAG（挂载 doc_search + read_file + grep + glob 四件只读工具，
  让 Agent 面对跨语言英文配置 / 长 CSV 多行过滤等顽固 Badcase 时自主多轮补查与展开原文）。

铁律：
- 100% 复用 eval_personal_rag.py 的确定性答案判分器 score_answer_deterministic（零 LLM-as-a-Judge）；
- 自动核验 FREEZE_MANIFEST.md SHA-256；Holdout 30 全程静默模式，不打印题干与答案详情。
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import json
import math
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from build_dataset import BASE_DIR, DOCS_DIR, SPLITS_DIR  # noqa: E402
from eval_personal_rag import (  # noqa: E402
    load_otter_env,
    score_answer_deterministic,
    verify_freeze_manifest,
)

# 专属只读知识库 Agent 系统提示（通用工作流，绝不含任何题干或文件名硬规则）
_AGENTIC_RAG_SYSTEM = """你是本地个人知识库助手 otter，配备了 doc_search、glob、grep、read_file 四个只读检索工具。

检索与作答规范：
1. 优先调用 doc_search 在给定知识库目录中做语义+词法混合检索；
2. 如果首轮检索结果没有直接包含所需信息（例如跨语言英文配置、表格多行状态过滤、或长文档上下文被截断），请主动使用 glob 查看目录结构、用 grep 精确搜索关键词（必要时尝试中英文同义关键词），并用 read_file 读取对应文件确认原文；
3. 若发现同一规则存在多个日期版本，以最新生效日期版本为准；
4. 拿到确切原文依据后立即简洁作答，直接给出准确数值、代号、名称或规则；不要多余客套，不要编造。"""


def _percentile(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    xs = sorted(values)
    k = (len(xs) - 1) * p
    f, c = math.floor(k), math.ceil(k)
    return float(xs[f] if f == c else xs[f] * (c - k) + xs[c] * (k - f))


async def _run_single_task(
    item: dict[str, Any],
    model: str,
    max_steps: int,
    is_holdout: bool,
    sem: asyncio.Semaphore,
) -> dict[str, Any]:
    """在独立临时 Store 与只读工具注册表下运行 otter 真实 AgentLoop 完成单题。"""
    from otter.loop import AgentLoop
    from otter.models import build_adapter
    from otter.models.types import Message
    from otter.rag import DocSearchTool
    from otter.store import Store
    from otter.tools.base import ToolRegistry
    from otter.tools.builtin import GlobTool, GrepTool, ReadFileTool

    async with sem:
        t0 = time.perf_counter()
        tool_seq: list[str] = []

        async def _on_event(kind: str, payload: dict[str, Any]) -> None:
            # 监听 otter AgentLoop 的 TOOL_STARTED 事件，精确记录 Agentic RAG 多轮轨迹
            if kind == "TOOL_STARTED" and isinstance(payload, dict):
                name = str(payload.get("name") or "")
                if name:
                    tool_seq.append(name)

        registry = ToolRegistry()
        for t in (DocSearchTool(), ReadFileTool(), GrepTool(), GlobTool()):
            t.deferred = False  # 四个知识库核心只读工具直接常驻，避免无谓的 tool_search 往返
            registry.register(t)

        adapter = build_adapter(
            os.environ.get("OTTER_BASE_URL", "https://api.deepseek.com"),
            os.environ.get("OTTER_API_KEY", ""),
            model,
        )

        with tempfile.TemporaryDirectory() as td:
            store = Store(Path(td) / "eval.sqlite")
            await store.open()
            try:
                run_id = await store.new_run(f"agentic_rag:{item['qid']}")
                loop = AgentLoop(
                    adapter=adapter,
                    registry=registry,
                    store=store,
                    on_event=_on_event,
                    git_auto=False,
                    memory_bundle=None,
                    base_system=_AGENTIC_RAG_SYSTEM,
                )
                user_msg = Message(
                    role="user",
                    content=f"知识库目录：{DOCS_DIR}\n\n问题：{item['question']}",
                )
                res = await loop.run([], user_msg, run_id=run_id, max_steps=max_steps)
            finally:
                await store.close()

        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        answer = (res.final_text or "").strip()
        qa_pass = score_answer_deterministic(
            answer,
            item["answer_must_contain"],
            item.get("answer_must_not_contain", []),
        )
        pt = int(res.usage.input_tokens or 0)
        ct = int(res.usage.output_tokens or 0)
        return {
            "qid": item["qid"],
            "category": item["category"],
            "qa_pass": int(qa_pass),
            "steps": int(res.steps),
            "model_calls": int(res.model_calls),
            "tool_calls": int(res.tool_calls),
            "tool_seq": ">".join(tool_seq),
            "used_fallback_tools": int(any(t != "doc_search" for t in tool_seq)),
            "stop_reason": res.stop_reason,
            "latency_ms": round(elapsed_ms, 1),
            "prompt_tokens": pt,
            "completion_tokens": ct,
            "answer": "" if is_holdout else answer[:240],
        }


async def run_agentic_eval(
    split_name: str,
    run_name: str,
    embed_model: str = "qwen3-embedding:0.6b",
    max_steps: int = 8,
    workers: int = 4,
    clean_index: bool = False,
) -> dict[str, Any]:
    load_otter_env()
    docs_sha, split_sha = verify_freeze_manifest(split_name)
    is_holdout = split_name.startswith("holdout")

    # 强制把当前评测指定的 Embedding 模型注入环境，供 DocSearchTool 读取
    os.environ["OTTER_EMBED_MODEL"] = embed_model
    os.environ.setdefault("OTTER_EMBED_BASE_URL", "http://localhost:11434/v1")
    qa_model = os.environ.get("OTTER_MODEL", "deepseek-flash")

    from otter.rag import _DOC_INDEX, build_embed_client_from_env, doc_hybrid_search

    if clean_index:
        rag_dir = DOCS_DIR / ".otter" / "rag"
        if rag_dir.exists():
            shutil.rmtree(rag_dir)
        _DOC_INDEX.pop(DOCS_DIR.resolve(), None)

    # 并发前先预热一次索引，确保 docs.sqlite 已以目标 embed_model 建库完毕，防止并发首次建库写锁冲突
    t_warm = time.perf_counter()
    await doc_hybrid_search(DOCS_DIR, "预热索引", limit=1, embed_client=build_embed_client_from_env())
    warm_s = round(time.perf_counter() - t_warm, 2)

    items: list[dict[str, Any]] = json.loads((SPLITS_DIR / f"{split_name}.json").read_text(encoding="utf-8"))
    sem = asyncio.Semaphore(max(1, workers))

    t_all = time.perf_counter()
    tasks = [
        asyncio.create_task(_run_single_task(item, qa_model, max_steps, is_holdout, sem))
        for item in items
    ]
    rows: list[dict[str, Any]] = []
    done = 0
    for fut in asyncio.as_completed(tasks):
        row = await fut
        rows.append(row)
        done += 1
        if is_holdout:
            if done % 10 == 0 or done == len(items):
                print(f"[HOLDOUT SILENT] agentic_rag={done}/{len(items)}", flush=True)
        else:
            print(
                f"[{done:02d}/{len(items):02d}] {row['qid']} ({row['category']:18s}) "
                f"qa={row['qa_pass']} steps={row['steps']} tools={row['tool_calls']} "
                f"seq={row['tool_seq']} ms={row['latency_ms']:.0f}",
                flush=True,
            )

    rows.sort(key=lambda r: r["qid"])
    total_s = round(time.perf_counter() - t_all, 2)

    out_dir = BASE_DIR / "experiments" / run_name
    out_dir.mkdir(parents=True, exist_ok=True)
    with (out_dir / "results.csv").open("w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)

    n = len(rows)
    latencies = [r["latency_ms"] for r in rows]
    tot_pt = sum(r["prompt_tokens"] for r in rows)
    tot_ct = sum(r["completion_tokens"] for r in rows)
    cost_usd = (tot_pt * 0.27 + tot_ct * 1.10) / 1_000_000.0

    by_cat: dict[str, Any] = {}
    for cat in sorted({r["category"] for r in rows}):
        sub = [r for r in rows if r["category"] == cat]
        by_cat[cat] = {
            "n": len(sub),
            "qa_accuracy": round(sum(r["qa_pass"] for r in sub) / len(sub), 4),
            "avg_steps": round(sum(r["steps"] for r in sub) / len(sub), 2),
            "fallback_rate": round(sum(r["used_fallback_tools"] for r in sub) / len(sub), 4),
        }

    summary = {
        "run_name": run_name,
        "mode": "agentic_rag",
        "split": split_name,
        "n": n,
        "docs_sha256": docs_sha,
        "split_sha256": split_sha,
        "qa_model": qa_model,
        "embed_model": embed_model,
        "max_steps": max_steps,
        "index_warmup_s": warm_s,
        "total_elapsed_s": total_s,
        "end_to_end_qa": {
            "qa_accuracy": round(sum(r["qa_pass"] for r in rows) / n, 4),
            "qa_pass_count": sum(r["qa_pass"] for r in rows),
            "avg_steps": round(sum(r["steps"] for r in rows) / n, 2),
            "avg_tool_calls": round(sum(r["tool_calls"] for r in rows) / n, 2),
            "fallback_tool_rate": round(sum(r["used_fallback_tools"] for r in rows) / n, 4),
            "p50_latency_ms": round(_percentile(latencies, 0.50), 1),
            "p95_latency_ms": round(_percentile(latencies, 0.95), 1),
            "total_prompt_tokens": tot_pt,
            "total_completion_tokens": tot_ct,
            "total_tokens": tot_pt + tot_ct,
            "cost_rmb_est": round(cost_usd * 7.25, 4),
        },
        "by_category": by_cat,
    }
    (out_dir / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print("\n=== AGENTIC RAG SUMMARY ===")
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return summary


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--split", default="dev_20", choices=["dev_20", "holdout_30"])
    ap.add_argument("--run-name", default="")
    ap.add_argument("--embed-model", default="qwen3-embedding:0.6b")
    ap.add_argument("--max-steps", type=int, default=8)
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--clean-index", action="store_true")
    a = ap.parse_args()
    run_name = a.run_name or f"{a.split}_agentic_rag_qwen3"
    asyncio.run(
        run_agentic_eval(
            split_name=a.split,
            run_name=run_name,
            embed_model=a.embed_model,
            max_steps=a.max_steps,
            workers=a.workers,
            clean_index=a.clean_index,
        )
    )


if __name__ == "__main__":
    main()
