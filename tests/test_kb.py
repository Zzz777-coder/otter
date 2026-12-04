"""2026-12-05 知识库入库离线测试:解析路由 / 幂等落盘 / 图片型 PDF 视觉转述
(fake adapter) / kb_ingest 与 view_image 工具面 / doc_search 联动检索。

可选解析库缺失时跳过对应用例(项目可选依赖纪律:缺库不红)。
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from otter.kb import KbIngestTool, ingest_file, parse_file
from otter.rag import doc_hybrid_search
from otter.vision import ViewImageTool

_PNG_1PX = ("data:image/png;base64,"
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==")


class FakeVisionAdapter:
    """回放固定描述并捕获请求的假视觉 adapter。"""

    def __init__(self, reply: str = "一张写着 OTTER-KB-TEST 的图") -> None:
        self.reply = reply
        self.requests: list[list] = []

    async def complete_stream(self, messages, tools=None, on_text_delta=None):
        self.requests.append(list(messages))
        from otter.models.types import ModelResponse

        return ModelResponse(content=self.reply)


def _make_files(tmp_path: Path) -> dict[str, Path]:
    files: dict[str, Path] = {}
    # 纯文本 PDF(fpdf2 已是项目可选件,缺失跳过 PDF 用例)
    fpdf = pytest.importorskip("fpdf")
    pdf = fpdf.FPDF()
    pdf.add_page()
    pdf.set_font("Helvetica", size=12)
    pdf.cell(0, 10, "Q3 revenue up 42 percent; key code KB-CASE-3319", new_x="LMARGIN", new_y="NEXT")
    pdf.output(str(tmp_path / "report.pdf"))
    files["pdf"] = tmp_path / "report.pdf"
    # docx(段落+表格)
    docx_mod = pytest.importorskip("docx")
    d = docx_mod.Document()
    d.add_paragraph("Vendor audit summary")
    t = d.add_table(rows=2, cols=2)
    t.cell(0, 0).text, t.cell(0, 1).text = "Vendor", "Score"
    t.cell(1, 0).text, t.cell(1, 1).text = "Acme", "91"
    d.save(str(tmp_path / "vendor.docx"))
    files["docx"] = tmp_path / "vendor.docx"
    # 表格
    pd = pytest.importorskip("pandas")
    pytest.importorskip("openpyxl")  # xlsx 引擎
    pd.DataFrame({"city": ["Shenzhen", "Dongguan"], "lines": [3, 5]}).to_excel(
        str(tmp_path / "cap.xlsx"), index=False)
    pd.DataFrame({"sku": ["A1", "B2"], "stock": [120, 80]}).to_csv(
        str(tmp_path / "stock.csv"), index=False)
    files["xlsx"], files["csv"] = tmp_path / "cap.xlsx", tmp_path / "stock.csv"
    return files


# ── 解析路由 ───────────────────────────────────────────────────────


def test_parse_routes_all_formats(tmp_path):
    files = _make_files(tmp_path)
    text, note, imgp = parse_file(files["pdf"])
    assert "KB-CASE-3319" in text and imgp == [] and "PDF" in note
    text, _, _ = parse_file(files["docx"])
    assert "Vendor audit summary" in text and "Acme | 91" in text  # 表格逐行展开
    text, _, _ = parse_file(files["xlsx"])
    assert "city=Shenzhen ; lines=3" in text
    text, _, _ = parse_file(files["csv"])
    assert "sku=A1 ; stock=120" in text


def test_parse_unsupported_extension(tmp_path):
    p = tmp_path / "x.zip"
    p.write_text("binary?")
    with pytest.raises(ValueError, match="不支持的文件格式"):
        parse_file(p)


# ── 入库:落盘 / 幂等 / 来源头 ──────────────────────────────────────


def test_ingest_lands_with_source_header_and_idempotent(tmp_path):
    files = _make_files(tmp_path)
    kb = tmp_path / "kbroot"
    info1 = asyncio.run(ingest_file(files["csv"], kb_root=kb))
    assert info1["out"].startswith(str(kb)) and Path(info1["out"]).is_file()
    body = Path(info1["out"]).read_text(encoding="utf-8")
    assert f"来源:{files['csv']}" in body and "sku=A1" in body
    # 同内容重复入库 → 同名产物(幂等;doc_search 的 chunk hash 机制随之零重嵌)
    info2 = asyncio.run(ingest_file(files["csv"], kb_root=kb))
    assert info2["out"] == info1["out"]
    assert len(list(kb.glob("*.md"))) == 1


def test_ingest_missing_file(tmp_path):
    with pytest.raises(FileNotFoundError):
        asyncio.run(ingest_file(tmp_path / "nope.pdf", kb_root=tmp_path))


# ── 图片型 PDF:视觉转述(fake adapter)/ 无 adapter 降级 ────────────


def _make_scanned_pdf(tmp_path: Path) -> Path:
    pytest.importorskip("pymupdf")
    pytest.importorskip("PIL")
    import pymupdf
    from PIL import Image

    img = tmp_path / "page.png"
    Image.new("RGB", (600, 200), "white").save(img)
    doc = pymupdf.open()
    page = doc.new_page(width=600, height=200)
    page.insert_image(pymupdf.Rect(0, 0, 600, 200), filename=str(img))
    doc.save(str(tmp_path / "scanned.pdf"))
    return tmp_path / "scanned.pdf"


def test_ingest_scanned_pdf_transcribes_via_vision(tmp_path):
    p = _make_scanned_pdf(tmp_path)
    adapter = FakeVisionAdapter(reply="扫描页内容:2026 年三季度产能规划表,深圳 3 条线。")
    info = asyncio.run(ingest_file(p, adapter=adapter, kb_root=tmp_path / "kb"))
    assert info["image_pages"] == 1 and info["transcribed"] == 1 and info["skipped"] == 0
    body = Path(info["out"]).read_text(encoding="utf-8")
    assert "[第1页·视觉转述]" in body and "产能规划表" in body
    # 转述请求:图片附件确实进了消息协议
    assert adapter.requests and adapter.requests[0][-1].images


def test_ingest_scanned_pdf_degrades_without_adapter(tmp_path):
    """无视觉通路:图片页跳过并注明,入库本身不阻断(降级取向)。"""
    p = _make_scanned_pdf(tmp_path)
    info = asyncio.run(ingest_file(p, adapter=None, kb_root=tmp_path / "kb"))
    assert info["transcribed"] == 0 and info["skipped"] == 1
    body = Path(info["out"]).read_text(encoding="utf-8")
    assert "未转述" in body


# ── 工具面 ─────────────────────────────────────────────────────────


def test_kb_ingest_tool_paths(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    files = _make_files(tmp_path)
    tool = KbIngestTool(adapter=None)
    ok = asyncio.run(tool.run({"path": str(files["csv"])}))
    assert "已入库" in ok and ".otter/kb" in ok
    assert "错误" in asyncio.run(tool.run({"path": ""}))
    assert "不存在" in asyncio.run(tool.run({"path": str(tmp_path / "nope.csv")}))
    bad = tmp_path / "x.zip"
    bad.write_text("z")
    assert "不支持的文件格式" in asyncio.run(tool.run({"path": str(bad)}))


def test_view_image_tool(tmp_path):
    from PIL import Image

    p = tmp_path / "shot.png"
    Image.new("RGB", (60, 40), "blue").save(p)
    adapter = FakeVisionAdapter(reply="一张纯蓝色小图")
    tool = ViewImageTool(adapter)
    out = asyncio.run(tool.run({"path": str(p), "question": "图什么颜色"}))
    assert out == "一张纯蓝色小图"
    assert adapter.requests[0][-1].images == [adapter.requests[0][-1].images[0]]
    # 无 adapter:明确提示而非异常
    assert "视觉通路未装配" in asyncio.run(ViewImageTool(None).run({"path": str(p)}))
    assert "错误" in asyncio.run(tool.run({"path": str(tmp_path / "nope.png")}))


# ── doc_search 联动:入库产物可被现有管道检索 ───────────────────────


def test_doc_search_retrieves_kb_products(tmp_path):
    files = _make_files(tmp_path)
    asyncio.run(ingest_file(files["pdf"], kb_root=tmp_path / ".otter" / "kb"))

    async def fake_embed(texts):
        # 关键词→固定向量:含 "revenue" 的文本给 x 向量,查询给同向
        return [[0.9, 0.1] if "revenue" in t or "季度营收" in t else [0.0, 1.0] for t in texts]

    hits = asyncio.run(doc_hybrid_search(tmp_path, "季度营收 增长",
                                         embed_fn=fake_embed))
    assert hits and "report.pdf" in hits[0].key


def test_doc_search_excludes_only_rag_index_dir(tmp_path):
    """2026-12-05 排除面收窄回归:.otter/rag(索引库)仍排除,.otter/kb(知识库)可检索。"""
    (tmp_path / ".otter" / "rag").mkdir(parents=True)
    (tmp_path / ".otter" / "rag" / "selfindex.md").write_text("ZYXW-INDEX-NOISE", encoding="utf-8")
    (tmp_path / ".otter" / "kb").mkdir(parents=True)
    (tmp_path / ".otter" / "kb" / "entry.md").write_text("KB-GOLD-3319 知识库条目", encoding="utf-8")
    hits = asyncio.run(doc_hybrid_search(tmp_path, "知识库条目 KB-GOLD"))
    keys = [h.key for h in hits]
    assert any("entry.md" in k for k in keys)
    assert not any("selfindex" in k for k in keys)
