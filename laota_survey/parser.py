"""字节级增量 JSON 流式解析器（老塔普查专用词法/结构内核）。

设计要点
--------
* 输入是 UTF-8 字节；``feed(data)`` 接受任意长度分块，``feed_byte(b)`` 等价于
  喂入 1 B 块。所有跨块状态（字符串内容、转义、``\\uXXXX`` 代理对、数字/字面量
  累加、容器栈）都保存在解析器对象上，因此在任意字节切点（包括多字节字符中间、
  转义中间、容器中间）暂停/续喂都与一次性解析完全一致。
* 偏移一律是相对逻辑文件的全局字节偏移：内部维护本地消费计数，事件偏移加上
  ``offset_base``。恢复时对某个边界单元（塔/层/构件）做带基址的重读，得到的
  边界与完整文件解析相同。
* 解析器只负责 JSON 结构与按嵌套路径推断领域角色，不使用数组下标作为身份；
  领域身份在构件/层/塔闭合时由复合键解析（见 model.py）。
"""

from __future__ import annotations

import re
from typing import Any, Protocol

from .model import (
    ComponentEvent,
    FloorClosed,
    TowerClosed,
    JSONSyntaxError,
    TruncatedJSONError,
    SchemaError,
    pick,
    as_str,
    as_revision,
    TOWER_ID_KEYS,
    TOWER_NAME_KEYS,
    TOWER_REV_KEYS,
    FLOOR_ID_KEYS,
    FLOOR_NAME_KEYS,
    FLOOR_REV_KEYS,
    FLOOR_DATE_KEYS,
    COMPONENT_ID_KEYS,
)

# 容器/节点角色
ROOT = "root"
ROOT_ARR = "root_arr"
TOWERS_ARR = "towers_arr"
TOWER = "tower"
FLOORS_ARR = "floors_arr"
FLOOR = "floor"
COMPONENTS_ARR = "components_arr"
COMPONENT = "component"
GENERIC_OBJ = "generic_obj"
GENERIC_ARR = "generic_arr"

# 数组元素角色映射：领域集合数组的元素是有身份的领域对象；其余数组是普通值数组。
ELEMENT_ROLE = {
    TOWERS_ARR: TOWER,
    FLOORS_ARR: FLOOR,
    COMPONENTS_ARR: COMPONENT,
    GENERIC_ARR: GENERIC_OBJ,
    ROOT_ARR: GENERIC_OBJ,
}

# 以“边界单元”方式重读时，顶层对象强制采用的角色。
UNIT_ROLES = {TOWER, FLOOR, COMPONENT}

_WS_BYTES = frozenset((0x20, 0x09, 0x0A, 0x0D))
_HEX_DIGITS = frozenset(b"0123456789abcdefABCDEF")


def _is_number_byte(b: int) -> bool:
    return 0x30 <= b <= 0x39 or b in (0x2D, 0x2B, 0x2E, 0x65, 0x45)


class EventListener(Protocol):
    def on_component(self, event: ComponentEvent) -> None: ...
    def on_floor(self, event: FloorClosed) -> None: ...
    def on_tower(self, event: TowerClosed) -> None: ...
    def on_root(self, start: int, end: int) -> None: ...


class _Frame:
    __slots__ = ("kind", "role", "start", "state", "key", "key_span",
                 "members", "spans", "items")

    def __init__(self, kind: str, role: str, start: int):
        self.kind = kind                 # 'obj' | 'arr'
        self.role = role                  # 上述角色常量
        self.start = start               # 开括号的本地偏移
        self.state = "expect_key" if kind == "obj" else "expect_value"
        self.key: str | None = None
        self.key_span: tuple[int, int] | None = None
        self.members: dict[str, Any] = {}
        self.spans: dict[str, tuple[int, int]] = {}
        # 只有普通数组才累积元素；领域集合数组是事件槽，不保留全部元素（流式内存）。
        self.items: list[Any] | None = [] if role in (GENERIC_ARR, ROOT_ARR) else None


class StreamingJSONParser:
    """单文档增量 JSON 解析器。

    参数
    ----
    listener: 接收领域闭合事件；可为 None（仅做语法解析）。
    offset_base: 本次喂入字节在完整逻辑文件中的起始全局偏移。
    unit: ``ROOT`` 解析完整根文档；或 ``TOWER``/``FLOOR``/``COMPONENT`` 表示
        只喂入一个边界单元对象（用于按边界恢复重读）。
    inherited: unit 为 FLOOR/COMPONENT 时，从已结束会话上下文继承的上级身份。
    """

    def __init__(self, listener: EventListener | None = None, *,
                 offset_base: int = 0, unit: str = ROOT,
                 inherited: dict[str, Any] | None = None):
        self.listener = listener
        self.offset_base = offset_base
        self.unit = unit
        self.inherited = inherited or {}

        self.local_pos = 0
        self.stack: list[_Frame] = []
        self.complete = False
        self.top_value: Any = None

        # 词法扫描状态
        self.scan = "ws"          # 'ws' | 'string' | 'number' | 'literal'
        self.string_buf = bytearray()
        self.string_start = 0
        self.string_escape = False
        self.u_remaining = 0
        self.u_buf = bytearray()
        self.high_surrogate: int | None = None
        self.number_buf = bytearray()
        self.number_start = 0
        self.literal_buf = bytearray()
        self.literal_key = ""

    # ------------------------------------------------------------------ 公共 API
    def feed(self, data: bytes | bytearray | memoryview) -> None:
        if data is None or len(data) == 0:
            return
        for b in data:
            self._step(int(b))

    def feed_byte(self, b: int) -> None:
        """喂入恰好 1 个字节（1 B 分块读法的热路径）。"""
        self._step(b)

    def finish(self) -> None:
        """声明输入结束；若文档不完整则抛出 TruncatedJSONError。"""
        if self.scan == "string":
            raise TruncatedJSONError("字符串未闭合（可能断在多字节字符或转义中）",
                                     self._global(self.local_pos))
        if self.scan == "number":
            raise TruncatedJSONError("数字 token 不完整", self._global(self.number_start))
        if self.scan == "literal":
            raise TruncatedJSONError(f"字面量 {self.literal_key!r} 不完整",
                                     self._global(self.literal_start))
        if self.stack:
            deepest = self.stack[-1]
            raise TruncatedJSONError(
                f"容器 {deepest.kind}({deepest.role}) 未闭合，栈深 {len(self.stack)}",
                self._global(deepest.start))
        if not self.complete:
            raise TruncatedJSONError("空输入或未得到完整 JSON 文档", self._global(self.local_pos))

    # ------------------------------------------------------------------ 偏移
    def _global(self, local_off: int) -> int:
        return self.offset_base + local_off

    # ------------------------------------------------------------------ 字节主循环
    def _step(self, b: int) -> None:
        off = self.local_pos
        self.local_pos += 1

        if self.scan == "string":
            self._step_string(b, off)
            return
        if self.scan == "number":
            self._step_number(b, off)
            return
        if self.scan == "literal":
            self._step_literal(b, off)
            return

        # scan == 'ws'：统一走标点/词法起始分发（含根文档结束后的多余内容检查）
        self._ws_dispatch(b, off)

    # ------------------------------------------------------------------ 字符串
    def _start_string(self, off: int) -> None:
        self.scan = "string"
        self.string_buf = bytearray()
        self.string_start = off
        self.string_escape = False
        self.u_remaining = 0
        self.u_buf = bytearray()
        self.high_surrogate = None

    def _step_string(self, b: int, off: int) -> None:
        buf = self.string_buf

        if self.u_remaining > 0:
            if b not in _HEX_DIGITS:
                raise JSONSyntaxError("\\u 转义后需要 4 个十六进制数字", self._global(off))
            self.u_buf.append(b)
            self.u_remaining -= 1
            if self.u_remaining == 0:
                code_unit = int(bytes(self.u_buf).decode("ascii"), 16)
                self._consume_code_unit(code_unit)
                self.u_buf = bytearray()
            return

        if self.string_escape:
            self.string_escape = False
            if b == 0x75:  # u
                self.u_remaining = 4
                self.u_buf = bytearray()
                return
            simple = {
                0x22: 0x22,   # \"
                0x5C: 0x5C,   # \\
                0x2F: 0x2F,   # \/
                0x62: 0x08,   # \b
                0x66: 0x0C,   # \f
                0x6E: 0x0A,   # \n
                0x72: 0x0D,   # \r
                0x74: 0x09,   # \t
            }
            if b in simple:
                buf.append(simple[b])
            else:
                raise JSONSyntaxError(f"非法转义序列 \\x{b:02x}", self._global(off))
            return

        if b == 0x5C:  # backslash
            self.string_escape = True
            return
        if b == 0x22:  # closing quote
            if self.high_surrogate is not None:
                # 孤高代理（宽松兼容；标准试样不会出现）
                buf.extend(chr(self.high_surrogate).encode("utf-8", errors="surrogatepass"))
                self.high_surrogate = None
            try:
                value = bytes(buf).decode("utf-8", errors="surrogatepass")
            except UnicodeDecodeError as exc:
                raise JSONSyntaxError(f"字符串不是合法 UTF-8: {exc}",
                                      self._global(self.string_start)) from exc
            start = self._global(self.string_start)
            end = self._global(off + 1)
            self.scan = "ws"
            self._on_string_token(value, start, end)
            return
        if b < 0x20:
            raise JSONSyntaxError("字符串内出现未转义控制字符", self._global(off))
        buf.append(b)

    def _consume_code_unit(self, cu: int) -> None:
        buf = self.string_buf
        if 0xD800 <= cu <= 0xDBFF:
            # 高代理；等待紧随的低代理 \uXXXX
            self.high_surrogate = cu
        elif 0xDC00 <= cu <= 0xDFFF:
            hi = self.high_surrogate
            if hi is None:
                buf.extend(chr(cu).encode("utf-8", errors="surrogatepass"))
            else:
                cp = 0x10000 + ((hi - 0xD800) << 10) + (cu - 0xDC00)
                buf.extend(chr(cp).encode("utf-8"))
            self.high_surrogate = None
        else:
            if self.high_surrogate is not None:
                buf.extend(chr(self.high_surrogate).encode("utf-8", errors="surrogatepass"))
                self.high_surrogate = None
            buf.extend(chr(cu).encode("utf-8"))

    def _on_string_token(self, value: str, start: int, end: int) -> None:
        frame = self.stack[-1] if self.stack else None
        if frame is not None and frame.kind == "obj" and frame.state == "expect_key":
            frame.key = value
            frame.key_span = (start, end)
            frame.state = "expect_colon"
            return
        self._route_value(value, start, end)

    # ------------------------------------------------------------------ 数字
    def _start_number(self, b: int, off: int) -> None:
        self.scan = "number"
        self.number_buf = bytearray((b,))
        self.number_start = off

    def _step_number(self, b: int, off: int) -> None:
        if _is_number_byte(b):
            self.number_buf.append(b)
            return
        text = bytes(self.number_buf).decode("ascii")
        value = self._parse_number(text, self._global(self.number_start))
        start = self._global(self.number_start)
        end = self._global(off)  # 终止符不在数字内
        self.scan = "ws"
        self._route_value(value, start, end)
        self._ws_dispatch(b, off)  # 重新处理终止符（空白/逗号/括号）

    @staticmethod
    def _parse_number(text: str, offset: int) -> Any:
        # 严格 JSON number 文法
        if not re.fullmatch(r"-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?", text):
            raise JSONSyntaxError(f"非法 JSON 数字 {text!r}", offset)
        if any(c in text for c in ".eE"):
            return float(text)
        return int(text)

    # ------------------------------------------------------------------ 字面量
    def _start_literal(self, b: int, off: int) -> None:
        self.scan = "literal"
        self.literal_buf = bytearray((b,))
        self.literal_start = off
        self.literal_key = {0x74: "true", 0x66: "false", 0x6E: "null"}[b]

    def _step_literal(self, b: int, off: int) -> None:
        if 0x61 <= b <= 0x7A:  # 小写字母
            self.literal_buf.append(b)
            return
        word = bytes(self.literal_buf).decode("ascii")
        if word != self.literal_key:
            raise JSONSyntaxError(f"非法字面量 {word!r}，期望 {self.literal_key}",
                                  self._global(self.literal_start))
        value = {"true": True, "false": False, "null": None}[word]
        start = self._global(self.literal_start)
        end = self._global(off)
        self.scan = "ws"
        self._route_value(value, start, end)
        self._ws_dispatch(b, off)

    # ------------------------------------------------------------------ 容器标点
    def _ws_dispatch(self, b: int, off: int) -> None:
        if self.complete and b not in _WS_BYTES:
            raise JSONSyntaxError("根文档结束后存在多余内容", self._global(off))
        if b in _WS_BYTES:
            return
        if b == 0x22:
            self._start_string(off)
        elif b == 0x7B:
            self._open_object(off)
        elif b == 0x5B:
            self._open_array(off)
        elif b == 0x7D:
            self._close_object(off)
        elif b == 0x5D:
            self._close_array(off)
        elif b == 0x3A:
            self._colon(off)
        elif b == 0x2C:
            self._comma(off)
        elif 0x30 <= b <= 0x39 or b == 0x2D:
            self._start_number(b, off)
        elif b in (0x74, 0x66, 0x6E):
            self._start_literal(b, off)
        else:
            raise JSONSyntaxError(f"意外字节 0x{b:02x}", self._global(off))

    def _colon(self, off: int) -> None:
        frame = self.stack[-1] if self.stack else None
        if frame is None or frame.kind != "obj" or frame.state != "expect_colon":
            raise JSONSyntaxError("冒号位置非法", self._global(off))
        frame.state = "expect_value"

    def _comma(self, off: int) -> None:
        frame = self.stack[-1] if self.stack else None
        if frame is None:
            raise JSONSyntaxError("逗号位置非法", self._global(off))
        if frame.kind == "obj":
            if frame.state != "after_value":
                raise JSONSyntaxError("对象成员之间的逗号位置非法", self._global(off))
            frame.state = "expect_key"
            frame.key = None
        else:
            if frame.state != "after_value":
                raise JSONSyntaxError("数组元素之间的逗号位置非法", self._global(off))
            frame.state = "expect_value"

    def _open_object(self, off: int) -> None:
        parent = self.stack[-1] if self.stack else None
        if parent is None:
            role = self.unit if self.unit in UNIT_ROLES else ROOT
        elif parent.kind == "arr":
            if parent.state != "expect_value":
                raise JSONSyntaxError("数组中对象值位置非法", self._global(off))
            role = ELEMENT_ROLE.get(parent.role, GENERIC_OBJ)
        else:
            if parent.state != "expect_value":
                raise JSONSyntaxError("对象成员值位置非法", self._global(off))
            role = GENERIC_OBJ
        self.stack.append(_Frame("obj", role, off))

    def _open_array(self, off: int) -> None:
        parent = self.stack[-1] if self.stack else None
        if parent is None:
            role = ROOT_ARR
        elif parent.kind == "arr":
            if parent.state != "expect_value":
                raise JSONSyntaxError("嵌套数组位置非法", self._global(off))
            role = GENERIC_ARR
        else:
            if parent.state != "expect_value":
                raise JSONSyntaxError("对象成员值位置非法", self._global(off))
            if parent.role == ROOT and parent.key == "towers":
                role = TOWERS_ARR
            elif parent.role == TOWER and parent.key == "floors":
                role = FLOORS_ARR
            elif parent.role == FLOOR and parent.key == "components":
                role = COMPONENTS_ARR
            else:
                role = GENERIC_ARR
        self.stack.append(_Frame("arr", role, off))

    def _close_object(self, off: int) -> None:
        if not self.stack or self.stack[-1].kind != "obj":
            raise JSONSyntaxError("出现不匹配的 '}'", self._global(off))
        frame = self.stack.pop()
        start = self._global(frame.start)
        end = self._global(off + 1)
        value = dict(frame.members)
        self._fire_object(frame, start, end)
        self._route_container_close(frame, value, start, end)

    def _close_array(self, off: int) -> None:
        if not self.stack or self.stack[-1].kind != "arr":
            raise JSONSyntaxError("出现不匹配的 ']'", self._global(off))
        frame = self.stack.pop()
        start = self._global(frame.start)
        end = self._global(off + 1)
        value = list(frame.items) if frame.items is not None else None
        self._route_container_close(frame, value, start, end)

    def _route_value(self, value: Any, start: int, end: int) -> None:
        frame = self.stack[-1] if self.stack else None
        if frame is None:
            self.top_value = value
            return
        if frame.kind == "obj":
            if frame.state != "expect_value" or frame.key is None:
                raise JSONSyntaxError("对象值缺少键或位置非法", end)
            frame.members[frame.key] = value
            frame.spans[frame.key] = (start, end)
            frame.state = "after_value"
        else:
            if frame.state != "expect_value":
                raise JSONSyntaxError("数组值位置非法", end)
            if frame.items is not None:
                frame.items.append(value)
            frame.state = "after_value"

    def _route_container_close(self, frame: _Frame, value: Any,
                                start: int, end: int) -> None:
        if not self.stack:
            self.top_value = value
            self.complete = True
            if frame.role == ROOT and self.listener is not None:
                self.listener.on_root(start, end)
            return
        parent = self.stack[-1]
        if parent.kind == "obj":
            if parent.state != "expect_value" or parent.key is None:
                raise JSONSyntaxError("容器值缺少键或位置非法", end)
            parent.members[parent.key] = value
            parent.spans[parent.key] = (start, end)
            parent.state = "after_value"
        else:
            if parent.state != "expect_value":
                raise JSONSyntaxError("数组容器值位置非法", end)
            if parent.items is not None and value is not None:
                parent.items.append(value)
            parent.state = "after_value"

    # ------------------------------------------------------------------ 领域事件
    def _nearest_frame(self, role: str) -> _Frame | None:
        for f in reversed(self.stack):
            if f.role == role:
                return f
        return None

    def _fire_object(self, frame: _Frame, start: int, end: int) -> None:
        if self.listener is None:
            return
        if frame.role == COMPONENT:
            self._fire_component(frame, start, end)
        elif frame.role == FLOOR:
            self._fire_floor(frame, start, end)
        elif frame.role == TOWER:
            self._fire_tower(frame, start, end)

    def _identity_from_ancestors(self, child_role: str) -> tuple[str | None, str | None,
                                                                   int | None, str | None]:
        """返回 (tower_id, tower_name, floor_id, floor_name) 中需要的上下文。"""
        tower_frame = self._nearest_frame(TOWER)
        floor_frame = self._nearest_frame(FLOOR)
        inh = self.inherited
        tower_id = tower_name = floor_id = floor_name = None
        if tower_frame is not None:
            tower_id = as_str(pick(tower_frame.members, TOWER_ID_KEYS), "towerId")
            tower_name = pick(tower_frame.members, TOWER_NAME_KEYS)
            tower_name = as_str(tower_name, "towerName") if tower_name is not None else None
        else:
            tower_id = inh.get("tower_id")
            tower_name = inh.get("tower_name")
        if floor_frame is not None:
            floor_id = as_str(pick(floor_frame.members, FLOOR_ID_KEYS), "floorId")
            fn = pick(floor_frame.members, FLOOR_NAME_KEYS)
            floor_name = as_str(fn, "floorName") if fn is not None else None
        else:
            floor_id = inh.get("floor_id")
            floor_name = inh.get("floor_name")
        return tower_id, tower_name, floor_id, floor_name

    def _fire_component(self, frame: _Frame, start: int, end: int) -> None:
        members = frame.members
        cid_raw = pick(members, COMPONENT_ID_KEYS)
        if cid_raw is None:
            raise SchemaError(f"构件缺少合法 componentId/窗框编号（字节 [{start},{end})）")
        component_id = as_str(cid_raw, "componentId")

        tower_id, tower_name, floor_id, floor_name = self._identity_from_ancestors(COMPONENT)
        if not tower_id:
            raise SchemaError(f"构件 {component_id} 缺少所属塔身份（嵌套路径或恢复上下文缺失）")
        if not floor_id:
            raise SchemaError(f"构件 {component_id} 缺少所属层身份（嵌套路径或恢复上下文缺失）")

        floor_rev_raw = None
        floor_frame = self._nearest_frame(FLOOR)
        if floor_frame is not None:
            floor_rev_raw = pick(floor_frame.members, FLOOR_REV_KEYS)
        else:
            floor_rev_raw = self.inherited.get("floor_revision")
        if floor_rev_raw is None:
            raise SchemaError(f"构件 {component_id} 所属层缺少 revision 修订号")
        floor_revision = as_revision(floor_rev_raw, "floor.revision")

        event = ComponentEvent(
            tower_id=tower_id,
            tower_name=tower_name,
            floor_id=floor_id,
            floor_name=floor_name,
            floor_revision=floor_revision,
            component_id=component_id,
            fields=dict(members),
            start=start,
            end=end,
        )
        self.listener.on_component(event)  # type: ignore[union-attr]

    def _fire_floor(self, frame: _Frame, start: int, end: int) -> None:
        members = frame.members
        fid_raw = pick(members, FLOOR_ID_KEYS)
        if fid_raw is None:
            raise SchemaError(f"层对象缺少 floorId（字节 [{start},{end})）")
        floor_id = as_str(fid_raw, "floorId")
        fn = pick(members, FLOOR_NAME_KEYS)
        floor_name = as_str(fn, "floorName") if fn is not None else None
        rev_raw = pick(members, FLOOR_REV_KEYS)
        if rev_raw is None:
            raise SchemaError(f"层 {floor_id} 缺少 revision 修订号")
        revision = as_revision(rev_raw, "floor.revision")
        date_raw = pick(members, FLOOR_DATE_KEYS)
        date = as_str(date_raw, "floor.date") if date_raw is not None else None

        tower_frame = self._nearest_frame(TOWER)
        if tower_frame is not None:
            tid = as_str(pick(tower_frame.members, TOWER_ID_KEYS), "towerId")
            tn = pick(tower_frame.members, TOWER_NAME_KEYS)
            tower_name = as_str(tn, "towerName") if tn is not None else None
        else:
            tid = self.inherited.get("tower_id")
            tower_name = self.inherited.get("tower_name")
        if not tid:
            raise SchemaError(f"层 {floor_id} 缺少所属塔身份")

        cs = frame.spans.get("components")
        event = FloorClosed(
            tower_id=tid,
            tower_name=tower_name,
            floor_id=floor_id,
            floor_name=floor_name,
            revision=revision,
            date=date,
            start=start,
            end=end,
            components_array_start=cs[0] if cs else None,
            components_array_end=cs[1] if cs else None,
        )
        self.listener.on_floor(event)  # type: ignore[union-attr]

    def _fire_tower(self, frame: _Frame, start: int, end: int) -> None:
        members = frame.members
        tid_raw = pick(members, TOWER_ID_KEYS)
        if tid_raw is None:
            raise SchemaError(f"塔对象缺少 towerId（字节 [{start},{end})）")
        tower_id = as_str(tid_raw, "towerId")
        tn = pick(members, TOWER_NAME_KEYS)
        tower_name = as_str(tn, "towerName") if tn is not None else None
        rev_raw = pick(members, TOWER_REV_KEYS)
        revision = as_revision(rev_raw, "tower.revision") if rev_raw is not None else None
        fs = frame.spans.get("floors")
        event = TowerClosed(
            tower_id=tower_id,
            tower_name=tower_name,
            revision=revision,
            start=start,
            end=end,
            floors_array_start=fs[0] if fs else None,
            floors_array_end=fs[1] if fs else None,
        )
        self.listener.on_tower(event)  # type: ignore[union-attr]


def parse_bytes(data: bytes, listener: EventListener | None = None, *,
                offset_base: int = 0, unit: str = ROOT,
                inherited: dict[str, Any] | None = None) -> StreamingJSONParser:
    """一次性喂入完整字节并 finish；主要供测试与边界单元解析使用。"""
    parser = StreamingJSONParser(listener, offset_base=offset_base, unit=unit,
                                 inherited=inherited)
    parser.feed(data)
    parser.finish()
    return parser
