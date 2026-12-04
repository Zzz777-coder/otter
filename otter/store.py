"""事件态持久化:SQLite(messages / runs / events 三表)。

持久化取向——"SQLite 管事件与状态,Markdown 管知识事实"(2026-09-24 去溯源字样)。
M0 只写不读(审计与验收用:Run 全程 Trace 落库);会话恢复读取在 M1/M2 实现。
库文件固定在 <cwd>/.otter/otter.db,与工作区绑定。
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import aiosqlite

from otter.models.types import Message


def _now() -> float:
    return time.time()


class Store:
    def __init__(self, db_path: Path | None = None) -> None:
        self.db_path = db_path or (Path.cwd() / ".otter" / "otter.db")
        self._db: aiosqlite.Connection | None = None

    async def open(self) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._db = await aiosqlite.connect(self.db_path)
        # 2026-10-21 新增 WAL journal 模式:GUI gui.py:784 只读连接与写连接在默认
        # rollback journal 下读写互斥,切 WAL 消除锁竞争;持久设置写入文件头。
        # PRAGMA 有返回行,消费掉游标避免挂起连接上的后续操作。
        async with self._db.execute("PRAGMA journal_mode=WAL") as cur:
            await cur.fetchone()
        await self._db.executescript(
            """
            CREATE TABLE IF NOT EXISTS runs(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                status TEXT NOT NULL,           -- running/completed/failed
                stop_reason TEXT,
                started_at REAL NOT NULL,
                finished_at REAL
            );
            CREATE TABLE IF NOT EXISTS messages(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                sequence INTEGER NOT NULL,       -- 稳定序号(会话消息稳定排序)
                run_id INTEGER,
                role TEXT NOT NULL,
                content TEXT,
                tool_calls_json TEXT,           -- assistant 消息的工具调用列表 JSON
                tool_call_id TEXT,
                name TEXT,
                conversation_id INTEGER,        -- 会话归属(v5 新增;旧库经下方 ALTER 迁移)
                images_json TEXT,               -- 2026-12-04 多模态:user 消息图片附件(data URL 数组 JSON)
                created_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS events(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                run_id INTEGER NOT NULL,
                type TEXT NOT NULL,             -- MODEL_STARTED/TOOL_STARTED/TOOL_COMPLETED/...
                payload_json TEXT,
                created_at REAL NOT NULL
            );
            -- v5(2026-09-22):会话表——支撑 GUI 次级栏历史会话与重启恢复(用户五要点之④)
            CREATE TABLE IF NOT EXISTS conversations(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT NOT NULL,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL,
                pinned INTEGER NOT NULL DEFAULT 0   -- 2026-09-28 置顶(会话⋯菜单)
            );
            -- M2(2026-09-22):Evidence 不可变归档——工具输出截断前存原文,可回取
            CREATE TABLE IF NOT EXISTS evidence(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                run_id INTEGER,
                tool_call_id TEXT,
                tool_name TEXT,
                content TEXT NOT NULL,
                sha256 TEXT NOT NULL,
                created_at REAL NOT NULL
            );
            -- M2:Checkpoint——中断恢复的最小边界
            CREATE TABLE IF NOT EXISTS run_checkpoints(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                run_id INTEGER NOT NULL,
                user_message TEXT,
                phase TEXT NOT NULL,              -- MODEL_REQUEST / TOOL_EXECUTION / FINISHED
                pending_tools_json TEXT,          -- 不确定是否已执行,恢复时禁止直接重试
                recovered INTEGER NOT NULL DEFAULT 0,
                created_at REAL NOT NULL
            );
            """
        )
        # 幂等迁移:旧库的 messages 没有 conversation_id 列(SQLite 无 IF NOT EXISTS ADD COLUMN)
        cursor = await self._db.execute("PRAGMA table_info(messages)")
        columns = {row[1] for row in await cursor.fetchall()}
        if "conversation_id" not in columns:
            await self._db.execute("ALTER TABLE messages ADD COLUMN conversation_id INTEGER")
        # 2026-09-28 置顶列迁移(旧库补列;新库建表已含)
        cursor = await self._db.execute("PRAGMA table_info(conversations)")
        conv_cols = {row[1] for row in await cursor.fetchall()}
        if "pinned" not in conv_cols:
            await self._db.execute("ALTER TABLE conversations ADD COLUMN pinned INTEGER NOT NULL DEFAULT 0")
        # 2026-09-29 子代理 run 挂父 Run(历史页可见归属;旧库补列)
        cursor = await self._db.execute("PRAGMA table_info(runs)")
        run_cols = {row[1] for row in await cursor.fetchall()}
        if "parent_run_id" not in run_cols:
            await self._db.execute("ALTER TABLE runs ADD COLUMN parent_run_id INTEGER")
        # 2026-12-04 多模态:messages 表补图片附件列(同款幂等迁移;新库建表已含)
        cursor = await self._db.execute("PRAGMA table_info(messages)")
        if "images_json" not in {row[1] for row in await cursor.fetchall()}:
            await self._db.execute("ALTER TABLE messages ADD COLUMN images_json TEXT")
        await self._db.commit()

    async def close(self) -> None:
        if self._db:
            await self._db.close()

    async def new_run(self, parent_run_id: int | None = None) -> int:
        """新建 Run;parent_run_id(2026-09-29)标记子代理 run 的父 Run 归属。"""
        cur = await self._db.execute(
            "INSERT INTO runs(status, started_at, parent_run_id) VALUES('running', ?, ?)",
            (_now(), parent_run_id),
        )
        await self._db.commit()
        return int(cur.lastrowid)

    async def latest_run_id(self) -> int | None:
        """v0.3(2026-09-24):最近一次 Run 的 id(/usage 缺省目标)。"""
        async with self._db.execute("SELECT MAX(id) FROM runs") as cur:
            row = await cur.fetchone()
        return int(row[0]) if row and row[0] is not None else None

    async def finish_run(self, run_id: int, status: str, stop_reason: str) -> None:
        await self._db.execute(
            "UPDATE runs SET status=?, stop_reason=?, finished_at=? WHERE id=?",
            (status, stop_reason, _now(), run_id),
        )
        await self._db.commit()

    async def recent_runs(self, hours: float = 24.0) -> list[dict]:
        """最近 N 小时的 Run(含子代理 run;2026-09-29 巡逻 --patrol 的取数口径)。
        running 状态的旧 Run 不在此修正(启动修正由 reconcile 负责),原样返回。"""
        cutoff = _now() - hours * 3600
        cur = await self._db.execute(
            "SELECT id, status, stop_reason, started_at, parent_run_id"
            " FROM runs WHERE started_at >= ? ORDER BY id",
            (cutoff,),
        )
        return [
            {"id": r[0], "status": r[1], "stop_reason": r[2],
             "started_at": r[3], "parent_run_id": r[4]}
            for r in await cur.fetchall()
        ]


    async def append_message(self, msg: Message, sequence: int, run_id: int,
                             conversation_id: int | None = None) -> None:
        tool_calls_json = (
            json.dumps(
                [{"id": t.id, "name": t.name, "arguments": t.arguments} for t in msg.tool_calls],
                ensure_ascii=False,
            )
            if msg.tool_calls
            else None
        )
        # 2026-12-04 多模态:图片附件序列化(data URL 数组;空列表存 NULL 与旧行一致)
        images_json = (
            json.dumps(msg.images, ensure_ascii=False) if getattr(msg, "images", None) else None
        )
        await self._db.execute(
            "INSERT INTO messages(sequence, run_id, role, content, tool_calls_json, tool_call_id, name, conversation_id, images_json, created_at)"
            " VALUES(?,?,?,?,?,?,?,?,?,?)",
            (sequence, run_id, msg.role, msg.content, tool_calls_json, msg.tool_call_id, msg.name,
             conversation_id, images_json, _now()),
        )
        await self._db.commit()

    # ── v5 会话 API(GUI 次级栏 + 重启恢复)────────────────────────────

    async def new_conversation(self, title: str = "新会话") -> int:
        cur = await self._db.execute(
            "INSERT INTO conversations(title, created_at, updated_at) VALUES(?,?,?)",
            (title, _now(), _now()),
        )
        await self._db.commit()
        return int(cur.lastrowid)

    async def list_conversations(self, limit: int = 50) -> list[dict]:
        # 2026-09-23 历史排版要求:卡片副行需要「N 轮对话」——
        # assistant 消息数作轮数,子查询一次拿齐(避免 N+1)
        # 2026-09-28:置顶优先,组内仍按活跃时间倒序(会话⋯菜单的置顶)
        cursor = await self._db.execute(
            "SELECT c.id, c.title, c.updated_at, c.pinned,"
            " (SELECT COUNT(*) FROM messages m WHERE m.conversation_id = c.id AND m.role = 'assistant')"
            " FROM conversations c ORDER BY c.pinned DESC, c.updated_at DESC LIMIT ?",
            (limit,),
        )
        return [{"id": r[0], "title": r[1], "updated_at": r[2], "pinned": bool(r[3]), "rounds": r[4]}
                for r in await cursor.fetchall()]

    async def exists_conversation(self, cid: int) -> bool:
        """会话存在性检查(2026-09-29 新增:HTTP API 层的 404 判定用,单行查询)。"""
        cur = await self._db.execute(
            "SELECT 1 FROM conversations WHERE id=?", (cid,))
        return await cur.fetchone() is not None

    async def latest_run_id(self) -> int | None:
        """最近一次 Run 的 id(2026-09-29 新增:评估 harness 取 trace 事件用;单进程串行场景安全)。"""
        async with self._db.execute("SELECT MAX(id) FROM runs") as cur:
            row = await cur.fetchone()
        return row[0] if row else None

    async def pin_conversation(self, cid: int, pinned: bool) -> bool:
        """置顶/取消置顶(2026-09-28 会话⋯菜单);不动 updated_at(排序位由 pinned 决定)。"""
        cur = await self._db.execute(
            "UPDATE conversations SET pinned=? WHERE id=?", (1 if pinned else 0, cid))
        await self._db.commit()
        return cur.rowcount > 0

    async def delete_conversation(self, cid: int) -> bool:
        """删除单个会话(2026-09-28 用户要求):conversations 行 +
        该会话 messages 级联删;events/runs 属 Run 级审计数据保留(历史页的
        "无会话 Run"兜底组会接住,现有聚合逻辑兼容)。返回是否实际删除。"""
        cur = await self._db.execute(
            "DELETE FROM conversations WHERE id=?", (cid,))
        await self._db.execute(
            "DELETE FROM messages WHERE conversation_id=?", (cid,))
        await self._db.commit()
        return cur.rowcount > 0

    async def touch_conversation(self, cid: int, title: str | None = None) -> None:
        """更新会话活跃时间;给标题则一并更新(首条消息落库时定标题用)。"""
        if title:
            await self._db.execute(
                "UPDATE conversations SET updated_at=?, title=? WHERE id=?", (_now(), title, cid)
            )
        else:
            await self._db.execute(
                "UPDATE conversations SET updated_at=? WHERE id=?", (_now(), cid)
            )
        await self._db.commit()

    async def load_conversation_messages(self, cid: int, include_tools: bool = False) -> list[Message]:
        """按会话加载历史。默认只取 user/assistant(重建对话上下文用);
        include_tools=True 时含工具消息——GUI 历史回看要还原当时的完整过程行(2026-09-22 用户要求)。"""
        where = "conversation_id=?" + ("" if include_tools else " AND role IN ('user','assistant')")
        cursor = await self._db.execute(
            "SELECT role, content, tool_calls_json, name, images_json FROM messages"
            f" WHERE {where} ORDER BY id",
            (cid,),
        )
        out: list[Message] = []
        for role, content, tc_json, name, img_json in await cursor.fetchall():
            tool_calls = []
            if tc_json:
                from otter.models.types import ToolCall

                tool_calls = [ToolCall(id=t["id"], name=t["name"], arguments=t["arguments"])
                              for t in json.loads(tc_json)]
            # 2026-12-04 多模态:还原图片附件(旧行/无图行为空列表,语义不变)
            images = list(json.loads(img_json)) if img_json else []
            out.append(Message(role=role, content=content, tool_calls=tool_calls, name=name,
                               images=images))
        return out

    async def conversation_message_index(self, cid: int) -> list[tuple[int, int | None]]:
        """2026-11-03 新增:会话消息的 (id, run_id) 同序索引——回放插压缩卡定位用
        (load_conversation_messages 不返回定位列,独立小查询避免动其签名)。"""
        cursor = await self._db.execute(
            "SELECT id, run_id FROM messages WHERE conversation_id=? ORDER BY id", (cid,))
        return [(r[0], r[1]) for r in await cursor.fetchall()]

    async def load_conversation_compactions(self, cid: int) -> dict[int, dict[str, Any]]:
        """2026-11-03 新增:会话内各 Run 的最近一次 CONTEXT_COMPACTED 载荷(回放渲染压缩卡)。
        压缩事件只在 events 表,回放消息流此前不含它——用户切回旧会话看不到任何压缩
        痕迹;归属经 messages.run_id(与 load_conversation_file_changes 同口径);
        同 Run 多次压缩只留最后一次(滚动摘要后一次覆盖前一次,水位语义)。"""
        cursor = await self._db.execute(
            "SELECT e.run_id, e.payload_json FROM events e"
            " WHERE e.type='CONTEXT_COMPACTED' AND e.run_id IN ("
            "  SELECT DISTINCT run_id FROM messages WHERE conversation_id=? AND run_id IS NOT NULL)"
            " ORDER BY e.id",
            (cid,),
        )
        out: dict[int, dict[str, Any]] = {}
        for run_id, payload_json in await cursor.fetchall():
            try:
                out[run_id] = json.loads(payload_json)
            except json.JSONDecodeError:
                continue  # 坏载荷跳过,不阻断回放
        return out

    async def load_conversation_file_changes(self, cid: int) -> list[dict[str, Any]]:
        """按会话取文件变更清单(2026-09-29 用户要求"界面能打开文件"):FILE_CHANGED
        事件经 messages.conversation_id 归会话(与 _runs_rows 同口径——runs 表本身
        无会话列,靠该 run 的消息归属)。同 path 只保留最后一次(最新 action/diffstat),
        顺序按最后一次变更的时间。回放 payload 只留链接行所需字段:预览内容点击时经
        preview_file 现拉磁盘(事件里的是当时快照,现拉永远是当前态,文件后续被改也准)。"""
        cursor = await self._db.execute(
            "SELECT e.id, e.payload_json FROM events e"
            " WHERE e.type='FILE_CHANGED' AND e.run_id IN ("
            "  SELECT DISTINCT run_id FROM messages WHERE conversation_id=? AND run_id IS NOT NULL)"
            " ORDER BY e.id",
            (cid,),
        )
        rows = await cursor.fetchall()
        latest: dict[str, dict[str, Any]] = {}   # path → 链接行 payload(同 path 留最后)
        last_id: dict[str, int] = {}             # path → 最后一次事件 id(排序用)
        for eid, payload_json in rows:
            try:
                p = json.loads(payload_json)
            except (json.JSONDecodeError, TypeError):
                continue
            path = str(p.get("path") or p.get("name") or "")
            if not path:
                continue
            latest[path] = {
                "path": path,
                "name": p.get("name") or path.rsplit("/", 1)[-1],
                "action": p.get("action") or "已修改",
                "plus": p.get("plus"),
                "minus": p.get("minus"),
            }
            last_id[path] = eid
        return sorted(latest.values(), key=lambda row: last_id[row["path"]])

    async def append_event(self, run_id: int, type_: str, payload: dict[str, Any]) -> None:
        await self._db.execute(
            "INSERT INTO events(run_id, type, payload_json, created_at) VALUES(?,?,?,?)",
            (run_id, type_, json.dumps(payload, ensure_ascii=False, default=str), _now()),
        )
        await self._db.commit()

    async def load_run_events(self, run_id: int) -> list[dict[str, Any]]:
        """v0.3(2026-09-24):按 Run 读事件流(Trace 分账/详情回放用)。
        返回 [{type, payload, created_at}] 按插入序。"""
        async with self._db.execute(
            "SELECT type, payload_json, created_at FROM events WHERE run_id=? ORDER BY rowid",
            (run_id,),
        ) as cur:
            rows = await cur.fetchall()
        return [
            {"type": t, "payload": json.loads(p or "{}"), "created_at": c}
            for t, p, c in rows
        ]

    # ── M2 Evidence(可逆压缩的存档侧)──────────────────────────────

    async def append_evidence(self, run_id: int, tool_call_id: str, tool_name: str,
                              content: str) -> int:
        import hashlib

        cur = await self._db.execute(
            "INSERT INTO evidence(run_id, tool_call_id, tool_name, content, sha256, created_at)"
            " VALUES(?,?,?,?,?,?)",
            (run_id, tool_call_id, tool_name, content,
             hashlib.sha256(content.encode()).hexdigest(), _now()),
        )
        await self._db.commit()
        return int(cur.lastrowid)

    async def get_evidence(self, evidence_id: int) -> dict | None:
        cursor = await self._db.execute(
            "SELECT id, tool_name, content, sha256, created_at FROM evidence WHERE id=?",
            (evidence_id,),
        )
        row = await cursor.fetchone()
        if not row:
            return None
        return {"id": row[0], "tool_name": row[1], "content": row[2], "sha256": row[3], "created_at": row[4]}

    async def list_evidence(self, run_id: int, limit: int = 30) -> list[dict]:
        cursor = await self._db.execute(
            "SELECT id, tool_name, length(content), created_at FROM evidence"
            " WHERE run_id=? ORDER BY id DESC LIMIT ?",
            (run_id, limit),
        )
        return [{"id": r[0], "tool_name": r[1], "chars": r[2], "created_at": r[3]}
                for r in await cursor.fetchall()]

    # ── M2 Checkpoint(中断恢复)────────────────────────────────────

    async def save_checkpoint(self, run_id: int, user_message: str, phase: str,
                              pending_tools: list[dict] | None = None) -> int:
        cur = await self._db.execute(
            "INSERT INTO run_checkpoints(run_id, user_message, phase, pending_tools_json, created_at)"
            " VALUES(?,?,?,?,?)",
            (run_id, user_message, phase,
             json.dumps(pending_tools or [], ensure_ascii=False), _now()),
        )
        await self._db.commit()
        return int(cur.lastrowid)

    async def mark_checkpoint_recovered(self, run_id: int) -> None:
        await self._db.execute(
            "UPDATE run_checkpoints SET recovered=1 WHERE run_id=?", (run_id,)
        )
        await self._db.commit()

    async def latest_unrecovered_checkpoint(self) -> dict | None:
        """reconciliation / --resume 用:最近一条未恢复且非 FINISHED 的 Checkpoint。"""
        cursor = await self._db.execute(
            "SELECT id, run_id, user_message, phase, pending_tools_json, created_at"
            " FROM run_checkpoints WHERE recovered=0 AND phase != 'FINISHED'"
            " ORDER BY id DESC LIMIT 1"
        )
        row = await cursor.fetchone()
        if not row:
            return None
        return {"id": row[0], "run_id": row[1], "user_message": row[2], "phase": row[3],
                "pending_tools": json.loads(row[4] or "[]"), "created_at": row[5]}

    async def load_run_messages(self, run_id: int) -> list[Message]:
        """按 run 加载全部消息(Checkpoint 恢复重建对话用,含工具轮)。"""
        cursor = await self._db.execute(
            "SELECT role, content, tool_calls_json, tool_call_id, name, images_json FROM messages"
            " WHERE run_id=? ORDER BY id",
            (run_id,),
        )
        from otter.models.types import ToolCall

        out: list[Message] = []
        for role, content, tc_json, tool_call_id, name, img_json in await cursor.fetchall():
            tool_calls = []
            if tc_json:
                tool_calls = [ToolCall(id=t["id"], name=t["name"], arguments=t["arguments"])
                              for t in json.loads(tc_json)]
            # 2026-12-04 多模态:还原图片附件(--resume 恢复带图对话不丢图)
            images = list(json.loads(img_json)) if img_json else []
            out.append(Message(role=role, content=content, tool_calls=tool_calls,
                               tool_call_id=tool_call_id, name=name, images=images))
        return out

    async def reconcile_interrupted_runs(self) -> int:
        """启动修正:遗留 running 的 Run 改标 interrupted(以 Checkpoint 为事实源,不伪造完成)。"""
        cur = await self._db.execute(
            "UPDATE runs SET status='interrupted', stop_reason='interrupted'"
            " WHERE status IN ('running','pending')"
        )
        await self._db.commit()
        return cur.rowcount or 0
