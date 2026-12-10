"""任意切点 / 任意分块下，流式结果必须与完整文件独立解析参照一致。"""

from __future__ import annotations

import json

import pytest

from laota_survey.parser import StreamingJSONParser, TruncatedJSONError, JSONSyntaxError
from laota_survey.ingest import SurveyIngest
from laota_survey.reference import build_reference
from laota_survey.compare import compare_components, compare_receipts, compare_towers
from conftest import run_stream


def _canonical(ing: SurveyIngest):
    events = [ing.registry[k].canonical() for k in ing.preview_order]
    receipts = [r.canonical() for r in ing.receipts.values()]
    towers = [ing.towers[t].canonical() for t in ing.tower_order]
    return events, receipts, towers


# 紧凑但包含全部“切点陷阱”的试样：共享层名/编号、3 字节中文、4 字节 emoji、
# \uXXXX 转义、简单转义、字符串内假括号/嵌套名、空数组与空字符串。
CUT_DOC = {
    "format": "laota-survey/1",
    "towers": [
        {"towerId": "TA", "name": "东塔", "revision": 1, "floors": [
            {"floorId": "F1", "name": "一层", "revision": 1, "date": "2026-12-10",
             "components": [
                 {"componentId": "W01", "note": "中文塔「一层」3字节序列与 😀4字节；"
                                                 "假括号 {x} }} 与 towers[0].floors[0]。",
                  "n": 1},
                 {"componentId": "W02", "note": "转义：\\u4e2d 字面 + 真换行\n 引号\" 反斜杠\\",
                  "n": -2.5},
                 {"componentId": "W03", "note": "", "tags": []},
             ]},
            {"floorId": "F2", "name": "二层", "revision": 2, "components": []},
        ]},
        {"towerId": "TB", "name": "西塔", "revision": 1, "floors": [
            {"floorId": "F1", "name": "一层", "revision": 1,
             "components": [
                 {"componentId": "W01", "note": "西塔同名一层同编号 W01，归属必须是 TB。"},
             ]},
        ]},
    ],
}
CUT_BYTES = json.dumps(CUT_DOC, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
CUT_REF = build_reference(CUT_BYTES)


def test_cut_fixture_contains_adversarial_sequences():
    # 前置自检：确实包含多字节与转义字节，避免测试空转
    assert "塔".encode("utf-8")[0:1] in CUT_BYTES
    assert b"\xf0\x9f\x98\x80" in CUT_BYTES          # 😀 4 字节
    assert b"\\u4e2d" in CUT_BYTES                   # 字面 中（序列化后反斜杠被转义为 \\）
    assert CUT_BYTES.count(b"{") > 0


@pytest.mark.parametrize("mode", ["full", "1b", "two", "random"])
def test_chunk_modes_match_reference(adversarial_bytes, adversarial_ref, mode):
    ing = run_stream(adversarial_bytes, chunk=mode, seed=123)
    events, receipts, towers = _canonical(ing)
    assert compare_components(events, adversarial_ref.components) == []
    assert compare_receipts(receipts, adversarial_ref.floors) == []
    assert compare_towers(towers, adversarial_ref.towers) == []


def test_every_two_block_cut_on_compact_fixture():
    """枚举两块切点 0..len：每点用全新解析器喂 data[:k]+data[k:]。"""
    bad = []
    for k in range(len(CUT_BYTES) + 1):
        ing = SurveyIngest()
        p = StreamingJSONParser(ing)
        p.feed(CUT_BYTES[:k])
        p.feed(CUT_BYTES[k:])
        p.finish()
        events, receipts, towers = _canonical(ing)
        errs = (compare_components(events, CUT_REF.components)
                + compare_receipts(receipts, CUT_REF.floors)
                + compare_towers(towers, CUT_REF.towers))
        if errs:
            bad.append((k, errs[:3]))
            if len(bad) > 5:
                break
    assert bad == [], f"切点不一致: {bad}"


def test_every_cut_inside_multibyte_and_escape_regions():
    """对对抗大试样中每个敏感字节位置做两块切分，必须全部一致。"""
    from laota_survey.fixtures import build_adversarial_document
    data = build_adversarial_document()
    ref = build_reference(data)

    sensitive = set()
    # 所有多字节序列的内部切点（lead 之后的每个字节位置）
    i = 0
    while i < len(data):
        b = data[i]
        if b < 0x80:
            i += 1
        elif b & 0xE0 == 0xC0:
            for j in range(i + 1, i + 2):
                sensitive.add(j)
            i += 2
        elif b & 0xF0 == 0xE0:
            for j in range(i + 1, i + 3):
                sensitive.add(j)
            i += 3
        elif b & 0xF8 == 0xF0:
            for j in range(i + 1, i + 4):
                sensitive.add(j)
            i += 4
        else:
            i += 1
    # 转义序列内部切点（\、u、四位 hex 之间）
    for idx, byte in enumerate(data):
        if byte == 0x5C and idx + 1 < len(data):
            sensitive.add(idx + 1)
            if data[idx + 1] == 0x75:
                for j in range(idx + 2, min(idx + 7, len(data))):
                    sensitive.add(j)

    assert sensitive, "未找到敏感切点"
    for k in sorted(sensitive):
        ing = SurveyIngest()
        p = StreamingJSONParser(ing)
        p.feed(data[:k])
        p.feed(data[k:])
        p.finish()
        events, _r, _t = _canonical(ing)
        errs = compare_components(events, ref.components)
        assert errs == [], f"敏感切点 {k} 失败: {errs[:2]}"


def test_zero_length_feeds_and_empty_data_are_noop():
    ing = SurveyIngest()
    p = StreamingJSONParser(ing)
    p.feed(b"")
    p.feed(bytearray())
    p.feed(memoryview(b""))
    p.feed(CUT_BYTES[:100])
    p.feed(b"")
    p.feed(CUT_BYTES[100:])
    p.finish()
    events, receipts, _towers = _canonical(ing)
    assert compare_components(events, CUT_REF.components) == []
    assert compare_receipts(receipts, CUT_REF.floors) == []


def test_empty_collections_produce_receipts():
    doc = {"format": "laota-survey/1", "towers": [
        {"towerId": "T", "name": "空塔", "floors": [
            {"floorId": "F0", "name": "空层", "revision": 7, "components": []},
        ]},
        {"towerId": "T2", "name": "无层塔", "floors": []},
    ]}
    data = json.dumps(doc, ensure_ascii=False, separators=(",", ":")).encode()
    ref = build_reference(data)
    ing = run_stream(data, chunk="1b")
    events, receipts, towers = _canonical(ing)
    assert events == []
    assert compare_receipts(receipts, ref.floors) == []
    assert receipts[0]["revision"] == 7 and receipts[0]["componentCount"] == 0
    assert len(towers) == 2


def test_truncated_prefixes_raise_truncated():
    """截断在多字节/转义/容器中间时，finish 必须报告不完整而非产出错误构件。"""
    # 取 CUT_BYTES 中一段包含中文的位置，构造若干截断前缀
    anchor = CUT_BYTES.find("中文".encode("utf-8"))
    assert anchor > 0
    truncations = [
        anchor + 1,          # 切在“中”的第一字节之后（只剩 lead）
        anchor + 2,          # 切在“中”的第二字节之后
        CUT_BYTES.find(b"\\u4e2d") + 2,  # 切在转义内部
        CUT_BYTES.find(b'"towers'),      # 切在字符串/结构附近的引号前
        len(CUT_BYTES) - 30,             # 末尾容器内部
        len(CUT_BYTES) - 1,              # 缺最后一个 }
    ]
    for k in truncations:
        p = StreamingJSONParser()
        p.feed(CUT_BYTES[:k])
        with pytest.raises(TruncatedJSONError):
            p.finish()


def test_invalid_json_raises_syntax_error():
    p = StreamingJSONParser()
    with pytest.raises(JSONSyntaxError):
        p.feed(b'{"towers": [}]')
        p.finish()


def test_trailing_content_after_root_rejected_but_trailing_ws_ok():
    p = StreamingJSONParser()
    with pytest.raises(JSONSyntaxError):
        p.feed(b'{"towers": []} junk')
        p.finish()
    p2 = StreamingJSONParser()
    with pytest.raises(JSONSyntaxError):
        p2.feed(b'{"towers": []}{}')
        p2.finish()
    p3 = StreamingJSONParser()
    p3.feed(b'{"towers": []} \n\t')
    p3.finish()  # 仅尾部空白合法


def test_preview_visible_exactly_at_component_close():
    """逐字节喂入：第一条构件预览出现的喂入位置必须等于其 end 边界。"""
    ref = CUT_REF
    first = ref.components[0]
    fired_at = []
    ing = SurveyIngest(on_preview=lambda ev: fired_at.append(ev))
    p = StreamingJSONParser(ing)
    seen = False
    for idx, b in enumerate(CUT_BYTES):
        p.feed_byte(b)
        if not seen and ing.registry:
            seen = True
            fired_offset = idx + 1
    p.finish()
    assert seen
    assert fired_offset == first["end"], (fired_offset, first["end"])
    assert CUT_BYTES[first["start"]] == ord("{")
    assert CUT_BYTES[first["end"] - 1] == ord("}")


def test_boundary_bytes_match_definition():
    for c in CUT_REF.components:
        assert CUT_BYTES[c["start"]] == ord("{")
        assert CUT_BYTES[c["end"] - 1] == ord("}")
    for f in CUT_REF.floors:
        assert CUT_BYTES[f["start"]] == ord("{")
        assert CUT_BYTES[f["end"] - 1] == ord("}")
        assert CUT_BYTES[f["componentsArrayStart"]] == ord("[")
        assert CUT_BYTES[f["componentsArrayEnd"] - 1] == ord("]")
    for t in CUT_REF.towers:
        assert CUT_BYTES[t["start"]] == ord("{")
        assert CUT_BYTES[t["end"] - 1] == ord("}")
        assert CUT_BYTES[t["floorsArrayStart"]] == ord("[")
        assert CUT_BYTES[t["floorsArrayEnd"] - 1] == ord("]")
