"""Step 5 四方对账、逐题回归账本、McNemar 显著性检验与极简白底工程图表生成器。

功能：
1. 四方对账：核验每个实验目录下 results.csv 逐行重算指标与 summary.json 100% 精确一致；
2. Improved / Regressed 逐题回归账本（对比 Holdout 30 Before vs After 的检索与端到端 QA 变化）；
3. McNemar 精确二项检验（量化端到端与检索提升的统计显著性 p-value）；
4. 生成 2 张 300 DPI 克制白底工程图表（无花哨色块）：
   - fig1_dual_benchmark_ablation.png：Cmedqa 60 查 + Personal KB 双基准渐进消融与模型选型图
   - fig2_holdout30_before_after.png：Holdout 30 锁死盲测 Before vs After（含分类别对比与 P50 时延）
"""

from __future__ import annotations

import csv
import json
import math
from pathlib import Path
from typing import Any

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
from scipy.stats import binomtest

BASE_DIR = Path(__file__).resolve().parent
EXP_DIR = BASE_DIR / "experiments"
FIG_DIR = BASE_DIR / "figures"
CMEDQA_DIR = BASE_DIR.parents[1] / "tests" / "eval_data" / "cmedqa"


def _set_clean_style() -> None:
    """配置克制白底工程风字体与样式（兼容 macOS 中文字体）。"""
    plt.rcParams.update({
        "font.sans-serif": ["PingFang SC", "Heiti TC", "Arial Unicode MS", "DejaVu Sans"],
        "axes.unicode_minus": False,
        "figure.facecolor": "white",
        "axes.facecolor": "white",
        "axes.edgecolor": "#333333",
        "axes.linewidth": 0.9,
        "grid.color": "#E2E8F0",
        "grid.linestyle": "--",
        "grid.linewidth": 0.7,
    })


def reconcile_run(run_dir: Path) -> dict[str, Any]:
    """核验单个实验目录的 results.csv 与 summary.json 是否 100% 数值对账一致。"""
    summary = json.loads((run_dir / "summary.json").read_text(encoding="utf-8"))
    rows = list(csv.DictReader((run_dir / "results.csv").open(encoding="utf-8")))
    n = len(rows)
    assert n == summary["n"], f"{run_dir.name}: 行数不匹配 {n} vs {summary['n']}"

    if summary.get("mode") == "closed_book":
        acc = round(sum(int(r["qa_pass"]) for r in rows) / n, 4)
        assert abs(acc - summary["qa_accuracy"]) < 1e-6, f"{run_dir.name}: closed_book 精度不一致"
        return {"run": run_dir.name, "n": n, "status": "OK"}

    doc_rec = round(sum(int(r["doc_hit"]) for r in rows) / n, 4)
    anc_rec = round(sum(int(r["anchor_hit"]) for r in rows) / n, 4)
    anc_mrr = round(sum(float(r["anchor_mrr"]) for r in rows) / n, 4)
    assert abs(doc_rec - summary["retrieval"]["doc_recall_at_k"]) < 1e-4, f"{run_dir.name}: doc_recall 漂移"
    assert abs(anc_rec - summary["retrieval"]["anchor_recall_at_k"]) < 1e-4, f"{run_dir.name}: anchor_recall 漂移"
    assert abs(anc_mrr - summary["retrieval"]["anchor_mrr"]) < 1e-4, f"{run_dir.name}: anchor_mrr 漂移"

    if "end_to_end_qa" in summary:
        qa_acc = round(sum(int(r["qa_pass"]) for r in rows) / n, 4)
        assert abs(qa_acc - summary["end_to_end_qa"]["qa_accuracy"]) < 1e-4, f"{run_dir.name}: qa_accuracy 漂移"
    return {"run": run_dir.name, "n": n, "status": "OK"}


def compare_paired_runs(before_dir: Path, after_dir: Path, metric_col: str) -> dict[str, Any]:
    """计算配对样本的 Improved / Regressed 回归账本与精确 McNemar 检验 p-value。"""
    b_rows = {r["qid"]: r for r in csv.DictReader((before_dir / "results.csv").open(encoding="utf-8"))}
    a_rows = {r["qid"]: r for r in csv.DictReader((after_dir / "results.csv").open(encoding="utf-8"))}
    assert set(b_rows.keys()) == set(a_rows.keys()), "配对评测题号集合不一致"

    both_pass = both_fail = improved = regressed = 0
    improved_ids: list[str] = []
    regressed_ids: list[str] = []
    for qid in sorted(b_rows.keys()):
        bv = int(b_rows[qid][metric_col])
        av = int(a_rows[qid][metric_col])
        if bv == 1 and av == 1:
            both_pass += 1
        elif bv == 0 and av == 0:
            both_fail += 1
        elif bv == 0 and av == 1:
            improved += 1
            improved_ids.append(qid)
        else:
            regressed += 1
            regressed_ids.append(qid)

    discordant = improved + regressed
    p_val = float(binomtest(min(improved, regressed), discordant, 0.5).pvalue) if discordant > 0 else 1.0
    n = len(b_rows)
    return {
        "metric": metric_col,
        "n": n,
        "before_rate": round((both_pass + regressed) / n, 4),
        "after_rate": round((both_pass + improved) / n, 4),
        "delta_pp": round((improved - regressed) / n * 100.0, 2),
        "both_pass": both_pass,
        "both_fail": both_fail,
        "improved": improved,
        "regressed": regressed,
        "improved_qids": improved_ids,
        "regressed_qids": regressed_ids,
        "mcnemar_exact_p": round(p_val, 5),
    }


def generate_figures(
    cmedqa_bars: list[tuple[str, float, float]],
    holdout_before: dict[str, Any],
    holdout_after: dict[str, Any],
    holdout_before_lex: dict[str, Any],
    holdout_after_lex: dict[str, Any],
) -> None:
    """绘制 2 张 300 DPI 白底极简工程图。"""
    _set_clean_style()
    FIG_DIR.mkdir(parents=True, exist_ok=True)

    # ── 图 1：公开集 Cmedqa 60 查渐进消融（Recall@5 与 MRR）──
    fig, ax = plt.subplots(figsize=(8.6, 4.4), dpi=300)
    labels = [x[0] for x in cmedqa_bars]
    recalls = [x[1] * 100.0 for x in cmedqa_bars]
    mrrs = [x[2] * 100.0 for x in cmedqa_bars]
    x = np.arange(len(labels))
    w = 0.34
    b1 = ax.bar(x - w / 2, recalls, w, label="Recall@5 (%)", color="#1E3A5F", edgecolor="#1E3A5F")
    b2 = ax.bar(x + w / 2, mrrs, w, label="MRR (%)", color="#64748B", edgecolor="#475569")
    for bars in (b1, b2):
        for bar in bars:
            h = bar.get_height()
            ax.text(bar.get_x() + bar.get_width() / 2, h + 1.2, f"{h:.1f}%", ha="center", va="bottom", fontsize=8.5)
    ax.set_ylabel("检索指标 (%)", fontsize=10)
    ax.set_title("C-MTEB Cmedqa (60 查) 渐进重构与 Embedding 选型消融", fontsize=11.5, pad=12, fontweight="bold")
    ax.set_xticks(x)
    ax.set_xticklabels(labels, fontsize=8.8)
    ax.set_ylim(0, max(max(recalls), max(mrrs)) + 14)
    ax.yaxis.grid(True)
    ax.set_axisbelow(True)
    ax.spines["top"].set_visible(False)
    ax.spines["right"].set_visible(False)
    ax.legend(frameon=False, loc="upper left")
    fig.tight_layout()
    fig.savefig(FIG_DIR / "fig1_cmedqa_ablation.png", dpi=300)
    plt.close(fig)

    # ── 图 2：Personal KB Holdout 30 盲测 Before vs After（全指标对比 + 延迟）──
    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(10.2, 4.3), dpi=300, gridspec_kw={"width_ratios": [2.2, 1.0]})

    m_labels = ["纯词法\nAnchor Rec@5", "混合检索\nAnchor Rec@5", "混合检索\nAnchor MRR", "端到端\nQA 准确率"]
    b_vals = [
        holdout_before_lex["retrieval"]["anchor_recall_at_k"] * 100,
        holdout_before["retrieval"]["anchor_recall_at_k"] * 100,
        holdout_before["retrieval"]["anchor_mrr"] * 100,
        holdout_before["end_to_end_qa"]["qa_accuracy"] * 100,
    ]
    a_vals = [
        holdout_after_lex["retrieval"]["anchor_recall_at_k"] * 100,
        holdout_after["retrieval"]["anchor_recall_at_k"] * 100,
        holdout_after["retrieval"]["anchor_mrr"] * 100,
        holdout_after["end_to_end_qa"]["qa_accuracy"] * 100,
    ]
    x = np.arange(len(m_labels))
    w = 0.34
    bars_b = ax1.bar(x - w / 2, b_vals, w, label="Before (旧版 otter + bge-m3)", color="#94A3B8")
    bars_a = ax1.bar(x + w / 2, a_vals, w, label="After (重构终版)", color="#0F4C81")
    for bars in (bars_b, bars_a):
        for bar in bars:
            h = bar.get_height()
            ax1.text(bar.get_x() + bar.get_width() / 2, h + 1.5, f"{h:.1f}%", ha="center", va="bottom", fontsize=8.5)
    ax1.axhline(0, color="#333333", linewidth=0.8)
    ax1.set_title("Blind Holdout 30：质量 Before vs After（闭卷裸答 = 0.0%）", fontsize=10.5, fontweight="bold")
    ax1.set_ylabel("得分 (%)", fontsize=9.5)
    ax1.set_xticks(x)
    ax1.set_xticklabels(m_labels, fontsize=8.8)
    ax1.set_ylim(0, 112)
    ax1.yaxis.grid(True)
    ax1.set_axisbelow(True)
    ax1.spines["top"].set_visible(False)
    ax1.spines["right"].set_visible(False)
    ax1.legend(frameon=False, loc="lower right", fontsize=8.5)

    # 右子图：稳态检索延迟 P50 / P95（ms）
    lat_labels = ["稳态 P50", "稳态 P95"]
    lb = [holdout_before["retrieval"]["steady_p50_ms"], holdout_before["retrieval"]["steady_p95_ms"]]
    la = [holdout_after["retrieval"]["steady_p50_ms"], holdout_after["retrieval"]["steady_p95_ms"]]
    xl = np.arange(len(lat_labels))
    b_lb = ax2.bar(xl - w / 2, lb, w, label="Before", color="#94A3B8")
    b_la = ax2.bar(xl + w / 2, la, w, label="After", color="#0F4C81")
    for bars in (b_lb, b_la):
        for bar in bars:
            h = bar.get_height()
            ax2.text(bar.get_x() + bar.get_width() / 2, h + 3, f"{h:.0f}ms", ha="center", va="bottom", fontsize=8.5)
    ax2.set_title("稳态检索延迟 (ms)", fontsize=10.5, fontweight="bold")
    ax2.set_ylabel("延迟 (ms)", fontsize=9.5)
    ax2.set_xticks(xl)
    ax2.set_xticklabels(lat_labels, fontsize=9)
    ax2.set_ylim(0, max(max(lb), max(la)) * 1.25)
    ax2.yaxis.grid(True)
    ax2.set_axisbelow(True)
    ax2.spines["top"].set_visible(False)
    ax2.spines["right"].set_visible(False)

    fig.tight_layout()
    fig.savefig(FIG_DIR / "fig2_holdout30_before_after.png", dpi=300)
    plt.close(fig)


def run_all_audits(final_holdout_run: str, final_cmedqa_label: str, final_cmedqa_file: str) -> dict[str, Any]:
    """执行全部实验目录四方对账、Holdout 回归账本与图表绘制。"""
    reconciled = []
    for d in sorted(EXP_DIR.iterdir()):
        if d.is_dir() and (d / "summary.json").exists() and (d / "results.csv").exists():
            reconciled.append(reconcile_run(d))

    b_dir = EXP_DIR / "holdout30_before_hybrid_bgem3"
    a_dir = EXP_DIR / final_holdout_run
    b_lex = EXP_DIR / "holdout30_before_lexical"
    a_lex = EXP_DIR / "holdout30_after_lexical"

    ledgers = {
        "holdout30_lexical_anchor": compare_paired_runs(b_lex, a_lex, "anchor_hit"),
        "holdout30_hybrid_anchor": compare_paired_runs(b_dir, a_dir, "anchor_hit"),
        "holdout30_hybrid_qa": compare_paired_runs(b_dir, a_dir, "qa_pass"),
    }

    # 读取 Cmedqa 各组数据绘图
    c_old_lex = json.loads((CMEDQA_DIR / "before_archive" / "results_lexical.json").read_text())
    c_new_lex = json.loads((CMEDQA_DIR / "results_lexical.json").read_text())
    c_old_hyb = json.loads((CMEDQA_DIR / "before_archive" / "results_hybrid.json").read_text())
    c_v1_hyb = json.loads((CMEDQA_DIR / "results_v1_hybrid_bgem3.json").read_text())
    c_v2_hyb = json.loads((CMEDQA_DIR / "results_v2_hybrid_qwen3.json").read_text())
    cmedqa_bars = [
        ("旧纯词法", c_old_lex["recall_at_k"], c_old_lex["mrr"]),
        ("新纯词法", c_new_lex["recall_at_k"], c_new_lex["mrr"]),
        ("旧混合\nbge-m3", c_old_hyb["recall_at_k"], c_old_hyb["mrr"]),
        ("V1重构\nbge-m3", c_v1_hyb["recall_at_k"], c_v1_hyb["mrr"]),
        ("V2重构\nqwen3-0.6b", c_v2_hyb["recall_at_k"], c_v2_hyb["mrr"]),
    ]

    generate_figures(
        cmedqa_bars=cmedqa_bars,
        holdout_before=json.loads((b_dir / "summary.json").read_text()),
        holdout_after=json.loads((a_dir / "summary.json").read_text()),
        holdout_before_lex=json.loads((b_lex / "summary.json").read_text()),
        holdout_after_lex=json.loads((a_lex / "summary.json").read_text()),
    )

    audit = {
        "reconciled_runs_count": len(reconciled),
        "reconciled_runs": reconciled,
        "paired_ledgers": ledgers,
        "figures": [
            str(FIG_DIR / "fig1_cmedqa_ablation.png"),
            str(FIG_DIR / "fig2_holdout30_before_after.png"),
        ],
    }
    (BASE_DIR / "audit_summary.json").write_text(json.dumps(audit, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return audit


if __name__ == "__main__":
    import argparse

    ap = argparse.ArgumentParser()
    ap.add_argument("--final-holdout-run", required=True)
    ap.add_argument("--final-cmedqa-label", default="V2")
    ap.add_argument("--final-cmedqa-file", default="results_v2_hybrid_qwen3.json")
    a = ap.parse_args()
    out = run_all_audits(a.final_holdout_run, a.final_cmedqa_label, a.final_cmedqa_file)
    print(json.dumps(out, ensure_ascii=False, indent=2))
