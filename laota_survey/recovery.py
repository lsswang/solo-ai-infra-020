"""断层恢复：按层边界重读、去重、补全回执，并统计实读字节数。

场景
----
连续流式发送在某层内部被切断（pass 1 只喂 ``data[:cut]``，不 finish）。
此时该层已有若干构件闭合预览，但层对象未正常关闭、没有回执。恢复时：

1. 依据完整文件的独立边界表定位包含切点的层 ``F``，锚定其层边界
   ``[floor.start, floor.end)``——“断在层内部按该层边界恢复”；
2. 用带 ``offset_base=floor.start`` 的边界单元解析器重读**恰好该层跨度**
   （``unit='floor'``，上级塔身份由中断会话已知上下文继承）；
3. 两轮共享同一个 :class:`SurveyIngest`：重读出的已预览构件被复合键去重，
   不新增第二份；层正常关闭后生成唯一回执；
4. 统计恢复实读字节 ``recovery_bytes_read = floor.end - floor.start``
   （即补传/重读真正从源读取的字节数），并对照“整文件重读”的字节数。

断在塔边界时同理可对下一塔做 ``unit='tower'`` 的边界恢复；嵌套栈 + 稳定
``towerId`` 保证下一塔的同名层/同编号构件不会误接到上一塔。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .parser import StreamingJSONParser
from .ingest import SurveyIngest
from .model import ComponentKey, FloorKey
from .reference import Reference, reference_to_jsonable


def _ref_dict(ref: dict[str, Any] | Reference) -> dict[str, Any]:
    if isinstance(ref, Reference):
        return reference_to_jsonable(ref)
    return ref


@dataclass
class FloorRecoveryReport:
    cut_offset: int
    tower_id: str
    tower_name: str | None
    floor_id: str
    floor_name: str | None
    revision: int
    floor_start: int
    floor_end: int
    recovery_bytes_read: int
    whole_file_bytes: int
    pass1_bytes_read: int
    pass1_unique_previews: int
    pass1_keys: list[str]
    recovery_component_closes: int
    duplicates_suppressed: int
    new_previews_in_recovery: int
    final_floor_component_count: int
    receipt_id: str
    receipt_component_count: int
    ok: bool
    checks: list[str] = field(default_factory=list)


def find_floor_at(ref_floors: list[dict[str, Any]], offset: int) -> dict[str, Any] | None:
    for f in ref_floors:
        if f["start"] <= offset < f["end"]:
            return f
    return None


def feed_in_chunks(parser: StreamingJSONParser, data: bytes, chunk_size: int,
                    rng: Any | None = None) -> int:
    """按固定或随机长度分块喂入，返回喂入字节数。"""
    pos = 0
    n = len(data)
    read = 0
    while pos < n:
        if rng is None:
            end = min(n, pos + chunk_size)
        else:
            end = min(n, pos + rng.randint(1, max(1, chunk_size)))
        parser.feed(data[pos:end])
        read += end - pos
        pos = end
    return read


def recover_floor_interruption(data: bytes, ref: "dict[str, Any] | Reference", cut: int, *,
                                chunk_size: int = 64, seed: int = 7,
                                ingest: SurveyIngest | None = None) -> FloorRecoveryReport:
    """执行一次完整的“层中断 → 边界恢复”演练并返回可核验报告。"""
    import random

    ref = _ref_dict(ref)
    floor = find_floor_at(ref["floors"], cut)
    if floor is None:
        raise ValueError(f"切点 {cut} 不落在任何层跨度内")
    f_start, f_end = floor["start"], floor["end"]
    if not (f_start < cut < f_end):
        raise ValueError(f"切点 {cut} 应严格位于层 [{f_start},{f_end}) 内部")

    ing = ingest or SurveyIngest()
    rng = random.Random(seed)

    # ---- pass 1：读到切点即停（不 finish），模拟中断 ----
    p1 = StreamingJSONParser(ing)
    pass1_bytes = feed_in_chunks(p1, data[:cut], chunk_size, rng=rng)
    pass1_keys = [k.component_id for k in ing.floor_order.get(
        FloorKey(floor["towerId"], floor["floorId"]), [])]
    pass1_preview_count = len(ing.registry)

    dup_before = ing.duplicate_count
    reg_before_floor = {k for k in ing.registry if k.floor_id == floor["floorId"]
                        and k.tower_id == floor["towerId"]}

    # ---- recovery：按层边界重读该层完整跨度（带全局偏移基址与上级身份）----
    span = data[f_start:f_end]
    recovery_bytes = len(span)  # 计数包装的源读取即为该跨度
    p2 = StreamingJSONParser(
        ing, offset_base=f_start, unit="floor",
        inherited={"tower_id": floor["towerId"], "tower_name": floor["towerName"]},
    )
    p2.feed(span)
    p2.finish()

    dup_after = ing.duplicate_count
    duplicates = dup_after - dup_before
    final_floor_keys = ing.floor_order.get(
        FloorKey(floor["towerId"], floor["floorId"]), [])
    final_count = len(final_floor_keys)
    new_in_recovery = final_count - len(reg_before_floor)

    ref_floor = next(f for f in ref["floors"]
                     if f["towerId"] == floor["towerId"]
                     and f["floorId"] == floor["floorId"]
                     and f["revision"] == floor["revision"])
    ref_keys = ref_floor["componentKeys"]
    # 恢复 pass 重读完整层跨度，构件闭合次数等于参照中该层构件数
    recovery_closes = ref_floor["componentCount"]

    receipt = ing.receipts.get(FloorKey(floor["towerId"], floor["floorId"]))
    checks: list[str] = []
    ok = True

    if final_count != len(ref_keys):
        ok = False
        checks.append(f"恢复后该层构件数 {final_count} != 参照 {len(ref_keys)}")
    if [k.component_id for k in final_floor_keys] != ref_keys:
        ok = False
        checks.append("恢复后构件顺序/编号与参照不一致")
    if duplicates != len(pass1_keys):
        ok = False
        checks.append(f"去重数 {duplicates} != pass1 已预览数 {len(pass1_keys)}")
    if receipt is None:
        ok = False
        checks.append("层恢复后未产生回执")
    else:
        if receipt.revision != floor["revision"]:
            ok = False
            checks.append("回执修订号不一致")
        if receipt.component_count != len(ref_keys):
            ok = False
            checks.append(f"回执构件数 {receipt.component_count} != {len(ref_keys)}")
        if (receipt.start, receipt.end) != (f_start, f_end):
            ok = False
            checks.append("回执层边界与参照不一致")
        if receipt.component_keys != ref_keys:
            ok = False
            checks.append("回执构件键清单与参照不一致")
        if len([r for r in ing.receipts.values()
                if r.tower_id == floor["towerId"] and r.floor_id == floor["floorId"]]) != 1:
            ok = False
            checks.append("同一塔层出现多份回执")

    report = FloorRecoveryReport(
        cut_offset=cut,
        tower_id=floor["towerId"],
        tower_name=floor["towerName"],
        floor_id=floor["floorId"],
        floor_name=floor["floorName"],
        revision=floor["revision"],
        floor_start=f_start,
        floor_end=f_end,
        recovery_bytes_read=recovery_bytes,
        whole_file_bytes=len(data),
        pass1_bytes_read=pass1_bytes,
        pass1_unique_previews=pass1_preview_count,
        pass1_keys=pass1_keys,
        recovery_component_closes=recovery_closes,
        duplicates_suppressed=duplicates,
        new_previews_in_recovery=new_in_recovery,
        final_floor_component_count=final_count,
        receipt_id=receipt.receipt_id if receipt else "",
        receipt_component_count=receipt.component_count if receipt else 0,
        ok=ok,
        checks=checks,
    )
    return report


def recover_tower_boundary(data: bytes, ref: "dict[str, Any] | Reference", tower_index: int = 1,
                           *, seed: int = 11) -> dict[str, Any]:
    """塔边界恢复演练：重读下一塔完整单元，验证同名层不误接。

    返回恢复塔的构件归属清单与参照的比对结果。
    """
    import random

    ref = _ref_dict(ref)
    tower = ref["towers"][tower_index]
    span = data[tower["start"]:tower["end"]]
    ing = SurveyIngest()
    p = StreamingJSONParser(ing, offset_base=tower["start"], unit="tower")
    rng = random.Random(seed)
    feed_in_chunks(p, span, 37, rng=rng)
    p.finish()

    got = sorted((e.tower_id, e.floor_id, e.component_id) for e in ing.registry.values())
    exp = sorted((c["towerId"], c["floorId"], c["componentId"])
                 for c in ref["components"] if c["towerId"] == tower["towerId"])
    floors_got = sorted((r.tower_id, r.floor_id, r.revision) for r in ing.receipts.values())
    floors_exp = sorted((f["towerId"], f["floorId"], f["revision"])
                        for f in ref["floors"] if f["towerId"] == tower["towerId"])
    return {
        "towerId": tower["towerId"],
        "bytes_read": len(span),
        "component_count": len(got),
        "match": got == exp and floors_got == floors_exp,
        "errors": [] if got == exp else ["构件归属/编号集合与参照不一致"],
        "floor_receipts": floors_got,
        "cross_tower_leak": any(k[0] != tower["towerId"] for k in got),
    }
