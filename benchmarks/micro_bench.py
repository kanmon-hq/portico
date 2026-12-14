"""Portico Python microbenchmark suite (zero external dependencies).

Measures hot-path latency (ns/op or us/op), throughput (ops/sec), and average
memory allocations (B/op, allocs/op) via time.perf_counter_ns() and tracemalloc.

Usage:
    uv run python benchmarks/micro_bench.py
    uv run python benchmarks/micro_bench.py --duration 1.0 --markdown
"""

from __future__ import annotations

import argparse
import gc
import json
import os
import platform
import subprocess
import sys
import time
import tracemalloc
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
BENCH_SECRET = "bench-gateway-shared-secret-32chars-min"
BENCH_ENC_KEY = "bench-secret-encryption-key-32bytes"


@dataclass
class BenchResult:
    name: str
    iterations: int
    ns_per_op: float
    ops_per_sec: float
    bytes_per_op: float
    allocs_per_op: float


def get_cpu_model() -> str:
    """Best-effort CPU model name using only standard library."""
    system = platform.system()
    if system == "Windows":
        try:
            import winreg

            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"HARDWARE\DESCRIPTION\System\CentralProcessor\0") as key:
                name, _ = winreg.QueryValueEx(key, "ProcessorNameString")
                if name:
                    return str(name).strip()
        except Exception:
            pass
    elif system == "Linux":
        try:
            with open("/proc/cpuinfo", encoding="utf-8") as fh:
                for line in fh:
                    if line.lower().startswith("model name"):
                        return line.split(":", 1)[1].strip()
        except Exception:
            pass
    elif system == "Darwin":
        try:
            out = subprocess.check_output(["sysctl", "-n", "machdep.cpu.brand_string"], text=True, timeout=2)
            if out.strip():
                return out.strip()
        except Exception:
            pass
    return platform.processor() or platform.machine()


def _format_duration_ns(ns: float) -> str:
    if ns < 1_000.0:
        return f"{ns:.1f} ns/op"
    if ns < 1_000_000.0:
        return f"{ns / 1_000.0:.2f} us/op"
    return f"{ns / 1_000_000.0:.2f} ms/op"


def _benchmark_one(
    name: str,
    fn: Callable[[], Any],
    *,
    target_duration_sec: float = 0.5,
    mem_iterations: int = 1000,
) -> BenchResult:
    # Warmup
    for _ in range(100):
        fn()

    # Auto-calibrate iteration count to run for ~target_duration_sec
    iterations = 100
    target_ns = int(target_duration_sec * 1_000_000_000)
    while True:
        t0 = time.perf_counter_ns()
        for _ in range(iterations):
            fn()
        dt_ns = time.perf_counter_ns() - t0
        if dt_ns >= target_ns or iterations >= 20_000_000:
            break
        if dt_ns == 0:
            iterations *= 10
        else:
            scale = max(2, int((target_ns / dt_ns) * 1.15))
            iterations = min(iterations * scale, 20_000_000)

    # Final timed run with GC paused for stability
    gc.collect()
    gc.disable()
    try:
        t0 = time.perf_counter_ns()
        for _ in range(iterations):
            fn()
        elapsed_ns = time.perf_counter_ns() - t0
    finally:
        gc.enable()

    ns_per_op = elapsed_ns / iterations
    ops_per_sec = 1_000_000_000.0 / ns_per_op if ns_per_op > 0 else 0.0

    # Allocation measurement via tracemalloc
    gc.collect()
    tracemalloc.start()
    snap_before = tracemalloc.take_snapshot()
    for _ in range(mem_iterations):
        fn()
    snap_after = tracemalloc.take_snapshot()
    tracemalloc.stop()

    # Measure total allocated size / count delta across the loop
    # Note: tracemalloc snapshots measure retained objects; for per-op transient allocations,
    # also capture peak memory over a single batch while holding references to return values.
    gc.collect()
    tracemalloc.start()
    tracemalloc.reset_peak()
    results_holder = [fn() for _ in range(mem_iterations)]
    current_bytes, peak_bytes = tracemalloc.get_traced_memory()
    snap_peak = tracemalloc.take_snapshot()
    tracemalloc.stop()
    del results_holder
    del snap_before
    del snap_after

    total_alloc_blocks = sum(stat.count for stat in snap_peak.statistics("lineno"))
    # Baseline overhead of the list comprehension itself is ~1 alloc + ~8B/slot
    bytes_per_op = max(0.0, peak_bytes / mem_iterations)
    allocs_per_op = max(0.0, total_alloc_blocks / mem_iterations)
    _ = current_bytes

    return BenchResult(
        name=name,
        iterations=iterations,
        ns_per_op=ns_per_op,
        ops_per_sec=ops_per_sec,
        bytes_per_op=bytes_per_op,
        allocs_per_op=allocs_per_op,
    )


def run_microbenchmarks(target_duration_sec: float = 0.5) -> list[BenchResult]:
    # Ensure src/ is importable and environment is configured before importing portico.core.config
    src_str = str(PROJECT_ROOT / "src")
    if src_str not in sys.path:
        sys.path.insert(0, src_str)

    os.environ["ENVIRONMENT"] = "development"
    os.environ["INSECURE_NO_GATEWAY_AUTH"] = "false"
    os.environ["GATEWAY_SHARED_SECRET"] = BENCH_SECRET
    os.environ["SECRET_ENCRYPTION_KEY"] = BENCH_ENC_KEY
    os.environ["CRYPTO_PROVIDER"] = "local"

    from portico.api.deps import verify_gateway_secret
    from portico.services.crypto import (
        LocalEnvelopeEncryptor,
        decrypt_auth_config,
        encrypt_auth_config,
    )
    from portico.services.server_service import check_scope_authorized
    from portico.services.url_validator import validate_mcp_url

    encryptor = LocalEnvelopeEncryptor()
    tenant_ctx = {"tenant_id": "tenant_bench", "purpose": "mcp_auth"}
    sample_payload = json.dumps({"auth_type": "bearer", "headers": {"Authorization": "Bearer tok_bench_secret_value_1234567890"}})
    encrypted_tenant_sample = encryptor.encrypt(sample_payload, context=tenant_ctx)

    user_auth_cfg = {
        "auth_type": "bearer",
        "headers": {"Authorization": "Bearer pat_user_secret_value_1234567890"},
    }
    encrypted_user_cfg = encrypt_auth_config(user_auth_cfg, tenant_id="tenant_bench", user_id="user_bench")

    cases: list[tuple[str, Callable[[], Any]]] = [
        (
            "check_scope_authorized (Exact Hit)",
            lambda: check_scope_authorized(["drive:read", "slack:write", "github:read"], ["github:read"]),
        ),
        (
            "check_scope_authorized (Wildcard Hit)",
            lambda: check_scope_authorized(["drive:*", "slack:read"], ["drive:write"]),
        ),
        (
            "check_scope_authorized (Miss)",
            lambda: check_scope_authorized(["drive:read", "slack:read"], ["billing:admin"]),
        ),
        (
            "verify_gateway_secret (Valid)",
            lambda: verify_gateway_secret(BENCH_SECRET),
        ),
        (
            "LocalEnvelopeEncryptor.encrypt",
            lambda: encryptor.encrypt(sample_payload, context=tenant_ctx),
        ),
        (
            "LocalEnvelopeEncryptor.decrypt",
            lambda: encryptor.decrypt(encrypted_tenant_sample, context=tenant_ctx),
        ),
        (
            "decrypt_auth_config (User-Scoped)",
            lambda: decrypt_auth_config(encrypted_user_cfg, tenant_id="tenant_bench", user_id="user_bench"),
        ),
        (
            "validate_mcp_url (IP literal)",
            lambda: validate_mcp_url("https://93.184.216.34/mcp", allow_local=False),
        ),
    ]

    results: list[BenchResult] = []
    for name, fn in cases:
        results.append(_benchmark_one(name, fn, target_duration_sec=target_duration_sec))
    return results


def _print_plain(results: list[BenchResult]) -> None:
    print("============================================================================================")
    print("  Portico Python Microbenchmarks")
    print("============================================================================================")
    print(f"[Environment] Python {platform.python_version()} / {platform.system()} {platform.machine()} / {get_cpu_model()}")
    print("--------------------------------------------------------------------------------------------")
    print(f"{'Benchmark':<40} | {'Iterations':>10} | {'Time/op':>13} | {'Ops/sec':>12} | {'Peak B/op':>10}")
    print("-" * 92)
    for r in results:
        print(f"{r.name:<40} | {r.iterations:>10,} | {_format_duration_ns(r.ns_per_op):>13} | {r.ops_per_sec:>12,.0f} | {r.bytes_per_op:>8.0f} B")
    print("============================================================================================")


def _print_markdown(results: list[BenchResult]) -> None:
    print("| Benchmark | Iterations | Time/op | Throughput (ops/sec) | Peak Mem/op |")
    print("| :--- | :---: | :---: | :---: | :---: |")
    for r in results:
        print(f"| `{r.name}` | `{r.iterations:,}` | **`{_format_duration_ns(r.ns_per_op)}`** | `{r.ops_per_sec:,.0f}` | `{r.bytes_per_op:.0f} B/op` |")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Portico Python microbenchmark suite")
    parser.add_argument("--duration", type=float, default=0.5, help="Target duration per benchmark in seconds (default: 0.5)")
    parser.add_argument("--markdown", action="store_true", help="Output results as a Markdown table")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    results = run_microbenchmarks(target_duration_sec=args.duration)
    if args.markdown:
        _print_markdown(results)
    else:
        _print_plain(results)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
