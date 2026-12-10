"""检修操作台：同一请求内的回执、档期、归属更正、工单版本查询。"""

from __future__ import annotations

import pytest

from laota_survey.parser import StreamingJSONParser
from laota_survey.ingest import SurveyIngest
from laota_survey.console import MaintenanceConsole, MaintenanceRequest, NotProcessable, ConsoleError
from laota_survey.fixtures import build_console_fixture, dump_utf8
from laota_survey.model import ComponentKey, Receipt, FloorKey


@pytest.fixture
def session():
    doc, meta = build_console_fixture()
    data = dump_utf8(doc)
    ing = SurveyIngest()
    p = StreamingJSONParser(ing)
    p.feed(data)
    p.finish()

    console = MaintenanceConsole(clock=lambda: "2026-12-10T09:00:00+08:00")
    req = MaintenanceRequest(console, "REQ-TEST-001")
    for receipt in ing.receipts.values():
        req.register_receipt(receipt)
    console.load_components_from_ingest(ing)
    for tid, fid in meta["slots"]:
        req.open_schedule(tid, fid, meta["date"])
    return meta, ing, console, req


def test_receipts_exist_for_all_three_tower_floors(session):
    meta, ing, console, req = session
    assert console.latest_receipt("TA", "F1").revision == 1
    assert console.latest_receipt("TB", "F1").revision == 1
    assert console.latest_receipt("TA", "F2").revision == 1
    ta_f1 = console.latest_receipt("TA", "F1")
    assert ta_f1.component_count == 9
    assert "W09" in ta_f1.component_keys


def test_issue_order_requires_receipt_and_open_slot(session):
    meta, ing, console, req = session
    wo = req.issue_work_order("TA", "F1", meta["date"])
    assert wo.wo_id == "WO-0001"
    assert wo.floor_revision == 1
    assert wo.attribution_version == 0
    assert len(wo.component_snapshot) == 9
    # 无回执的塔层不能发单
    with pytest.raises(NotProcessable):
        req.issue_work_order("TA", "F9", meta["date"])
    # 无档期日期不能发单
    with pytest.raises(NotProcessable):
        req.issue_work_order("TA", "F1", "2026-12-11")


def test_attribution_correction_affects_records_and_withdraws_only_old_slot(session):
    meta, ing, console, req = session
    date = meta["date"]
    wo_ta_before = req.issue_work_order("TA", "F1", date)
    wo_tb_before = req.issue_work_order("TB", "F1", date)

    old_key = ComponentKey(*meta["misplaced_key"])   # TA/F1/W09
    new_t, new_f = meta["true_key"][0], meta["true_key"][1]  # TB/F1
    corr = req.correct_attribution(
        old_key, new_t, new_f, reason="铭牌复核", withdraw_date=date)
    assert corr.old_key == old_key
    assert corr.new_key == ComponentKey("TB", "F1", "W09")

    # 1) 对应塔层的可办理记录真实变化
    ta_ids = [c["componentId"] for c in console.processable_components("TA", "F1")]
    tb_ids = [c["componentId"] for c in console.processable_components("TB", "F1")]
    assert "W09" not in ta_ids and len(ta_ids) == 8
    assert "W09" in tb_ids and len(tb_ids) == 9
    assert console.attribution_version[FloorKey("TA", "F1")] == 1
    assert console.attribution_version[FloorKey("TB", "F1")] == 1

    # 2) 完整回执原样保留（含更正前的 W09 清单与数量）
    ta_receipt = console.latest_receipt("TA", "F1")
    assert ta_receipt.component_count == 9
    assert ta_receipt.component_keys[-1] == "W09"
    assert len(console.receipt_history) == 3
    # 更正流水只追加一条
    assert len(console.corrections) == 1

    # 3) 只撤去原归属塔层当日档期；同日另一塔层档期仍开放
    assert console.slots[("TA", "F1", date)].state == "withdrawn"
    assert console.schedule_open("TB", "F1", date) is True
    assert console.schedule_open("TA", "F2", date) is True

    # 4) 被撤档期的旧塔层当日不能新发单
    with pytest.raises(NotProcessable, match="档期已撤"):
        req.issue_work_order("TA", "F1", date)

    # 5) 同日另一塔层（更正目标 TB/F1 与 TA/F2）仍能发单
    wo_tb_after = req.issue_work_order("TB", "F1", date)
    wo_ta_f2 = req.issue_work_order("TA", "F2", date)
    assert wo_tb_after.wo_id == "WO-0003"
    assert wo_ta_f2.wo_id == "WO-0004"
    # 新工单快照反映更正后的归属与版本
    assert wo_tb_after.attribution_version == 1
    assert any(c.get("componentId") == "W09" for c in wo_tb_after.component_snapshot)

    # 6) 以前签出的工单按所属塔层和版本可查，且快照不被更正改动
    old_orders = console.query_orders("TA", "F1", version=1)
    assert [w.wo_id for w in old_orders] == [wo_ta_before.wo_id]
    old_wo = old_orders[0]
    assert len(old_wo.component_snapshot) == 9
    assert any(c.get("componentId") == "W09" and c.get("towerId") == "TA"
               for c in old_wo.component_snapshot)
    assert old_wo.attribution_version == 0
    # TB/F1 旧工单（更正前签出，归属版本 0）仍可按塔层+版本查到，快照保持 8 件
    tb_v1 = console.query_orders("TB", "F1", version=1)
    tb_old = next(w for w in tb_v1 if w.wo_id == wo_tb_before.wo_id)
    assert len(tb_old.component_snapshot) == 8
    assert not any(c.get("componentId") == "W09" for c in tb_old.component_snapshot)
    assert [w.wo_id for w in console.query_orders(
        "TB", "F1", version=1, attribution_version=0)] == [wo_tb_before.wo_id]
    # 更正后新签的 TB/F1 工单归属版本为 1
    assert [w.wo_id for w in console.query_orders(
        "TB", "F1", version=1, attribution_version=1)] == [wo_tb_after.wo_id]
    # 不带版本的塔层查询返回该塔层全部工单
    assert [w.wo_id for w in console.query_orders("TA", "F1")] == [wo_ta_before.wo_id]


def test_correction_into_existing_composite_key_is_rejected(session):
    """目标塔层已有同编号构件时不得合并两条观察（需要稳定记录身份）。"""
    meta, ing, console, req = session
    # TA/F2/W01 存在；尝试把 TA/F1/W01 改到 TA/F2（目标已有 W01）
    with pytest.raises(ConsoleError, match="已存在同编号构件"):
        req.correct_attribution(
            ComponentKey("TA", "F1", "W01"), "TA", "F2",
            reason="测试冲突", withdraw_date=meta["date"])
    # 冲突时不得撤档期、不得移动视图
    assert console.schedule_open("TA", "F1", meta["date"]) is True
    assert len(console.corrections) == 0


def test_receipt_registration_is_idempotent_and_conflict_detected(session):
    meta, ing, console, req = session
    r = console.latest_receipt("TA", "F1")
    again = console.register_receipt(r)
    assert again is r
    conflict = Receipt(tower_id="TA", floor_id="F1", revision=99, component_count=1)
    with pytest.raises(ConsoleError):
        console.register_receipt(conflict)
