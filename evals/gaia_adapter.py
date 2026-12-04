#!/usr/bin/env python3
"""GAIA 基准适配器:validation 题 → run_evals 任务集。

为什么接 GAIA:自建 39 题回归集对内有效、对外无通用验收意义;GAIA 是通用助手
基准的事实标准(Meta/HF 2023,官方 leaderboard 各家可比),且判卷为标准答案
归一化匹配(纯确定性)——与本项目"确定性优先,judge 只兜开放题"的验收哲学一致。

数据口径(诚实声明,写进报告):
- 127 题版(2026-11-03):hf-mirror 非官方 text-only 拷贝(sayan1101/gaia_filtered_text_only),
  已滤除需看图/听音频的多模态题;官方 validation 165 → 127 题(L1×42/L2×66/L3×19);
  该拷贝不含附件文件(本题集内 file_name 全空)
- 165 题全量版(2026-12-05):hf-mirror 非 gated 拷贝(evatan/GAIA,与官方 38 附件
  清单一致),metadata.jsonl + 38 个附件实体;xlsx/pdf/docx 等文本附件题 agent 直接
  可解,图片附件题走 view_image 视觉通路,音频附件题(.mp3)超出能力面预期失败
  (保留在全量口径内如实计,报告单列)
- 判卷:run_evals 的 gaia_answer(官方 normalization 简化版,宽松子串匹配)

用法:
    .venv/bin/python evals/gaia_adapter.py /tmp/gaia_val.parquet       # 旧路:127 题 → gaia_tasks.json
    .venv/bin/python evals/gaia_adapter.py /tmp/gaia-full/validation/metadata.jsonl
                                                                       # 全量:165 题(附件注入)→ gaia_tasks_full.json
"""
from __future__ import annotations

import base64
import json
import sys
from pathlib import Path

EVALS_DIR = Path(__file__).resolve().parent

# 尾部格式指令:GAIA 判卷为答案子串匹配,给 agent 明确的收尾信号
SUFFIX = ("\n\n(Think step by step using your tools. "
          "End your reply with the exact final answer.)")


def convert(parquet_path: str) -> list[dict]:
    import pandas as pd

    df = pd.read_parquet(parquet_path)
    tasks = []
    for _, row in df.iterrows():
        level = int(row["Level"])
        tasks.append({
            "id": f"gaia-l{level}-{str(row['task_id'])[:8]}",
            "category": f"gaia-L{level}",  # 报告按 Level 天然分组
            "prompt": str(row["Question"]).strip() + SUFFIX,
            # 2026-11-03 上调 30→40:冒烟 10 题中 3 个失败里有 2 个是 30 步卡死(GAIA 长任务),
            # 自建集默认 12 更不够,GAIA 多步(检索+读页+计算)需要更多步数预算
            "max_steps": 40,
            "checks": [{"type": "gaia_answer", "answer": str(row["Final answer"])}],
            "probe": False,
        })
    return tasks


def convert_full(metadata_path: str) -> list[dict]:
    """2026-12-05 全量模式:官方 metadata.jsonl + 同目录附件实体 → 165 题任务集。

    附件以 b64 注入 setup_files(run_evals 解码落盘到任务工作区根,与题目
    引用的 file_name 同名);音频后缀题单独 category 便于报告分组披露。
    """
    meta = Path(metadata_path)
    attach_dir = meta.parent
    audio_exts = {".mp3", ".mp4", ".wav", ".m4a"}
    tasks = []
    with meta.open(encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            row = json.loads(line)
            level = int(row["Level"])
            fname = str(row.get("file_name") or "").strip()
            t = {
                "id": f"gaia-l{level}-{str(row['task_id'])[:8]}",
                "category": f"gaia-L{level}",
                "prompt": str(row["Question"]).strip() + SUFFIX,
                "max_steps": 40,
                "checks": [{"type": "gaia_answer", "answer": str(row["Final answer"])}],
                "probe": False,
            }
            if fname:
                blob = attach_dir / fname
                if not blob.is_file():
                    # 附件缺失(拷贝不全)如实跳过该题,不静默降级为无附件题
                    print(f"[skip] 附件缺失 {fname},跳过 {t['id']}")
                    continue
                t["setup_files"] = {fname: "b64:" + base64.b64encode(
                    blob.read_bytes()).decode("ascii")}
                if blob.suffix.lower() in audio_exts:
                    t["category"] = "gaia-audio"  # 报告单列:超出能力面,预期失败
            tasks.append(t)
    return tasks


def main() -> int:
    src = sys.argv[1] if len(sys.argv) > 1 else "/tmp/gaia_val.parquet"
    if src.endswith(".jsonl"):
        tasks = convert_full(src)
        out = EVALS_DIR / "gaia_tasks_full.json"
    else:
        tasks = convert(src)
        out = EVALS_DIR / "gaia_tasks.json"
    out.write_text(json.dumps({"tasks": tasks}, ensure_ascii=False, indent=1),
                   encoding="utf-8")
    from collections import Counter
    print(f"生成 {len(tasks)} 题 → {out}")
    print("Level 分布:", dict(sorted(Counter(t['category'] for t in tasks).items())))
    n_attach = sum(1 for t in tasks if t.get("setup_files"))
    print(f"带附件题:{n_attach}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
