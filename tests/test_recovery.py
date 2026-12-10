"""层中断边界恢复、去重、塔边界同名层防误接。"""

from __future__ import annotations

from laota_survey.fixtures import build_adversarial_document
from laota_survey.reference import build_reference, reference_to_jsonable
from laota_survey.recovery import (
    recover_floor_interruption,
    recover_tower_boundary,
    find_floor_at,
)
from laota_survey.model import ComponentKey


def _ref_dict(data: bytes) -> dict:
    return reference_to_jsonable(build_reference(data))


def _cut_inside_component(ref: dict, tower_id: str, floor_id: str, component_id: str,
                           inside: int = 3) -> int:
    comp = next(c for c in ref["components"]
                if c["towerId"] == tower_id and c["floorId"] == floor_id
                and c["componentId"] == component_id)
    return comp["start"] + inside


def test_floor_recovery_dedups_previewed_components():
    data = build_adversarial_document()
    ref = _ref_dict(data)
    # TB/F1/W04 是带 10240 B 备注的构件；切点放在该构件对象开头内部
    cut = _cut_inside_component(ref, "TB", "F1", "W04")
    floor = find_floor_at(ref["floors"], cut)
    assert floor is not None and floor["towerId"] == "TB" and floor["floorId"] == "F1"

    report = recover_floor_interruption(data, ref, cut, chunk_size=32, seed=3)
    assert report.ok, report.checks
    # pass1 已预览该层 W01（W04 尚未闭合），恢复时恰好抑制 1 份重复
    assert report.pass1_keys == ["W01"]
    assert report.duplicates_suppressed == 1
    assert report.new_previews_in_recovery == 1
    assert report.final_floor_component_count == 2
    assert report.receipt_component_count == 2
    assert report.receipt_id == "TB/F1/r1"
    # 恢复实读 = 该层完整边界跨度，远小于整文件
    assert report.recovery_bytes_read == floor["end"] - floor["start"]
    assert report.recovery_bytes_read < len(data)


def test_recovery_is_idempotent_when_rerun_on_same_ingest():
    """同一台账上连续两次层恢复：第二次全部命中去重，回执仍只有一份。"""
    data = build_adversarial_document()
    ref = _ref_dict(data)
    cut = _cut_inside_component(ref, "TA", "F1", "W02")
    from laota_survey.ingest import SurveyIngest
    ing = SurveyIngest()
    r1 = recover_floor_interruption(data, ref, cut, ingest=ing, seed=1)
    assert r1.ok
    receipts_before = len(ing.receipts)
    r2 = recover_floor_interruption(data, ref, cut, ingest=ing, seed=2)
    assert r2.ok
    assert len(ing.receipts) == receipts_before
    # 第二次恢复重读的构件全部已是唯一键，重复计数增加该层构件总数
    assert ing.duplicate_count >= r2.final_floor_component_count


def test_big_sample_floor_recovery_metrics_and_no_duplicates():
    """160 塔层/2 万构件试样上的指定层恢复（T05/F09，切口在 W051 内）。"""
    from laota_survey.fixtures import build_sample_document, dump_utf8
    doc, manifest = build_sample_document()
    data = dump_utf8(doc)
    ref = _ref_dict(data)
    ti, fi = manifest.designated_recovery_floor
    cut = _cut_inside_component(ref, f"T{ti + 1:02d}", f"F{fi + 1:02d}",
                                f"W{manifest.recovery_cut_component + 1:03d}")
    report = recover_floor_interruption(data, ref, cut, chunk_size=64, seed=7)
    assert report.ok, report.checks
    assert report.tower_id == "T05" and report.floor_id == "F09"
    assert report.final_floor_component_count == 125
    assert report.duplicates_suppressed == 50
    assert report.new_previews_in_recovery == 75
    assert report.recovery_bytes_read == report.floor_end - report.floor_start
    # 边界恢复只重读该层（约 35 KB），不是整文件（约 4 MB）
    assert report.recovery_bytes_read < len(data) / 50
    # pass1 在该层恰好预览切口前的 50 件
    assert len(report.pass1_keys) == 50


def test_tower_boundary_recovery_never_misconnects_same_named_floor():
    data = build_adversarial_document()
    ref = _ref_dict(data)
    result = recover_tower_boundary(data, ref, tower_index=1, seed=11)
    assert result["match"], result["errors"]
    assert result["towerId"] == "TB"
    assert result["cross_tower_leak"] is False
    assert result["component_count"] == 2
    # TB/F1 与 TA/F1 同名同编号 W01，但内容归属各自正确
    tb_w01 = next(c for c in ref["components"]
                  if c["towerId"] == "TB" and c["floorId"] == "F1" and c["componentId"] == "W01")
    ta_w01 = next(c for c in ref["components"]
                  if c["towerId"] == "TA" and c["floorId"] == "F1" and c["componentId"] == "W01")
    assert "西塔" in tb_w01["fields"]["note"]
    assert "花括号" in ta_w01["fields"]["note"]
    assert "towers[2].floors[3]" in ta_w01["fields"]["note"]
    # 复合身份键在跨塔复用时互不相同
    assert ComponentKey("TA", "F1", "W01") != ComponentKey("TB", "F1", "W01")


def test_continuous_1b_parse_attributes_same_named_floors_correctly(adversarial_bytes):
    from conftest import run_stream
    ing = run_stream(adversarial_bytes, chunk="1b")
    ta = ing.registry[ComponentKey("TA", "F1", "W01")]
    tb = ing.registry[ComponentKey("TB", "F1", "W01")]
    assert "西塔" in tb.fields["note"]
    assert "花括号" in ta.fields["note"]
    assert ta.start != tb.start  # 边界是各自真实字节位置
