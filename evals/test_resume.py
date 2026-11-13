"""长线任务中断注入验证(2026-11-14):kill -9 后 resume 的恢复完成率与副作用比对。

固定 10 个多步任务(脚本化模型回放,产物逐字可验);每个任务跑到第 k 步
(k=3/5/8 分档)对执行进程 kill -9,再 resume 到终态,统计:
  ① 恢复完成率:resume 后任务终态 done 且退出码 0;
  ② 副作用:工作区产物文件集合与内容逐一比对(不多、不少、不坏)。
验收线:恢复完成率 ≥80%;达不到如实报数,不粉饰。

运行:.venv/bin/python evals/test_resume.py(报告落 evals/resume-report.md)
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
PY = sys.executable
PROC = REPO / "evals" / "resume_proc.py"

# 10 个固定多步任务:步数 6~10,产物 out/t<no>_s<j>.txt 内容确定性;
# kill_at 按 3/5/8 三档分配(3,5,8 各 3/4/3 个),k 之后必须仍有未完成步骤
TASKS = [
    {"no": 1, "steps": 6, "kill_at": 3},
    {"no": 2, "steps": 6, "kill_at": 3},
    {"no": 3, "steps": 7, "kill_at": 3},
    {"no": 4, "steps": 7, "kill_at": 5},
    {"no": 5, "steps": 8, "kill_at": 5},
    {"no": 6, "steps": 8, "kill_at": 5},
    {"no": 7, "steps": 9, "kill_at": 5},
    {"no": 8, "steps": 10, "kill_at": 8},
    {"no": 9, "steps": 10, "kill_at": 8},
    {"no": 10, "steps": 10, "kill_at": 8},
]


def build_plan() -> dict:
    """由 (no, steps) 生成确定性任务计划(路径与内容全固定,产物比对才有唯一期望)。"""
    tasks = []
    for t in TASKS:
        steps = [
            {"path": f"out/t{t['no']}_s{j}.txt", "content": f"task{t['no']}-step{j}-ok"}
            for j in range(1, t["steps"] + 1)
        ]
        tasks.append({
            "no": t["no"], "goal": f"验证任务{t['no']}:依次写 {t['steps']} 个文件后汇报完成",
            "steps": steps, "final": f"任务{t['no']}:{t['steps']} 个文件全部写入完成",
            "max_steps": 30,
        })
    return {"tasks": tasks}


def task_id(no: int) -> str:
    import hashlib

    return hashlib.sha256(f"longtask-probe-{no}".encode()).hexdigest()


def wait_for_checkpoint(ws: Path, no: int, kill_at: int, proc: subprocess.Popen,
                        timeout: float = 60.0) -> bool:
    """轮询等待第 kill_at 步位点文件出现(kill 时机=步边界刚落盘)。"""
    cp = ws / ".otter" / "longtasks" / task_id(no) / "steps" / f"{kill_at:06d}.json"
    deadline = time.time() + timeout
    while time.time() < deadline:
        if cp.exists():
            return True
        if proc.poll() is not None:  # 进程先退了(没赶上注入窗口):如实记 miss
            return False
        time.sleep(0.01)
    return False


def run_one(ws_root: Path, plan_path: Path, t: dict) -> dict:
    """单个任务的注入全流程:start → 第 k 步位点出现即 kill -9 → resume → 校验。"""
    ws = ws_root / f"ws_{t['no']:02d}"
    ws.mkdir(parents=True, exist_ok=True)
    row = {"no": t["no"], "k": t["kill_at"], "killed": False, "resumed": False,
           "files_ok": False, "detail": ""}

    proc = subprocess.Popen([PY, str(PROC), str(ws), str(plan_path), "start", str(t["no"])],
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    if not wait_for_checkpoint(ws, t["no"], t["kill_at"], proc):
        proc.kill()
        proc.wait()
        row["detail"] = f"未等到第 {t['kill_at']} 步位点(进程提前退出或超时)"
        return row
    os.kill(proc.pid, signal.SIGKILL)  # 注入:位点刚落盘的瞬间硬杀,不给清理机会
    proc.wait()
    row["killed"] = True

    r = subprocess.run([PY, str(PROC), str(ws), str(plan_path), "resume", str(t["no"])],
                       capture_output=True, text=True, timeout=180,
                       cwd=str(REPO))
    row["resumed"] = (r.returncode == 0)

    # 副作用比对:产物集合与内容逐一精确(不多、不少、不坏);每任务独立工作区,
    # 期望=本任务全部步的产物(含 kill 前已写 + resume 后补写的)
    my_expect = {f"out/t{t['no']}_s{j}.txt": f"task{t['no']}-step{j}-ok"
                 for j in range(1, t["steps"] + 1)}
    actual_files = {str(p.relative_to(ws)) for p in (ws / "out").rglob("*") if p.is_file()} \
        if (ws / "out").exists() else set()
    bad = []
    if actual_files != set(my_expect):
        bad.append(f"文件集合不符:多={sorted(actual_files - set(my_expect))} "
                   f"少={sorted(set(my_expect) - actual_files)}")
    for rel, content in my_expect.items():
        p = ws / rel
        if p.exists() and p.read_text(encoding="utf-8") != content:
            bad.append(f"内容不符:{rel}")
    row["files_ok"] = not bad and actual_files == set(my_expect)
    if bad:
        row["detail"] += ";".join(bad[:3])
    if not row["resumed"]:
        row["detail"] += f" resume退出码={r.returncode}:{(r.stdout or r.stderr)[-200:]}"
    return row


def main() -> int:
    ws_root = Path(tempfile.mkdtemp(prefix="otter-resume-eval-"))
    plan_path = ws_root / "plan.json"
    plan_path.write_text(json.dumps(build_plan(), ensure_ascii=False), encoding="utf-8")
    rows = []
    try:
        for t in TASKS:
            rows.append(run_one(ws_root, plan_path, t))
            r = rows[-1]
            print(f"task{r['no']:>2} k={r['k']} kill={r['killed'] and '√' or '×'} "
                  f"resume={r['resumed'] and '√' or '×'} files={r['files_ok'] and '√' or '×'} "
                  f"{r['detail'][:90]}", flush=True)
    finally:
        shutil.rmtree(ws_root, ignore_errors=True)

    full = sum(1 for r in rows if r["killed"] and r["resumed"] and r["files_ok"])
    rate = full / len(TASKS)
    lines = [
        "# 长线任务中断注入验证报告",
        "",
        f"- 固定任务数:{len(TASKS)}(kill 档位 k=3/5/8)",
        f"- 恢复完成(kill 命中 + resume done + 产物逐字一致):**{full}/{len(TASKS)} = {rate:.0%}**",
        f"- 验收线:≥80% → **{'达标' if rate >= 0.8 else '未达标(如实报数)'}**",
        "",
        "| 任务 | k | kill 命中 | resume 完成 | 产物比对 | 备注 |",
        "|---|---|---|---|---|---|",
    ]
    for r in rows:
        lines.append(f"| {r['no']} | {r['k']} | {'√' if r['killed'] else '×'} "
                     f"| {'√' if r['resumed'] else '×'} | {'√' if r['files_ok'] else '×'} "
                     f"| {r['detail'][:60]} |")
    report = "\n".join(lines)
    (REPO / "evals" / "resume-report.md").write_text(report + "\n", encoding="utf-8")
    print("\n" + report)
    return 0 if rate >= 0.8 else 1


if __name__ == "__main__":
    raise SystemExit(main())
