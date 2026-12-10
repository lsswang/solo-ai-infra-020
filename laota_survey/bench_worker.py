"""大规模读法轮次 worker（子进程运行，便于精确测量峰值常驻集）。

用法：
    python -m laota_survey.bench_worker --input work/sample.json \
        --mode 1b --out-components work/events_1b.jsonl \
        --out-receipts work/receipts_1b.jsonl --out-towers work/towers_1b.jsonl \
        --metrics work/metrics_1b.json [--seed 20261210] [--max-chunk 4096]

``--mode 1b`` 逐字节喂入（每块 1 B）；``--mode random`` 用固定种子的随机长度块。
指标含总耗时、第一条构件可见耗时、处理字节数与 ru_maxrss 峰值常驻字节。
"""

from __future__ import annotations

import argparse
import json
import resource
import sys
import threading
import time
from pathlib import Path

from .parser import StreamingJSONParser
from .ingest import StreamingRoundWriter


def _vm_status() -> dict[str, int]:
    """读取 /proc/self/status 的 VmRSS/VmHWM（单位 KiB）。

    门槛依据不用 getrusage(RUSAGE_SELF).ru_maxrss：经 fork 派生的子进程可能
    继承重父进程的 maxrss 高水位，与本读法进程的真实常驻集无关；VmHWM 是本
    进程 exec 之后自身的峰值常驻集。
    """
    out: dict[str, int] = {}
    try:
        for line in Path("/proc/self/status").read_text(encoding="ascii").splitlines():
            if line.startswith(("VmRSS:", "VmHWM:", "VmPeak:")):
                key, _, rest = line.partition(":")
                out[key] = int(rest.strip().split()[0])
    except OSError:
        pass
    return out


class RssSampler(threading.Thread):
    """运行期间每 2 ms 采样当前 VmRSS，记录观察到的最大常驻集（字节）。"""

    def __init__(self, interval: float = 0.002):
        super().__init__(daemon=True)
        self.interval = interval
        self.max_rss_kib = 0
        self._stop_event = threading.Event()

    def run(self) -> None:
        while not self._stop_event.is_set():
            rss = _vm_status().get("VmRSS", 0)
            if rss > self.max_rss_kib:
                self.max_rss_kib = rss
            self._stop_event.wait(self.interval)

    def stop(self) -> int:
        self._stop_event.set()
        self.join(timeout=2.0)
        return self.max_rss_kib * 1024


def peak_rss_bytes() -> int:
    vm = _vm_status()
    if "VmHWM" in vm:
        return vm["VmHWM"] * 1024
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * 1024


def run_round(input_path: str, mode: str, comp_out: str, receipt_out: str | None,
              tower_out: str | None, seed: int = 20261210,
              max_chunk: int = 4096) -> dict:
    t_wall0 = time.perf_counter()
    data = Path(input_path).read_bytes()
    read_seconds = time.perf_counter() - t_wall0

    t_feed0 = time.perf_counter()
    writer = StreamingRoundWriter(comp_out, receipt_out, tower_out, start_perf=t_feed0)
    parser = StreamingJSONParser(writer)  # type: ignore[arg-type]

    sampler = RssSampler()
    sampler.start()

    chunk_count = 0
    if mode == "1b":
        for b in data:
            parser.feed_byte(b)
            chunk_count += 1
    elif mode == "random":
        import random
        rng = random.Random(seed)
        pos = 0
        n = len(data)
        while pos < n:
            size = rng.randint(1, max_chunk)
            end = min(n, pos + size)
            parser.feed(data[pos:end])
            pos = end
            chunk_count += 1
    else:
        raise ValueError(f"未知 mode: {mode}")

    parser.finish()
    close_info = writer.close()
    observed_rss_bytes = sampler.stop()
    feed_seconds = time.perf_counter() - t_feed0
    elapsed = time.perf_counter() - t_wall0

    vm = _vm_status()
    hwm_bytes = vm.get("VmHWM", 0) * 1024
    rusage_bytes = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * 1024
    # 门槛口径：本进程自身的 VmHWM（不被 fork 继承的父进程高水位污染）；
    # 采样最大值作为“运行期间观察到的常驻集”佐证。
    rss_peak = max(hwm_bytes, observed_rss_bytes) if hwm_bytes else observed_rss_bytes

    metrics = {
        "mode": mode,
        "seed": seed,
        "maxChunk": max_chunk,
        "inputPath": str(input_path),
        "dataBytes": len(data),
        "chunkCount": chunk_count,
        "readSeconds": round(read_seconds, 6),
        "feedParseSeconds": round(feed_seconds, 6),
        "elapsedSeconds": round(elapsed, 6),
        "firstComponentVisibleSeconds": (
            round(close_info["first_component_elapsed"], 6)
            if close_info["first_component_elapsed"] is not None else None),
        "componentCount": close_info["component_count"],
        "receiptCount": close_info["receipt_count"],
        "towerCount": close_info["tower_count"],
        "rssPeakBytes": rss_peak,
        "rssPeakMiB": round(rss_peak / (1024 * 1024), 2),
        "observedRssPeakBytes": observed_rss_bytes,
        "vmHwmBytes": hwm_bytes,
        "rusageMaxrssBytes": rusage_bytes,
        "rssLimitBytes": 109051904,
        "python": sys.version.split()[0],
    }
    return metrics


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="老塔普查流式读法轮次")
    ap.add_argument("--input", required=True)
    ap.add_argument("--mode", choices=["1b", "random"], required=True)
    ap.add_argument("--out-components", required=True)
    ap.add_argument("--out-receipts")
    ap.add_argument("--out-towers")
    ap.add_argument("--metrics", required=True)
    ap.add_argument("--seed", type=int, default=20261210)
    ap.add_argument("--max-chunk", type=int, default=4096)
    args = ap.parse_args(argv)

    metrics = run_round(args.input, args.mode, args.out_components,
                        args.out_receipts, args.out_towers, args.seed, args.max_chunk)
    Path(args.metrics).write_text(json.dumps(metrics, ensure_ascii=False, indent=2),
                                  encoding="utf-8")
    print(json.dumps(metrics, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
