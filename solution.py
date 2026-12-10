"""老塔普查顶层便捷入口（兼容 ``import solution`` / ``python3 solution.py``）。

完整说明见 ``SPEC.md``，一键核验见 ``scripts/run_checks.sh``。
"""

from __future__ import annotations

from laota_survey import (
    ComponentEvent,
    FloorClosed,
    TowerClosed,
    Receipt,
    ComponentKey,
    FloorKey,
    StreamingJSONParser,
    parse_bytes,
    build_reference,
    SurveyIngest,
    StreamingRoundWriter,
    MaintenanceConsole,
    MaintenanceRequest,
    WorkOrder,
    recover_floor_interruption,
    recover_tower_boundary,
)
from laota_survey.acceptance import main as run_acceptance
from laota_survey.fixtures import build_sample_document, dump_utf8

__all__ = [
    "ComponentEvent", "FloorClosed", "TowerClosed", "Receipt",
    "ComponentKey", "FloorKey", "StreamingJSONParser", "parse_bytes",
    "build_reference", "SurveyIngest", "StreamingRoundWriter",
    "MaintenanceConsole", "MaintenanceRequest", "WorkOrder",
    "recover_floor_interruption", "recover_tower_boundary",
    "build_sample_document", "dump_utf8", "run_acceptance",
]


def parse_file_streaming(path: str, *, mode: str = "1b", seed: int = 20261210) -> dict:
    """便捷函数：对完整文件做一次流式读法，返回台账摘要（身份去重/回执计数）。"""
    from pathlib import Path
    data = Path(path).read_bytes()
    ing = SurveyIngest()
    ing.start_clock()
    parser = StreamingJSONParser(ing)
    if mode == "1b":
        for b in data:
            parser.feed_byte(b)
    elif mode == "random":
        import random
        rng = random.Random(seed)
        pos = 0
        while pos < len(data):
            end = min(len(data), pos + rng.randint(1, 4096))
            parser.feed(data[pos:end])
            pos = end
    else:
        raise ValueError(f"未知 mode: {mode}")
    parser.finish()
    return ing.summary()


if __name__ == "__main__":
    raise SystemExit(run_acceptance())
