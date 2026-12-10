""" ingest 编排：把解析器领域事件汇成预览流、层回执与塔记录。

``SurveyIngest`` 保留每个构件的权威首次预览记录并按三级复合键去重——恢复重读
同一个层边界单元时，已预览构件只会计一次（``duplicate_count`` 增加），不会产生
第二份预览。回执按 ``(tower, floor, revision)`` 幂等生成。

``StreamingRoundWriter`` 是大规模读法用的低内存监听器：事件直接写 JSONL，
只保留 160 个塔层的计数，不留存两万条构件。
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from .model import (
    ComponentEvent,
    FloorClosed,
    TowerClosed,
    Receipt,
    ComponentKey,
    FloorKey,
)


class SurveyIngest:
    """带身份去重与回执台账的接收编排（可跨多个解析 pass 共享）。"""

    def __init__(self, on_preview: Callable[[ComponentEvent], None] | None = None,
                 on_receipt: Callable[[Receipt], None] | None = None):
        self.registry: dict[ComponentKey, ComponentEvent] = {}
        self.preview_order: list[ComponentKey] = []
        # 每个塔层内构件按首次可见顺序排列（恢复重读时重复件不再追加）
        self.floor_order: dict[FloorKey, list[ComponentKey]] = {}
        self.duplicate_count = 0
        self.repeat_receipt_count = 0

        self.receipts: dict[FloorKey, Receipt] = {}
        self.receipt_order: list[FloorKey] = []
        self.towers: dict[str, TowerClosed] = {}
        self.tower_order: list[str] = []

        self.on_preview = on_preview
        self.on_receipt = on_receipt
        self.first_preview_at: float | None = None
        self._t0: float | None = None

    def start_clock(self) -> None:
        self._t0 = time.perf_counter()

    def _mark_first(self) -> None:
        if self.first_preview_at is None and self._t0 is not None:
            self.first_preview_at = time.perf_counter() - self._t0

    # ---- 解析器监听器接口 ----
    def on_component(self, event: ComponentEvent) -> bool:
        """返回 True 表示这是一条新的唯一可见构件；False 表示恢复重读出的重复件。"""
        if event.key in self.registry:
            self.duplicate_count += 1
            return False
        self.registry[event.key] = event
        self.preview_order.append(event.key)
        fk = FloorKey(event.tower_id, event.floor_id)
        self.floor_order.setdefault(fk, []).append(event.key)
        self._mark_first()
        if self.on_preview is not None:
            self.on_preview(event)
        return True

    def on_floor(self, fc: FloorClosed) -> Receipt | None:
        key = FloorKey(fc.tower_id, fc.floor_id)
        if key in self.receipts:
            old = self.receipts[key]
            if old.revision != fc.revision:
                raise ValueError(
                    f"同一塔层 {key} 出现冲突修订号 {old.revision} != {fc.revision}")
            self.repeat_receipt_count += 1
            return old
        keys = self.floor_order.get(key, [])
        receipt = Receipt(
            tower_id=fc.tower_id,
            tower_name=fc.tower_name,
            floor_id=fc.floor_id,
            floor_name=fc.floor_name,
            revision=fc.revision,
            date=fc.date,
            start=fc.start,
            end=fc.end,
            components_array_start=fc.components_array_start,
            components_array_end=fc.components_array_end,
            component_count=len(keys),
            component_keys=[k.component_id for k in keys],
            receipt_seq=len(self.receipt_order) + 1,
        )
        self.receipts[key] = receipt
        self.receipt_order.append(key)
        if self.on_receipt is not None:
            self.on_receipt(receipt)
        return receipt

    def on_tower(self, tc: TowerClosed) -> None:
        if tc.tower_id not in self.towers:
            self.towers[tc.tower_id] = tc
            self.tower_order.append(tc.tower_id)

    def on_root(self, start: int, end: int) -> None:
        return None

    # ---- 查询 ----
    def components_of_floor(self, tower_id: str, floor_id: str) -> list[ComponentEvent]:
        return [self.registry[k] for k in self.floor_order.get(FloorKey(tower_id, floor_id), [])]

    def summary(self) -> dict[str, Any]:
        return {
            "unique_components": len(self.registry),
            "preview_events": len(self.preview_order),
            "duplicate_previews_suppressed": self.duplicate_count,
            "receipts": len(self.receipts),
            "repeat_receipts": self.repeat_receipt_count,
            "towers": len(self.towers),
            "first_preview_seconds": self.first_preview_at,
        }


class StreamingRoundWriter:
    """把一轮流式读法的事件落盘为 JSONL，内存占用与构件总数无关。"""

    def __init__(self, components_path: str | Path,
                 receipts_path: str | Path | None = None,
                 towers_path: str | Path | None = None,
                 start_perf: float | None = None):
        self.comp_f = open(components_path, "w", encoding="utf-8", buffering=1 << 20)
        self.receipt_f = (
            open(receipts_path, "w", encoding="utf-8", buffering=1 << 20)
            if receipts_path else None
        )
        self.tower_f = open(towers_path, "w", encoding="utf-8", buffering=1 << 20) if towers_path else None
        self.start_perf = start_perf if start_perf is not None else time.perf_counter()
        self.component_count = 0
        self.floor_counts: dict[FloorKey, int] = {}
        self.receipt_count = 0
        self.tower_count = 0
        self.first_component_elapsed: float | None = None
        self.bytes_seen = 0

    def on_component(self, event: ComponentEvent) -> None:
        if self.first_component_elapsed is None:
            self.first_component_elapsed = time.perf_counter() - self.start_perf
        self.comp_f.write(json.dumps(event.canonical(), ensure_ascii=False, separators=(",", ":")))
        self.comp_f.write("\n")
        self.component_count += 1
        fk = FloorKey(event.tower_id, event.floor_id)
        self.floor_counts[fk] = self.floor_counts.get(fk, 0) + 1

    def on_floor(self, fc: FloorClosed) -> None:
        if self.receipt_f is None:
            return
        fk = FloorKey(fc.tower_id, fc.floor_id)
        count = self.floor_counts.get(fk, 0)
        rec = {
            "receiptId": f"{fc.tower_id}/{fc.floor_id}/r{fc.revision}",
            "towerId": fc.tower_id,
            "towerName": fc.tower_name,
            "floorId": fc.floor_id,
            "floorName": fc.floor_name,
            "revision": fc.revision,
            "date": fc.date,
            "start": fc.start,
            "end": fc.end,
            "componentsArrayStart": fc.components_array_start,
            "componentsArrayEnd": fc.components_array_end,
            "componentCount": count,
        }
        self.receipt_f.write(json.dumps(rec, ensure_ascii=False, separators=(",", ":")))
        self.receipt_f.write("\n")
        self.receipt_count += 1

    def on_tower(self, tc: TowerClosed) -> None:
        if self.tower_f is None:
            return
        self.tower_f.write(json.dumps({
            "towerId": tc.tower_id,
            "towerName": tc.tower_name,
            "revision": tc.revision,
            "start": tc.start,
            "end": tc.end,
            "floorsArrayStart": tc.floors_array_start,
            "floorsArrayEnd": tc.floors_array_end,
        }, ensure_ascii=False, separators=(",", ":")))
        self.tower_f.write("\n")
        self.tower_count += 1

    def on_root(self, start: int, end: int) -> None:
        return None

    def close(self) -> dict[str, Any]:
        for f in (self.comp_f, self.receipt_f, self.tower_f):
            if f is not None:
                f.close()
        return {
            "component_count": self.component_count,
            "receipt_count": self.receipt_count,
            "tower_count": self.tower_count,
            "first_component_elapsed": self.first_component_elapsed,
        }
