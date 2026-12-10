"""老塔普查（Laota Survey）领域模型。

身份规则（合法身份）
--------------------
* ``towerId``：塔的稳定编号，根文件内全局唯一。塔的 ``name``（塔名）只用于展示，
  不能作为身份——不同塔可能同名或沿用相似称呼。
* ``floorId``：层的稳定编号，仅要求在同一座塔内唯一；不同塔复用相同的层名
  （如 ``一层``）与 ``floorId``（如 ``F01``），因此层的合法身份是复合键
  ``(towerId, floorId)``。层的 ``name``（层名）不是身份。
* ``componentId``：构件（窗框等）编号，仅在同一塔层内唯一；不同塔层普遍复用
  相同窗框编号（如 ``W001``）。构件的合法身份是三级复合键
  ``(towerId, floorId, componentId)``。任何数组下标、会话内自增序号都不是身份，
  跨班次/重开后不得用下标把构件贴到另一座塔。
* 层回执与工单版本使用 ``(towerId, floorId, revision)``：``revision`` 是该层
  观测记录的修订号（整数），同一塔层的每次正常关闭回执都带修订号。

嵌套关系（严格路径）
--------------------
root object
  └─ ``towers`` : array<Tower>
       Tower = {towerId, name?, revision?, floors: array<Floor>}
            Floor = {floorId, name, revision, date?, components: array<Component>}
                 Component = {componentId, frame?, kind?, status?, note?, ...任意标量字段}

构件字段值必须是 JSON 标量（字符串/数字/布尔/null）；``note`` 等字符串里可以出现
形似 ``{``、``}``、``"``、``\\uXXXX`` 或 ``towers[0].floors[1]`` 的普通句子，
解析器按词法处理，绝不在字符串内部识别结构括号。

字节与边界定义（UTF-8，0 起、半开区间 ``[start, end)``，单位为字节）
------------------------------------------------------------------
* 一个 JSON 值的 ``start``：该值第一个有效词法字节的全局偏移（不含前导空白）。
* 一个 JSON 值的 ``end``：该值最后一个有效词法字节之后的第一个字节偏移
  （不含尾部空白）。对象即紧跟匹配的 ``}`` 之后，数组即紧跟匹配的 ``]`` 之后，
  字符串即闭合引号之后，数字/字面量即最后一个字符之后。
* 构件边界 ``ComponentEvent.start/end``：构件对象 ``{...}`` 的跨度；
  构件在其闭合 ``}`` 被完整消费的那一刻即可预览。
* 层边界 ``FloorReceipt.start/end``：层对象 ``{...}`` 的跨度；
  ``components_array_start/end`` 是该层 ``components`` 数组 ``[...]`` 的跨度。
* 塔边界 ``TowerRecord.start/end``：塔对象 ``{...}`` 的跨度；
  ``floors_array_start/end`` 是其 ``floors`` 数组跨度。

所有偏移都是相对完整逻辑文件的全局字节偏移；分块大小（1 B 或随机长度）与
恢复时的 ``offset_base`` 只影响喂入方式，不改变边界数值。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, NamedTuple


FORMAT = "laota-survey/1"

# 规范字段名；解析器对身份字段接受少量别名，以增强对合成附件/外部试样的容错。
TOWER_ID_KEYS = ("towerId", "tower_id", "towerID", "towerCode", "塔编号", "塔号")
TOWER_NAME_KEYS = ("name", "towerName", "tower_name", "塔名")
TOWER_REV_KEYS = ("revision", "rev", "版本", "修订号")
FLOOR_ID_KEYS = ("floorId", "floor_id", "floorID", "floorCode", "layerId", "层编号", "楼层编号")
FLOOR_NAME_KEYS = ("name", "floorName", "floor_name", "layerName", "层名", "楼层名")
FLOOR_REV_KEYS = ("revision", "rev", "版本", "修订号")
FLOOR_DATE_KEYS = ("date", "day", "日期", "档期日")
COMPONENT_ID_KEYS = ("componentId", "component_id", "componentID", "frameId", "windowId",
                     "构件编号", "窗框编号")


class SurveyError(Exception):
    """普查处理相关错误的基类。"""


class JSONSyntaxError(SurveyError):
    """JSON 词法/结构非法。"""

    def __init__(self, message: str, offset: int | None = None):
        super().__init__(f"{message} (byte offset {offset})" if offset is not None else message)
        self.offset = offset


class TruncatedJSONError(SurveyError):
    """输入在 JSON 完整结束前被截断（如断在多字节字符、转义或容器内部）。"""

    def __init__(self, message: str, offset: int | None = None):
        super().__init__(f"{message} (byte offset {offset})" if offset is not None else message)
        self.offset = offset


class SchemaError(SurveyError):
    """JSON 合法但不符合老塔普查的身份/嵌套约定。"""


class TowerKey(NamedTuple):
    tower_id: str


class FloorKey(NamedTuple):
    tower_id: str
    floor_id: str


class ComponentKey(NamedTuple):
    tower_id: str
    floor_id: str
    component_id: str


def pick(members: dict[str, Any], keys: tuple[str, ...]) -> Any:
    """按候选键顺序取第一个存在且非 None 的值。"""
    for k in keys:
        if k in members and members[k] is not None:
            return members[k]
    return None


def as_str(value: Any, what: str, key_offset: int | None = None) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, bool):
        raise SchemaError(f"{what} 必须是字符串编号，得到布尔值", key_offset)
    if isinstance(value, int):
        return str(value)
    raise SchemaError(f"{what} 必须是字符串编号，得到 {type(value).__name__}", key_offset)


def as_revision(value: Any, what: str) -> int:
    if isinstance(value, bool):
        raise SchemaError(f"{what} 修订号必须是整数")
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().lstrip("-").isdigit():
        return int(value.strip())
    raise SchemaError(f"{what} 修订号必须是整数，得到 {value!r}")


@dataclass(frozen=True)
class ComponentEvent:
    """单个构件闭合后产生的可预览观察。"""

    tower_id: str
    tower_name: str | None
    floor_id: str
    floor_name: str | None
    floor_revision: int
    component_id: str
    fields: dict[str, Any]
    start: int
    end: int

    @property
    def key(self) -> ComponentKey:
        return ComponentKey(self.tower_id, self.floor_id, self.component_id)

    def canonical(self) -> dict[str, Any]:
        """可序列化的参照/事件表示（字段顺序固定，便于逐字节比对）。"""
        return {
            "towerId": self.tower_id,
            "towerName": self.tower_name,
            "floorId": self.floor_id,
            "floorName": self.floor_name,
            "floorRevision": self.floor_revision,
            "componentId": self.component_id,
            "fields": self.fields,
            "start": self.start,
            "end": self.end,
        }


@dataclass(frozen=True)
class FloorClosed:
    """层对象正常闭合时的边界与身份事件（回执由台账据此生成）。"""

    tower_id: str
    tower_name: str | None
    floor_id: str
    floor_name: str | None
    revision: int
    date: str | None
    start: int
    end: int
    components_array_start: int | None
    components_array_end: int | None


@dataclass(frozen=True)
class TowerClosed:
    tower_id: str
    tower_name: str | None
    revision: int | None
    start: int
    end: int
    floors_array_start: int | None
    floors_array_end: int | None

    def canonical(self) -> dict[str, Any]:
        return {
            "towerId": self.tower_id,
            "towerName": self.tower_name,
            "revision": self.revision,
            "start": self.start,
            "end": self.end,
            "floorsArrayStart": self.floors_array_start,
            "floorsArrayEnd": self.floors_array_end,
        }


@dataclass
class Receipt:
    """层接收回执：只在层正常关闭后产生，按 (塔, 楼层, 修订号) 复查。"""

    tower_id: str
    floor_id: str
    revision: int
    tower_name: str | None = None
    floor_name: str | None = None
    date: str | None = None
    start: int = 0
    end: int = 0
    components_array_start: int | None = None
    components_array_end: int | None = None
    component_count: int = 0
    component_keys: list[str] = field(default_factory=list)
    receipt_seq: int = 0

    @property
    def key(self) -> FloorKey:
        return FloorKey(self.tower_id, self.floor_id)

    @property
    def receipt_id(self) -> str:
        return f"{self.tower_id}/{self.floor_id}/r{self.revision}"

    def canonical(self) -> dict[str, Any]:
        return {
            "receiptId": self.receipt_id,
            "towerId": self.tower_id,
            "towerName": self.tower_name,
            "floorId": self.floor_id,
            "floorName": self.floor_name,
            "revision": self.revision,
            "date": self.date,
            "start": self.start,
            "end": self.end,
            "componentsArrayStart": self.components_array_start,
            "componentsArrayEnd": self.components_array_end,
            "componentCount": self.component_count,
            "componentKeys": list(self.component_keys),
            "receiptSeq": self.receipt_seq,
        }
