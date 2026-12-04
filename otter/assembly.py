"""M2+M3 公共装配:工具注册表 / 审批门 / 沙箱 / 记忆包 / repo map。

独立成模块以避免循环导入(evidence/memory 复用 builtin,反向不能引用)。
M3:memory_*/evidence_* 标记 deferred(不进默认 schema,经 tool_search 激活);
repo_map 与 tool_search 常驻(小 schema 高价值)。
"""

from __future__ import annotations

from pathlib import Path

from otter.evidence import EvidenceListTool, EvidenceReadTool
from otter.memory_runtime import build_memory_tools
from otter.repo_map import RepoMap, RepoMapTool
from otter.sandbox import SandboxBackend, SeatbeltSandbox, make_sandbox
from otter.store import Store
from otter.tools.base import Tool, ToolRegistry
from otter.tools.builtin import builtin_registry
from otter.tools.deferred import ToolSearchTool
from otter.tools.permissions import (
    ALLOW,
    ASK,
    DENY,
    ApprovalGate,
    ConsoleApprovalGate,
    PermissionEngine,
    Rule,
    SessionMemory,
    WebApprovalGate,
)


def _mark_deferred(tool: Tool) -> Tool:
    tool.deferred = True  # M3:低频工具延迟加载,省每步 schema 开销
    return tool


def full_registry(store: Store, activated: set[str] | None = None,
                  with_memory: bool = True, with_repo_map: bool = True) -> ToolRegistry:
    """内置 + Evidence + 记忆 + repo_map + tool_search;返回 (registry, memory_bundle)由 build_full 提供。"""
    registry = builtin_registry()
    registry.register(_mark_deferred(EvidenceReadTool(store)))
    registry.register(_mark_deferred(EvidenceListTool(store)))
    if with_repo_map:
        registry.register(RepoMapTool(RepoMap()))
    # M4:Artifact 产物发布 + Skill 列表 + Replan 领域包(deferred)
    from otter.artifact import ArtifactPublishTool
    from otter.skills import SkillListTool, SkillReadTool

    # 2026-09-23 artifact_publish 改为常驻(用户要求文件预览,模型需随时可见)
    registry.register(ArtifactPublishTool())
    registry.register(_mark_deferred(SkillListTool()))
    # 2026-09-24 Skill 运行时注入配套:brief 常驻 system,正文按需读(deferred 省 schema)
    registry.register(_mark_deferred(SkillReadTool()))
    # 2026-09-24 身份通用化配套:通用小工具包——current_time 常驻(高频刚需,
    # schema 极短);web_fetch/calculate 低频走 deferred(tool_search 激活)
    from otter.tools.general import CalculateTool, CurrentTimeTool, WebFetchTool, WebSearchTool

    registry.register(CurrentTimeTool())
    registry.register(_mark_deferred(WebFetchTool()))
    registry.register(_mark_deferred(CalculateTool()))
    # 2026-09-24 补:web_search 走 DuckDuckGo Lite 免 key 线路,deferred 注册
    # (与 web_fetch 同为低频网络工具;搜索+抓取两件套配齐"查实时信息"能力面)
    registry.register(_mark_deferred(WebSearchTool()))
    # 2026-09-29 P5:doc_search 文档语义检索(分片+Embedding+混合检索,deferred)
    from otter.rag import DocSearchTool

    registry.register(_mark_deferred(DocSearchTool()))
    # v0.3(2026-09-24):Task 系统(task/ )——4 工具常驻(同为主工具面);
    # store/ctx 挂在 registry 上由 loop 统一写入(conversation_id/run_id/mode),
    # GUI/REPL 装配方无需各自维护
    from otter.task import FileTaskStore, build_task_tools

    task_store = FileTaskStore()
    task_ctx: dict = {}
    for t in build_task_tools(task_store, task_ctx):
        registry.register(t)
    registry.task_store = task_store  # loop 每 Step 取活动任务快照用
    registry.task_ctx = task_ctx      # loop.run 开头注入会话/运行上下文用
    # Replan 领域工具包(说明书 M4 示范):get_schedule/simulate/commit
    import os

    # 2026-09-24 用户要求:默认不装载——排程工具的领域描述曾混入模型自我认知
    # ("编码助理兼车间排程助手");回归通用编码助理身份,演示时显式 OTTER_REPLAN=1
    if os.environ.get("OTTER_REPLAN", "0") not in ("0", "false", "no"):
        from otter.replan import build_replan_tools

        for t in build_replan_tools():
            registry.register(t)  # 常驻(领域主工具面,共 3 个 schema 可承受)
    activated = activated if activated is not None else set()
    registry.register(ToolSearchTool(registry, activated))
    return registry


def build_full(store: Store, memory_root: Path | None = None,
               activated: set[str] | None = None, with_memory: bool = True,
               adapter=None) -> tuple[ToolRegistry, tuple | None]:
    """完整装配:registry + memory_bundle(None 当 with_memory=False);adapter 供子代理复用(M4)。"""
    registry = full_registry(store, activated=activated, with_memory=with_memory)
    bundle = None
    if with_memory:
        tools, mem_store, core, mem_ctx = build_memory_tools(memory_root)
        for t in tools:
            registry.register(_mark_deferred(t))
        bundle = (mem_store, core, mem_ctx)
    # M4 子代理:explore 工具(只读探索,上下文隔离);需要 adapter
    # 2026-09-29 L2:dispatch 可写子代理(权限三级 none/whitelist/full)同批注册
    if adapter is not None:
        from otter.subagent import SubagentTool, WritableSubagentTool

        registry.register(SubagentTool(adapter, registry, store))
        registry.register(WritableSubagentTool(adapter, registry, store))
        # 2026-12-05 多模态两件(deferred:低频,tool_search 激活)——
        # view_image:模型中途主动看图片文件;kb_ingest:文件入库知识库
        # (图片型 PDF 的视觉转述复用同一 adapter)。无 adapter 的装配(纯
        # HTTP 服务形态)两者不注册,工具面自然缺席而非运行时报错
        from otter.kb import KbIngestTool
        from otter.vision import ViewImageTool

        registry.register(_mark_deferred(ViewImageTool(adapter)))
        registry.register(_mark_deferred(KbIngestTool(adapter)))
        # 2026-09-29 L3:多角色编排工具(deferred:低频重器,tool_search 激活)
        from otter.orchestrator import OrchestrateTool

        registry.register(_mark_deferred(OrchestrateTool(adapter, registry, store)))
    return registry, bundle


def build_gate(window=None) -> ApprovalGate:
    """审批门:GUI 传 window(confirm 弹窗),CLI 不传(终端三选项)。"""
    engine = PermissionEngine()
    memory = SessionMemory()
    if window is not None:
        return WebApprovalGate(engine, memory, window)
    return ConsoleApprovalGate(engine, memory)


__all__ = [
    "full_registry", "build_full", "build_gate", "make_sandbox", "SeatbeltSandbox",
    "SandboxBackend", "PermissionEngine", "SessionMemory", "Rule", "ALLOW", "ASK", "DENY",
]
