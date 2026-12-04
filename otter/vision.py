"""视觉输入(多模态)支撑件——2026-12-04 新增。

职责收敛:图片文件 → 可发送的 data URL(超大图先缩图)、data URL 解析、
macOS 截图封装、历史图片转述用的提示词。消息协议与压缩降级逻辑不在本层
(types.Message.images 承载附件,loop._maybe_compress 负责降级)。
"""

from __future__ import annotations

import base64
import binascii
import mimetypes
import subprocess
import tempfile
from pathlib import Path

from otter.tools.base import Tool

# 发送前等比缩放的长边上限:截图/照片普遍 2K~5K 分辨率,直接 base64 会让
# 单张图吃掉数千~上万 token;1568 是主流多模态接口的常见高效档位,
# 问答场景(看个报错弹窗/图表)信息量足够。
MAX_SIDE = 1568

# 缩图后仍超过该字节的文件直接拒发(防呆:异常巨型图即使缩了也不该整段塞进对话)
MAX_BYTES = 8 * 1024 * 1024

# 可接受的图片扩展名(入口过滤;非图片文件给用户明确提示而不是硬塞给模型)
IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".tiff"}

# 历史图片转述(压缩降级)用的提示词:要求结构化、面向后续问答复用
DESCRIBE_PROMPT = (
    "请详细描述这张图片的内容,用于在后续对话中替代原图。要求:"
    "1)若有文字(报错弹窗/代码/表格),逐字转录关键部分;2)说明图表类型与核心数据;"
    "3)描述界面元素或场景布局;4)总长度控制在 300 字以内,只输出描述本身。"
)


async def describe_image(adapter, data_url: str, prompt: str = DESCRIBE_PROMPT) -> str:
    """用视觉模型对单张图片生成文字(2026-12-05 抽出公共能力)。

    使用方:知识库图片型 PDF 逐页转述入库、view_image 工具;与压缩降级
    (loop 内联实现,需记账 usage)各自独立,不互相依赖。
    """
    from otter.models.types import Message

    resp = await adapter.complete_stream(
        [Message(role="user", content=prompt, images=[data_url])]
    )
    return (resp.content or "").strip()


class ViewImageTool(Tool):
    """view_image(2026-12-05):看图文件——把图片交给视觉模型分析,返回文字。

    使用方:agent 拿到图片路径(用户截图/照片/图表,或任务附带图片文件)需要
    「看」的时候。工具结果只能是文本,故形态为一次视觉调用 + 文字返回;
    与消息协议的多模态入口(CLI --image 直发原图)互补:本工具服务
    「模型中途主动看某文件」,入口服务「用户随消息直接给图」。"""

    # 注册时由 assembly 打 deferred 标记(低频,tool_search 激活)
    name = "view_image"
    description = (
        "查看图片文件:对截图/照片/图表提出问题,返回视觉模型的文字分析"
        "(读文字、认界面、看图表数据均可)。question 不填则给整体描述。"
    )
    parameters = {
        "type": "object",
        "properties": {
            "path": {"type": "string", "description": "图片文件路径"},
            "question": {"type": "string", "description": "想问什么(默认:详细描述内容)"},
        },
        "required": ["path"],
    }

    def __init__(self, adapter=None) -> None:
        self._adapter = adapter

    async def run(self, args: dict) -> str:
        raw = str(args.get("path", "")).strip()
        if not raw:
            return "[otter] 错误:path 为空"
        if self._adapter is None:
            return "[otter] 错误:视觉通路未装配(无模型 adapter),无法看图"
        try:
            data_url, note = load_image_data_url(raw)
        except (OSError, ValueError, RuntimeError) as exc:
            return f"[otter] 错误:图片加载失败:{exc}"
        question = str(args.get("question", "")).strip() or "请详细描述这张图片的内容。"
        try:
            desc = await describe_image(self._adapter, data_url, question)
        except Exception as exc:
            return f"[otter] 视觉调用失败:{exc}"
        return desc or "(视觉模型返回为空)"


def parse_data_url(data_url: str) -> tuple[str, str] | None:
    """拆解 data URL → (media_type, base64 数据);非 data URL 形态返回 None。"""
    if not data_url.startswith("data:"):
        return None
    try:
        header, _, payload = data_url.partition(",")
        media_type = header[5:].split(";", 1)[0] or "image/png"
        base64.b64decode(payload, validate=True)
    except (binascii.Error, ValueError):
        return None
    return media_type, payload


def _b64(data: bytes, media_type: str) -> str:
    return f"data:{media_type};base64," + base64.b64encode(data).decode("ascii")


def load_image_data_url(path: str | Path, max_side: int = MAX_SIDE) -> tuple[str, str]:
    """图片文件 → (data URL, 备注)。

    超大图先等比缩放再编码(Pillow 懒导入,遵循项目可选依赖纪律:核心安装
    不带图像库时,小图原样直发、大图给出安装指引,不炸主流程)。
    返回备注供入口向用户说明做了缩图/原样/降级,便于成本可感知。
    """
    p = Path(path).expanduser()
    if not p.is_file():
        raise FileNotFoundError(f"图片不存在:{p}")
    if p.suffix.lower() not in IMAGE_EXTS:
        raise ValueError(f"不支持的图片格式 {p.suffix}(支持:{', '.join(sorted(IMAGE_EXTS))})")
    raw = p.read_bytes()
    if len(raw) > MAX_BYTES:
        raise ValueError(f"图片过大({len(raw) // 1024 // 1024}MB,上限 {MAX_BYTES // 1024 // 1024}MB)")
    media_type = mimetypes.guess_type(str(p))[0] or "image/png"

    # 小图直接发,不重编码(保留原格式;重编码反而有损)
    try:
        from PIL import Image  # 懒导入:图像库属可选依赖
    except ImportError:
        if len(raw) <= 1024 * 1024:
            return _b64(raw, media_type), "原样发送(未装 Pillow,跳过缩图检查)"
        raise RuntimeError("图片较大且未安装 Pillow,无法缩图。请执行 pip install Pillow 后重试")

    import io

    with Image.open(io.BytesIO(raw)) as im:
        w, h = im.size
        if max(w, h) <= max_side:
            return _b64(raw, media_type), f"原样发送({w}x{h})"
        # 等比缩到长边 max_side;RGBA/P 模式先转 RGB(JPEG 不带透明通道)
        scale = max_side / max(w, h)
        nw, nh = max(1, round(w * scale)), max(1, round(h * scale))
        im_resized = im.convert("RGB").resize((nw, nh))
        buf = io.BytesIO()
        im_resized.save(buf, format="JPEG", quality=85)
        return _b64(buf.getvalue(), "image/jpeg"), f"已缩图 {w}x{h}→{nw}x{nh}(JPEG q85)"


def capture_screenshot(interactive: bool = True, timeout: float = 120.0) -> Path | None:
    """macOS screencapture 截图 → 临时文件路径;用户按 Esc 取消返回 None。

    interactive=True 走 -i(选区/窗口模式,截图场景最高频);False 截全屏。
    输出落在系统临时目录(截图多为"看完即弃",不入工作区污染 git)。
    """
    try:
        fd, name = tempfile.mkstemp(suffix=".png", prefix="otter-shot-")
        import os

        os.close(fd)
        Path(name).unlink()  # screencapture 要求目标不存在(mkstemp 预占的空文件先让位)
        cmd = ["screencapture", "-x", "-o"] + (["-i"] if interactive else []) + [name]
        proc = subprocess.run(cmd, capture_output=True, timeout=timeout)
        if proc.returncode != 0 or not Path(name).is_file() or Path(name).stat().st_size == 0:
            Path(name).unlink(missing_ok=True)
            return None
        return Path(name)
    except (OSError, subprocess.SubprocessError):
        return None
