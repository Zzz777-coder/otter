#!/usr/bin/env python3
"""GAIA transcript → GUI 会话库导入(2026-11-04)。

背景:eval 任务的消息写进临时工作区的临时库且成功任务即焚(run_evals.py 设计),
GUI 会话侧栏看不到评测内容。本脚本把逐题问答落盘文件(gaia_tasks-transcript.jsonl)
经 Store 官方 API 写进 GUI 用的 ~/otter/.otter/otter.db——前端侧栏即可点开每题对话。
不修改任何 otter 现有代码,只调用公开接口;副作用仅新增 [GAIA] 前缀会话。

用法:
    .venv/bin/python evals/gaia_import_frontend.py           # 导入(重复执行会被幂等拦截)
    .venv/bin/python evals/gaia_import_frontend.py --undo   # 撤销:删除全部 [GAIA] 会话及其消息
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

EVALS_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(EVALS_DIR.parent))  # 源码树直导 otter 包(与 run_evals 同款)

from otter.models.types import Message  # noqa: E402
from otter.store import Store  # noqa: E402

# GUI 实际读的库(2026-11-04 探测:全盘唯一 otter.db,3.9MB/19 条历史会话)
DB_PATH = EVALS_DIR.parent / ".otter" / "otter.db"
SRC = EVALS_DIR / "gaia_tasks-transcript.jsonl"
PREFIX = "[GAIA]"


async def count_imported(store: Store) -> int:
    async with store._db.execute(  # noqa: SLF001 独立脚本借私有连接做只读计数
            "SELECT COUNT(*) FROM conversations WHERE title LIKE ?", (PREFIX + "%",)) as cur:
        return int((await cur.fetchone())[0])


async def run_import() -> int:
    recs = [json.loads(l) for l in SRC.read_text(encoding="utf-8").splitlines() if l.strip()]
    store = Store(db_path=DB_PATH)
    await store.open()
    if await count_imported(store):
        print(f"库中已有 [GAIA] 会话,拒绝重复导入;如需重导先执行 --undo")
        await store.close()
        return 2
    ok_n = 0
    for r in recs:
        # 会话标题一眼可见对错(侧栏列表即评测结果页)
        mark = "✅" if r["ok"] else "❌"
        cid = await store.new_conversation(title=f"{PREFIX} {r['id']} {mark}")
        run_id = await store.new_run()
        await store.append_message(Message(role="user", content=r["prompt"]), 1, run_id, cid)
        # 评注与 agent 原文用分隔线区分,不混淆"agent 说过什么"
        note = (f"\n\n---\n📝 评注(评测器,非 agent 输出):标准答案 {r.get('expected')!r}"
                f" · 判卷{'通过' if r['ok'] else '未过'} · {r.get('latency_s')}s"
                f" · {r.get('steps')} 步 · stop={r.get('stop_reason')}")
        await store.append_message(
            Message(role="assistant", content=(r.get("answer") or "") + note), 2, run_id, cid)
        await store.finish_run(run_id, "done", r.get("stop_reason") or "?")
        ok_n += 1 if r["ok"] else 0
    print(f"导入 {len(recs)} 个会话到 {DB_PATH}(其中 ✅ {ok_n} / ❌ {len(recs) - ok_n})")
    print(f"GUI 侧栏即可查看;撤销:.venv/bin/python evals/gaia_import_frontend.py --undo")
    await store.close()
    return 0


async def run_undo() -> int:
    store = Store(db_path=DB_PATH)
    await store.open()
    n = await count_imported(store)
    if not n:
        print("没有可撤销的 [GAIA] 会话")
        await store.close()
        return 0
    # 先圈定精确集合再删(子表→主表),runs 不清会残留成历史页 "Run #N" 兜底行
    async with store._db.execute(  # noqa: SLF001 撤销属维护操作,直接 SQL 最简
            "SELECT id FROM conversations WHERE title LIKE ?", (PREFIX + "%",)) as cur:
        cids = [r[0] for r in await cur.fetchall()]
    placeholders = ",".join("?" * len(cids))
    async with store._db.execute(
            f"SELECT DISTINCT run_id FROM messages WHERE conversation_id IN ({placeholders})", cids) as cur:
        run_ids = [r[0] for r in await cur.fetchall() if r[0] is not None]
    if run_ids:
        rp = ",".join("?" * len(run_ids))
        await store._db.execute(f"DELETE FROM events WHERE run_id IN ({rp})", run_ids)
        await store._db.execute(f"DELETE FROM runs WHERE id IN ({rp})", run_ids)
    await store._db.execute(
        f"DELETE FROM messages WHERE conversation_id IN ({placeholders})", cids)
    await store._db.execute(
        f"DELETE FROM conversations WHERE id IN ({placeholders})", cids)
    await store._db.commit()
    print(f"已删除 {n} 个 [GAIA] 会话(含其消息/事件/runs)")
    await store.close()
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="GAIA transcript 导入/撤销 GUI 会话库")
    parser.add_argument("--undo", action="store_true", help="删除全部 [GAIA] 前缀会话")
    args = parser.parse_args()
    return asyncio.run(run_undo() if args.undo else run_import())


if __name__ == "__main__":
    raise SystemExit(main())
