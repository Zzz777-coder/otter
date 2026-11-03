"""otter MCP Server(2026-10-31):把 otter 的检索能力以 MCP 协议开放给外部 AI 客户端。

定位是薄壳适配层:工具实现全部复用包内现成模块(检索=rag.py 的 DocSearchTool,
信息=包版本),本文件只做协议转换,不复制业务逻辑——CLI、HTTP API、MCP 三种
入口走同一份实现,修一处三处同步,不存在"MCP 版行为不一样"的分叉。
传输用 stdio(MCP 标准传输,客户端以子进程拉起,零网络暴露,与本地工具定位一致)。
未配置 OTTER_EMBED_* 环境变量时检索自动退纯词法(FTS5),Server 始终可拉起;
配置后同一 Server 即升级为语义混合检索,无需改代码——降级策略与 CLI 完全一致。
"""

from __future__ import annotations

import os

# 2026-10-31 适配 mcp 2.x:旧版 FastMCP 已更名 MCPServer(官方迁移指引),
# 与 mcp_client.py 消费的是同一份 SDK,版本绑定一致不引入第二套 mcp 依赖
from mcp.server.mcpserver import MCPServer

from otter import __version__
from otter.rag import DocSearchTool

# Server 名是客户端侧展示的能力来源标识;版本随包单源(__init__),不双处维护
mcp = MCPServer("otter")


@mcp.tool()
async def doc_search(path: str, query: str, limit: int = 5) -> str:
    """语义检索本地文档(向量+词法混合):给定文件或目录与自然语言问题,
    返回最相关的原文片段与出处。适合「哪份文档讲过 X」「在哪定义的」这类
    词面不完全匹配的查找。
    """
    # 薄壳直通:复用 CLI 同一个工具类,参数校验/降级策略/输出格式与 CLI 完全一致
    return await DocSearchTool().run({"path": path, "query": query, "limit": limit})


@mcp.tool()
def otter_info() -> str:
    """返回 otter 版本与当前检索模式,供客户端做接入后的健康检查。"""
    # 检索模式由环境变量决定,如实上报让客户端可判断当前是词法还是语义档位
    mode = ("语义混合(FTS5+KNN)" if os.environ.get("OTTER_EMBED_MODEL")
            else "纯词法(FTS5,未配 OTTER_EMBED_MODEL)")
    return f"otter {__version__} | 检索模式:{mode}"


def main() -> None:
    # stdio:客户端以子进程方式拉起本入口,经标准输入输出交换 JSON-RPC 消息
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
