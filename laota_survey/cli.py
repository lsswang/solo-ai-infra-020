"""老塔普查命令行入口：生成试样 / 构建参照 / 恢复演练 / 操作台演示。"""

from __future__ import annotations

import argparse
import dataclasses
import json
from pathlib import Path
from typing import Any

from .fixtures import (
    write_sample, build_sample_document, dump_utf8, build_console_fixture,
    GENERATOR_SEED,
)
from .reference import build_reference, reference_to_jsonable, reference_from_jsonable
from .parser import StreamingJSONParser
from .ingest import SurveyIngest
from .recovery import recover_floor_interruption, recover_tower_boundary
from .console import MaintenanceConsole, MaintenanceRequest, NotProcessable
from .model import ComponentKey
from .compare import evaluate_round


def _write_json(path: str | Path, obj: Any) -> None:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text(json.dumps(obj, ensure_ascii=False, indent=2, default=str),
                          encoding="utf-8")


def cmd_generate(args: argparse.Namespace) -> int:
    data, manifest = write_sample(args.out)
    manifest_path = Path(args.out).with_suffix(".manifest.json")
    _write_json(manifest_path, manifest.to_dict())
    print(json.dumps({"out": args.out, "bytes": len(data),
                      "manifest": manifest_path.name, **manifest.to_dict()},
                     ensure_ascii=False, indent=2))
    return 0


def cmd_reference(args: argparse.Namespace) -> int:
    data = Path(args.input).read_bytes()
    ref = build_reference(data)
    _write_json(args.out, reference_to_jsonable(ref))
    print(json.dumps({"out": args.out, "dataLen": ref.data_len,
                      "towers": len(ref.towers), "floors": len(ref.floors),
                      "components": len(ref.components)}, ensure_ascii=False, indent=2))
    return 0


def _recovery_cut(ref: dict[str, Any], ti: int, fi: int, comp_index: int) -> tuple[int, dict]:
    tower_id = f"T{ti + 1:02d}"
    floor_id = f"F{fi + 1:02d}"
    floor = next(f for f in ref["floors"]
                 if f["towerId"] == tower_id and f["floorId"] == floor_id)
    comps = [c for c in ref["components"]
             if c["towerId"] == tower_id and c["floorId"] == floor_id]
    comp = comps[comp_index]
    # 切在该构件对象开头几个字节之后（仍在其内部，且在其长备注之前）
    cut = comp["start"] + 3
    return cut, floor


def cmd_recovery(args: argparse.Namespace) -> int:
    data = Path(args.input).read_bytes()
    ref = json.loads(Path(args.reference).read_text(encoding="utf-8"))
    cut, floor = _recovery_cut(ref, args.tower_index, args.floor_index, args.component_index)
    report = recover_floor_interruption(
        data, ref, cut, chunk_size=args.chunk_size, seed=args.seed)
    tower_report = recover_tower_boundary(data, ref, tower_index=args.tower_boundary_index)
    out = {
        "floorRecovery": dataclasses.asdict(report),
        "towerBoundaryRecovery": tower_report,
        "cutSelection": {"cut": cut, "floor": f"{floor['towerId']}/{floor['floorId']}",
                         "componentIndex": args.component_index},
    }
    _write_json(args.out, out)
    print(json.dumps(out, ensure_ascii=False, indent=2, default=str))
    if not report.ok or not tower_report["match"]:
        return 1
    return 0


def cmd_console_demo(args: argparse.Namespace) -> int:
    doc, meta = build_console_fixture()
    data = dump_utf8(doc)
    ing = SurveyIngest()
    p = StreamingJSONParser(ing)
    p.feed(data)
    p.finish()

    console = MaintenanceConsole(clock=lambda: "2026-12-10T09:00:00+08:00")
    req = MaintenanceRequest(console, "REQ-20261210-001")
    for receipt in ing.receipts.values():
        req.register_receipt(receipt)
    console.load_components_from_ingest(ing)
    for tid, fid in meta["slots"]:
        req.open_schedule(tid, fid, meta["date"])

    wo_ta = req.issue_work_order("TA", "F1", meta["date"])
    wo_tb = req.issue_work_order("TB", "F1", meta["date"])

    old_key = ComponentKey(*meta["misplaced_key"])
    corr = req.correct_attribution(
        old_key, meta["true_key"][0], meta["true_key"][1],
        reason="换班批次塔码录入错误，现场铭牌复核", withdraw_date=meta["date"])

    blocked = None
    try:
        req.issue_work_order("TA", "F1", meta["date"])
    except NotProcessable as exc:
        blocked = str(exc)

    wo_tb_new = req.issue_work_order("TB", "F1", meta["date"])
    wo_ta_f2 = req.issue_work_order("TA", "F2", meta["date"])

    old_orders = console.query_orders("TA", "F1", version=1)
    old_wo = next(w for w in old_orders if w.wo_id == wo_ta.wo_id)
    snapshot_has_w09 = any(
        (c.get("componentId") == "W09" and c.get("towerId") == "TA")
        for c in old_wo.component_snapshot)

    transcript = {
        "requestId": req.request_id,
        "receiptsRetained": [r.receipt_id for r in console.receipt_history],
        "initialOrders": [wo_ta.wo_id, wo_tb.wo_id],
        "correction": dataclasses.asdict(corr),
        "taF1SlotAfterCorrection": console.slots[("TA", "F1", meta["date"])].state,
        "taF1ReissueBlockedReason": blocked,
        "tbF1SlotStillOpen": console.schedule_open("TB", "F1", meta["date"]),
        "taF2SlotStillOpen": console.schedule_open("TA", "F2", meta["date"]),
        "newOrdersAfterCorrection": [wo_tb_new.wo_id, wo_ta_f2.wo_id],
        "taF1CurrentComponents": [c.get("componentId")
                                  for c in console.processable_components("TA", "F1")],
        "tbF1CurrentComponents": [c.get("componentId")
                                 for c in console.processable_components("TB", "F1")],
        "oldOrderTaF1V1": {
            "woId": old_wo.wo_id, "tower": old_wo.tower_id, "floor": old_wo.floor_id,
            "revision": old_wo.floor_revision,
            "snapshotStillHasTaW09": snapshot_has_w09,
            "snapshotCount": len(old_wo.component_snapshot),
        },
        "ordersQueryTaF1V1": [w.wo_id for w in console.query_orders("TA", "F1", version=1)],
    }
    _write_json(args.out, transcript)
    print(json.dumps(transcript, ensure_ascii=False, indent=2))
    ok = (blocked is not None and snapshot_has_w09
          and "W09" not in transcript["taF1CurrentComponents"]
          and "W09" in transcript["tbF1CurrentComponents"]
          and transcript["taF1SlotAfterCorrection"] == "withdrawn")
    return 0 if ok else 1


def cmd_verify_rounds(args: argparse.Namespace) -> int:
    ref = json.loads(Path(args.reference).read_text(encoding="utf-8"))
    verdict = evaluate_round(args.components, args.receipts, args.towers, ref)
    _write_json(args.out, verdict)
    print(json.dumps({"ok": verdict["ok"], "eventCount": verdict["event_count"],
                      "receiptCount": verdict["receipt_count"],
                      "towerCount": verdict["tower_count"],
                      "errorCount": verdict["error_count"]}, ensure_ascii=False, indent=2))
    return 0 if verdict["ok"] else 1


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="laota_survey", description="老塔普查流式 JSON 核验工具")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_gen = sub.add_parser("generate", help="生成 160 塔层/2 万构件试样")
    p_gen.add_argument("--out", default="work/sample.json")
    p_gen.set_defaults(func=cmd_generate)

    p_ref = sub.add_parser("reference", help="独立解析完整文件并写出参照")
    p_ref.add_argument("--input", default="work/sample.json")
    p_ref.add_argument("--out", default="work/reference.json")
    p_ref.set_defaults(func=cmd_reference)

    p_rec = sub.add_parser("recovery", help="层中断恢复演练")
    p_rec.add_argument("--input", default="work/sample.json")
    p_rec.add_argument("--reference", default="work/reference.json")
    p_rec.add_argument("--out", default="work/recovery.json")
    p_rec.add_argument("--tower-index", type=int, default=4)
    p_rec.add_argument("--floor-index", type=int, default=8)
    p_rec.add_argument("--component-index", type=int, default=50)
    p_rec.add_argument("--chunk-size", type=int, default=64)
    p_rec.add_argument("--seed", type=int, default=7)
    p_rec.add_argument("--tower-boundary-index", type=int, default=1)
    p_rec.set_defaults(func=cmd_recovery)

    p_demo = sub.add_parser("console-demo", help="操作台归属更正/档期/工单剧情演示")
    p_demo.add_argument("--out", default="reports/console_demo.json")
    p_demo.set_defaults(func=cmd_console_demo)

    p_ver = sub.add_parser("verify-rounds", help="把一轮 JSONL 产物与参照比对")
    p_ver.add_argument("--reference", default="work/reference.json")
    p_ver.add_argument("--components", required=True)
    p_ver.add_argument("--receipts", required=True)
    p_ver.add_argument("--towers", required=True)
    p_ver.add_argument("--out", default="work/verify.json")
    p_ver.set_defaults(func=cmd_verify_rounds)
    return ap


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
