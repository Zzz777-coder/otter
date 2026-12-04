"""知识库文件入库(2026-12-05 Phase B 新增)。

设计取向:本模块只做「多格式文件 → 纯文本」的解析路由与落盘,解析产物以
.md 形态存入工作区知识库目录(<cwd>/.otter/kb/);检索不另写——doc_search
对知识库目录做现有的「扫描-分片-惰性 Embedding-FTS5∪KNN-RRF」全管道,
增量幂等(chunk 内容 hash)全部白得。

图片型 PDF(扫描件):文本层缺字的页用视觉模型逐页转述为文字后入库,
与多模态入口(vision.py)同一能力汇合;无 adapter 或渲染库缺失时降级
(跳过图片页并在产物头注明),不阻断入库。
"""

from __future__ import annotations

import hashlib
from pathlib import Path

from otter.tools.base import Tool
from otter.vision import MAX_SIDE

KB_DIR = Path(".otter") / "kb"  # 知识库根(相对工作区;doc_search path 指到此处即检索)

# 单页正文少于该字符数判「图片型页」(扫描件/纯图页):文本层基本没有可用信息
_IMAGE_PAGE_MIN_CHARS = 40

# 解析路由表(扩展名 → 处理器);纯文本族沿用文档检索的既有扩展面
_PLAIN_EXTS = {".md", ".txt", ".py", ".json", ".yaml", ".yml", ".csv", ".html", ".log", ".tsv"}
_TABLE_EXTS = {".csv", ".tsv", ".xlsx", ".xls"}


def _header(source: Path, pages: int, extra: str = "") -> str:
    """入库产物的来源头:检索命中片段时可溯源到原文件。"""
    lines = [f"[知识库条目] 来源:{source}", f"页/段数:{pages}"]
    if extra:
        lines.append(extra)
    return "\n".join(lines) + "\n\n"


def parse_pdf(path: Path) -> tuple[str, list[int]]:
    """PDF → (全文, 图片型页码列表, 0 基)。

    文本层用 pypdf 提取;图片型判定交给调用方(需要视觉模型逐页转述)。
    """
    from pypdf import PdfReader

    reader = PdfReader(str(path))
    texts: list[str] = []
    image_pages: list[int] = []
    for i, page in enumerate(reader.pages):
        try:
            t = (page.extract_text() or "").strip()
        except Exception:
            t = ""  # 单页提取失败不炸整份(损坏页按图片型走视觉兜底)
        if len(t) < _IMAGE_PAGE_MIN_CHARS:
            image_pages.append(i)
        texts.append(t)
    return "\n\n".join(f"[第{i + 1}页]\n{t}" for i, t in enumerate(texts) if t), image_pages


def parse_docx(path: Path) -> str:
    """docx → 纯文本(段落 + 表格逐行展开;表格是文档问答的高价值部分)。"""
    import docx

    d = docx.Document(str(path))
    parts: list[str] = [p.text for p in d.paragraphs if p.text.strip()]
    for t_i, table in enumerate(d.tables, 1):
        rows = []
        for row in table.rows:
            cells = [c.text.strip() for c in row.cells]
            if any(cells):
                rows.append(" | ".join(cells))
        if rows:
            parts.append(f"[表格{t_i}]\n" + "\n".join(rows))
    return "\n\n".join(parts)


def parse_table(path: Path) -> str:
    """表格(csv/tsv/xlsx/xls)→ 每行「列=值」文本(语义检索对这种形态召回最好)。"""
    import pandas as pd

    if path.suffix.lower() in (".csv", ".tsv"):
        df = pd.read_csv(path, sep="\t" if path.suffix.lower() == ".tsv" else ",")
    else:
        df = pd.read_excel(path)  # xlsx/xls(依赖 openpyxl/xlrd,缺库时给安装指引)
    lines = [f"[表格] {path.name} · {len(df)} 行 × {len(df.columns)} 列"]
    for _, row in df.iterrows():
        fields = [f"{col}={('' if pd.isna(v) else v)}" for col, v in zip(df.columns, row)]
        lines.append(" ; ".join(fields))
    return "\n".join(lines)


def parse_file(path: Path) -> tuple[str, str, list[int]]:
    """解析路由入口:按扩展名分发,返回 (纯文本, 格式备注, 图片型页码列表)。

    图片型页码仅 PDF 有(扫描件页,需调用方拿视觉模型转述);其余格式恒空。"""
    ext = path.suffix.lower()
    if ext == ".pdf":
        text, image_pages = parse_pdf(path)
        note = f"PDF({len(image_pages)} 个图片型页待视觉转述)" if image_pages else "PDF(纯文本层)"
        return text, note, image_pages
    if ext == ".docx":
        return parse_docx(path), "docx(段落+表格)", []
    if ext in _TABLE_EXTS:
        return parse_table(path), "表格(逐行展开)", []
    if ext in _PLAIN_EXTS:
        return path.read_text(encoding="utf-8", errors="ignore"), "纯文本", []
    raise ValueError(f"不支持的文件格式 {ext}(支持:pdf/docx/csv/tsv/xlsx/xls/md/txt 等纯文本)")


def render_pdf_page(path: Path, page_no: int, max_side: int = MAX_SIDE) -> str | None:
    """渲染 PDF 单页为图片 data URL(图片型页的视觉转述前置)。

    渲染库(PyMuPDF)属可选依赖:未安装返回 None,调用方降级跳过该页。
    """
    try:
        import pymupdf  # 新包名(fitz 别名已废弃,导入会发 FutureWarning)
    except ImportError:
        return None
    import base64

    doc = pymupdf.open(str(path))
    try:
        if page_no >= len(doc):
            return None
        # 长边等比缩到视觉入口同一上限:扫描页 2~3K 分辨率直发 token 失控
        page = doc[page_no]
        zoom = min(1.0, max_side / max(page.rect.width, page.rect.height))
        pix = page.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom))
        # tobytes 返回 PNG 字节(新版 save 只收文件名不收流对象)
        b64 = base64.b64encode(pix.tobytes("png")).decode("ascii")
        return f"data:image/png;base64,{b64}"
    finally:
        doc.close()


async def ingest_file(path: str | Path, adapter=None,
                      kb_root: Path | None = None) -> dict:
    """入库主流程:解析(→图片页视觉转述)→ 落盘知识库目录 → 返回统计。

    产物命名 <原名>-<内容hash6>.md:同内容重复入库落同名文件(幂等,
    doc_search 的 chunk hash 机制随之零重嵌);内容变了换文件自然增量。
    """
    src = Path(path).expanduser()
    if not src.is_file():
        raise FileNotFoundError(f"文件不存在:{src}")
    text, note, image_pages = parse_file(src)

    transcribed = skipped = 0
    if image_pages:
        from otter.vision import describe_image

        pages_out: list[str] = []
        for no in image_pages:
            data_url = render_pdf_page(src, no)
            if data_url is None or adapter is None:
                why = "渲染库未装(pip install pymupdf)" if data_url is None else "无视觉通路"
                skipped += 1
                pages_out.append(f"[第{no + 1}页](图片型,{why},未转述)")
                continue
            try:
                desc = await describe_image(
                    adapter, data_url,
                    "这是 PDF 扫描页。请完整转录页面内容:正文、表格逐行、图表给出数据要点。")
                pages_out.append(f"[第{no + 1}页·视觉转述]\n{desc}")
                transcribed += 1
            except Exception:
                skipped += 1
                pages_out.append(f"[第{no + 1}页](视觉转述失败,已跳过)")
        text = (text + "\n\n" + "\n\n".join(pages_out)).strip()
        note += f";视觉转述 {transcribed} 页"
        if skipped:
            note += f",跳过 {skipped} 页"

    if not text.strip():
        raise ValueError("解析结果为空(既无文本层也无图片页内容),不入库")

    root = kb_root if kb_root is not None else Path.cwd() / KB_DIR
    root.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha1((src.name + text).encode("utf-8")).hexdigest()[:6]
    out = root / f"{src.name}-{digest}.md"
    extra = f"格式:{note}" + (f";图片页转述 {transcribed}/{len(image_pages)}" if image_pages else "")
    out.write_text(_header(src, pages=max(1, text.count("[第")), extra=extra) + text,
                   encoding="utf-8")
    return {"out": str(out), "chars": len(text), "note": note,
            "image_pages": len(image_pages), "transcribed": transcribed, "skipped": skipped}


class KbIngestTool(Tool):
    """kb_ingest(2026-12-05):文件入库知识库——「存资料」动作的落地件。

    分工边界(工具描述引导模型自行判断):用户把文件给助手并表达
    「存/记/入库/以后查」→ 本工具;用户「直接问这个文件」→ 先 read_file
    直接答,篇幅大或多次追问才值得入库。入库产物落 .otter/kb/,
    检索走 doc_search(path=.otter/kb)现有混合检索管道,不另设检索工具。
    """

    name = "kb_ingest"
    description = (
        "把文件解析存入知识库,供后续用 doc_search 检索(path 填 .otter/kb)。"
        "支持 pdf(扫描件自动视觉转述)/docx/csv/tsv/xlsx/xls/md/txt。"
        "适用:用户让你「存下这份资料」「入库」「以后可以查」时调用;"
        "用户只是问文件里的问题时不必入库,直接 read_file 回答更直接。"
    )
    parameters = {
        "type": "object",
        "properties": {
            "path": {"type": "string", "description": "要入库的文件路径"},
        },
        "required": ["path"],
    }

    def __init__(self, adapter=None) -> None:
        # adapter(可选):图片型 PDF 视觉转述用;None 时图片页降级跳过不阻断
        self.adapter = adapter

    async def run(self, args: dict) -> str:
        raw = str(args.get("path", "")).strip()
        if not raw:
            return "[otter] 错误:path 为空"
        try:
            info = await ingest_file(raw, adapter=self.adapter)
        except FileNotFoundError as exc:
            return f"[otter] 错误:{exc}"
        except ValueError as exc:
            return f"[otter] 错误:{exc}"
        except ImportError as exc:
            return (f"[otter] 错误:该格式需要的解析库未安装({exc})。"
                    "PDF 需要 pypdf、docx 需要 python-docx、表格需要 pandas(+openpyxl),"
                    "请安装:pip install 'otter-agent[kb]'")
        return (f"已入库:{info['out']}\n正文 {info['chars']} 字 · {info['note']}\n"
                f"后续检索用 doc_search(path='.otter/kb', query=…)")
