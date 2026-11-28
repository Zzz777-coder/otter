"""长线任务离线单测:状态机/步级位点/恢复语义,全部 fake adapter 驱动,不发真实请求。

运行:python -m pytest tests/test_longtask.py -v(测试体 asyncio.run 手动驱动)
"""

from __future__ import annotations

import asyncio
import json
import os

from otter.loop import AgentLoop, SummaryState
from otter.longtask import (
    LT_DONE,
    LT_FAILED,
    LongTaskStore,
    _pid_alive,
    _synthesize_pending_tool_results,
    check_resumable,
    load_step_checkpoint,
    run_long_task,
    run_task_cli,
    save_step_checkpoint,
)
from otter.models.types import Message, ModelResponse, ToolCall
from otter.store import Store
from otter.tools.base import ToolRegistry
from otter.tools.builtin import WriteFileTool


class FakeAdapter:
    """按脚本回放的假 adapter:依次返回预设 ModelResponse;脚本耗尽即抛(模拟进程异常中断)。"""

    def __init__(self, script: list[ModelResponse]) -> None:
        self.script = list(script)
        self.requests: list[list[Message]] = []  # 记录每次请求消息(验证恢复通知注入)

    async def complete_stream(self, messages, tools=None, on_text_delta=None):
        self.requests.append(list(messages))
        resp = self.script.pop(0)  # 耗尽 → IndexError,loop 侧转 MODEL_ERROR/failed
        if on_text_delta and resp.content:
            on_text_delta(resp.content)
        return resp


def _write_call(cid: str, path: str, content: str) -> ModelResponse:
    return ModelResponse(tool_calls=[
        ToolCall(id=cid, name="write_file", arguments={"path": path, "content": content})
    ])


def _build_loop(adapter, store: Store) -> AgentLoop:
    """最小装配:真注册表(write_file)+ 真 Store,无审批/沙箱/git(离线测试取向)。"""
    registry = ToolRegistry()
    registry.register(WriteFileTool())
    return AgentLoop(adapter, registry, store, git_auto=False)


def test_pid_alive_probe():
    # 自身进程=活着;pid 0 按"无进程"处理(校验放行路径)
    assert _pid_alive(os.getpid()) is True
    assert _pid_alive(0) is False
    assert _pid_alive(None) is False


def test_record_append_load_and_bad_line_tolerance(tmp_path):
    store = LongTaskStore(tmp_path / "longtasks")
    rec = store.create("目标甲", "aa" * 16, 111)
    assert store.load_all()["aa" * 16].status == "running"
    # 追加第二行(状态推进)→ 后行覆盖前行
    rec.status = LT_DONE
    store.append(rec)
    assert store.load_all()["aa" * 16].status == LT_DONE
    # 模拟 kill -9 截断的尾行(半截 JSON):坏行跳过,索引不毁
    with open(store.index_path, "a", encoding="utf-8") as f:
        f.write('{"task_id": "bb", "status": "run')  # 无换行半行
    assert "bb" not in store.load_all()
    assert store.load_all()["aa" * 16].status == LT_DONE


def test_record_resolve_prefix(tmp_path):
    store = LongTaskStore(tmp_path / "longtasks")
    store.create("a", "a" * 32, 1)
    store.create("b", "b" * 32, 2)
    assert store.resolve("a" * 32).goal == "a"
    assert store.resolve("b" * 4).goal == "b"
    # 未命中与多任务命中都返回 None(前缀歧义由调用方提示)
    assert store.resolve("c") is None
    assert store.resolve("") is None


def test_check_resumable_guards(tmp_path):
    store = LongTaskStore(tmp_path / "longtasks")
    # done 终态拒绝;running+活进程拒绝;一步未完成(无位点)拒绝
    rec = store.create("g", "d" * 32, 0)
    rec.status, rec.checkpoint_path = LT_DONE, "steps/000001.json"
    assert "已完成" in check_resumable(rec)
    rec2 = store.create("g2", "e" * 32, os.getpid())
    rec2.checkpoint_path = "steps/000001.json"
    assert "仍在运行" in check_resumable(rec2)
    rec3 = store.create("g3", "f" * 32, 0)
    assert "一步未完成" in check_resumable(rec3)
    rec3.checkpoint_path = "steps/000001.json"
    assert check_resumable(rec3) is None  # 进程已死 + 有位点 = 放行


def test_synthesize_pending_tool_results():
    # 防御修补:悬空 tool_calls 补"状态未知"结果,序列协议合法
    msgs = [Message(role="user", content="u"),
            Message(role="assistant", content="", tool_calls=[
                ToolCall(id="x1", name="write_file", arguments={})])]
    _synthesize_pending_tool_results(msgs)
    assert msgs[-1].role == "tool" and msgs[-1].tool_call_id == "x1"


def test_step_checkpoint_roundtrip(tmp_path):
    store = LongTaskStore(tmp_path / "longtasks")
    msgs = [Message(role="user", content="目标"),
            Message(role="assistant", content="", tool_calls=[
                ToolCall(id="t1", name="write_file", arguments={"path": "a", "content": "x"})]),
            Message(role="tool", content="[otter] 已写入 a", tool_call_id="t1", name="write_file")]
    rel = save_step_checkpoint(store, "a" * 32, 3, 3, "目标", msgs, SummaryState())
    assert rel == "steps/000003.json"
    loaded = load_step_checkpoint(store, "a" * 32, rel)
    assert loaded is not None
    back, state, meta = loaded
    assert [m.role for m in back] == ["user", "assistant", "tool"]
    assert back[1].tool_calls[0].arguments == {"path": "a", "content": "x"}
    assert meta["global_step"] == 3 and meta["last_tool_summary"].startswith("[otter] 已写入")
    # 坏路径(位点被删)返回 None 而非抛错
    assert load_step_checkpoint(store, "a" * 32, "steps/999999.json") is None


def test_run_writes_step_checkpoints_then_resume_finishes(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)  # write_file 产物与 .otter 状态都落 tmp 工作区

    async def _scenario():
        # 全程单事件循环:aiosqlite 连接绑创建时的 loop,跨 asyncio.run 复用会挂死
        store = Store()
        await store.open()
        ts = LongTaskStore()
        rec = ts.create("依次写四个文件并汇报", "1" * 32, os.getpid())

        # 首跑:2 步位点落盘后脚本耗尽 → failed(模拟执行进程死亡前的最后落点)
        adapter1 = FakeAdapter([
            _write_call("c1", "out/a1.txt", "v1"),
            _write_call("c2", "out/a2.txt", "v2"),
        ])
        r1 = await run_long_task(_build_loop(adapter1, store), store, ts, rec.task_id, max_steps=10)
        assert r1.ok is False
        rec_now = ts.load_all()[rec.task_id]
        assert rec_now.status == LT_FAILED and rec_now.step_cursor == 2
        assert rec_now.checkpoint_path == "steps/000002.json"
        assert (ts.task_dir(rec.task_id) / "steps/000001.json").exists()
        assert (ts.task_dir(rec.task_id) / "steps/000002.json").exists()
        # 位点内容=步边界合法消息序列:两步全量(user + 2×(assistant+tool),尾部为 tool 结果)
        loaded = load_step_checkpoint(ts, rec.task_id, rec_now.checkpoint_path)
        assert len(loaded[0]) == 5 and loaded[0][-1].role == "tool"

        # 进程死亡接管:pid 清零(模拟 kill -9 后的探活结果)
        rec_now.pid = 0
        ts.append(rec_now)
        assert check_resumable(rec_now) is None

        # resume:续 2 步 + 最终答复 → done;位点全局步号接续(3/4 不与 1/2 重叠)
        adapter2 = FakeAdapter([
            _write_call("c3", "out/a3.txt", "v3"),
            _write_call("c4", "out/a4.txt", "v4"),
            ModelResponse(content="四个文件全部写入完成"),
        ])
        r2 = await run_long_task(_build_loop(adapter2, store), store, ts, rec.task_id,
                                 max_steps=10, resume=True)
        assert r2.ok is True
        final = ts.load_all()[rec.task_id]
        assert final.status == LT_DONE and final.step_cursor == 4
        assert final.checkpoint_path == "steps/000004.json"
        await store.close()
        return adapter2

    adapter2 = asyncio.run(_scenario())
    # 产物副作用:四个文件内容逐字精确(重放幂等:恢复步从位点后开始,不重写旧步)
    for i in range(1, 5):
        assert (tmp_path / f"out/a{i}.txt").read_text() == f"v{i}"
    # 恢复通知注入了首请求(user 消息带"长线任务恢复"与原始目标)
    first_view = adapter2.requests[0]
    notices = [m for m in first_view if m.role == "user" and "长线任务恢复" in (m.content or "")]
    assert notices and "依次写四个文件并汇报" in notices[-1].content


def test_cli_list_empty_and_with_rows(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    assert run_task_cli(["list"]) == 0
    assert "没有长线任务" in capsys.readouterr().out
    ts = LongTaskStore()
    ts.create("演示任务", "9" * 32, 1)
    assert run_task_cli(["list"]) == 0
    out = capsys.readouterr().out
    assert "演示任务" in out and "99999999" in out


# ── 2026-11-28 位点增量格式(v2 base+delta):往返等价 / v1 兼容 / 损坏回退 ──

def test_step_checkpoint_delta_roundtrip_and_v1_compat(tmp_path):
    """增量位点读回=base全量+delta拼接,等价全量;v1 旧格式(无 format 字段)照读。"""
    import json as _json

    store = LongTaskStore(tmp_path / "longtasks")
    tid = "b" * 32
    m1 = [Message(role="user", content="u1"),
          Message(role="assistant", content="", tool_calls=[ToolCall(id="c1", name="echo", arguments={})]),
          Message(role="tool", content="t1", tool_call_id="c1", name="echo")]
    m2 = m1 + [Message(role="assistant", content="a2")]
    m3 = m2 + [Message(role="assistant", content="a3")]
    save_step_checkpoint(store, tid, 1, 1, "目标", m1, SummaryState())
    save_step_checkpoint(store, tid, 2, 2, "目标", m2, SummaryState())
    save_step_checkpoint(store, tid, 3, 3, "目标", m3, SummaryState())

    loaded3 = load_step_checkpoint(store, tid, "steps/000003.json")
    assert loaded3 is not None
    assert [m.content for m in loaded3[0]] == ["u1", "", "t1", "a2", "a3"]
    d3 = _json.loads((tmp_path / "longtasks" / tid / "steps" / "000003.json").read_text(encoding="utf-8"))
    assert d3["format"] == "delta" and d3["base_count"] == 3 and d3["base"] == "steps/000001.json"
    assert len(d3["messages"]) == 2                        # 只存了相对 base 的增量尾部(a2/a3)

    v1 = {"version": 1, "task_id": tid,
          "messages": [{"role": "user", "content": "旧任务消息"}], "summary_state": None}
    (tmp_path / "longtasks" / tid / "steps" / "000099.json").write_text(
        _json.dumps(v1, ensure_ascii=False), encoding="utf-8")
    got = load_step_checkpoint(store, tid, "steps/000099.json")
    assert got is not None and got[0][0].content == "旧任务消息"


def test_step_checkpoint_delta_base_missing(tmp_path):
    """delta 的 base 文件丢失 → 判损坏返回 None(由恢复侧回退,不拼错数据)。"""
    store = LongTaskStore(tmp_path / "longtasks")
    tid = "c" * 32
    m1 = [Message(role="user", content="u1"), Message(role="assistant", content="a1")]
    m2 = m1 + [Message(role="assistant", content="a2")]
    save_step_checkpoint(store, tid, 1, 1, "目标", m1, SummaryState())
    save_step_checkpoint(store, tid, 2, 2, "目标", m2, SummaryState())
    (tmp_path / "longtasks" / tid / "steps" / "000001.json").unlink()
    assert load_step_checkpoint(store, tid, "steps/000002.json") is None


def test_resume_falls_back_when_latest_checkpoint_corrupt(tmp_path, monkeypatch):
    """恢复回退:最新位点损坏(被删)→自动回退次新位点重放,任务仍到终态且产物正确。"""
    monkeypatch.chdir(tmp_path)

    async def _scenario():
        store = Store()
        await store.open()
        ts = LongTaskStore()
        rec = ts.create("写三份周报", "2" * 32, os.getpid())

        adapter1 = FakeAdapter([
            _write_call("c1", "out/w1.txt", "v1"),
            _write_call("c2", "out/w2.txt", "v2"),
        ])
        r1 = await run_long_task(_build_loop(adapter1, store), store, ts, rec.task_id, max_steps=10)
        assert r1.ok is False
        rec_now = ts.load_all()[rec.task_id]
        assert rec_now.step_cursor == 2
        rec_now.pid = 0
        ts.append(rec_now)
        (ts.task_dir(rec.task_id) / "steps" / "000002.json").unlink()   # 模拟最新位点损坏

        adapter2 = FakeAdapter([
            _write_call("c2b", "out/w2.txt", "v2"),     # 从步1位点重放步2(写覆盖幂等)
            _write_call("c3", "out/w3.txt", "v3"),
            ModelResponse(content="三份周报完成"),
        ])
        try:
            r2 = await run_long_task(_build_loop(adapter2, store), store, ts, rec.task_id,
                                     max_steps=10, resume=True)
            assert r2.ok is True
            final = ts.load_all()[rec.task_id]
            # 回退重放:offset=1(回退到步1位点) + 2 个工具步 = 3;final 纯文本步不落位点
            assert final.status == LT_DONE and final.step_cursor == 3
        finally:
            await store.close()   # 断言失败也必须关连接,残留会挂住整个 pytest 进程

    asyncio.run(_scenario())
    for i in range(1, 4):
        assert (tmp_path / f"out/w{i}.txt").read_text() == f"v{i}"
