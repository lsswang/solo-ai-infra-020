"""可复现试样生成。

规模基线（任务验收口径）：
* 10 座塔 × 每塔 16 层 = 160 个塔层；
* 每层 125 个构件 = 20000 个构件；
* 层名在所有塔复用（一层…十六层），窗框编号 W001…W125 在所有塔层复用；
* 备注中包含恰好 10240 UTF-8 字节的长文本，以及多字节（含 4 字节字符）、
  转义、形似花括号/嵌套名称的普通句子。

生成的字节是紧凑、无 ASCII 转义（ensure_ascii=False）的 UTF-8 JSON；
备注里若本身含反斜杠/引号，json 序列化会产生真正的 JSON 转义。
"""

from __future__ import annotations

import json
import random
from dataclasses import dataclass
from typing import Any

from .model import FORMAT

TOWER_COUNT = 10
FLOORS_PER_TOWER = 16
COMPONENTS_PER_FLOOR = 125
TOTAL_TOWER_FLOORS = TOWER_COUNT * FLOORS_PER_TOWER          # 160
TOTAL_COMPONENTS = TOWER_COUNT * FLOORS_PER_TOWER * COMPONENTS_PER_FLOOR  # 20000

LONG_NOTE_BYTES = 10240
GENERATOR_SEED = 20261210

# 合成附件里的“陷阱句子”：这些文字出现在字符串内部，绝不能被当成结构。
TRAP_SENTENCES = [
    "附件说明：本句含形似花括号 {塔: 一层}、双花括号 {{F01}} 与嵌套名称 "
    "towers[2].floors[3].components[W-01]，但它只是普通句子。",
    "巡查备注：窗框编号 W01 在东塔一层与西塔一层都出现；记录路径写作 "
    "root.towers[0].floors[0].components[0]，不代表下标可复用。",
    "文本里有引号 \"嵌套名\" 与反斜杠路径 C:\\普查\\塔\\一层，还有换行与制表：\n\t结束。",
    "转义样例文本：反斜杠加 u 序列 \\u4e2d\\u6587 是字面六个字符，不是 Unicode 转义。",
    "多字节样例：镇海塔 🗼 与中文「一层·窗框」以及 emoji 😀（4 字节 UTF-8）混排。",
    "括号噪声：}}]]\"\" 与 {{[]}} 和 ,,, 都在备注字符串里，解析器必须视而不见。",
]

PLAIN_NOTES = [
    "外观完好，窗框密封胶略有老化，建议下次巡检复查。",
    "玻璃无裂纹；合页转动正常；窗台有轻微水渍。",
    "结构观测数据正常，未见异常变形。",
    "窗框编号与铭牌一致，预埋件状态良好。",
    "一层采光面完好，雨水管接口无渗漏。",
    "普查员现场复核：构件可辨认，附属文字不影响结构判断。",
]


def exact_byte_note(target_bytes: int, prefix: str = "长备注普查记录：") -> str:
    """构造 UTF-8 编码后恰好 ``target_bytes`` 字节的备注。"""
    prefix_bytes = prefix.encode("utf-8")
    if len(prefix_bytes) > target_bytes:
        raise ValueError("前缀已超过目标字节数")
    pad = target_bytes - len(prefix_bytes)
    return prefix + ("Z" * pad)


def _note_for(rng: random.Random, tower_idx: int, floor_idx: int, comp_idx: int,
              long_note_locations: set[tuple[int, int, int]]) -> str:
    loc = (tower_idx, floor_idx, comp_idx)
    if loc in long_note_locations:
        return exact_byte_note(LONG_NOTE_BYTES)
    if rng.random() < 0.18:
        return TRAP_SENTENCES[(tower_idx * 7 + floor_idx * 3 + comp_idx) % len(TRAP_SENTENCES)]
    base = PLAIN_NOTES[(tower_idx + floor_idx + comp_idx) % len(PLAIN_NOTES)]
    if rng.random() < 0.25:
        base += f"（塔{tower_idx + 1}-层{floor_idx + 1}-件{comp_idx + 1} 复核）"
    return base


@dataclass
class SampleManifest:
    tower_count: int
    tower_floor_count: int
    component_count: int
    seed: int
    long_note_locations: list[tuple[int, int, int]]
    designated_recovery_floor: tuple[int, int]   # (tower_idx, floor_idx)
    recovery_cut_component: int                  # 在该层第几个构件内部切

    def to_dict(self) -> dict[str, Any]:
        return {
            "towerCount": self.tower_count,
            "towerFloorCount": self.tower_floor_count,
            "componentCount": self.component_count,
            "seed": self.seed,
            "longNoteLocations": self.long_note_locations,
            "designatedRecoveryFloor": list(self.designated_recovery_floor),
            "recoveryCutComponent": self.recovery_cut_component,
            "longNoteBytes": LONG_NOTE_BYTES,
        }


def build_sample_document(*, seed: int = GENERATOR_SEED,
                          tower_count: int = TOWER_COUNT,
                          floors_per_tower: int = FLOORS_PER_TOWER,
                          components_per_floor: int = COMPONENTS_PER_FLOOR,
                          with_long_notes: bool = True) -> tuple[dict[str, Any], SampleManifest]:
    """构造完整试样文档对象（Python 数据）与清单。"""
    rng = random.Random(seed)
    total_floors = tower_count * floors_per_tower
    total_components = total_floors * components_per_floor

    # 4 条恰好 10240 B 的长备注，分布在不同塔层；另在指定恢复层放一条。
    long_locations: set[tuple[int, int, int]] = set()
    if with_long_notes and components_per_floor > 0:
        candidates = [
            (0, 0, 0),
            (2, 7, 60),
            (4, 8, 50),   # 指定恢复层的切口附近
            (9, 15, 124),
        ]
        for loc in candidates:
            ti, fi, ci = loc
            if ti < tower_count and fi < floors_per_tower and ci < components_per_floor:
                long_locations.add(loc)

    towers: list[dict[str, Any]] = []
    for ti in range(tower_count):
        tower_id = f"T{ti + 1:02d}"
        tower_name = f"老塔{ti + 1:02d}"
        floors: list[dict[str, Any]] = []
        for fi in range(floors_per_tower):
            floor_id = f"F{fi + 1:02d}"
            floor_name = f"{fi + 1}层"
            revision = 1 + ((ti + fi) % 3)   # 修订号 1..3，便于按版本复查
            components: list[dict[str, Any]] = []
            for ci in range(components_per_floor):
                component_id = f"W{ci + 1:03d}"  # 每层都从 W001 复用
                note = _note_for(rng, ti, fi, ci, long_locations)
                comp = {
                    "componentId": component_id,
                    "frame": f"窗框 {component_id}",
                    "kind": "window",
                    "status": "observed",
                    "seq": ci + 1,
                    "reading": round(10.0 + rng.random() * 90.0, 3),
                    "note": note,
                }
                components.append(comp)
            floors.append({
                "floorId": floor_id,
                "name": floor_name,
                "revision": revision,
                "date": "2026-12-10",
                "components": components,
            })
        towers.append({
            "towerId": tower_id,
            "name": tower_name,
            "revision": 1 + (ti % 2),
            "floors": floors,
        })

    doc = {
        "format": FORMAT,
        "revision": 1,
        "generatedAt": "2026-12-10T01:30:00+08:00",
        "towers": towers,
    }
    manifest = SampleManifest(
        tower_count=tower_count,
        tower_floor_count=total_floors,
        component_count=total_components,
        seed=seed,
        long_note_locations=sorted(long_locations),
        designated_recovery_floor=(4, 8),
        recovery_cut_component=50,
    )
    return doc, manifest


def dump_utf8(doc: dict[str, Any]) -> bytes:
    """序列化为紧凑 UTF-8 JSON 字节（保留原始多字节字符）。"""
    return json.dumps(doc, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")


def write_sample(path: str) -> tuple[bytes, SampleManifest]:
    doc, manifest = build_sample_document()
    data = dump_utf8(doc)
    with open(path, "wb") as f:
        f.write(data)
    return data, manifest


def build_adversarial_document() -> bytes:
    """小规模对抗试样：共享层名/编号、空集合、多字节与各种转义、陷阱文本。"""
    doc = {
        "format": FORMAT,
        "revision": 1,
        "towers": [
            {
                "towerId": "TA",
                "name": "东塔",
                "revision": 1,
                "floors": [
                    {
                        "floorId": "F1",
                        "name": "一层",
                        "revision": 1,
                        "date": "2026-12-10",
                        "components": [
                            {
                                "componentId": "W01",
                                "frame": "窗框 W01",
                                "kind": "window",
                                "status": "observed",
                                "note": TRAP_SENTENCES[0] + " 😀",
                                "tags": ["a", "b", "含{括号}"],
                            },
                            {
                                "componentId": "W02",
                                "note": "截断切点测试：中文「塔」是 3 字节，😀 是 4 字节；"
                                        "转义 \\u4e2d 字面与真转义 \n\t\"\\",
                                "value": -0.5,
                            },
                            {
                                "componentId": "W03",
                                "note": "",
                                "flags": {"nested": [1, 2, {"x": "}]"}]},
                            },
                        ],
                    },
                    {
                        "floorId": "F2",
                        "name": "二层",
                        "revision": 2,
                        "components": [],
                    },
                ],
            },
            {
                "towerId": "TB",
                "name": "西塔",
                "revision": 1,
                "floors": [
                    {
                        "floorId": "F1",
                        "name": "一层",
                        "revision": 1,
                        "date": "2026-12-10",
                        "components": [
                            {
                                "componentId": "W01",
                                "frame": "窗框 W01",
                                "kind": "window",
                                "status": "observed",
                                "note": "西塔一层同名层同编号构件，绝不能贴到东塔。"
                                        "句子里有 towers[0].floors[0] 字样。",
                            },
                            {
                                "componentId": "W04",
                                "note": exact_byte_note(10240, prefix="边界长备注"),
                            },
                        ],
                    }
                ],
            },
        ],
        "emptyTowerList": [],
    }
    return dump_utf8(doc)


def build_console_fixture() -> tuple[dict[str, Any], dict[str, Any]]:
    """检修操作台剧情试样：TA/F1 下的 W09 真实归属应为 TB/F1。"""
    ta_f1_components = [
        {"componentId": f"W{i:02d}", "frame": f"窗框 W{i:02d}", "status": "observed",
         "note": f"东塔一层常规窗件 {i}"} for i in range(1, 9)
    ]
    # 被错误归入 TA/F1 的构件：换班批次塔码录入错误，真实属于 TB/F1
    ta_f1_components.append({
        "componentId": "W09", "frame": "窗框 W09", "status": "observed",
        "note": "换班补传批次：记录挂在东塔一层，但现场铭牌指向西塔一层 W09。",
        "shift": "B",
    })
    tb_f1_components = [
        {"componentId": f"W{i:02d}", "frame": f"窗框 W{i:02d}", "status": "observed",
         "note": f"西塔一层常规窗件 {i}"} for i in range(1, 9)
    ]
    doc = {
        "format": FORMAT,
        "revision": 1,
        "towers": [
            {"towerId": "TA", "name": "东塔", "revision": 1, "floors": [
                {"floorId": "F1", "name": "一层", "revision": 1, "date": "2026-12-10",
                 "components": ta_f1_components},
                {"floorId": "F2", "name": "二层", "revision": 1, "date": "2026-12-10",
                 "components": [{"componentId": "W01", "note": "东塔二层独立构件"}]},
            ]},
            {"towerId": "TB", "name": "西塔", "revision": 1, "floors": [
                {"floorId": "F1", "name": "一层", "revision": 1, "date": "2026-12-10",
                 "components": tb_f1_components},
            ]},
        ],
    }
    meta = {
        "date": "2026-12-10",
        "misplaced_key": ("TA", "F1", "W09"),
        "true_key": ("TB", "F1", "W09"),
        "slots": [("TA", "F1"), ("TB", "F1"), ("TA", "F2")],
    }
    return doc, meta
