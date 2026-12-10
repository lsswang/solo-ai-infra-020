"""检修操作台：在同一个检修请求内办理层回执、当日档期与工单。

核心不变量（对应任务剧情）
--------------------------
1. 回执是只追加的完整记录：构件真实归属被更正后，历史回执与其中的构件清单
   原样保留，不重写、不删除。
2. 归属更正只移动“当前权威归属视图”中的那一条构件，并使受影响塔层的
   可办理记录发生变化；同时只撤去**原归属塔层当日**的档期。
3. 同日其他塔层（含更正目标塔层）的档期不受影响，仍可发单。
4. 已签出工单按 ``(towerId, floorId, floorRevision)`` 永久可查，并保存
   签出时刻的构件快照与归属版本；后续更正不改变旧工单。
"""

from __future__ import annotations

import itertools
from dataclasses import dataclass, field
from datetime import datetime, timezone, timedelta
from typing import Any

from .model import Receipt, ComponentKey, FloorKey

_CST = timezone(timedelta(hours=8))


class ConsoleError(Exception):
    """操作台业务规则错误（如无回执、档期已撤、重复办理）。"""


class NotProcessable(ConsoleError):
    """塔层当日不具备发单条件。"""


@dataclass
class ScheduleSlot:
    tower_id: str
    floor_id: str
    date: str
    state: str = "open"                     # 'open' | 'withdrawn'
    reason: str | None = None
    request_id: str | None = None
    updated_at: str | None = None

    @property
    def key(self) -> tuple[str, str, str]:
        return (self.tower_id, self.floor_id, self.date)


@dataclass
class WorkOrder:
    wo_id: str
    request_id: str
    tower_id: str
    floor_id: str
    date: str
    floor_revision: int                     # 签出时的层回执修订号（版本）
    attribution_version: int                # 签出时该塔层的归属版本
    component_snapshot: list[dict[str, Any]]
    status: str = "issued"
    issued_at: str = ""

    def query_key(self) -> tuple[str, str, int]:
        return (self.tower_id, self.floor_id, self.floor_revision)


@dataclass
class AttributionCorrection:
    seq: int
    request_id: str
    component_uid: str
    old_key: ComponentKey
    new_key: ComponentKey
    reason: str
    at: str


def _now_iso() -> str:
    return datetime.now(_CST).isoformat(timespec="seconds")


class MaintenanceConsole:
    """持有回执台账、档期簿、归属视图、工单簿与更正流水。"""

    def __init__(self, *, clock: Any = None):
        self.receipts: dict[FloorKey, Receipt] = {}
        self.receipt_history: list[Receipt] = []
        self.slots: dict[tuple[str, str, str], ScheduleSlot] = {}
        self.orders: dict[str, WorkOrder] = {}
        self.order_history: list[str] = []
        self.corrections: list[AttributionCorrection] = []
        # 当前权威归属视图：ComponentKey -> 构件快照(dict)
        self.current_view: dict[ComponentKey, dict[str, Any]] = {}
        self.attribution_version: dict[FloorKey, int] = {}
        self._wo_seq = itertools.count(1)
        self._corr_seq = itertools.count(1)
        self._clock = clock or _now_iso
        self.requests: dict[str, dict[str, Any]] = {}

    # ------------------------------------------------------------ 回执
    def register_receipt(self, receipt: Receipt) -> Receipt:
        """登记一份正常层关闭产生的回执；同键同修订幂等，冲突报错。"""
        key = receipt.key
        existing = self.receipts.get(key)
        if existing is not None:
            if existing.revision != receipt.revision:
                raise ConsoleError(
                    f"塔层 {key} 已有修订 {existing.revision} 的回执，"
                    f"不能登记冲突修订 {receipt.revision}")
            return existing
        self.receipts[key] = receipt
        self.receipt_history.append(receipt)
        self.attribution_version.setdefault(key, 0)
        # 用回执中的构件清单初始化当前归属视图（由调用方灌入构件快照时更完整；
        # 这里至少保证键存在）。
        for cid in receipt.component_keys:
            ck = ComponentKey(receipt.tower_id, receipt.floor_id, cid)
            self.current_view.setdefault(ck, {
                "towerId": receipt.tower_id,
                "floorId": receipt.floor_id,
                "componentId": cid,
                "_fromReceipt": receipt.receipt_id,
            })
        return receipt

    def load_components_from_ingest(self, ingest: Any) -> None:
        """从 SurveyIngest 的权威预览记录灌入当前归属视图（完整字段快照）。"""
        for key, ev in ingest.registry.items():
            self.current_view[key] = {
                "towerId": ev.tower_id,
                "floorId": ev.floor_id,
                "componentId": ev.component_id,
                "fields": dict(ev.fields),
                "start": ev.start,
                "end": ev.end,
            }
            self.attribution_version.setdefault(FloorKey(key.tower_id, key.floor_id), 0)

    def latest_receipt(self, tower_id: str, floor_id: str) -> Receipt | None:
        return self.receipts.get(FloorKey(tower_id, floor_id))

    # ------------------------------------------------------------ 档期
    def open_schedule(self, tower_id: str, floor_id: str, date: str,
                      request_id: str | None = None) -> ScheduleSlot:
        key = (tower_id, floor_id, date)
        slot = self.slots.get(key)
        if slot is None:
            slot = ScheduleSlot(tower_id, floor_id, date, state="open",
                                request_id=request_id, updated_at=self._clock())
            self.slots[key] = slot
        elif slot.state != "open":
            # 重新开档（新请求）是允许的，但本次剧情只撤不重开
            slot.state = "open"
            slot.reason = None
            slot.request_id = request_id
            slot.updated_at = self._clock()
        return slot

    def withdraw_schedule(self, tower_id: str, floor_id: str, date: str, *,
                          reason: str, request_id: str) -> ScheduleSlot:
        key = (tower_id, floor_id, date)
        slot = self.slots.get(key)
        if slot is None:
            slot = ScheduleSlot(tower_id, floor_id, date)
            self.slots[key] = slot
        slot.state = "withdrawn"
        slot.reason = reason
        slot.request_id = request_id
        slot.updated_at = self._clock()
        return slot

    def schedule_open(self, tower_id: str, floor_id: str, date: str) -> bool:
        slot = self.slots.get((tower_id, floor_id, date))
        return slot is not None and slot.state == "open"

    # ------------------------------------------------------------ 可办理记录
    def processable_components(self, tower_id: str, floor_id: str) -> list[dict[str, Any]]:
        """该塔层当前权威归属下的构件记录（更正后立即变化）。"""
        prefix = FloorKey(tower_id, floor_id)
        return [snap for ck, snap in self.current_view.items()
                if FloorKey(ck.tower_id, ck.floor_id) == prefix]

    def is_processable(self, tower_id: str, floor_id: str, date: str) -> tuple[bool, str]:
        rec = self.latest_receipt(tower_id, floor_id)
        if rec is None:
            return False, "缺少该塔层的完整接收回执"
        slot = self.slots.get((tower_id, floor_id, date))
        if slot is None:
            return False, "当日没有现场检修档期"
        if slot.state != "open":
            return False, f"当日档期已撤（{slot.reason or '无原因'}）"
        return True, "ok"

    # ------------------------------------------------------------ 工单
    def issue_work_order(self, request_id: str, tower_id: str, floor_id: str,
                         date: str) -> WorkOrder:
        ok, why = self.is_processable(tower_id, floor_id, date)
        if not ok:
            raise NotProcessable(f"{tower_id}/{floor_id} {date} 不可发单：{why}")
        receipt = self.latest_receipt(tower_id, floor_id)
        assert receipt is not None
        fk = FloorKey(tower_id, floor_id)
        av = self.attribution_version.get(fk, 0)
        snapshot = [dict(c) for c in self.processable_components(tower_id, floor_id)]
        wo_id = f"WO-{next(self._wo_seq):04d}"
        wo = WorkOrder(
            wo_id=wo_id, request_id=request_id, tower_id=tower_id, floor_id=floor_id,
            date=date, floor_revision=receipt.revision, attribution_version=av,
            component_snapshot=snapshot, issued_at=self._clock(),
        )
        self.orders[wo_id] = wo
        self.order_history.append(wo_id)
        return wo

    def query_orders(self, tower_id: str | None = None, floor_id: str | None = None,
                     version: int | None = None,
                     attribution_version: int | None = None) -> list[WorkOrder]:
        """按所属塔层与版本查以前签出的工单。

        ``version`` 匹配签出时的层回执修订号（业务版本）；
        ``attribution_version`` 匹配签出时刻的塔层归属版本（更正流水版本）。
        """
        out = []
        for wo in self.orders.values():
            if tower_id is not None and wo.tower_id != tower_id:
                continue
            if floor_id is not None and wo.floor_id != floor_id:
                continue
            if version is not None and wo.floor_revision != version:
                continue
            if attribution_version is not None and wo.attribution_version != attribution_version:
                continue
            out.append(wo)
        return out

    # ------------------------------------------------------------ 归属更正
    def correct_attribution(self, request_id: str, old_key: ComponentKey,
                            new_tower_id: str, new_floor_id: str, *,
                            reason: str, withdraw_date: str | None = None) -> AttributionCorrection:
        """把一条构件从旧塔层移动到新塔层（只改真实归属）。

        影响：当前视图迁移；新旧塔层归属版本 +1；旧塔层 ``withdraw_date`` 当日
        档期被撤（默认取旧键所在层的 2026-12-10，由调用方显式传入）。
        回执与已签工单不动。
        """
        if old_key not in self.current_view:
            raise ConsoleError(f"当前归属视图中找不到构件 {old_key}")
        new_key = ComponentKey(new_tower_id, new_floor_id, old_key.component_id)
        if new_key in self.current_view:
            raise ConsoleError(
                f"目标塔层 {new_key} 已存在同编号构件；需要稳定记录身份区分，"
                f"不能合并两条观察")
        snap = self.current_view.pop(old_key)
        snap = dict(snap)
        snap["towerId"] = new_tower_id
        snap["floorId"] = new_floor_id
        self.current_view[new_key] = snap

        old_fk = FloorKey(old_key.tower_id, old_key.floor_id)
        new_fk = FloorKey(new_tower_id, new_floor_id)
        self.attribution_version[old_fk] = self.attribution_version.get(old_fk, 0) + 1
        self.attribution_version[new_fk] = self.attribution_version.get(new_fk, 0) + 1

        corr = AttributionCorrection(
            seq=next(self._corr_seq), request_id=request_id,
            component_uid=old_key.component_id, old_key=old_key, new_key=new_key,
            reason=reason, at=self._clock(),
        )
        self.corrections.append(corr)

        if withdraw_date is not None:
            self.withdraw_schedule(old_key.tower_id, old_key.floor_id, withdraw_date,
                                   reason=f"构件 {old_key.component_id} 真实归属更正至 "
                                          f"{new_tower_id}/{new_floor_id}，当日记录待复核",
                                   request_id=request_id)
        return corr


class MaintenanceRequest:
    """同一个检修请求的办理会话：所有操作盖上同一 request_id。"""

    def __init__(self, console: MaintenanceConsole, request_id: str):
        self.console = console
        self.request_id = request_id
        console.requests[request_id] = {"openedAt": console._clock(), "actions": []}

    def _record(self, action: str, **detail: Any) -> None:
        self.console.requests[self.request_id]["actions"].append(
            {"at": self.console._clock(), "action": action, "detail": detail})

    def register_receipt(self, receipt: Receipt) -> Receipt:
        r = self.console.register_receipt(receipt)
        self._record("register_receipt", receipt=receipt.receipt_id)
        return r

    def open_schedule(self, tower_id: str, floor_id: str, date: str) -> ScheduleSlot:
        s = self.console.open_schedule(tower_id, floor_id, date, self.request_id)
        self._record("open_schedule", tower=tower_id, floor=floor_id, date=date)
        return s

    def issue_work_order(self, tower_id: str, floor_id: str, date: str) -> WorkOrder:
        wo = self.console.issue_work_order(self.request_id, tower_id, floor_id, date)
        self._record("issue_work_order", wo_id=wo.wo_id,
                     tower=tower_id, floor=floor_id, revision=wo.floor_revision)
        return wo

    def correct_attribution(self, old_key: ComponentKey, new_tower_id: str,
                            new_floor_id: str, *, reason: str,
                            withdraw_date: str | None) -> AttributionCorrection:
        c = self.console.correct_attribution(
            self.request_id, old_key, new_tower_id, new_floor_id,
            reason=reason, withdraw_date=withdraw_date)
        self._record("correct_attribution", old=str(old_key), new=str(c.new_key),
                     correction_seq=c.seq)
        return c
