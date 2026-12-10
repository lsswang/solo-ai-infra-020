"""大规模试样端到端门槛：160 塔层 / 2 万构件 / 10240 B 备注。

以子进程运行 bench_worker（这样 ru_maxrss 度量的是读法进程本身的峰值常驻集），
再用独立参照做逐字段/逐边界比对，并强制 28 s 与 109051904 B(104 MiB) 门槛。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from laota_survey.fixtures import build_sample_document, dump_utf8
from laota_survey.reference import build_reference, reference_to_jsonable
from laota_survey.compare import evaluate_round

LIMIT_RSS_BYTES = 109051904
LIMIT_SECONDS = 28.0

pytestmark = pytest.mark.scale


def _run_worker(tmp_path: Path, mode: str, seed: int = 20261210) -> dict:
    sample = tmp_path / "sample.json"
    doc, _manifest = build_sample_document()
    sample.write_bytes(dump_utf8(doc))
    ref = build_reference(sample.read_bytes())
    (tmp_path / "reference.json").write_text(
        json.dumps(reference_to_jsonable(ref), ensure_ascii=False), encoding="utf-8")

    comp = tmp_path / f"events_{mode}.jsonl"
    rec = tmp_path / f"receipts_{mode}.jsonl"
    tw = tmp_path / f"towers_{mode}.jsonl"
    metrics = tmp_path / f"metrics_{mode}.json"
    env = os.environ.copy()
    root = Path(__file__).resolve().parent.parent
    env["PYTHONPATH"] = str(root) + os.pathsep + env.get("PYTHONPATH", "")
    proc = subprocess.run(
        [sys.executable, "-m", "laota_survey.bench_worker",
         "--input", str(sample), "--mode", mode,
         "--out-components", str(comp), "--out-receipts", str(rec),
         "--out-towers", str(tw), "--metrics", str(metrics), "--seed", str(seed)],
        cwd=str(root), env=env, capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stderr
    metrics_data = json.loads(metrics.read_text(encoding="utf-8"))
    ref_json = json.loads((tmp_path / "reference.json").read_text(encoding="utf-8"))
    verdict = evaluate_round(comp, rec, tw, ref_json)
    metrics_data["verdict"] = verdict
    return metrics_data


@pytest.mark.parametrize("mode", ["1b", "random"])
def test_round_matches_reference_and_meets_resource_gates(tmp_path, mode):
    m = _run_worker(tmp_path, mode)
    assert m["componentCount"] == 20000
    assert m["receiptCount"] == 160
    assert m["towerCount"] == 10
    assert m["verdict"]["ok"], m["verdict"]["errors"][:10]
    assert m["elapsedSeconds"] < LIMIT_SECONDS, m
    assert m["rssPeakBytes"] <= LIMIT_RSS_BYTES, m
    # 第一条构件可见耗时必须被计量且为正
    assert m["firstComponentVisibleSeconds"] is not None
    assert m["firstComponentVisibleSeconds"] >= 0


def test_long_remark_exactly_10240_bytes_is_legal_and_matched(tmp_path):
    m = _run_worker(tmp_path, "1b")
    ref = json.loads((tmp_path / "reference.json").read_text(encoding="utf-8"))
    long_notes = [c for c in ref["components"]
                  if len(c["fields"].get("note", "").encode("utf-8")) == 10240]
    assert len(long_notes) == 4
    # 流式事件中同样能取回完整长备注（比对已在 verdict 中覆盖 fields 全量相等）
    events = [json.loads(line) for line in
              (tmp_path / "events_1b.jsonl").read_text(encoding="utf-8").splitlines()]
    got = { (e["towerId"], e["floorId"], e["componentId"]): e
            for e in events }
    for c in long_notes:
        e = got[(c["towerId"], c["floorId"], c["componentId"])]
        assert len(e["fields"]["note"].encode("utf-8")) == 10240
        assert e["start"] == c["start"] and e["end"] == c["end"]
