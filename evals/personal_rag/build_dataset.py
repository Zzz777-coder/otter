"""Step 1 构建器：落盘 32 篇私有知识库文档、按类别 4:6 固定种子切分 Dev 20 / Blind Holdout 30 并锁定 SHA-256。"""

from __future__ import annotations

import hashlib
import json
import random
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from corpus_data import build_documents, build_questions

BASE_DIR = Path(__file__).resolve().parent
DOCS_DIR = BASE_DIR / "docs"
SPLITS_DIR = BASE_DIR / "splits"
SPLIT_SEED = 42


def sha256_file(path: Path) -> str:
    """计算单个文件的 SHA-256 指纹。"""
    return hashlib.sha256(path.read_bytes()).hexdigest()


def sha256_dir(root: Path) -> str:
    """对目录下所有语料文件按相对路径排序计算聚合 SHA-256，防止语料被隐性修改（忽略 macOS .DS_Store）。"""
    h = hashlib.sha256()
    for p in sorted(root.rglob("*")):
        if p.is_file() and ".otter" not in p.parts and p.name != ".DS_Store":
            rel = p.relative_to(root).as_posix()
            h.update(rel.encode("utf-8"))
            h.update(b"\x00")
            h.update(p.read_bytes())
            h.update(b"\x00")
    return h.hexdigest()


def build_and_freeze() -> dict[str, Any]:
    """生成文档、校验全部 50 题真值锚点闭合，并按类别分层冻结 Dev 20 / Holdout 30。"""
    docs = build_documents()
    questions = build_questions()
    assert len(questions) == 50, f"题目总数应为 50，实际 {len(questions)}"

    # 1. 落盘 32 篇多格式私有知识库文档（保持目录结构）
    DOCS_DIR.mkdir(parents=True, exist_ok=True)
    for rel, content in docs.items():
        target = DOCS_DIR / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")

    # 2. 确定性真值闭合校验：确保每题的 gold_doc 存在且 gold_anchor 原文出现在目标文档中
    for q in questions:
        doc_path = DOCS_DIR / q["gold_doc"]
        assert doc_path.is_file(), f"{q['qid']} 目标文档缺失: {q['gold_doc']}"
        text = doc_path.read_text(encoding="utf-8")
        assert q["gold_anchor"] in text, f"{q['qid']} 锚点未在文档中找到: {q['gold_anchor']}"

    # 3. 固定随机种子按 5 大类别精确 4:6 切分（每类 4 题进 Dev=20，6 题进 Blind Holdout=30）
    rng = random.Random(SPLIT_SEED)
    by_cat: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for q in sorted(questions, key=lambda x: x["qid"]):
        by_cat[q["category"]].append(q)

    dev_items: list[dict[str, Any]] = []
    holdout_items: list[dict[str, Any]] = []
    for cat in sorted(by_cat.keys()):
        bucket = list(by_cat[cat])
        assert len(bucket) == 10, f"类别 {cat} 题数应为 10，实际 {len(bucket)}"
        rng.shuffle(bucket)
        dev_items.extend(bucket[:4])
        holdout_items.extend(bucket[4:])

    dev_items.sort(key=lambda x: x["qid"])
    holdout_items.sort(key=lambda x: x["qid"])

    assert len(dev_items) == 20 and len(holdout_items) == 30
    assert {x["qid"] for x in dev_items}.isdisjoint({x["qid"] for x in holdout_items})

    SPLITS_DIR.mkdir(parents=True, exist_ok=True)
    dev_path = SPLITS_DIR / "dev_20.json"
    holdout_path = SPLITS_DIR / "holdout_30.json"
    dev_path.write_text(json.dumps(dev_items, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    holdout_path.write_text(json.dumps(holdout_items, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    # 4. 写 FREEZE_MANIFEST.md 锁定语料与切分 SHA-256（绝不暴露 Holdout 题目正文）
    docs_sha = sha256_dir(DOCS_DIR)
    dev_sha = sha256_file(dev_path)
    holdout_sha = sha256_file(holdout_path)
    dev_cat = Counter(x["category"] for x in dev_items)
    hold_cat = Counter(x["category"] for x in holdout_items)
    now_str = datetime.now(timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M:%S %z")

    cat_rows = "\n".join(
        f"| `{c}` | {dev_cat[c]} | {hold_cat[c]} | {dev_cat[c] + hold_cat[c]} |"
        for c in sorted(by_cat.keys())
    )
    manifest = f"""# FREEZE_MANIFEST — Personal Agent 私有知识库 50 题评测集

- **冻结时间**：{now_str}
- **私有知识库规模**：**{len(docs)}** 篇多格式私有文档（Markdown / YAML / Python / JSON / CSV），总计 {sum(len(v) for v in docs.values()):,} 字
- **抽样切分**：固定种子 `seed={SPLIT_SEED}`，按 5 大类别精确 4:6 分层切分（Dev 20 / Blind Holdout 30，零交集）

## SHA-256 校验指纹

| 工件 | 规模 | SHA-256 |
|---|---|---|
| `docs/`（全部私有语料） | {len(docs)} 篇文档 | `{docs_sha}` |
| `splits/dev_20.json` | 20 题 | `{dev_sha}` |
| `splits/holdout_30.json` | 30 题 | `{holdout_sha}` |

## 类别分层汇总

| 类别 (`category`) | Dev (20) | Holdout (30) | 合计 (50) |
|---|---:|---:|---:|
{cat_rows}

## 反过拟合与防泄露红线

1. 调优期间（Step 2 ~ Step 4）严禁查看、打印或针对 `splits/holdout_30.json` 调整任何规则或参数。
2. `holdout_30.json` 在整轮专项中仅允许运行 2 次：`Before`（旧版 `otter`）一次 + `After`（终版最优方案）一次。
3. 终考前后自动核验 `docs/` 与 `holdout_30.json` 的 SHA-256 与本清单一致。
"""
    (BASE_DIR / "FREEZE_MANIFEST.md").write_text(manifest, encoding="utf-8")

    return {
        "num_docs": len(docs),
        "total_chars": sum(len(v) for v in docs.values()),
        "dev_count": len(dev_items),
        "holdout_count": len(holdout_items),
        "docs_sha256": docs_sha,
        "dev_sha256": dev_sha,
        "holdout_sha256": holdout_sha,
    }


if __name__ == "__main__":
    print(json.dumps(build_and_freeze(), ensure_ascii=False, indent=2))
