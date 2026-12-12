"""
Offline pipeline evaluation for IBVAP.

Runs the full AnalyticsEngine (YOLO + ByteTrack + rule detectors) over sample
videos and reports speed and behaviour metrics. It does NOT compute accuracy
(precision/recall): that needs labelled ground truth, which this repository
does not contain.

Usage (from the repository root):
    python -m scripts.evaluate_pipeline
    python -m scripts.evaluate_pipeline --videos samples/test_border_feed.mp4 --max-frames 200
    python -m scripts.evaluate_pipeline --output eval_results.json
"""
from __future__ import annotations

import argparse
import json
import statistics
import sys
import time
from collections import Counter
from pathlib import Path
from typing import Any

import cv2

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

VIDEO_EXTENSIONS = {".mp4", ".avi", ".mov", ".mkv"}
THREAT_ORDER = ["NORMAL", "LOW", "MEDIUM", "HIGH", "CRITICAL"]


def discover_videos(samples_dir: Path) -> list[Path]:
    """Return all video files in ``samples_dir`` (sorted)."""
    if not samples_dir.is_dir():
        return []
    return sorted(
        p for p in samples_dir.iterdir()
        if p.is_file() and p.suffix.lower() in VIDEO_EXTENSIONS
    )


def percentile(values: list[float], pct: float) -> float:
    """Nearest-rank percentile; 0.0 for an empty list."""
    if not values:
        return 0.0
    ordered = sorted(values)
    rank = max(0, min(len(ordered) - 1, int(round(pct / 100.0 * len(ordered))) - 1))
    return ordered[rank]


def evaluate_video(
    engine: Any,
    video_path: Path,
    max_frames: int,
    stride: int,
) -> dict[str, Any]:
    """Run ``engine`` over one video and aggregate metrics."""
    capture = cv2.VideoCapture(str(video_path))
    if not capture.isOpened():
        return {"video": video_path.name, "error": "could not open video"}

    width = int(capture.get(cv2.CAP_PROP_FRAME_WIDTH))
    height = int(capture.get(cv2.CAP_PROP_FRAME_HEIGHT))
    source_fps = capture.get(cv2.CAP_PROP_FPS) or 0.0

    latencies_ms: list[float] = []
    class_counts: Counter[str] = Counter()
    event_counts: Counter[str] = Counter()
    detections_per_frame: list[int] = []
    max_threat = "NORMAL"
    read_index = 0
    processed = 0

    while processed < max_frames:
        ok, frame = capture.read()
        if not ok:
            break
        read_index += 1
        if (read_index - 1) % stride != 0:
            continue

        started = time.perf_counter()
        result = engine.process_frame(frame)
        latencies_ms.append((time.perf_counter() - started) * 1000.0)
        processed += 1

        detections = result.get("detections", [])
        detections_per_frame.append(len(detections))
        for detection in detections:
            class_counts[str(detection.get("class_name", "unknown"))] += 1
        for event in result.get("events", []):
            event_counts[str(event.get("event_type", "unknown"))] += 1

        level = str(result.get("threat_level", "NORMAL")).upper()
        if level in THREAT_ORDER and THREAT_ORDER.index(level) > THREAT_ORDER.index(max_threat):
            max_threat = level

    capture.release()

    total_seconds = sum(latencies_ms) / 1000.0
    return {
        "video": video_path.name,
        "resolution": f"{width}x{height}",
        "source_fps": round(source_fps, 2),
        "frames_processed": processed,
        "stride": stride,
        "avg_latency_ms": round(statistics.fmean(latencies_ms), 2) if latencies_ms else 0.0,
        "p95_latency_ms": round(percentile(latencies_ms, 95), 2),
        "throughput_fps": round(processed / total_seconds, 2) if total_seconds > 0 else 0.0,
        "avg_detections_per_frame": (
            round(statistics.fmean(detections_per_frame), 2) if detections_per_frame else 0.0
        ),
        "detections_by_class": dict(class_counts),
        "events_by_type": dict(event_counts),
        "max_threat_level": max_threat,
    }


def format_report(results: list[dict[str, Any]], model_path: str) -> str:
    """Render results as a Markdown report."""
    lines = [
        "# IBVAP pipeline evaluation",
        "",
        f"Model: `{model_path}`",
        "",
        "Speed and behaviour only; no accuracy metrics (no ground-truth labels).",
        "",
    ]
    for item in results:
        lines.append(f"## {item['video']}")
        if "error" in item:
            lines += [f"- ERROR: {item['error']}", ""]
            continue
        lines += [
            f"- Resolution: {item['resolution']} @ {item['source_fps']} fps (source)",
            f"- Frames processed: {item['frames_processed']} (stride {item['stride']})",
            f"- Latency: avg {item['avg_latency_ms']} ms, p95 {item['p95_latency_ms']} ms",
            f"- Throughput: {item['throughput_fps']} fps",
            f"- Avg detections/frame: {item['avg_detections_per_frame']}",
            f"- Detections by class: {item['detections_by_class'] or 'none'}",
            f"- Events by type: {item['events_by_type'] or 'none'}",
            f"- Max threat level: {item['max_threat_level']}",
            "",
        ]
    return "\n".join(lines)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--videos", nargs="*", type=Path, help="Video files (default: all in samples/)")
    parser.add_argument("--samples-dir", type=Path, default=PROJECT_ROOT / "samples")
    parser.add_argument("--max-frames", type=int, default=300, help="Max processed frames per video")
    parser.add_argument("--stride", type=int, default=1, help="Process every Nth frame")
    parser.add_argument("--confidence", type=float, default=0.25)
    parser.add_argument("--output", type=Path, help="Write JSON results to this file")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.max_frames < 1 or args.stride < 1:
        print("--max-frames and --stride must be >= 1", file=sys.stderr)
        return 2

    videos = list(args.videos) if args.videos else discover_videos(args.samples_dir)
    if not videos:
        print(f"No videos found (looked in {args.samples_dir})", file=sys.stderr)
        return 2

    # Imported here so --help and the helpers work without torch installed.
    from backend.services.analytics_engine import AnalyticsEngine
    from config.settings import settings

    results = []
    for video in videos:
        # Fresh engine per video so tracker/rule state does not leak between clips.
        engine = AnalyticsEngine(confidence_threshold=args.confidence)
        results.append(evaluate_video(engine, video, args.max_frames, args.stride))

    print(format_report(results, settings.MODEL_PATH))
    if args.output:
        args.output.write_text(
            json.dumps({"model": settings.MODEL_PATH, "results": results}, indent=2),
            encoding="utf-8",
        )
        print(f"JSON written to {args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
