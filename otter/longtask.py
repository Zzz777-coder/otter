"""长线任务(v0.7,2026-11-14)——小时级任务的后台执行、步级位点与断点续跑。

四件套(全部进程内单机实现;刻意不做分布式队列、Web 管理界面、优先级调度——
单机单用户场景,线程+落盘状态足够,过度工程反成负资产):
① TaskRecord 状态机:index.jsonl 事件溯源式追加(进程死了记录仍在,坏行容错),
   任务工作区 .otter/longtasks/<id>/ 存步级位点文件;
② 后台执行:线程内驱动既有 agent 循环本体(循环不改写,位点经回调注入);
③ 步级位点:每步工具轮收尾把"步边界上的合法消息序列+摘要状态"原子落盘
   (临时文件+rename+fsync,kill -9 安全);
④ 恢复语义:resume 读最新位点重建上下文,新 Run 承接续跑(不复活旧 Run,
   与既有 --resume 同语义);步骤幂等依赖工具层既有保障(写盘覆盖式、
   命令整组收割),位点必落在工具轮收尾,重放天然从步边界开始。

与 task.py(v0.3 任务事实系统)是两个层面的东西:那边管"计划事实的权威源",
这边管"执行进程的生命周期与断点",目录与数据互不相交。
"""

from __future__ import annotations

import asyncio
import json
import os
import threading
import time
from dataclasses import dataclass, field, asdict
from pathlib import Path

from otter.context.summarizer import ConversationSummary
from otter.loop import MODE_NORMAL, AgentLoop, SummaryState
from otter.models.types import Message, ToolCall

# 任务状态机(running 执行中 / paused 进程退出但位点在 / done 正常完成 / failed 异常终止)
LT_RUNNING = "running"
LT_PAUSED = "paused"
LT_DONE = "done"
LT_FAILED = "failed"


def _now() -> float:
    return time.time()


def _pid_alive(pid: int | None) -> bool:
    """探测 pid 是否存活(POSIX 零信号探测;异常一律按"不在了"处理,
    恢复侧宁可放行接管也不误拒——resume 后位点覆盖是幂等的)。"""
    if not pid or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # 存在但属别的用户:按活着处理,避免误接管
    except OSError:
        return False


# ── TaskRecord 状态机(状态外置:index.jsonl + 任务工作区)──────────────

@dataclass
class TaskRecord:
    """长线任务的持久化记录:进程死了它还在,恢复的事实源。"""

    task_id: str
    goal: str
    status: str = LT_RUNNING
    created: float = field(default_factory=_now)
    updated: float = field(default_factory=_now)
    step_cursor: int = 0                 # 全局累积步号(resume 续跑不归零,位点文件名单调递增)
    checkpoint_path: str = ""            # 最新位点相对路径(steps/000003.json)
    pid: int = 0                         # 最近一次执行进程(kill -9 后按此探活决定能否接管)
    note: str = ""                       # 终态备注(final 摘要 / 失败原因,截断 200 字)

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> "TaskRecord":
        # 容错构造:未知字段忽略、缺失字段走默认(历史行结构变化时旧记录仍可读)
        return cls(
            task_id=str(d.get("task_id") or ""),
            goal=str(d.get("goal") or ""),
            status=str(d.get("status") or LT_RUNNING),
            created=float(d.get("created") or _now()),
            updated=float(d.get("updated") or _now()),
            step_cursor=int(d.get("step_cursor") or 0),
            checkpoint_path=str(d.get("checkpoint_path") or ""),
            pid=int(d.get("pid") or 0),
            note=str(d.get("note") or ""),
        )


class LongTaskStore:
    """长线任务落盘:index.jsonl(追加写)+ 每任务工作区(位点文件)。

    追加写是刻意选择:kill -9 任何时刻落下,最坏损失最后一行未刷数据,
    整体索引不会写坏(坏行读取侧跳过);覆盖写则有整文件损坏风险。"""

    def __init__(self, root: Path | None = None) -> None:
        # 根目录默认绑 cwd(与 .otter 下其他数据同口径;测试注入显式 root)
        self.root = root or (Path.cwd() / ".otter" / "longtasks")

    @property
    def index_path(self) -> Path:
        return self.root / "index.jsonl"

    def task_dir(self, task_id: str) -> Path:
        return self.root / task_id

    def steps_dir(self, task_id: str) -> Path:
        return self.task_dir(task_id) / "steps"

    def create(self, goal: str, task_id: str, pid: int) -> TaskRecord:
        """新建任务记录(首行即 running,工作区目录一并建好)。"""
        rec = TaskRecord(task_id=task_id, goal=goal, status=LT_RUNNING, pid=pid)
        self.steps_dir(task_id).mkdir(parents=True, exist_ok=True)
        self.append(rec)
        return rec

    def append(self, record: TaskRecord) -> None:
        """状态外置的唯一写入口:追加一行全量记录并强制刷盘。"""
        self.root.mkdir(parents=True, exist_ok=True)
        record.updated = _now()
        with open(self.index_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(record.to_dict(), ensure_ascii=False) + "\n")
            f.flush()
            os.fsync(f.fileno())  # kill -9 前最后一行也必须已在盘上

    def load_all(self) -> dict[str, TaskRecord]:
        """读全部任务:逐行解析,坏行跳过(截断尾行不毁索引),同 id 后行覆盖前行。"""
        if not self.index_path.exists():
            return {}
        out: dict[str, TaskRecord] = {}
        with open(self.index_path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    d = json.loads(line)
                except json.JSONDecodeError:
                    continue  # 追加被 kill -9 截断的尾行:丢弃即可,前一行仍生效
                tid = str(d.get("task_id") or "")
                if tid:
                    out[tid] = TaskRecord.from_dict(d)
        return out

    def resolve(self, prefix: str) -> TaskRecord | None:
        """按 id 前缀定位任务(CLI 输入短 id 用;歧义/未命中返回 None 由调用方提示)。"""
        prefix = prefix.strip().lower()
        if not prefix:
            return None
        hits = [r for tid, r in self.load_all().items() if tid.lower().startswith(prefix)]
        return hits[0] if len(hits) == 1 else None

    def latest_step(self, task_id: str) -> int:
        """工作区里已落盘的最大全局步号(恢复起点;无位点=0)。"""
        steps = self.steps_dir(task_id)
        if not steps.exists():
            return 0
        best = 0
        for p in steps.glob("*.json"):
            try:
                best = max(best, int(p.stem))
            except ValueError:
                continue  # 非数字文件名(人工放置等):忽略
        return best


# ── 步级位点:消息序列的序列化与原子落盘──────────────────────────────

def _dump_messages(messages: list[Message]) -> list[dict]:
    """消息 → JSON 行结构与持久层同字段口径(role/content/tool_calls/tool_call_id/name)。"""
    return [
        {
            "role": m.role,
            "content": m.content,
            "tool_calls": [
                {"id": t.id, "name": t.name, "arguments": t.arguments} for t in m.tool_calls
            ],
            "tool_call_id": m.tool_call_id,
            "name": m.name,
            # 2026-12-04 多模态:图片附件随位点落盘(resume 后带图对话不丢图);
            # 空列表不落键,与旧位点文件保持字段兼容
            **({"images": m.images} if getattr(m, "images", None) else {}),
        }
        for m in messages
    ]


def _load_messages(rows: list[dict]) -> list[Message]:
    out: list[Message] = []
    for r in rows or []:
        tcs = [
            ToolCall(id=t.get("id") or "", name=t.get("name") or "",
                     arguments=t.get("arguments") or {})
            for t in (r.get("tool_calls") or [])
        ]
        # 2026-12-04 多模态:还原图片附件(旧位点文件无该键 = 空列表,语义不变)
        out.append(Message(role=r.get("role") or "user", content=r.get("content"),
                           tool_calls=tcs, tool_call_id=r.get("tool_call_id"),
                           name=r.get("name"), images=list(r.get("images") or [])))
    return out


def _dump_summary_state(state: SummaryState) -> dict:
    """摘要状态(水位/次数/滚动摘要)随位点一并保存——resume 后压缩不从头再来。"""
    return {
        "covered": state.covered,
        "compressions": state.compressions,
        "summary": state.summary.model_dump() if state.summary else None,
    }


def _load_summary_state(d: dict | None) -> SummaryState:
    if not d:
        return SummaryState()
    summary = None
    if d.get("summary"):
        try:
            summary = ConversationSummary.model_validate(d["summary"])
        except Exception:
            summary = None  # 摘要结构不认识:丢摘要保水位,恢复侧最坏多付一次压缩
    return SummaryState(summary=summary, covered=int(d.get("covered") or 0),
                        compressions=int(d.get("compressions") or 0))


def save_step_checkpoint(store: LongTaskStore, task_id: str, global_step: int,
                         run_step: int, goal: str, messages: list[Message],
                         state: SummaryState) -> str:
    """位点落盘(步边界调用):临时文件写全 → rename 原子替换,任何时刻 kill -9
    都不会读到半截位点。返回相对路径(供 TaskRecord.checkpoint_path 引用)。

    2026-11-28 增量格式(v2):此前每步全量序列化 messages,总写盘量 O(N²)——
    小时级任务几十步后单步位点就数 MB,写放大可感知。现改为 base+delta:
    首步与每 BASE_INTERVAL 步落全量 base,其余步只存"相对 base 的新增尾部";
    落新 base 时清掉更早的历史位点(resume 只需最新链)。任何不确定情形
    (上一步文件缺失/解析失败/条数对不上)一律降级写全量,可靠性优先。"""
    steps = store.steps_dir(task_id)
    steps.mkdir(parents=True, exist_ok=True)
    rel = f"steps/{global_step:06d}.json"
    interval = int(os.environ.get("OTTER_CKPT_BASE_INTERVAL", "20"))
    base_rel, base_count = _locate_base(store, task_id, global_step)
    use_delta = (
        base_rel is not None
        and global_step % max(1, interval) != 0   # 周期性重基:delta 链有界
        and base_count is not None and 0 <= base_count < len(messages)
    )
    payload = {
        "version": 2,
        "task_id": task_id,
        "global_step": global_step,   # 任务全生命周期步号(resume 续跑不归零)
        "run_step": run_step,         # 本次 Run 内步号(诊断用)
        "goal": goal,
        "summary_state": _dump_summary_state(state),
        "last_tool_summary": (messages[-1].content or "")[:200]
        if messages and messages[-1].role == "tool" else "",
        "recorded_at": _now(),
    }
    if use_delta:
        payload["format"] = "delta"
        payload["base"] = base_rel
        payload["base_count"] = base_count
        payload["messages"] = _dump_messages(messages[base_count:])
    else:
        payload["format"] = "full"
        payload["messages"] = _dump_messages(messages)
    final_path = steps / f"{global_step:06d}.json"
    tmp_path = steps / f".{global_step:06d}.json.tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp_path, final_path)  # 原子替换:读者要么看到旧位点要么看到新位点
    if payload["format"] == "full":
        _prune_before(steps, global_step)   # 新 base 已含全部消息,更早位点不再被引用
    return rel


def _locate_base(store: LongTaskStore, task_id: str, global_step: int) -> tuple[str | None, int | None]:
    """找上一步位点的 (base 引用, base 条数) 供增量续写;读不出就返回 (None, None)
    触发调用方降级全量。只看元字段不反序列化 Message,开销与文件大小成正比但
    无对象构造成本。"""
    if global_step <= 0:
        return None, None
    p = store.steps_dir(task_id) / f"{global_step - 1:06d}.json"
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None, None
    fmt = d.get("format") or "full"   # v1 旧文件无 format 字段=全量
    if fmt == "delta":
        return d.get("base"), d.get("base_count")
    return f"steps/{global_step - 1:06d}.json", len(d.get("messages") or [])


def _prune_before(steps: Path, keep_from: int) -> None:
    """删除步号小于 keep_from 的历史位点(新 base 已含其全部消息)。"""
    for p in steps.glob("*.json"):
        try:
            n = int(p.stem)
        except ValueError:
            continue
        if n < keep_from:
            try:
                p.unlink()
            except OSError:
                pass   # 清理失败无害:多占磁盘,不影响正确性


def load_step_checkpoint(store: LongTaskStore, task_id: str,
                         rel_path: str) -> tuple[list[Message], SummaryState, dict] | None:
    """读回位点:返回 (消息序列, 摘要状态, 元信息);文件缺失/损坏返回 None。

    2026-11-28:delta 位点 = base 全量 + 本文件增量拼接(base 恒指向 full 文件,
    写入侧保证,无递归链);base 缺失或条数对不上按损坏处理返回 None,由调用方
    回退到更早位点(v1 无 format 字段按全量读,旧任务位点位点照常可恢复)。"""
    p = store.task_dir(task_id) / rel_path
    try:
        payload = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    rows = payload.get("messages")
    if (payload.get("format") or "full") == "delta":
        base_p = store.task_dir(task_id) / str(payload.get("base") or "")
        try:
            base_payload = json.loads(base_p.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        base_rows = base_payload.get("messages") or []
        if (base_payload.get("format") or "full") != "full":
            return None   # 防御:base 必须是全量(写入侧保证,异常数据不猜)
        if payload.get("base_count") != len(base_rows):
            return None   # 链条错位:拼出来会少消息,宁可判损坏走回退
        rows = base_rows + (rows or [])
    return _load_messages(rows), _load_summary_state(payload.get("summary_state")), payload


# ── 执行与恢复(线程内驱动既有循环本体,循环零改写)────────────────────

RESUME_NOTICE = (
    "[otter 长线任务恢复] 原始目标:{goal}。前次执行到第 {step} 步后进程中断,"
    "已载入全部历史与摘要水位。请先核实现状(哪些产物已落盘),再继续完成目标;"
    "已完成步骤不要重复执行。"
)


def _synthesize_pending_tool_results(messages: list[Message]) -> None:
    """防御性修补:位点尾部若悬着未应答的 tool_calls(理论不会发生——位点只落
    工具轮收尾),补"状态未知"结果保证消息序列协议合法,否则下一次请求直接 400。"""
    if messages and messages[-1].role == "assistant" and messages[-1].tool_calls:
        for tc in messages[-1].tool_calls:
            messages.append(Message(
                role="tool",
                content="[otter 恢复] 此调用在进程中断时执行状态未知;禁止盲目重试,"
                        "请先用读类工具核实现状再决定继续或跳过。",
                tool_call_id=tc.id, name=tc.name,
            ))


async def run_long_task(loop: AgentLoop, store, task_store: LongTaskStore,
                        task_id: str, max_steps: int, resume: bool = False):
    """长线任务执行体:新建(或恢复)上下文 → 驱动循环 → 终态回写 TaskRecord。

    位点回调挂进循环的步边界(工具轮收尾),每步落一次盘并推进 step_cursor;
    进程任何时刻死亡,最新位点 + index.jsonl 即全部恢复事实。"""
    records = task_store.load_all()
    record = records.get(task_id)
    if record is None:
        raise ValueError(f"长线任务不存在:{task_id}")

    if resume:
        # 恢复语义:最新位点重建上下文,新 Run 承接(不复活旧 Run,审计轨迹保留)
        if not record.checkpoint_path:
            raise ValueError("任务没有可用位点(一步未完成),无法恢复")
        loaded = None
        # 2026-11-28 损坏回退:最新位点读不出(delta 的 base 被手动删/半截写)时,
        # 从 step_cursor 向下逐个尝试更早位点——丢几步进度重放,远好于整任务报废;
        # 周期性 base(OTTER_CKPT_BASE_INTERVAL)保证回退窗口有界。
        for step_try in range(record.step_cursor, 0, -1):
            rel_try = f"steps/{step_try:06d}.json"
            if not (task_store.task_dir(task_id) / rel_try).exists():
                continue
            candidate = load_step_checkpoint(task_store, task_id, rel_try)
            if candidate is not None:
                loaded = candidate
                if rel_try != record.checkpoint_path:
                    record.checkpoint_path = rel_try
                    record.step_cursor = step_try
                break
        if loaded is None:
            raise ValueError(f"任务没有可用的完整位点(尝试至第 1 步):{record.checkpoint_path}")
        messages, state, meta = loaded
        _synthesize_pending_tool_results(messages)
        prompt = RESUME_NOTICE.format(goal=record.goal, step=record.step_cursor)
    else:
        messages, state, prompt = [], SummaryState(), record.goal

    # 全局步号偏移:续跑位点文件名不与旧位点重叠(step_cursor 即已落盘最大步)
    offset = record.step_cursor if resume else 0
    run_id = await store.new_run()

    async def _recorder(run_step: int, msgs: list[Message], st: SummaryState) -> None:
        # 步边界回调:先落位点(事实源),成功后再推进 TaskRecord——顺序保证
        # "checkpoint_path 指向的文件一定存在",反向写则可能出现记录领先于文件的窗口
        global_step = offset + run_step
        rel = save_step_checkpoint(task_store, task_id, global_step, run_step,
                                   record.goal, msgs, st)
        record.step_cursor = global_step
        record.checkpoint_path = rel
        record.status = LT_RUNNING
        record.pid = os.getpid()
        task_store.append(record)

    result = await loop.run(
        messages, Message(role="user", content=prompt), run_id, max_steps,
        mode=MODE_NORMAL, summary_state=state, step_recorder=_recorder,
    )
    # 终态回写:正常收口=done(ok 含 max_steps 收尾);模型错误/预算硬停/取消=failed
    record.status = LT_DONE if result.ok else LT_FAILED
    record.pid = os.getpid()
    record.note = (result.final_text or result.stop_reason)[:200]
    task_store.append(record)
    return result


def check_resumable(record: TaskRecord) -> str | None:
    """resume 前置校验:返回 None=可恢复,否则返回拒绝原因(CLI 提示用)。"""
    if record.status == LT_DONE:
        return f"任务已完成({record.note[:60]}),无需恢复"
    if record.status == LT_RUNNING and _pid_alive(record.pid):
        return f"执行进程 {record.pid} 仍在运行,请先停止它再恢复"
    if not record.checkpoint_path:
        return "任务还没有任何步级位点(一步未完成),无法恢复"
    return None


# ── CLI 子命令(otter task start / list / resume)─────────────────────

def _fmt_duration(sec: float) -> str:
    sec = max(0, int(sec))
    return f"{sec // 60}m{sec % 60:02d}s" if sec >= 60 else f"{sec}s"


def cmd_list(task_store: LongTaskStore) -> int:
    records = task_store.load_all()
    if not records:
        print("(没有长线任务;otter task start \"目标\" 创建)")
        return 0
    now = _now()
    print(f"{'id':<10}{'状态':<9}{'步数':>5}  {'耗时':>7}  目标")
    for r in sorted(records.values(), key=lambda x: x.created):
        dur = _fmt_duration(now - r.created)
        print(f"{r.task_id[:8]:<10}{r.status:<9}{r.step_cursor:>5}  {dur:>7}  {r.goal[:40]}")
    return 0


def _run_in_worker_thread(task_store: LongTaskStore, task_id: str,
                          coro_factory) -> object | None:
    """后台线程驱动执行体,主线程守候并周期打印进度(状态随时外置可查)。

    线程为 daemon:主线程被 Ctrl+C/终止时进程整体退出,线程内的执行中断,
    但位点与 TaskRecord 已落盘——这正是"中断后可 resume"的设计形态。"""
    holder: dict = {}

    def _worker() -> None:
        holder["result"] = asyncio.run(coro_factory())

    th = threading.Thread(target=_worker, name="otter-longtask-worker", daemon=True)
    th.start()
    try:
        while th.is_alive():
            th.join(2.0)
            rec = task_store.load_all().get(task_id)
            if rec is not None:
                print(f"[otter] {rec.status} · 第 {rec.step_cursor} 步 · {rec.goal[:36]}", flush=True)
    except KeyboardInterrupt:
        print("\n[otter] 已中断执行(位点保留,otter task resume 可续跑)")
        raise SystemExit(130) from None  # daemon 线程随进程终止,不阻塞退出
    return holder.get("result")


async def _engine_main(config, task_store: LongTaskStore, task_id: str,
                       max_steps: int, resume: bool):
    """装配引擎 → 执行长线任务 → 释放(线程内的事件循环由 asyncio.run 提供)。"""
    from otter.engine import build_engine  # 延迟导入:纯 list 子命令不触碰模型装配

    engine = await build_engine(config=config, yes=True)  # 无人值守:跳过审批交互门
    try:
        return await run_long_task(engine.loop, engine.store, task_store,
                                   task_id, max_steps, resume=resume)
    finally:
        await engine.aclose()


def run_task_cli(argv: list[str]) -> int:
    """otter task 子命令入口(start/list/resume)。"""
    import argparse
    from uuid import uuid4

    parser = argparse.ArgumentParser(prog="otter task", description="长线任务:后台执行/进度/断点续跑")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_start = sub.add_parser("start", help="创建并执行长线任务(前台守候,Ctrl+C 中断后可 resume)")
    p_start.add_argument("goal", help="任务目标描述")
    p_start.add_argument("--max-steps", type=int, default=None, help="步数上限(默认取配置)")
    p_start.add_argument("--model", default=None, help="覆盖 OTTER_MODEL 配置")
    sub.add_parser("list", help="列出全部长线任务(状态/步数/耗时)")
    p_resume = sub.add_parser("resume", help="从最新步级位点恢复续跑")
    p_resume.add_argument("task_id", help="任务 id(前缀即可)")
    p_resume.add_argument("--max-steps", type=int, default=None, help="步数上限(默认取配置)")
    p_resume.add_argument("--model", default=None, help="覆盖 OTTER_MODEL 配置")
    args = parser.parse_args(argv)

    task_store = LongTaskStore()

    if args.cmd == "list":
        return cmd_list(task_store)

    from otter.config import Config

    config = Config.load()
    if args.model:
        config.model = args.model
    if not config.api_key:
        print("错误:未配置 OTTER_API_KEY(复制 .env.example 为 .env 并填入,或设置环境变量)",
              file=__import__("sys").stderr)
        return 2
    max_steps = args.max_steps or config.max_steps

    if args.cmd == "start":
        task_id = uuid4().hex
        record = task_store.create(args.goal, task_id, os.getpid())
        print(f"[otter] 长线任务已创建 {task_id[:8]} · {args.goal[:50]}")
        result = _run_in_worker_thread(
            task_store, task_id,
            lambda: _engine_main(config, task_store, task_id, max_steps, resume=False))
        ok = bool(result and result.ok)
        print(f"[otter] 任务结束:{record.status if result is None else ('done' if ok else 'failed')}"
              f" · {(getattr(result, 'final_text', '') or '')[:120]}")
        return 0 if ok else 1

    # resume:前置校验(终态拦截/活进程拦截),通过后线程内续跑
    record = task_store.resolve(args.task_id)
    if record is None:
        print(f"错误:找不到任务(前缀歧义或不存在):{args.task_id}", file=__import__("sys").stderr)
        return 2
    reason = check_resumable(record)
    if reason is not None:
        print(f"无法恢复:{reason}", file=__import__("sys").stderr)
        return 2
    print(f"[otter] 恢复任务 {record.task_id[:8]} · 从第 {record.step_cursor} 步位点续跑")
    result = _run_in_worker_thread(
        task_store, record.task_id,
        lambda: _engine_main(config, task_store, record.task_id, max_steps, resume=True))
    ok = bool(result and result.ok)
    print(f"[otter] 恢复执行结束:{'done' if ok else 'failed'}"
          f" · {(getattr(result, 'final_text', '') or '')[:120]}")
    return 0 if ok else 1
