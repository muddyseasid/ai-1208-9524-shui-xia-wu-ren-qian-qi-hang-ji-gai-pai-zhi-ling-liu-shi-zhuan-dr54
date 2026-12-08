"""CLI entry point providing demo, bench, fuzz, and serve subcommands."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import random
import statistics
import sys
import tempfile
import time
import tracemalloc
from typing import Any, Sequence

from auv_mission_fsm.auv_chart_wal import NoDiveZonePolygon
from auv_mission_fsm.coordinator import MissionPipelineCoordinator, PipelineConfig
from auv_mission_fsm.http_api import create_http_server


def default_data_dir() -> Path:
    base = os.environ.get("DATA_DIR") or os.path.join(tempfile.gettempdir(), "auv_mission_fsm")
    return Path(base)


def _build_demo_stream() -> bytes:
    frames = [
        (
            '$AUV[seq=101 auv=HADAL-07 chart=chart-v1 mode=DIVE] '
            '<SONAR ping=12.4kHz floor="马里亚纳海沟北坡 11°21′N" temp=1.8C clarity=0.94> '
            '<WP lat=11°21.0′N lon=142°14.5′E depth=2,450.5 phase=DIVE heading=145.0 speed=1.6 '
            'site="挑战者深渊东脊🌊"> '
            '{corridor="西太安全航道", sensors={ctd=true, adcp=1200}, note="避让\\"北段光缆\\""} '
            '$END\n'
        ),
        (
            '$AUV[seq=102 auv=HADAL-07 chart=chart-v1] '
            '<WP lat=11.4500 lon=142.1400 depth=2,600.0 phase=CRUISE site="光缆禁潜区越界点"> '
            '{alert="expected_block"} $END\n'
        ),
        (
            '$AUV[seq=103 auv=HADAL-07 chart=chart-v1] '
            '<WP lat=11.3600 lon=142.2600 depth=5,800.0 phase=CRUISE site="超耐压极限点"> '
            '$END\n'
        ),
        (
            '$AUV[seq=104 auv=HADAL-07 chart=chart-v1] '
            '<SONAR ping=18.0kHz floor="东脊平缓沉积区" temp=1.5C clarity=0.97> '
            '<WP lat=11.3550 lon=142.2550 depth=3,120.25 phase=HOVER_SAMPLE heading=180.0 speed=0.5 '
            'site="热液采泥点A-1"> '
            '<WP lat=11.3620 lon=142.2620 depth=2,900.0 phase=CRUISE heading=210.0 speed=1.8 '
            'site="离底巡航点B-2"> '
            '{sample_core=true, tags=["沉积物","冷水珊瑚"]} $END\n'
        ),
    ]
    return b"\xef\xbb\xbf" + "".join(frames).encode("utf-8")


def run_demo(data_dir: Path) -> dict[str, Any]:
    data_dir.mkdir(parents=True, exist_ok=True)
    db_file = data_dir / f"demo_{os.getpid()}_{int(time.time() * 1000)}.sqlite"
    coord = MissionPipelineCoordinator(db_file)
    try:
        payload = _build_demo_stream()
        coord.open_mission_session("demo-s1", "HADAL-07")
        events: list[dict[str, Any]] = []
        step = 13
        for pos in range(0, len(payload), step):
            events.extend(coord.feed_chunk("demo-s1", payload[pos : pos + step]))
        events.extend(coord.finish_session("demo-s1"))

        coord.open_mission_session("demo-upgrade", "HADAL-08")
        partial_v1 = b'$AUV[seq=201 auv=HADAL-08 chart=chart-v1] <WP lat=11.33 lon=142.22 '
        coord.feed_chunk("demo-upgrade", partial_v1)
        upgrade_res = coord.publish_chart_and_isolate(
            version_id="chart-v2",
            description="新增东脊新铺光缆禁潜区 v2",
            max_allowed_depth_m=4000.0,
            zones=(
                NoDiveZonePolygon(
                    zone_id="CABLE-EAST-V2",
                    label="东脊新铺光缆禁潜带",
                    vertices=(
                        (11.3100, 142.2000),
                        (11.3100, 142.2400),
                        (11.3400, 142.2400),
                        (11.3400, 142.2000),
                    ),
                    min_depth_m=500.0,
                    max_depth_m=5000.0,
                ),
            ),
        )
        coord.rebind_session("demo-upgrade")
        post_v2 = (
            b'$AUV[seq=202 auv=HADAL-08 chart=chart-v2] '
            b'<WP lat=11.3800 lon=142.2800 depth=1,800.0 phase=DIVE site="V2-SAFE"> $END'
        )
        v2_events = coord.feed_chunk("demo-upgrade", post_v2) + coord.finish_session("demo-upgrade")

        eq_report = MissionPipelineCoordinator.verify_split_equivalence(
            payload, auv_id="HADAL-EQ-DEMO", seed=77
        )
        wm = coord.chart_repo.get_vehicle_watermark("HADAL-07")
        return {
            "ok": bool(eq_report["equivalent"] and wm is not None),
            "command": "demo",
            "db_path": str(db_file),
            "wal_mode": coord.chart_repo.wal_mode_status(),
            "committed_waypoints_hadal07": len(coord.chart_repo.list_committed_waypoints("HADAL-07")),
            "quarantined_events": len(coord.chart_repo.list_quarantine_events()),
            "watermark_hadal07": wm.to_dict() if wm else None,
            "chart_upgrade_isolated": len(upgrade_res["isolated_sessions"]),
            "post_rebind_events": len(v2_events),
            "split_equivalence": eq_report,
            "policy_counters": coord.helm_policy.counters().to_dict(),
        }
    finally:
        coord.close()


def run_bench(items: int, data_dir: Path) -> dict[str, Any]:
    data_dir.mkdir(parents=True, exist_ok=True)
    count = max(10, int(items))
    db_file = data_dir / f"bench_{os.getpid()}_{int(time.time() * 1000)}.sqlite"
    coord = MissionPipelineCoordinator(db_file)
    latencies_ms: list[float] = []
    total_bytes = 0
    mem_probe_items = min(count, 80)

    def _build_frame(seq: int) -> bytes:
        phase = "DIVE" if seq == 1 else ("CRUISE" if seq % 3 != 0 else "HOVER_SAMPLE")
        lat = 11.3200 + (seq % 40) * 0.0012
        lon = 142.2400 + (seq % 50) * 0.0015
        depth = 1200.0 + (seq % 120) * 18.5
        return (
            f'$AUV[seq={seq} auv=HADAL-BENCH chart=chart-v1] '
            f'<SONAR ping=14.2kHz floor="海盆测线-{seq}" temp=1.9C clarity=0.95> '
            f'<WP lat={lat:.4f} lon={lon:.4f} depth={depth:,.1f} phase={phase} '
            f'heading={(seq * 17) % 360}.0 speed=1.6 site="测点-{seq}"> '
            f'{{leg={seq}, ok=true}} $END\n'
        ).encode("utf-8")

    try:
        coord.open_mission_session("bench-s1", "HADAL-BENCH")
        t0 = time.perf_counter()
        for seq in range(1, count + 1):
            frame = _build_frame(seq)
            total_bytes += len(frame)
            f_start = time.perf_counter()
            half = len(frame) // 2
            coord.feed_chunk("bench-s1", frame[:half])
            coord.feed_chunk("bench-s1", frame[half:])
            latencies_ms.append((time.perf_counter() - f_start) * 1000.0)
        elapsed = max(1e-6, time.perf_counter() - t0)

        tracemalloc.start()
        try:
            for seq in range(count + 1, count + mem_probe_items + 1):
                frame = _build_frame(seq)
                half = len(frame) // 2
                coord.feed_chunk("bench-s1", frame[:half])
                coord.feed_chunk("bench-s1", frame[half:])
            _, peak_bytes = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()

        coord.finish_session("bench-s1")
        sorted_lat = sorted(latencies_ms)
        p95_idx = min(len(sorted_lat) - 1, int(len(sorted_lat) * 0.95))
        return {
            "ok": True,
            "command": "bench",
            "items": count,
            "total_bytes": total_bytes,
            "elapsed_sec": round(elapsed, 4),
            "frames_per_sec": round(count / elapsed, 1),
            "kb_per_sec": round((total_bytes / 1024.0) / elapsed, 1),
            "p50_latency_ms": round(statistics.median(sorted_lat), 4),
            "p95_latency_ms": round(sorted_lat[p95_idx], 4),
            "peak_memory_kib": round(peak_bytes / 1024.0, 2),
            "policy_counters": coord.helm_policy.counters().to_dict(),
        }
    finally:
        coord.close()


def _build_fuzz_stream(rng: random.Random, iteration: int) -> bytes:
    parts: list[bytes] = []
    if iteration % 2 == 0:
        parts.append(b"\xef\xbb\xbf")
    parts.append(
        (
            f'$AUV[seq={iteration * 10 + 1} auv=AUV-FZ-{iteration} chart=chart-v1] '
            f'<SONAR ping=15.0kHz floor="深渊东坡🌊-{iteration}" temp=1.7C clarity=0.92> '
            f'<WP lat=11°21.2′N lon=142°16.0′E depth=2,150.5 phase=DIVE site="初潜点-{iteration}🌊"> '
            f'{{meta={{idx={iteration}, tags=["a","b"]}}}} $END\n'
        ).encode("utf-8")
    )
    fault_kind = iteration % 5
    if fault_kind == 0:
        parts.append(b"\x80\xffgarbled_noise_" + f'$AUV[seq={iteration * 10 + 2}] <WP lat=11.3 lon=142.2 depth=1000> '.encode("utf-8"))
        parts.append(b"{{{{{{{{{{deep_overflow}}}}}}}}}} $END\n")
    elif fault_kind == 1:
        parts.append(
            f'$AUV[seq={iteration * 10 + 2} auv=AUV-FZ-{iteration} chart=chart-v1] '
            f'<WP lat=11.4500 lon=142.1400 depth=2400.0 phase=CRUISE site="光缆撞线"> $END\n'.encode("utf-8")
        )
    elif fault_kind == 2:
        parts.append(
            f'$AUV[seq={iteration * 10 + 2} auv=AUV-FZ-{iteration} chart=chart-v1] '
            f'<WP lat=11.3500 lon=142.2600 depth=2500.0 phase=HOVER_SAMPLE> '
            f'<WP lat=11.3520 lon=142.2620 depth=2700.0 phase=DIVE> $END\n'.encode("utf-8")
        )
    elif fault_kind == 3:
        parts.append(
            f'$AUV[seq={iteration * 10 + 2} auv=AUV-FZ-{iteration} chart=chart-v1] '
            f'<WP lat=11.3550 lon=142.2700 depth=5,900.0 phase=CRUISE site="超深"> $END\n'.encode("utf-8")
        )
    else:
        parts.append(
            f'$AUV[seq={iteration * 10 + 2} auv=AUV-FZ-{iteration} chart=chart-v1] '
            f'<WP lat=11.3550 lon=142.2700 depth=2,300.0 phase=CRUISE site="unclosed_quote\n'.encode("utf-8")
        )

    parts.append(
        (
            f'$AUV[seq={iteration * 10 + 3} auv=AUV-FZ-{iteration} chart=chart-v1] '
            f'<WP lat=11.3700 lon=142.2800 depth=2,350.0 phase=CRUISE site="恢复点-{iteration}"> '
            f'{{recovered=true}} $END\n'
        ).encode("utf-8")
    )
    if iteration % 3 == 0:
        parts.append(
            f'$AUV[seq={iteration * 10 + 4} auv=AUV-FZ-{iteration} chart=chart-v1] <WP lat=11.38 lon=142.29'.encode("utf-8")
        )
    return b"".join(parts)


def run_fuzz(seed: int, iterations: int, data_dir: Path) -> dict[str, Any]:
    rng = random.Random(seed)
    iters = max(5, int(iterations))
    all_eq = True
    total_committed = 0
    total_quarantined = 0
    for idx in range(iters):
        stream = _build_fuzz_stream(rng, idx)
        res = MissionPipelineCoordinator.verify_split_equivalence(
            stream,
            auv_id=f"AUV-FZ-{idx}",
            seed=seed + idx,
        )
        if not res["equivalent"]:
            all_eq = False
        total_committed += int(res["committed_waypoints"])
        total_quarantined += int(res["quarantined_events"])
    return {
        "ok": bool(all_eq and total_committed > 0 and total_quarantined > 0),
        "command": "fuzz",
        "seed": seed,
        "iterations": iters,
        "all_split_equivalent": all_eq,
        "total_committed_waypoints": total_committed,
        "total_quarantined_events": total_quarantined,
        "data_dir": str(data_dir),
    }


def run_serve(host: str, port: int, data_dir: Path) -> None:
    data_dir.mkdir(parents=True, exist_ok=True)
    db_file = data_dir / "auv_mission_fsm.sqlite"
    coord = MissionPipelineCoordinator(db_file)
    server = create_http_server(coord, host=host, port=port)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        coord.close()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="auv_mission_fsm",
        description="AUV acoustic trajectory reassignment stream parser and no-dive zone guard.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_demo = sub.add_parser("demo", help="Run end-to-end AUV mission stream demonstration")
    p_demo.add_argument("--data-dir", type=Path, default=None)

    p_bench = sub.add_parser("bench", help="Benchmark streaming throughput, latency, and peak memory")
    p_bench.add_argument("--items", type=int, default=600)
    p_bench.add_argument("--data-dir", type=Path, default=None)

    p_fuzz = sub.add_parser("fuzz", help="Run seeded arbitrary-split and adversarial fault verification")
    p_fuzz.add_argument("--seed", type=int, default=42)
    p_fuzz.add_argument("--iterations", type=int, default=40)
    p_fuzz.add_argument("--data-dir", type=Path, default=None)

    p_serve = sub.add_parser("serve", help="Start stdlib ThreadingHTTPServer API")
    p_serve.add_argument("--host", default="0.0.0.0")
    p_serve.add_argument("--port", type=int, default=8000)
    p_serve.add_argument("--data-dir", type=Path, default=None)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    data_dir = args.data_dir or default_data_dir()
    if args.command == "demo":
        result = run_demo(data_dir)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result["ok"] else 1
    if args.command == "bench":
        result = run_bench(args.items, data_dir)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result["ok"] else 1
    if args.command == "fuzz":
        result = run_fuzz(args.seed, args.iterations, data_dir)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result["ok"] else 1
    if args.command == "serve":
        run_serve(args.host, args.port, data_dir)
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
