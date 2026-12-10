"""端到端验收编排：生成试样 → 独立参照 → 1 B/乱长两轮 → 逐字段比对 →
层中断恢复 → 操作台剧情 → 硬门槛判定 → 写出 reports/acceptance.json 与 REPORT.md。

直接运行：``python3 -m laota_survey.acceptance``
退出码 0 表示全部门槛与一致性检查通过。
"""

from __future__ import annotations

import json
import os
import platform
import subprocess
import sys
import time
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any

WORKSPACE = Path(__file__).resolve().parent.parent
WORK = WORKSPACE / "work"
REPORTS = WORKSPACE / "reports"

LIMIT_SECONDS = 28.0
LIMIT_RSS_BYTES = 109051904  # 104 MiB
EXPECT_TOWER_FLOORS = 160
EXPECT_COMPONENTS = 20000
LONG_NOTE_BYTES = 10240


def _env() -> dict[str, str]:
    env = os.environ.copy()
    env["PYTHONPATH"] = str(WORKSPACE) + os.pathsep + env.get("PYTHONPATH", "")
    return env


def run_module(module: str, args: list[str], *, timeout: int = 300) -> dict[str, Any]:
    t0 = time.perf_counter()
    proc = subprocess.run(
        [sys.executable, "-m", module, *args],
        cwd=str(WORKSPACE), env=_env(), capture_output=True, text=True, timeout=timeout)
    return {
        "module": module,
        "args": args,
        "returncode": proc.returncode,
        "seconds": round(time.perf_counter() - t0, 3),
        "stdout_tail": proc.stdout[-1200:],
        "stderr_tail": proc.stderr[-2000:],
    }


def load_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def main() -> int:
    WORK.mkdir(exist_ok=True)
    REPORTS.mkdir(exist_ok=True)
    started = datetime.now(timezone(timedelta(hours=8))).isoformat(timespec="seconds")
    checks: list[dict[str, Any]] = []
    steps: list[dict[str, Any]] = []

    def check(name: str, ok: bool, detail: Any = None) -> bool:
        checks.append({"name": name, "ok": bool(ok), "detail": detail})
        return bool(ok)

    # 1) 试样
    steps.append(run_module("laota_survey.cli",
                            ["generate", "--out", str(WORK / "sample.json")]))
    sample_bytes = (WORK / "sample.json").stat().st_size
    manifest = load_json(WORK / "sample.manifest.json")
    check("sample_scale",
          manifest["towerFloorCount"] == EXPECT_TOWER_FLOORS
          and manifest["componentCount"] == EXPECT_COMPONENTS
          and manifest["longNoteBytes"] == LONG_NOTE_BYTES,
          {"bytes": sample_bytes, **manifest})

    # 2) 独立参照
    steps.append(run_module("laota_survey.cli",
                            ["reference", "--input", str(WORK / "sample.json"),
                             "--out", str(WORK / "reference.json")]))
    ref = load_json(WORK / "reference.json")
    check("reference_scale",
          len(ref["floors"]) == EXPECT_TOWER_FLOORS
          and len(ref["components"]) == EXPECT_COMPONENTS
          and len(ref["towers"]) == 10,
          {"towers": len(ref["towers"]), "floors": len(ref["floors"]),
           "components": len(ref["components"])})

    # 3) 两种读法轮次
    round_metrics: dict[str, dict[str, Any]] = {}
    verdicts: dict[str, dict[str, Any]] = {}
    for mode, seed in (("1b", 20261210), ("random", 20261210)):
        mpath = WORK / f"metrics_{mode}.json"
        steps.append(run_module("laota_survey.bench_worker", [
            "--input", str(WORK / "sample.json"), "--mode", mode,
            "--out-components", str(WORK / f"events_{mode}.jsonl"),
            "--out-receipts", str(WORK / f"receipts_{mode}.jsonl"),
            "--out-towers", str(WORK / f"towers_{mode}.jsonl"),
            "--metrics", str(mpath), "--seed", str(seed)]))
        metrics = load_json(mpath)
        round_metrics[mode] = metrics

        vpath = WORK / f"verify_{mode}.json"
        vstep = run_module("laota_survey.cli", [
            "verify-rounds", "--reference", str(WORK / "reference.json"),
            "--components", str(WORK / f"events_{mode}.jsonl"),
            "--receipts", str(WORK / f"receipts_{mode}.jsonl"),
            "--towers", str(WORK / f"towers_{mode}.jsonl"),
            "--out", str(vpath)])
        steps.append(vstep)
        verdict = load_json(vpath)
        verdicts[mode] = verdict

        check(f"{mode}_matches_reference", verdict["ok"],
              {"eventCount": verdict["event_count"], "errorCount": verdict["error_count"],
               "errors": verdict["errors"][:10]})
        check(f"{mode}_counts",
              metrics["componentCount"] == EXPECT_COMPONENTS
              and metrics["receiptCount"] == EXPECT_TOWER_FLOORS
              and metrics["towerCount"] == 10,
              {"components": metrics["componentCount"],
               "receipts": metrics["receiptCount"], "towers": metrics["towerCount"]})
        check(f"{mode}_time_under_28s", metrics["elapsedSeconds"] < LIMIT_SECONDS,
              {"elapsedSeconds": metrics["elapsedSeconds"], "limitSeconds": LIMIT_SECONDS})
        check(f"{mode}_rss_under_104MiB", metrics["rssPeakBytes"] <= LIMIT_RSS_BYTES,
              {"rssPeakBytes": metrics["rssPeakBytes"],
               "rssPeakMiB": metrics["rssPeakMiB"], "limitBytes": LIMIT_RSS_BYTES,
               "observedRssPeakBytes": metrics.get("observedRssPeakBytes"),
               "vmHwmBytes": metrics.get("vmHwmBytes")})
        check(f"{mode}_first_component_metric",
              metrics["firstComponentVisibleSeconds"] is not None
              and metrics["firstComponentVisibleSeconds"] >= 0,
              {"firstComponentVisibleSeconds": metrics["firstComponentVisibleSeconds"]})

    # 4) 层中断恢复 + 塔边界恢复
    rpath = WORK / "recovery.json"
    rstep = run_module("laota_survey.cli", [
        "recovery", "--input", str(WORK / "sample.json"),
        "--reference", str(WORK / "reference.json"), "--out", str(rpath)])
    steps.append(rstep)
    recovery = load_json(rpath)
    fr = recovery["floorRecovery"]
    tb = recovery["towerBoundaryRecovery"]
    check("floor_recovery_ok", fr["ok"], fr.get("checks"))
    check("floor_recovery_dedup",
          fr["duplicates_suppressed"] == 50
          and fr["new_previews_in_recovery"] == 75
          and fr["final_floor_component_count"] == 125,
          {"duplicates": fr["duplicates_suppressed"],
           "new": fr["new_previews_in_recovery"],
           "final": fr["final_floor_component_count"]})
    check("floor_recovery_bytes_boundary_local",
          fr["recovery_bytes_read"] == fr["floor_end"] - fr["floor_start"]
          and fr["recovery_bytes_read"] < fr["whole_file_bytes"] / 50,
          {"recoveryBytesRead": fr["recovery_bytes_read"],
           "floorSpan": [fr["floor_start"], fr["floor_end"]],
           "wholeFileBytes": fr["whole_file_bytes"]})
    check("tower_boundary_recovery_no_misconnect", tb["match"] and not tb["cross_tower_leak"],
          {"towerId": tb["towerId"], "bytesRead": tb["bytes_read"],
           "componentCount": tb["component_count"], "errors": tb["errors"]})

    # 5) 操作台剧情
    cpath = REPORTS / "console_demo.json"
    cstep = run_module("laota_survey.cli", ["console-demo", "--out", str(cpath)])
    steps.append(cstep)
    console = load_json(cpath)
    check("console_narrative",
          console["taF1SlotAfterCorrection"] == "withdrawn"
          and console["taF1ReissueBlockedReason"] is not None
          and console["tbF1SlotStillOpen"] is True
          and console["taF2SlotStillOpen"] is True
          and "W09" not in console["taF1CurrentComponents"]
          and "W09" in console["tbF1CurrentComponents"]
          and console["oldOrderTaF1V1"]["snapshotStillHasTaW09"] is True
          and console["oldOrderTaF1V1"]["revision"] == 1
          and set(console["receiptsRetained"]) == {
              "TA/F1/r1", "TA/F2/r1", "TB/F1/r1"},
          console)

    finished = datetime.now(timezone(timedelta(hours=8))).isoformat(timespec="seconds")
    overall = all(c["ok"] for c in checks)

    report = {
        "task": "solo-ai-infra-020 老塔普查流式 JSON 核验",
        "startedAt": started,
        "finishedAt": finished,
        "environment": {
            "python": sys.version.split()[0],
            "platform": platform.platform(),
            "machine": platform.machine(),
            "cpuCount": os.cpu_count(),
            "cwd": str(WORKSPACE),
        },
        "thresholds": {"roundSecondsMax": LIMIT_SECONDS, "rssBytesMax": LIMIT_RSS_BYTES,
                       "rssMiBMax": LIMIT_RSS_BYTES / 1024 / 1024},
        "sample": {"path": str(WORK / "sample.json"), "bytes": sample_bytes,
                   "manifest": manifest},
        "rounds": round_metrics,
        "verifications": verdicts,
        "recovery": recovery,
        "consoleDemo": console,
        "checks": checks,
        "steps": [{k: v for k, v in s.items() if k != "stdout_tail"} for s in steps],
        "overallPass": overall,
    }
    (REPORTS / "acceptance.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    _write_markdown(report)

    print("=" * 72)
    print(f"验收结果：{'PASS' if overall else 'FAIL'}  ({sum(c['ok'] for c in checks)}/{len(checks)} 项检查)")
    for c in checks:
        print(f"  [{'PASS' if c['ok'] else 'FAIL'}] {c['name']}")
    for mode, m in round_metrics.items():
        print(f"  轮次 {mode:6s}: {m['elapsedSeconds']:.3f}s "
              f"首构件可见 {m['firstComponentVisibleSeconds']:.4f}s "
              f"RSS峰值 {m['rssPeakMiB']:.1f}MiB / 104MiB "
              f"构件 {m['componentCount']}")
    fr = recovery["floorRecovery"]
    print(f"  层中断恢复: 实读 {fr['recovery_bytes_read']} B "
          f"(层跨度 {fr['floor_start']}-{fr['floor_end']}), "
          f"抑制重复 {fr['duplicates_suppressed']}, 新增 {fr['new_previews_in_recovery']}")
    print(f"报告: {REPORTS / 'acceptance.json'}")
    print(f"文档: {REPORTS / 'REPORT.md'}")
    return 0 if overall else 1


def _write_markdown(report: dict[str, Any]) -> None:
    L: list[str] = []
    L.append("# 老塔普查（solo-ai-infra-020）验收报告\n")
    L.append(f"- 开始：{report['startedAt']}　结束：{report['finishedAt']}")
    L.append(f"- 环境：Python {report['environment']['python']}，"
             f"{report['environment']['platform']}，CPU {report['environment']['cpuCount']}")
    L.append(f"- 总体结论：**{'PASS ✅' if report['overallPass'] else 'FAIL ❌'}**\n")

    L.append("## 1. 试样规模\n")
    s = report["sample"]
    L.append(f"- 文件：`work/sample.json`，{s['bytes']:,} 字节（UTF-8）")
    L.append(f"- 塔 {s['manifest']['towerCount']} 座，塔层 "
             f"{s['manifest']['towerFloorCount']} 个，构件 {s['manifest']['componentCount']:,} 条")
    L.append(f"- 恰好 {LONG_NOTE_BYTES} B 的备注 4 条（分布在不同塔层），"
             "含 3/4 字节多字节字符、JSON 转义与形似花括号/嵌套名称的普通句子\n")

    L.append("## 2. 两种读法轮次（与独立完整文件参照逐字段、逐边界一致）\n")
    L.append("| 读法 | 分块数 | 总耗时(s) | 28s 门槛 | 首构件可见(s) | "
             "RSS 峰值(MiB) | 104MiB 门槛 | 构件/回执/塔 | 比对 |")
    L.append("|---|---:|---:|:---:|---:|---:|:---:|---|:---:|")
    for mode, m in report["rounds"].items():
        v = report["verifications"][mode]
        L.append(f"| {mode} | {m['chunkCount']:,} | {m['elapsedSeconds']:.3f} | "
                 f"{'✅' if m['elapsedSeconds'] < LIMIT_SECONDS else '❌'} | "
                 f"{m['firstComponentVisibleSeconds']:.4f} | "
                 f"{m['rssPeakMiB']:.1f} | "
                 f"{'✅' if m['rssPeakBytes'] <= LIMIT_RSS_BYTES else '❌'} | "
                 f"{m['componentCount']}/{m['receiptCount']}/{m['towerCount']} | "
                 f"{'✅ 0 差异' if v['ok'] else '❌ '+str(v['error_count'])} |")
    L.append("")
    L.append("> RSS 口径为 worker 进程 `/proc/self/status` VmHWM 与运行期 2 ms 采样 "
             "VmRSS 的最大值；`getrusage.ru_maxrss` 在 fork 派生场景会继承父进程高水位，"
             "仅作诊断（见 acceptance.json `rusageMaxrssBytes`）。\n")

    L.append("## 3. 断层恢复与身份防串塔\n")
    fr = report["recovery"]["floorRecovery"]
    tb = report["recovery"]["towerBoundaryRecovery"]
    L.append(f"- 层中断切点：字节 {fr['cut_offset']}，位于 "
             f"`{fr['tower_id']}/{fr['floor_id']}`（修订 {fr['revision']}），"
             f"层边界 `[{fr['floor_start']}, {fr['floor_end']})`")
    L.append(f"- 恢复按该层边界重读，**实读 {fr['recovery_bytes_read']:,} 字节**"
             f"（整文件 {fr['whole_file_bytes']:,} 字节的 "
             f"{fr['recovery_bytes_read'] / fr['whole_file_bytes'] * 100:.2f}%）")
    L.append(f"- pass1 已预览该层 {len(fr['pass1_keys'])} 件；恢复重读闭合 "
             f"{fr['recovery_component_closes']} 件，复合键去重抑制重复 "
             f"{fr['duplicates_suppressed']}，新增 {fr['new_previews_in_recovery']}；"
             f"恢复后该层 {fr['final_floor_component_count']} 件，回执 "
             f"`{fr['receipt_id']}` 计数 {fr['receipt_component_count']}，"
             f"检查 {'全部通过 ✅' if fr['ok'] else '❌ '+str(fr['checks'])}")
    L.append(f"- 塔边界恢复：重读 `{tb['towerId']}` 塔单元 {tb['bytes_read']:,} B、"
             f"{tb['component_count']} 构件，归属与参照一致={tb['match']}，"
             f"跨塔泄漏={tb['cross_tower_leak']}")
    L.append("- 全切点枚举（0..len 的两块切分、多字节/转义敏感切点、1 B 与多种随机分块）"
             "由 `pytest tests/` 覆盖，见 `reports/pytest.log`。\n")

    L.append("## 4. 检修操作台同一请求办理\n")
    c = report["consoleDemo"]
    L.append(f"- 请求 `{c['requestId']}` 内登记回执：{', '.join(c['receiptsRetained'])}（完整保留）")
    L.append(f"- 更正 `TA/F1/W09 → TB/F1/W09` 后：TA/F1 当日档期 = "
             f"**{c['taF1SlotAfterCorrection']}**，新发单被拒：{c['taF1ReissueBlockedReason']}")
    L.append(f"- 同日 `TB/F1` 档期开放={c['tbF1SlotStillOpen']}，`TA/F2` 档期开放="
             f"{c['taF2SlotStillOpen']}，均成功发单：{', '.join(c['newOrdersAfterCorrection'])}")
    L.append(f"- 当前可办理记录：TA/F1 = {c['taF1CurrentComponents']}；"
             f"TB/F1 = {c['tbF1CurrentComponents']}")
    L.append(f"- 更正前签出的 `{c['oldOrderTaF1V1']['woId']}`（TA/F1 修订 "
             f"{c['oldOrderTaF1V1']['revision']}）仍可按塔层+版本查到，"
             f"快照 {c['oldOrderTaF1V1']['snapshotCount']} 件且仍含 TA 归属 W09="
             f"{c['oldOrderTaF1V1']['snapshotStillHasTaW09']}\n")

    L.append("## 5. 检查清单\n")
    L.append("| 检查 | 结果 | 细节 |")
    L.append("|---|:---:|---|")
    for chk in report["checks"]:
        detail = chk["detail"]
        if isinstance(detail, (dict, list)):
            detail = "`" + json.dumps(detail, ensure_ascii=False)[:180] + "`"
        L.append(f"| {chk['name']} | {'✅' if chk['ok'] else '❌'} | {detail} |")
    L.append("")
    L.append("## 6. 复现命令\n")
    L.append("```bash")
    L.append("python3 -m pytest tests/ -q          # 切点枚举/截断/恢复/操作台/规模门槛")
    L.append("python3 -m laota_survey.acceptance   # 端到端两轮性能、内存与报告")
    L.append("bash scripts/run_checks.sh            # 以上两者并保存 reports/pytest.log")
    L.append("```")
    (REPORTS / "REPORT.md").write_text("\n".join(L), encoding="utf-8")


if __name__ == "__main__":
    raise SystemExit(main())
