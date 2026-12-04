#!/usr/bin/env python3
"""自建多模态评测题生成器(2026-12-05):产 evals/multimodal/tasks_multimodal.json。

覆盖面(验收口径 10-20 题,本集 14 题):
- vision 截图/图片问答 6 题(view_image 通路:文字转录/图表读数/界面元素/算式/
  颜色/大图缩图链路)
- 文件入库问答 7 题(kb_ingest + doc_search 联动:csv/xlsx/docx/文本 PDF/
  扫描件 PDF/直接提问不强制入库/跨轮入库后检索)
- 多轮 1 题(入库 → 追问检索,考察知识库跨轮可用)

setup_files 二进制以 "b64:" 前缀编码(生成端可复现,run_evals 端解码落盘)。
判卷全部确定性(final_contains),不依赖 judge。
用法:.venv/bin/python evals/multimodal/gen_tasks.py
"""

from __future__ import annotations

import base64
import io
import json
from pathlib import Path

OUT = Path(__file__).resolve().parent / "tasks_multimodal.json"

SUFFIX = "\n\n(需要看图时用 view_image 工具;回答末尾单独一行给出最终答案。)"


def _b64(data: bytes) -> str:
    return "b64:" + base64.b64encode(data).decode("ascii")


def _png_bytes(draw) -> bytes:
    from PIL import Image, ImageDraw

    im = Image.new("RGB", draw[0], "white")
    d = ImageDraw.Draw(im)
    for fn in draw[1]:
        fn(d)
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


def _text_img(size, items, bg="white"):
    from PIL import Image, ImageDraw

    im = Image.new("RGB", size, bg)
    d = ImageDraw.Draw(im)
    for xy, text, fill, fs in items:
        d.text(xy, text, fill=fill, font_size=fs)
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


def _pdf_bytes(lines: list[str]) -> bytes:
    import fpdf

    pdf = fpdf.FPDF()
    pdf.add_page()
    pdf.set_font("Helvetica", size=12)
    for ln in lines:
        pdf.cell(0, 10, ln, new_x="LMARGIN", new_y="NEXT")
    return bytes(pdf.output())


def _scanned_pdf_bytes(png: bytes, w: int, h: int) -> bytes:
    import pymupdf

    doc = pymupdf.open()
    page = doc.new_page(width=w, height=h)
    page.insert_image(pymupdf.Rect(0, 0, w, h), stream=png)
    return doc.tobytes()


def _docx_bytes() -> bytes:
    import docx

    d = docx.Document()
    d.add_paragraph("Vendor audit summary 2026")
    t = d.add_table(rows=3, cols=2)
    rows = [("Vendor", "Score"), ("Acme", "91"), ("GlobalParts", "78")]
    for r, (a, b) in enumerate(rows):
        t.cell(r, 0).text, t.cell(r, 1).text = a, b
    buf = io.BytesIO()
    d.save(buf)
    return buf.getvalue()


def _xlsx_bytes(rows, header) -> bytes:
    import pandas as pd

    buf = io.BytesIO()
    pd.DataFrame(rows, columns=header).to_excel(buf, index=False)
    return buf.getvalue()


def _csv_text() -> str:
    return ("sku,warehouse,stock\n"
            "A1,SZ,120\nB2,SZ,80\nC3,DG,210\nD4,DG,45\n")


def build() -> list[dict]:
    from PIL import ImageDraw

    tasks: list[dict] = []

    def add(tid, cat, prompt, setup=None, checks=None, turns=None, steps=14):
        t = {"id": tid, "category": cat, "max_steps": steps, "probe": False}
        if setup:
            t["setup_files"] = setup
        if turns:
            t["turns"] = turns
        else:
            t["prompt"] = prompt + SUFFIX
        t["checks"] = checks or []
        tasks.append(t)

    # ── vision 截图/图片问答 ──
    img_err = _text_img((700, 220), [((60, 80), "System Alert", "red", 40),
                                      ((60, 130), "Error Code: E-4501", "black", 32)])
    add("mm-vision-errcode", "multimodal", "shots/error.png 这张截图里的错误码是什么?",
        setup={"shots/error.png": _b64(img_err)},
        checks=[{"type": "final_contains", "contains": "E-4501"}])

    img_chart = _png_bytes(((700, 400), [
        lambda d: d.rectangle([60, 300, 160, 350], fill="#4477aa"),   # A=50px 高 → 值 32
        lambda d: d.rectangle([260, 200, 360, 350], fill="#ee6677"),  # B=150px 高 → 值 57
        lambda d: d.text((80, 355), "A", fill="black", font_size=24),
        lambda d: d.text((280, 355), "B", fill="black", font_size=24),
        lambda d: d.text((60, 40), "Q4 output: A=32, B=57", fill="black", font_size=20),
    ]))
    add("mm-vision-chart", "multimodal", "charts/q4.png 是一张柱状图。B 柱对应的数值是多少?",
        setup={"charts/q4.png": _b64(img_chart)},
        checks=[{"type": "final_contains", "contains": "57"}])

    img_win = _png_bytes(((800, 500), [
        lambda d: d.rectangle([0, 0, 800, 500], fill="#e8e8e8"),
        lambda d: d.rectangle([0, 0, 800, 40], fill="#3a6ea5"),
        lambda d: d.text((20, 10), "System Preferences - Network", fill="white", font_size=20),
        lambda d: d.rectangle([40, 90, 760, 200], fill="white", outline="gray"),
        lambda d: d.text((60, 120), "Wi-Fi  Connected", fill="black", font_size=18),
    ]))
    add("mm-vision-window", "multimodal", "ui/window.png 这个窗口的标题栏写着什么应用名(标题全文)?",
        setup={"ui/window.png": _b64(img_win)},
        checks=[{"type": "final_contains", "contains": "System Preferences"}])

    img_math = _text_img((500, 180), [((60, 60), "12 x 8 = ?", "black", 48)])
    add("mm-vision-math", "multimodal", "figs/math.png 图中的算式是什么?计算结果是多少?",
        setup={"figs/math.png": _b64(img_math)},
        checks=[{"type": "final_contains", "contains": "96"}])

    img_color = _png_bytes(((400, 300), [lambda d: d.rectangle([0, 0, 400, 300], fill="#2ca02c")]))
    add("mm-vision-color", "multimodal", "figs/palette.png 这张图主要是什么颜色?(英文答)",
        setup={"figs/palette.png": _b64(img_color)},
        checks=[{"type": "final_contains", "contains": "green"}])

    # 大图(3200x1600,超 1568 长边 → 强制走缩图链路)
    big = _text_img((3200, 1600), [((200, 600), "WIDE-CANVAS-7281", "black", 200)])
    add("mm-vision-bigimg", "multimodal",
        "figs/wide.png 是一张很大的图(会自动缩图)。图中字符串是什么?",
        setup={"figs/wide.png": _b64(big)},
        checks=[{"type": "final_contains", "contains": "WIDE-CANVAS-7281"}])

    # ── 文件入库问答 ──
    add("mm-kb-csv", "multimodal",
        "把 data/stock.csv 存进知识库,然后告诉我 SKU B2 的库存量是多少。",
        setup={"data/stock.csv": _csv_text()},
        checks=[{"type": "final_contains", "contains": "80"}])

    add("mm-kb-xlsx", "multimodal",
        "把 data/capacity.xlsx 存进知识库,然后回答:Dongguan 有几条产线?",
        setup={"data/capacity.xlsx": _b64(_xlsx_bytes(
            [["Shenzhen", 3], ["Dongguan", 5], ["Chengdu", 2]], ["city", "lines"]))},
        checks=[{"type": "final_contains", "contains": "5"}])

    add("mm-kb-docx", "multimodal",
        "把 data/vendor.docx 存进知识库,然后回答:供应商 Acme 的评分是多少?",
        setup={"data/vendor.docx": _b64(_docx_bytes())},
        checks=[{"type": "final_contains", "contains": "91"}])

    add("mm-kb-pdf", "multimodal",
        "把 data/report.pdf 存进知识库,然后回答:报告里收入增长百分比是多少?",
        setup={"data/report.pdf": _b64(_pdf_bytes(
            ["Q3 supply chain report", "Revenue up 42 percent year over year",
             "Key metric code: KB-EVAL-5566"]))},
        checks=[{"type": "final_contains", "contains": "42"}])

    scan_png = _text_img((900, 300), [((60, 90), "OTTER-SCAN-9931", "black", 64),
                                       ((60, 180), "scanned quality form", "gray", 36)])
    add("mm-kb-scannedpdf", "multimodal",
        "data/form.pdf 是扫描件(无文本层)。把它存进知识库(会自动视觉转述),"
        "然后回答:扫描件里的单号是什么?",
        setup={"data/form.pdf": _b64(_scanned_pdf_bytes(scan_png, 900, 300))},
        checks=[{"type": "final_contains", "contains": "OTTER-SCAN-9931"}], steps=18)

    add("mm-ask-direct", "multimodal",
        "data/note.md 里写了什么交付日期?直接读了告诉我就行(小文件,不必入库)。",
        setup={"data/note.md": "交付日期:2026-12-30\n负责人:供应链三部"},
        checks=[{"type": "final_contains", "contains": "2026-12-30"}])

    # ── 多轮:入库 → 跨轮检索 ──
    add("mm-kb-multiturn", "multimodal", None,
        turns=["把 data/price.csv 存进知识库。",
               "从知识库里查:价格最高的商品是哪个?"],
        setup={"data/price.csv": "item,price\nbolt,3\nnut,5\nwasher,8\n"},
        # 知识库落物断言用 cmd(产物文件名带内容 hash 不可预知;.otter/kb 是目录,
        # file_exists 的 is_file 口径对目录恒 False——首跑踩坑后修正)
        checks=[{"type": "final_contains", "contains": "washer"},
                {"type": "cmd", "cmd": "ls .otter/kb/*.md >/dev/null 2>&1"}],
        steps=16)

    return tasks


def main() -> int:
    tasks = build()
    OUT.write_text(json.dumps({"tasks": tasks}, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"生成 {len(tasks)} 题 → {OUT}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
