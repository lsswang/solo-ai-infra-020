"""老塔普查：字节级增量 JSON 流式观测、边界恢复与检修操作台。"""

from .model import (
    ComponentEvent,
    FloorClosed,
    TowerClosed,
    Receipt,
    ComponentKey,
    FloorKey,
    TowerKey,
    JSONSyntaxError,
    TruncatedJSONError,
    SchemaError,
)
from .parser import StreamingJSONParser, parse_bytes
from .reference import build_reference
from .ingest import SurveyIngest, StreamingRoundWriter
from .console import MaintenanceConsole, MaintenanceRequest, WorkOrder
from .recovery import recover_floor_interruption, recover_tower_boundary

__all__ = [
    "ComponentEvent", "FloorClosed", "TowerClosed", "Receipt",
    "ComponentKey", "FloorKey", "TowerKey",
    "JSONSyntaxError", "TruncatedJSONError", "SchemaError",
    "StreamingJSONParser", "parse_bytes", "build_reference",
    "SurveyIngest", "StreamingRoundWriter",
    "MaintenanceConsole", "MaintenanceRequest", "WorkOrder",
    "recover_floor_interruption", "recover_tower_boundary",
]

__version__ = "1.0.0"
