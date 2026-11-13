"""长线任务中断注入验证的进程载体(2026-11-14)。

被 evals/test_resume.py 当子进程驱动的两用跑法:
  start  <workspace> <plan.json> <task_no>   创建并执行长线任务(确定性 id,供 resume 定位)
  resume <workspace> <plan.json> <task_no>   从最新步级位点恢复续跑

模型侧用脚本回放 adapter(按"请求里已出现的 write_file 工具结果条数"定位续放
位置,天然与位点对齐),不触网不耗 key;工具层用真实 write_file,产物逐字可验。
每步间留固定延时,给外层注入进程留出 kill 窗口。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import sys
import time
from pathlib import Path

STEP_DELAY = 0.15  # 每步固定延时:注入方按位点文件出现时机 kill,窗口必须够宽


def task_id_for(no: int) -> str:
    """确定性任务 id(同号任务跨进程同 id,resume 侧无需传递真实 uuid)。"""
    return hashlib.sha256(f"longtask-probe-{no}".encode()).hexdigest()


class ScriptedAdapter:
    """按计划回放的假模型:第 j 次请求回放第 j 步的工具调用,j 超出后回放终答。

    定位依据 = 请求视图里 role=tool 且 name=write_file 的消息条数(与步级位点
    的全局步号语义一致),恢复进程载入历史后自动从断点步续放。"""

    def __init__(self, task: dict) -> None:
        self.steps = task["steps"]
        self.final = task["final"]
        self.calls = 0

    async def complete_stream(self, messages, tools=None, on_text_delta=None):
        done = sum(1 for m in messages
                   if m.role == "tool" and getattr(m, "name", "") == "write_file")
        time.sleep(STEP_DELAY)
        self.calls += 1
        from otter.models.types import ModelResponse, ToolCall

        if done < len(self.steps):
            s = self.steps[done]
            return ModelResponse(tool_calls=[
                ToolCall(id=f"c{done + 1}", name="write_file",
                         arguments={"path": s["path"], "content": s["content"]})
            ])
        resp = ModelResponse(content=self.final)
        if on_text_delta and resp.content:
            on_text_delta(resp.content)
        return resp


async def run_scenario(task: dict, ts, tid: str, resume: bool):
    """单事件循环内完成装配与执行(aiosqlite 连接绑 loop,不得跨 asyncio.run 复用)。"""
    from otter.loop import AgentLoop
    from otter.longtask import run_long_task
    from otter.store import Store
    from otter.tools.base import ToolRegistry
    from otter.tools.builtin import WriteFileTool

    store = Store()
    await store.open()
    registry = ToolRegistry()
    registry.register(WriteFileTool())
    loop = AgentLoop(ScriptedAdapter(task), registry, store, git_auto=False)
    return await run_long_task(loop, store, ts, tid,
                               max_steps=task.get("max_steps", 30), resume=resume)


def main() -> int:
    if len(sys.argv) < 5 or sys.argv[3] not in ("start", "resume"):
        print(__doc__)
        return 2
    _, workspace, plan_path, action, no_str = sys.argv
    no = int(no_str)
    os.chdir(workspace)  # 工作区切换在前:.otter 状态与产物路径全部落 workspace
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # 仓库根进 path(任意 cwd 可跑)

    plan = json.loads(Path(plan_path).read_text(encoding="utf-8"))
    task = next(t for t in plan["tasks"] if t["no"] == no)

    from otter.longtask import LongTaskStore, check_resumable, run_long_task

    ts = LongTaskStore()
    tid = task_id_for(no)

    if action == "start":
        ts.create(task["goal"], tid, os.getpid())
        resume = False
    else:
        rec = ts.load_all().get(tid)
        if rec is None:
            print(f"[resume_proc] 任务不存在:{tid[:8]}")
            return 2
        reason = check_resumable(rec)
        if reason is not None:
            print(f"[resume_proc] 不可恢复:{reason}")
            return 2
        resume = True

    result = asyncio.run(run_scenario(task, ts, tid, resume))
    print(f"[resume_proc] task{no} {action} -> ok={result.ok} reason={result.stop_reason}")
    return 0 if result.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
