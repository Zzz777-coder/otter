#!/usr/bin/env python3
"""GAIA 基准适配器(2026-11-03):HF text-only validation 拷贝 → run_evals 任务集。

为什么接 GAIA:自建 39 题回归集对内有效、对外无通用验收意义;GAIA 是通用助手
基准的事实标准(Meta/HF 2023,官方 leaderboard 各家可比),且判卷为标准答案
归一化匹配(纯确定性)——与本项目"确定性优先,judge 只兜开放题"的验收哲学一致。

数据口径(诚实声明,写进报告):
- 源:hf-mirror 非官方 text-only 拷贝(sayan1101/gaia_filtered_text_only),
  已滤除需看图/听音频的多模态题;官方 validation 165 → 127 题(L1×42/L2×66/L3×19)
- 该拷贝不含附件文件(本题集内 file_name 全空,无遗漏题)
- 判卷:run_evals 的 gaia_answer(官方 normalization 简化版,宽松子串匹配)

用法:
    .venv/bin/python evals/gaia_adapter.py /tmp/gaia_val.parquet
    → 生成 evals/gaia_tasks.json,再由 run_evals.py --tasks gaia_tasks.json 跑
"""
from __future__ import annotations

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


def main() -> int:
    src = sys.argv[1] if len(sys.argv) > 1 else "/tmp/gaia_val.parquet"
    tasks = convert(src)
    out = EVALS_DIR / "gaia_tasks.json"
    out.write_text(json.dumps({"tasks": tasks}, ensure_ascii=False, indent=1),
                   encoding="utf-8")
    from collections import Counter
    print(f"生成 {len(tasks)} 题 → {out}")
    print("Level 分布:", dict(sorted(Counter(t['category'] for t in tasks).items())))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
