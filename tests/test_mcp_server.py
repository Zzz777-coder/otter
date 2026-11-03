"""MCP Server 薄壳测试(2026-10-31):只验证「适配层不改变工具行为」。

测两件事:工具注册面(名称/可调用)与 doc_search 经 MCP 入口的词法检索离线可用
(删 embed 环境变量退 FTS5,隔离手法与 test_rag.py 一致);检索语义本身已由
test_rag.py 覆盖,此处不重复造用例。
"""

import asyncio
from pathlib import Path

from otter.mcp_server import doc_search, mcp, otter_info


def test_tool_registration():
    """注册面:doc_search 与 otter_info 均已注册到 Server"""
    tools = asyncio.run(mcp.list_tools())
    names = {t.name for t in tools}
    assert {"doc_search", "otter_info"} <= names


def test_doc_search_lexical_via_mcp(tmp_path: Path, monkeypatch):
    """离线主路径:未配 embed 时 MCP 入口退纯词法,仍能命中中文关键词"""
    monkeypatch.delenv("OTTER_EMBED_MODEL", raising=False)  # 与 test_rag 同款隔离
    (tmp_path / "plan.md").write_text("排产计划:急单插单时先重排物料再锁产能", encoding="utf-8")
    out = asyncio.run(doc_search(path=str(tmp_path), query="排产", limit=3))
    assert "plan.md" in out


def test_doc_search_bad_path_via_mcp():
    """错误路径:路径不存在时返回带 [otter] 前缀的提示,不抛异常(MCP 工具约定文本返回)"""
    out = asyncio.run(doc_search(path="/nonexistent-dir-xyz", query="任意", limit=3))
    assert out.startswith("[otter]")


def test_otter_info_reports_mode(monkeypatch):
    """健康检查:未配 embed 时如实上报词法档位;配了则报语义档位"""
    monkeypatch.delenv("OTTER_EMBED_MODEL", raising=False)
    assert "纯词法" in otter_info()
    monkeypatch.setenv("OTTER_EMBED_MODEL", "bge-m3")
    assert "语义混合" in otter_info()
