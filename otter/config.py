"""配置加载:环境变量 > ./.env > ~/.otter/.env。

M0 有意不引入 pydantic-settings(少依赖);配置面只有四项。
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


def _opt_float(name: str) -> float | None:
    """2026-10-13 新增:可选浮点环境变量解析——未设/空串/非法值一律 None(不发送),
    非法值不炸启动(配置面宽容:采样参数写错不该挡住整个助手)。"""
    raw = os.environ.get(name, "").strip()
    if not raw:
        return None
    try:
        return float(raw)
    except ValueError:
        return None


def _load_dotenv() -> None:
    """极简 .env 解析(KEY=VALUE,# 开头为注释),不覆盖已存在的环境变量。"""
    candidates = [Path.cwd() / ".env", Path.home() / ".otter" / ".env"]
    for path in candidates:
        if not path.is_file():
            continue
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            key, value = key.strip(), value.strip()
            if key and key not in os.environ:  # 环境变量优先,不覆盖
                os.environ[key] = value
        break  # 只加载第一个命中的文件,避免多份配置叠加


@dataclass
class Config:
    base_url: str
    api_key: str
    model: str
    max_steps: int
    # ── M1 新增(2026-09-22):上下文压缩 / git / 摘要模型配置 ──
    context_budget: int = 50_000   # 日常输入预算(token,估算口径)
    trigger_ratio: float = 0.8     # 达到预算的该比例触发滚动摘要
    keep_recent: int = 10          # 压缩时保留的最近消息条数
    summary_model: str = ""        # 摘要模型(空=复用 main 模型)
    git_auto: bool = True          # 写类工具成功后自动 git commit
    sandbox: str = "off"           # 2026-09-23 用户要求:agent 可访问任意路径,沙箱默认关闭
    run_budget: int = 3_000_000    # 2026-09-24 用户要求扩大(300k 真实长任务频繁硬停;10 倍至 3M,0=禁用)
    # ── 2026-09-24 新增:Anthropic 原生 adapter 配置 ──
    provider: str = "auto"         # auto=按 base_url 判定;可显式 anthropic / openai
    max_tokens: int = 8192         # Anthropic max_tokens 必填(OpenAI 层忽略此值)
    # ── 2026-10-02 新增:机制开关(ablation 对照实验用)──
    # 关闭后装配层不建对应组件,loop 代码不变;默认全开,仅评估/诊断场景关闭
    compress: bool = True          # OTTER_COMPRESS=0 关滚动摘要压缩(超窗由模型端报错兜底)
    memory: bool = True            # OTTER_MEMORY=0 关双层记忆注入与 Run 后反思(检索工具面保留)
    # ── 2026-10-13 新增:采样参数透传(None=不发送,走服务端默认)──
    # 工具调用/结构化输出场景建议显式低温度(如 0.0-0.3);此前有意不暴露采样面,
    # 但零配置导致无法按场景定采样,现按"显式配置才发送"补透传,默认行为不变
    temperature: float | None = None   # OTTER_TEMPERATURE(空/未设=None)
    top_p: float | None = None         # OTTER_TOP_P(与 temperature 只建议配一个)
    # ── 2026-12-04 新增:多模态(vision)配置 ──
    vision: bool = True            # OTTER_VISION=0 关闭图片输入入口(模型不支持视觉时)
    keep_images: int = 2           # OTTER_KEEP_IMAGES:压缩触发时保留最近 N 张原图不降级

    @classmethod
    def load(cls) -> "Config":
        _load_dotenv()
        return cls(
            base_url=os.environ.get("OTTER_BASE_URL", "https://api.deepseek.com"),
            api_key=os.environ.get("OTTER_API_KEY", ""),
            model=os.environ.get("OTTER_MODEL", "deepseek-v4-flash"),
            max_steps=int(os.environ.get("OTTER_MAX_STEPS", "30")),
            context_budget=int(os.environ.get("OTTER_CONTEXT_BUDGET", "50000")),
            trigger_ratio=float(os.environ.get("OTTER_TRIGGER_RATIO", "0.8")),
            keep_recent=int(os.environ.get("OTTER_KEEP_RECENT", "10")),
            summary_model=os.environ.get("OTTER_SUMMARY_MODEL", ""),
            git_auto=os.environ.get("OTTER_GIT_AUTO", "1") not in ("0", "false", "no"),
            sandbox=os.environ.get("OTTER_SANDBOX", "on"),
            run_budget=int(os.environ.get("OTTER_RUN_BUDGET", "3000000")),  # 2026-09-24:默认扩至 3M
            provider=os.environ.get("OTTER_PROVIDER", "auto"),
            max_tokens=int(os.environ.get("OTTER_MAX_TOKENS", "8192")),
            # 2026-10-02 ablation 开关(默认开)
            compress=os.environ.get("OTTER_COMPRESS", "1") not in ("0", "false", "no"),
            memory=os.environ.get("OTTER_MEMORY", "1") not in ("0", "false", "no"),
            # 2026-10-13 采样透传:空串/未设=None(adapter 层不发送该字段)
            temperature=_opt_float("OTTER_TEMPERATURE"),
            top_p=_opt_float("OTTER_TOP_P"),
            # 2026-12-04 多模态:默认开(实测主流模型已支持图片输入);
            # keep_images 夹在 [0, 4]:0=全部降级,过大失去 token 控制意义
            vision=os.environ.get("OTTER_VISION", "1") not in ("0", "false", "no"),
            keep_images=min(4, max(0, int(os.environ.get("OTTER_KEEP_IMAGES", "2")))),
        )
