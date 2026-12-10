"""把流式轮次产物与独立参照逐字段、逐边界比对。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any


def load_jsonl(path: str | Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                rows.append(json.loads(line))
    return rows


def compare_components(events: list[dict[str, Any]],
                       ref_components: list[dict[str, Any]]) -> list[str]:
    errors: list[str] = []
    if len(events) != len(ref_components):
        errors.append(f"构件数量不一致：流式 {len(events)} vs 参照 {len(ref_components)}")
    n = min(len(events), len(ref_components))
    for i in range(n):
        got, exp = events[i], ref_components[i]
        ident_got = (got.get("towerId"), got.get("floorId"), got.get("componentId"))
        ident_exp = (exp.get("towerId"), exp.get("floorId"), exp.get("componentId"))
        if ident_got != ident_exp:
            errors.append(f"#{i} 身份/顺序不一致：流式 {ident_got} vs 参照 {ident_exp}")
            if len(errors) > 20:
                return errors
        for key in ("towerName", "floorName", "floorRevision", "start", "end"):
            if got.get(key) != exp.get(key):
                errors.append(
                    f"#{i} {ident_exp} 字段 {key} 不一致：流式 {got.get(key)!r} "
                    f"vs 参照 {exp.get(key)!r}")
                if len(errors) > 20:
                    return errors
        if got.get("fields") != exp.get("fields"):
            errors.append(f"#{i} {ident_exp} 构件内容 fields 不一致")
            # 给出首个差异的键，便于定位
            gf, ef = got.get("fields", {}), exp.get("fields", {})
            for k in set(gf) | set(ef):
                if gf.get(k) != ef.get(k):
                    errors.append(f"    字段键 {k!r}: 流式 {gf.get(k)!r} vs 参照 {ef.get(k)!r}")
                    break
            if len(errors) > 20:
                return errors
    return errors


def compare_receipts(receipts: list[dict[str, Any]],
                     ref_floors: list[dict[str, Any]]) -> list[str]:
    errors: list[str] = []
    if len(receipts) != len(ref_floors):
        errors.append(f"回执数量不一致：{len(receipts)} vs 参照层 {len(ref_floors)}")
    by_key = {(r["towerId"], r["floorId"], r["revision"]): r for r in receipts}
    if len(by_key) != len(receipts):
        errors.append("回执存在重复的 (塔,层,修订号) 键")
    for exp in ref_floors:
        k = (exp["towerId"], exp["floorId"], exp["revision"])
        got = by_key.get(k)
        if got is None:
            errors.append(f"缺少回执 {k}")
            continue
        for key, ek in (("start", "start"), ("end", "end"),
                        ("componentsArrayStart", "componentsArrayStart"),
                        ("componentsArrayEnd", "componentsArrayEnd"),
                        ("componentCount", "componentCount"),
                        ("floorName", "floorName"), ("towerName", "towerName"),
                        ("date", "date")):
            if got.get(key) != exp.get(ek):
                errors.append(f"回执 {k} 字段 {key} 不一致：{got.get(key)!r} vs {exp.get(ek)!r}")
    return errors


def compare_towers(towers: list[dict[str, Any]],
                   ref_towers: list[dict[str, Any]]) -> list[str]:
    errors: list[str] = []
    if len(towers) != len(ref_towers):
        errors.append(f"塔数量不一致：{len(towers)} vs {len(ref_towers)}")
    by_id = {t["towerId"]: t for t in towers}
    for exp in ref_towers:
        got = by_id.get(exp["towerId"])
        if got is None:
            errors.append(f"缺少塔记录 {exp['towerId']}")
            continue
        for key in ("start", "end", "floorsArrayStart", "floorsArrayEnd",
                    "towerName", "revision"):
            if got.get(key) != exp.get(key):
                errors.append(f"塔 {exp['towerId']} 字段 {key} 不一致："
                              f"{got.get(key)!r} vs {exp.get(key)!r}")
    return errors


def evaluate_round(events_path: str | Path, receipts_path: str | Path,
                   towers_path: str | Path, ref: dict[str, Any]) -> dict[str, Any]:
    events = load_jsonl(events_path)
    receipts = load_jsonl(receipts_path)
    towers = load_jsonl(towers_path)
    errors = []
    errors += [f"[components] {e}" for e in compare_components(events, ref["components"])]
    errors += [f"[receipts] {e}" for e in compare_receipts(receipts, ref["floors"])]
    errors += [f"[towers] {e}" for e in compare_towers(towers, ref["towers"])]
    return {
        "ok": not errors,
        "event_count": len(events),
        "receipt_count": len(receipts),
        "tower_count": len(towers),
        "errors": errors[:50],
        "error_count": len(errors),
    }
