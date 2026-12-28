#!/usr/bin/env python3
"""Benchmark stateless command latency:
  1. mini-swe-mcp persistent hardened container + stateless `docker exec`
  2. Cold hardened `docker run --rm` per command

Run:
    python benchmarks/exec_latency.py --iterations 20
"""

from __future__ import annotations

import argparse
import json
import statistics
import subprocess
import time

from mini_swe_mcp.docker_runner import LAUNCH_SCRIPT
from mini_swe_mcp.sandbox import DEFAULT_LOCAL_IMAGE, current_uid_gid, inspect_container, resolve_sandbox_image


def _percentile(values: list[float], pct: float) -> float:
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, int(round((pct / 100.0) * (len(ordered) - 1)))))
    return ordered[idx]


def _measure(argv: list[str], iterations: int) -> list[float]:
    samples_ms: list[float] = []
    # Warm up 1 iteration before timing
    subprocess.run(argv, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)
    for _ in range(iterations):
        t0 = time.perf_counter()
        subprocess.run(argv, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)
        samples_ms.append((time.perf_counter() - t0) * 1000.0)
    return samples_ms


def main() -> None:
    parser = argparse.ArgumentParser(description="Benchmark persistent docker exec vs cold docker run.")
    parser.add_argument("--iterations", type=int, default=20, help="Number of timed iterations per mode.")
    parser.add_argument("--container", default="mini-swe-mcp-sandbox", help="Running sandbox container name.")
    parser.add_argument("--image", default=DEFAULT_LOCAL_IMAGE, help="Sandbox image for cold docker run.")
    parser.add_argument("--docker-bin", default="docker", help="Container runtime binary (docker or podman).")
    parser.add_argument("--json", action="store_true", help="Emit JSON output.")
    args = parser.parse_args()

    status = inspect_container(args.docker_bin, args.container)
    if not status.running:
        raise SystemExit(
            f"Sandbox container {args.container!r} is not running. "
            "Start it with `docker compose up -d` or `mini-swe-mcp sandbox up` first."
        )

    image = status.image or resolve_sandbox_image(args.docker_bin, args.image)
    uid, gid = current_uid_gid()

    exec_argv = [
        args.docker_bin,
        "exec",
        "--workdir",
        "/workspace",
        "--env",
        "TERM=dumb",
        "--env",
        "NO_COLOR=1",
        args.container,
        "/bin/bash",
        "-c",
        LAUNCH_SCRIPT,
        "mini-swe-launch",
        "/tmp/mini-swe-pids/bench.pgid",
        "echo ok",
    ]
    cold_argv = [
        args.docker_bin,
        "run",
        "--rm",
        "--init",
        "--workdir",
        "/workspace",
        "--user",
        f"{uid}:{gid}",
        "--network",
        "none",
        "--read-only",
        "--cap-drop",
        "ALL",
        "--security-opt",
        "no-new-privileges:true",
        "--memory",
        "4g",
        "--cpus",
        "2.0",
        "--pids-limit",
        "256",
        "--tmpfs",
        "/tmp:size=256m,mode=1777,nosuid,nodev",
        image,
        "/bin/bash",
        "-c",
        "echo ok",
    ]

    exec_ms = _measure(exec_argv, args.iterations)
    cold_ms = _measure(cold_argv, args.iterations)

    summary = {
        "iterations": args.iterations,
        "image": image,
        "persistent_docker_exec_ms": {
            "min": round(min(exec_ms), 1),
            "p50": round(statistics.median(exec_ms), 1),
            "p95": round(_percentile(exec_ms, 95), 1),
            "mean": round(statistics.mean(exec_ms), 1),
        },
        "cold_docker_run_ms": {
            "min": round(min(cold_ms), 1),
            "p50": round(statistics.median(cold_ms), 1),
            "p95": round(_percentile(cold_ms, 95), 1),
            "mean": round(statistics.mean(cold_ms), 1),
        },
        "p50_speedup": round(statistics.median(cold_ms) / max(0.1, statistics.median(exec_ms)), 2),
    }

    if args.json:
        print(json.dumps(summary, indent=2))
        return

    e = summary["persistent_docker_exec_ms"]
    c = summary["cold_docker_run_ms"]
    print(f"Benchmarked {args.iterations} stateless commands on `{image}`:\n")
    print("| Mode | Min (ms) | p50 (ms) | p95 (ms) | Mean (ms) |")
    print("| --- | ---: | ---: | ---: | ---: |")
    print(f"| **mini-swe-mcp** (persistent container + stateless `docker exec`) | {e['min']} | **{e['p50']}** | {e['p95']} | {e['mean']} |")
    print(f"| Cold hardened `docker run --rm` per call | {c['min']} | {c['p50']} | {c['p95']} | {c['mean']} |")
    print(f"\nMedian speedup: **{summary['p50_speedup']}x faster** per tool call with identical stateless subshell isolation.")


if __name__ == "__main__":
    main()
