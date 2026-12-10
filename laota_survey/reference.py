"""独立参照解析：对完整文件做递归下降扫描，产出逻辑值与字节边界。

与 ``parser.py`` 的增量状态机是两套独立实现：这里一次性持有完整字节、用递归
下降和游标扫描，字符串值直接交给标准库 ``json.loads`` 解码；随后再用
``json.loads(完整字节)`` 对扫描结果做整树交叉校验。验收时以本模块产物为参照，
比对 1 B / 乱长分块流式执行得到的可见构件、所属塔层与边界。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

from .model import (
    FORMAT,
    TOWER_ID_KEYS,
    TOWER_NAME_KEYS,
    TOWER_REV_KEYS,
    FLOOR_ID_KEYS,
    FLOOR_NAME_KEYS,
    FLOOR_REV_KEYS,
    FLOOR_DATE_KEYS,
    COMPONENT_ID_KEYS,
    pick,
)


@dataclass
class RefNode:
    kind: str                      # 'object' | 'array' | 'scalar'
    value: Any
    start: int
    end: int
    members: list[tuple[str, tuple[int, int], "RefNode"]] = field(default_factory=list)
    items: list["RefNode"] = field(default_factory=list)


class SpanScanner:
    """整缓冲递归下降 JSON 扫描器，每个节点记录 ``[start, end)`` 字节跨度。"""

    def __init__(self, data: bytes):
        self.data = data
        self.i = 0
        self.n = len(data)

    def parse(self) -> RefNode:
        self._ws()
        node = self._value()
        self._ws()
        if self.i != self.n:
            raise ValueError(f"参照扫描：根值后有多余字节 @{self.i}")
        return node

    def _ws(self) -> None:
        d = self.data
        while self.i < self.n and d[self.i] in (0x20, 0x09, 0x0A, 0x0D):
            self.i += 1

    def _value(self) -> RefNode:
        self._ws()
        if self.i >= self.n:
            raise ValueError("参照扫描：意外的输入结束")
        b = self.data[self.i]
        if b == 0x7B:
            return self._object()
        if b == 0x5B:
            return self._array()
        if b == 0x22:
            return self._string_node()
        if b in (0x30,) or 0x31 <= b <= 0x39 or b == 0x2D:
            return self._number_node()
        if self.data[self.i:self.i + 4] == b"true":
            start = self.i
            self.i += 4
            return RefNode("scalar", True, start, self.i)
        if self.data[self.i:self.i + 5] == b"false":
            start = self.i
            self.i += 5
            return RefNode("scalar", False, start, self.i)
        if self.data[self.i:self.i + 4] == b"null":
            start = self.i
            self.i += 4
            return RefNode("scalar", None, start, self.i)
        raise ValueError(f"参照扫描：非法值起始字节 0x{b:02x} @{self.i}")

    def _string_span(self) -> tuple[int, int]:
        """定位字符串 token 的 ``[quote_start, after_quote)``，不做解码。"""
        start = self.i
        assert self.data[start] == 0x22
        j = start + 1
        d = self.data
        while j < self.n:
            b = d[j]
            if b == 0x5C:  # 转义：跳过下一字符；\u 再跳 4 个十六进制
                j += 1
                if j < self.n and d[j] == 0x75:
                    j += 5  # u + 4 hex
                else:
                    j += 1
                continue
            if b == 0x22:
                return start, j + 1
            j += 1
        raise ValueError(f"参照扫描：字符串未闭合 @{start}")

    def _string_node(self) -> RefNode:
        start, end = self._string_span()
        token = self.data[start:end]
        value = json.loads(token)  # 标准库负责 UTF-8/转义/代理对解码
        self.i = end
        return RefNode("scalar", value, start, end)

    def _number_node(self) -> RefNode:
        start = self.i
        d = self.data
        j = self.i
        while j < self.n and (0x30 <= d[j] <= 0x39 or d[j] in b"-+.[eE"):
            j += 1
        token = d[start:j]
        value = json.loads(token)
        self.i = j
        return RefNode("scalar", value, start, j)

    def _object(self) -> RefNode:
        start = self.i
        self.i += 1  # {
        members: list[tuple[str, tuple[int, int], RefNode]] = []
        self._ws()
        if self.i < self.n and self.data[self.i] == 0x7D:
            self.i += 1
            return RefNode("object", None, start, self.i, members=members)
        while True:
            self._ws()
            if self.data[self.i] != 0x22:
                raise ValueError(f"参照扫描：对象键必须是字符串 @{self.i}")
            ks, ke = self._string_span()
            key = json.loads(self.data[ks:ke])
            self.i = ke
            self._ws()
            if self.data[self.i] != 0x3A:
                raise ValueError(f"参照扫描：缺少冒号 @{self.i}")
            self.i += 1
            node = self._value()
            members.append((key, (ks, ke), node))
            self._ws()
            if self.i >= self.n:
                raise ValueError("参照扫描：对象未闭合")
            b = self.data[self.i]
            if b == 0x2C:
                self.i += 1
                continue
            if b == 0x7D:
                self.i += 1
                return RefNode("object", None, start, self.i, members=members)
            raise ValueError(f"参照扫描：对象成员后应为 , 或 }}，得到 0x{b:02x} @{self.i}")

    def _array(self) -> RefNode:
        start = self.i
        self.i += 1  # [
        items: list[RefNode] = []
        self._ws()
        if self.i < self.n and self.data[self.i] == 0x5D:
            self.i += 1
            return RefNode("array", None, start, self.i, items=items)
        while True:
            items.append(self._value())
            self._ws()
            if self.i >= self.n:
                raise ValueError("参照扫描：数组未闭合")
            b = self.data[self.i]
            if b == 0x2C:
                self.i += 1
                continue
            if b == 0x5D:
                self.i += 1
                return RefNode("array", None, start, self.i, items=items)
            raise ValueError(f"参照扫描：数组元素后应为 , 或 ]，得到 0x{b:02x} @{self.i}")


def node_to_value(node: RefNode) -> Any:
    if node.kind == "scalar":
        return node.value
    if node.kind == "array":
        return [node_to_value(it) for it in node.items]
    return {k: node_to_value(v) for k, _ks, v in node.members}


def _member(node: RefNode, key: str) -> RefNode | None:
    for k, _span, v in node.members:
        if k == key:
            return v
    return None


def _id(members: dict[str, Any], keys: tuple[str, ...], what: str) -> str:
    v = pick(members, keys)
    if v is None:
        raise ValueError(f"参照：缺少 {what}")
    return str(v)


@dataclass
class Reference:
    data_len: int
    root_span: tuple[int, int]
    components: list[dict[str, Any]] = field(default_factory=list)
    floors: list[dict[str, Any]] = field(default_factory=list)
    towers: list[dict[str, Any]] = field(default_factory=list)
    stdlib_document: Any = None

    def component_index(self) -> dict[tuple[str, str, str], dict[str, Any]]:
        return {(c["towerId"], c["floorId"], c["componentId"]): c for c in self.components}


def build_reference(data: bytes, *, cross_check: bool = True) -> Reference:
    """解析完整文件并构造参照；默认与标准库 ``json.loads`` 整树交叉校验。"""
    scanner = SpanScanner(data)
    root = scanner.parse()
    if root.kind != "object":
        raise ValueError("根必须是对象（含 towers）")

    stdlib_doc = json.loads(data)  # 直接接受 UTF-8 字节
    if cross_check and node_to_value(root) != stdlib_doc:
        raise AssertionError("独立扫描器结果与 json.loads 不一致")

    ref = Reference(data_len=len(data), root_span=(root.start, root.end),
                    stdlib_document=stdlib_doc)

    towers_node = _member(root, "towers")
    if towers_node is None or towers_node.kind != "array":
        raise ValueError("根对象缺少 towers 数组")

    for tower_node in towers_node.items:
        if tower_node.kind != "object":
            raise ValueError("towers 元素必须是对象")
        tval = node_to_value(tower_node)
        tid = _id(tval, TOWER_ID_KEYS, "towerId")
        tname = pick(tval, TOWER_NAME_KEYS)
        trev = pick(tval, TOWER_REV_KEYS)
        floors_node = _member(tower_node, "floors")
        if floors_node is None or floors_node.kind != "array":
            raise ValueError(f"塔 {tid} 缺少 floors 数组")

        ref.towers.append({
            "towerId": tid,
            "towerName": tname,
            "revision": trev,
            "start": tower_node.start,
            "end": tower_node.end,
            "floorsArrayStart": floors_node.start,
            "floorsArrayEnd": floors_node.end,
            "floorCount": len(floors_node.items),
        })

        for floor_node in floors_node.items:
            fval = node_to_value(floor_node)
            fid = _id(fval, FLOOR_ID_KEYS, "floorId")
            fname = pick(fval, FLOOR_NAME_KEYS)
            frev = pick(fval, FLOOR_REV_KEYS)
            if frev is None:
                raise ValueError(f"层 {tid}/{fid} 缺少 revision")
            date = pick(fval, FLOOR_DATE_KEYS)
            comps_node = _member(floor_node, "components")
            if comps_node is None or comps_node.kind != "array":
                raise ValueError(f"层 {tid}/{fid} 缺少 components 数组")

            keys: list[str] = []
            for comp_node in comps_node.items:
                cval = node_to_value(comp_node)
                cid = _id(cval, COMPONENT_ID_KEYS, "componentId")
                keys.append(cid)
                ref.components.append({
                    "towerId": tid,
                    "towerName": tname,
                    "floorId": fid,
                    "floorName": fname,
                    "floorRevision": frev if isinstance(frev, int) else int(str(frev)),
                    "componentId": cid,
                    "fields": cval,
                    "start": comp_node.start,
                    "end": comp_node.end,
                })

            ref.floors.append({
                "towerId": tid,
                "towerName": tname,
                "floorId": fid,
                "floorName": fname,
                "revision": frev if isinstance(frev, int) else int(str(frev)),
                "date": date,
                "start": floor_node.start,
                "end": floor_node.end,
                "componentsArrayStart": comps_node.start,
                "componentsArrayEnd": comps_node.end,
                "componentCount": len(comps_node.items),
                "componentKeys": keys,
            })

    return ref


def reference_to_jsonable(ref: Reference) -> dict[str, Any]:
    return {
        "format": FORMAT,
        "dataLen": ref.data_len,
        "rootSpan": list(ref.root_span),
        "towers": ref.towers,
        "floors": ref.floors,
        "components": ref.components,
    }


def reference_from_jsonable(obj: dict[str, Any]) -> Reference:
    ref = Reference(data_len=obj["dataLen"], root_span=tuple(obj["rootSpan"]))
    ref.towers = obj["towers"]
    ref.floors = obj["floors"]
    ref.components = obj["components"]
    return ref
