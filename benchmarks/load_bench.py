"""Portico integrated load benchmark CLI (equivalent to Tollgate cmd/bench).

Uses Python stdlib ThreadPoolExecutor + persistent http.client Keep-Alive
connections (10,000+ req/sec generator capacity with zero external dependencies)
so the load generator never bottlenecks the server under test.

Runs either:
1. Self-contained local mode (default): spawns a mock downstream MCP server and
   a Portico Uvicorn server (SQLite :memory:, full gateway auth, scope check,
   AES-256-GCM envelope decryption, SSRF validation), registers a test server,
   and drives concurrent HTTP traffic.
2. External mode (--url): benchmarks an already-running Portico instance.

Usage:
    uv run python benchmarks/load_bench.py -n 5000 -c 50
    uv run python benchmarks/load_bench.py --scenario tools_list --cache memory -n 10000 -c 50
    uv run python benchmarks/load_bench.py --scenario tool_call --credential-scope user --cache none -n 3000 -c 50
    uv run python benchmarks/load_bench.py --url http://localhost:8001 --secret <SECRET> -n 5000 -c 50
"""

from __future__ import annotations

import argparse
import contextlib
import ctypes
import http.client
import json
import os
import platform
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_SECRET = "bench-gateway-shared-secret-32chars-min"
DEFAULT_ENCRYPTION_KEY = "bench-secret-encryption-key-32bytes"


def _allocate_free_ports(count: int) -> list[int]:
    """Reserve distinct ephemeral localhost TCP ports."""
    sockets: list[socket.socket] = []
    ports: list[int] = []
    try:
        for _ in range(count):
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.bind(("127.0.0.1", 0))
            ports.append(sock.getsockname()[1])
            sockets.append(sock)
    finally:
        for sock in sockets:
            sock.close()
    return ports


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


def _get_descendant_pids_windows(root_pid: int) -> list[int]:
    """Return [root_pid, ...all descendant PIDs] on Windows using Toolhelp32."""
    th32cs_snapprocess = 0x00000002
    invalid_handle_value = ctypes.c_void_p(-1).value

    class _ProcessEntry32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", ctypes.c_ulong),
            ("cntUsage", ctypes.c_ulong),
            ("th32ProcessID", ctypes.c_ulong),
            ("th32DefaultHeapID", ctypes.c_void_p),
            ("th32ModuleID", ctypes.c_ulong),
            ("cntThreads", ctypes.c_ulong),
            ("th32ParentProcessID", ctypes.c_ulong),
            ("pcPriClassBase", ctypes.c_long),
            ("dwFlags", ctypes.c_ulong),
            ("szExeFile", ctypes.c_wchar * 260),
        ]

    kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
    snapshot = kernel32.CreateToolhelp32Snapshot(th32cs_snapprocess, 0)
    if snapshot == invalid_handle_value or not snapshot:
        return [root_pid]

    children_map: dict[int, list[int]] = {}
    try:
        entry = _ProcessEntry32W()
        entry.dwSize = ctypes.sizeof(_ProcessEntry32W)
        if kernel32.Process32FirstW(snapshot, ctypes.byref(entry)):
            while True:
                children_map.setdefault(entry.th32ParentProcessID, []).append(entry.th32ProcessID)
                if not kernel32.Process32NextW(snapshot, ctypes.byref(entry)):
                    break
    finally:
        kernel32.CloseHandle(snapshot)

    result: list[int] = []
    stack = [root_pid]
    seen: set[int] = set()
    while stack:
        cur = stack.pop()
        if cur in seen:
            continue
        seen.add(cur)
        result.append(cur)
        stack.extend(children_map.get(cur, []))
    return result


def _get_single_rss_mb_windows(pid: int) -> float | None:
    process_query_limited_info = 0x1000
    process_vm_read = 0x0010

    class _ProcessMemoryCounters(ctypes.Structure):
        _fields_ = [
            ("cb", ctypes.c_ulong),
            ("PageFaultCount", ctypes.c_ulong),
            ("PeakWorkingSetSize", ctypes.c_size_t),
            ("WorkingSetSize", ctypes.c_size_t),
            ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
            ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
            ("PagefileUsage", ctypes.c_size_t),
            ("PeakPagefileUsage", ctypes.c_size_t),
        ]

    kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
    psapi = ctypes.windll.psapi  # type: ignore[attr-defined]
    handle = kernel32.OpenProcess(process_query_limited_info | process_vm_read, False, pid)
    if not handle:
        return None
    try:
        counters = _ProcessMemoryCounters()
        counters.cb = ctypes.sizeof(_ProcessMemoryCounters)
        ok = psapi.GetProcessMemoryInfo(handle, ctypes.byref(counters), counters.cb)
        if ok:
            return counters.WorkingSetSize / (1024 * 1024)
    finally:
        kernel32.CloseHandle(handle)
    return None


def get_process_rss_mb(pid: int) -> float | None:
    """Return total Resident Set Size (RSS) in MiB for a process tree using only stdlib."""
    system = platform.system()
    if system == "Windows":
        try:
            pids = _get_descendant_pids_windows(pid)
            total = 0.0
            found = False
            for target_pid in pids:
                rss = _get_single_rss_mb_windows(target_pid)
                if rss is not None:
                    total += rss
                    found = True
            return total if found else None
        except Exception:
            return None
    elif system == "Linux":
        try:
            with open(f"/proc/{pid}/status", encoding="utf-8") as fh:
                for line in fh:
                    if line.startswith("VmRSS:"):
                        kb = int(line.split()[1])
                        return kb / 1024.0
        except Exception:
            return None
    else:
        try:
            out = subprocess.check_output(["ps", "-o", "rss=", "-p", str(pid)], text=True, timeout=2)
            return int(out.strip()) / 1024.0
        except Exception:
            return None
    return None


def _open_connection(scheme: str, host: str, port: int, timeout: float = 30.0) -> http.client.HTTPConnection:
    if scheme == "https":
        return http.client.HTTPSConnection(host, port, timeout=timeout)
    return http.client.HTTPConnection(host, port, timeout=timeout)


def _parse_url(url: str) -> tuple[str, str, int, str]:
    parsed = urlsplit(url)
    scheme = parsed.scheme.lower() or "http"
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or (443 if scheme == "https" else 80)
    path = parsed.path or "/"
    if parsed.query:
        path = f"{path}?{parsed.query}"
    return scheme, host, port, path


def _wait_for_http_ok(url: str, proc: subprocess.Popen[bytes], label: str, timeout_sec: float = 30.0) -> None:
    scheme, host, port, path = _parse_url(url)
    deadline = time.perf_counter() + timeout_sec
    last_err = ""
    while time.perf_counter() < deadline:
        if proc.poll() is not None:
            stderr_text = ""
            if proc.stderr is not None:
                stderr_text = proc.stderr.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"{label} exited early (code={proc.returncode}):\n{stderr_text}")
        conn: http.client.HTTPConnection | None = None
        try:
            conn = _open_connection(scheme, host, port, timeout=2.0)
            conn.request("GET", path)
            resp = conn.getresponse()
            resp.read()
            if resp.status == 200:
                return
            last_err = f"HTTP {resp.status}"
        except Exception as exc:
            last_err = f"{type(exc).__name__}: {exc}"
        finally:
            if conn is not None:
                with contextlib.suppress(Exception):
                    conn.close()
        time.sleep(0.1)
    raise TimeoutError(f"Timed out waiting for {label} at {url} (last error: {last_err})")


def _terminate_process(proc: subprocess.Popen[bytes] | None) -> None:
    if proc is None or proc.poll() is not None:
        return
    if platform.system() == "Windows":
        # Terminate entire process tree (handles uv trampoline + child python/uvicorn workers)
        with contextlib.suppress(Exception):
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
                check=False,
            )
        with contextlib.suppress(Exception):
            proc.wait(timeout=5)
        return
    proc.terminate()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=5)


def _percentile(sorted_values: list[float], p: float) -> float:
    if not sorted_values:
        return 0.0
    idx = min(int(len(sorted_values) * p), len(sorted_values) - 1)
    return sorted_values[idx]


def _build_env(
    *,
    secret: str,
    cache_layer: str,
    sqlite_path: str,
) -> dict[str, str]:
    env = os.environ.copy()
    for proxy_key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        env.pop(proxy_key, None)
    env["NO_PROXY"] = "127.0.0.1,localhost"
    existing_pythonpath = env.get("PYTHONPATH", "")
    src_path = str(PROJECT_ROOT / "src")
    root_path = str(PROJECT_ROOT)
    parts = [src_path, root_path]
    if existing_pythonpath:
        parts.append(existing_pythonpath)
    env["PYTHONPATH"] = os.pathsep.join(parts)

    env.update(
        {
            "ENVIRONMENT": "development",
            "INSECURE_NO_GATEWAY_AUTH": "false",
            "GATEWAY_SHARED_SECRET": secret,
            "SECRET_ENCRYPTION_KEY": DEFAULT_ENCRYPTION_KEY,
            "CRYPTO_PROVIDER": "local",
            "ALLOW_LOCAL_MCP_SERVERS": "true",
            "STORAGE_BACKEND": "sqlite",
            "SQLITE_PATH": sqlite_path,
            "CACHE_LAYER": cache_layer,
            "ROOT_PATH": "",
            "LOG_LEVEL": "WARNING",
            "MOCK_EXTERNAL_APIS": "false",
        }
    )
    return env


def _setup_bench_server(
    base_url: str,
    mock_url: str,
    *,
    secret: str,
    tenant_id: str,
    user_id: str,
    scopes: str,
    credential_scope: str,
) -> str:
    scheme, host, port, _ = _parse_url(base_url)
    headers = {
        "X-Gateway-Secret": secret,
        "X-Tenant-ID": tenant_id,
        "Content-Type": "application/json",
        "Connection": "keep-alive",
    }
    scope_list = [s.strip() for s in scopes.replace(",", " ").split() if s.strip()]
    payload: dict[str, Any] = {
        "name": "Bench MCP",
        "url": mock_url,
        "auth_type": "bearer",
        "credential_scope": credential_scope,
        "scopes": scope_list,
    }
    if credential_scope == "tenant":
        payload["auth_token"] = "bench-downstream-token"

    conn = _open_connection(scheme, host, port, timeout=15.0)
    try:
        conn.request("POST", "/v1/servers", body=json.dumps(payload).encode("utf-8"), headers=headers)
        resp = conn.getresponse()
        body = resp.read().decode("utf-8", errors="replace")
        if resp.status not in (200, 201):
            raise RuntimeError(f"Failed to register bench MCP server (status={resp.status}): {body}")
        server_id = json.loads(body)["id"]

        if credential_scope == "user":
            user_headers = {**headers, "X-User-ID": user_id}
            cred_body = json.dumps({"auth_type": "bearer", "auth_token": "bench-user-downstream-token"}).encode("utf-8")
            conn.request("PUT", f"/v1/servers/{server_id}/user-credentials", body=cred_body, headers=user_headers)
            cred_resp = conn.getresponse()
            cred_text = cred_resp.read().decode("utf-8", errors="replace")
            if cred_resp.status not in (200, 201):
                raise RuntimeError(f"Failed to upsert user credentials (status={cred_resp.status}): {cred_text}")
    finally:
        conn.close()

    return server_id


def _run_benchmark(args: argparse.Namespace) -> dict[str, Any]:
    mock_proc: subprocess.Popen[bytes] | None = None
    portico_proc: subprocess.Popen[bytes] | None = None
    temp_dir: str | None = None

    external_mode = bool(args.url)
    base_url = args.url.rstrip("/")

    try:
        if not external_mode:
            mock_port, portico_port = _allocate_free_ports(2)
            base_url = f"http://127.0.0.1:{portico_port}"
            mock_url = f"http://127.0.0.1:{mock_port}/mcp"

            sqlite_path = ":memory:"
            if args.workers > 1:
                temp_dir = tempfile.mkdtemp(prefix="portico_bench_")
                sqlite_path = str(Path(temp_dir) / "bench.db")

            env = _build_env(
                secret=args.secret,
                cache_layer=args.cache,
                sqlite_path=sqlite_path,
            )

            mock_proc = subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "uvicorn",
                    "benchmarks.mock_mcp_server:app",
                    "--host",
                    "127.0.0.1",
                    "--port",
                    str(mock_port),
                    "--log-level",
                    "error",
                    "--no-access-log",
                ],
                cwd=str(PROJECT_ROOT),
                env=env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
            )
            _wait_for_http_ok(f"http://127.0.0.1:{mock_port}/health", mock_proc, "Mock MCP Server")

            portico_proc = subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "uvicorn",
                    "portico.main:app",
                    "--host",
                    "127.0.0.1",
                    "--port",
                    str(portico_port),
                    "--workers",
                    str(args.workers),
                    "--log-level",
                    "warning",
                    "--no-access-log",
                ],
                cwd=str(PROJECT_ROOT),
                env=env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
            )
            _wait_for_http_ok(f"{base_url}/readyz", portico_proc, "Portico Server")

            _setup_bench_server(
                base_url,
                mock_url,
                secret=args.secret,
                tenant_id=args.tenant_id,
                user_id=args.user_id,
                scopes=args.scopes,
                credential_scope=args.credential_scope,
            )

        if args.scenario == "tool_call":
            target_url = f"{base_url}/v1/tools/{args.tool_name}/call"
            http_method = "POST"
            req_body_bytes: bytes | None = json.dumps({"parameters": {"msg": "hello"}}).encode("utf-8")
        else:
            target_url = f"{base_url}/v1/tools"
            http_method = "GET"
            req_body_bytes = None

        scheme, host, port, req_path = _parse_url(target_url)

        req_headers: dict[str, str] = {
            "X-Gateway-Secret": args.secret,
            "X-Tenant-ID": args.tenant_id,
            "X-Scopes": args.scopes,
            "Connection": "keep-alive",
        }
        if req_body_bytes is not None:
            req_headers["Content-Type"] = "application/json"
        if args.credential_scope == "user" or (external_mode and args.user_id):
            req_headers["X-User-ID"] = args.user_id

        mode_label = "External Gateway" if external_mode else "In-Process Local Gateway"
        print("==========================================================")
        print("  Portico High-Throughput Load Test")
        print("==========================================================")
        print(f"[Environment] Python {platform.python_version()} / {platform.system()} {platform.machine()} / {get_cpu_model()}")
        print(f"[Mode]        {mode_label}: {target_url}")
        print(f"[Config]      Scenario={args.scenario}, CredentialScope={args.credential_scope}, Cache={args.cache}, Workers={args.workers}, Requests={args.requests}, Concurrency={args.concurrency}")
        print("----------------------------------------------------------")

        # Warmup & sanity check
        warm_conn = _open_connection(scheme, host, port, timeout=30.0)
        try:
            for _ in range(args.warmup):
                warm_conn.request(http_method, req_path, body=req_body_bytes, headers=req_headers)
                resp = warm_conn.getresponse()
                body = resp.read()
                if resp.status != 200:
                    raise RuntimeError(f"Warmup request failed (status={resp.status}): {body.decode('utf-8', errors='replace')[:300]}")
        finally:
            warm_conn.close()

        mem_before_mb = get_process_rss_mb(portico_proc.pid) if portico_proc is not None else None

        total_requests: int = args.requests
        concurrency: int = min(args.concurrency, total_requests)
        sample_rate = max(1, total_requests // 10000) if total_requests > 100000 else 1

        base_quota, remainder = divmod(total_requests, concurrency)
        worker_quotas = [base_quota + (1 if i < remainder else 0) for i in range(concurrency)]
        worker_progress = [0] * concurrency

        start_perf = time.perf_counter()
        stop_progress = threading.Event()

        def _progress_reporter() -> None:
            last_completed = 0
            last_t = time.perf_counter()
            is_tty = sys.stdout.isatty()
            while not stop_progress.wait(timeout=1.0):
                now = time.perf_counter()
                cur = sum(worker_progress)
                delta = cur - last_completed
                dt = max(now - last_t, 1e-6)
                inst_rps = delta / dt
                pct = (cur / total_requests) * 100.0
                elapsed_s = now - start_perf
                prefix = "\r" if is_tty else ""
                end_ch = "" if is_tty else "\n"
                print(
                    f"{prefix}[Progress] {cur:7d} / {total_requests} ({pct:5.1f}%) | Speed: {inst_rps:7.1f} req/s | Elapsed: {elapsed_s:5.1f}s",
                    end=end_ch,
                    flush=True,
                )
                last_completed = cur
                last_t = now

        def _worker(worker_id: int, quota: int) -> tuple[int, int, dict[str, int], list[float]]:
            local_success = 0
            local_fail = 0
            local_errors: dict[str, int] = {}
            local_samples: list[float] = []
            conn = _open_connection(scheme, host, port, timeout=30.0)
            try:
                for i in range(quota):
                    t0 = time.perf_counter()
                    try:
                        try:
                            conn.request(http_method, req_path, body=req_body_bytes, headers=req_headers)
                            resp = conn.getresponse()
                            resp.read()
                        except http.client.RemoteDisconnected, BrokenPipeError, ConnectionResetError, http.client.CannotSendRequest:
                            with contextlib.suppress(Exception):
                                conn.close()
                            conn = _open_connection(scheme, host, port, timeout=30.0)
                            conn.request(http_method, req_path, body=req_body_bytes, headers=req_headers)
                            resp = conn.getresponse()
                            resp.read()

                        dur_ms = (time.perf_counter() - t0) * 1000.0
                        if resp.status == 200:
                            local_success += 1
                        else:
                            local_fail += 1
                            key = f"HTTP {resp.status}"
                            local_errors[key] = local_errors.get(key, 0) + 1
                    except Exception as exc:
                        dur_ms = (time.perf_counter() - t0) * 1000.0
                        local_fail += 1
                        key = type(exc).__name__
                        local_errors[key] = local_errors.get(key, 0) + 1
                        with contextlib.suppress(Exception):
                            conn.close()
                        conn = _open_connection(scheme, host, port, timeout=30.0)

                    if (worker_id + i) % sample_rate == 0:
                        local_samples.append(dur_ms)
                    worker_progress[worker_id] = i + 1
            finally:
                with contextlib.suppress(Exception):
                    conn.close()
            return local_success, local_fail, local_errors, local_samples

        progress_thread = threading.Thread(target=_progress_reporter, daemon=True)
        progress_thread.start()

        success_count = 0
        fail_count = 0
        status_errors: dict[str, int] = {}
        samples_ms: list[float] = []

        with ThreadPoolExecutor(max_workers=concurrency) as executor:
            futures = [executor.submit(_worker, w_id, q) for w_id, q in enumerate(worker_quotas)]
            for fut in futures:
                s_cnt, f_cnt, errs, l_samples = fut.result()
                success_count += s_cnt
                fail_count += f_cnt
                for k, v in errs.items():
                    status_errors[k] = status_errors.get(k, 0) + v
                samples_ms.extend(l_samples)

        elapsed_sec = time.perf_counter() - start_perf
        stop_progress.set()
        progress_thread.join(timeout=2.0)
        if sys.stdout.isatty():
            print()

        mem_after_mb = get_process_rss_mb(portico_proc.pid) if portico_proc is not None else None

        samples_ms.sort()
        lat_min = samples_ms[0] if samples_ms else 0.0
        lat_p50 = _percentile(samples_ms, 0.50)
        lat_p90 = _percentile(samples_ms, 0.90)
        lat_p99 = _percentile(samples_ms, 0.99)
        lat_max = samples_ms[-1] if samples_ms else 0.0
        rps = total_requests / elapsed_sec if elapsed_sec > 0 else 0.0
        success_rate = (success_count / total_requests) * 100.0 if total_requests > 0 else 0.0

        print("\n==========================================================")
        print("  Portico Load Test Summary")
        print("==========================================================")
        print(f"Scenario:             {args.scenario} (credential_scope={args.credential_scope}, cache={args.cache})")
        print(f"Total Requests:       {total_requests:,}")
        print(f"Concurrency:          {concurrency} workers")
        print(f"Total Time:           {elapsed_sec:.3f}s")
        print(f"Throughput (RPS):     {rps:,.2f} req/sec")
        print(f"Success Rate (200):   {success_count:,} ({success_rate:.2f}%)")
        print(f"Failure Count:        {fail_count:,}")
        if status_errors:
            print(f"Error Breakdown:      {status_errors}")
        print("----------------------------------------------------------")
        print(f"Latency Min:          {lat_min:.2f}ms")
        print(f"Latency p50:          {lat_p50:.2f}ms")
        print(f"Latency p90:          {lat_p90:.2f}ms")
        print(f"Latency p99:          {lat_p99:.2f}ms")
        print(f"Latency Max:          {lat_max:.2f}ms")
        if mem_before_mb is not None and mem_after_mb is not None:
            print("----------------------------------------------------------")
            print(f"Server RSS (MB):      {mem_before_mb:.2f} MB -> {mem_after_mb:.2f} MB")
        print("==========================================================")

        summary: dict[str, Any] = {
            "environment": {
                "python": platform.python_version(),
                "os": f"{platform.system()} {platform.machine()}",
                "cpu": get_cpu_model(),
            },
            "scenario": args.scenario,
            "credential_scope": args.credential_scope,
            "cache": args.cache,
            "workers": args.workers,
            "total_requests": total_requests,
            "concurrency": concurrency,
            "elapsed_sec": round(elapsed_sec, 4),
            "rps": round(rps, 2),
            "success_count": success_count,
            "fail_count": fail_count,
            "success_rate_pct": round(success_rate, 2),
            "latency_ms": {
                "min": round(lat_min, 2),
                "p50": round(lat_p50, 2),
                "p90": round(lat_p90, 2),
                "p99": round(lat_p99, 2),
                "max": round(lat_max, 2),
            },
            "server_rss_mb": {
                "before": round(mem_before_mb, 2) if mem_before_mb is not None else None,
                "after": round(mem_after_mb, 2) if mem_after_mb is not None else None,
            },
        }
        if args.json:
            print(json.dumps(summary, indent=2))
        return summary
    finally:
        _terminate_process(portico_proc)
        _terminate_process(mock_proc)
        if temp_dir:
            shutil.rmtree(temp_dir, ignore_errors=True)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Portico high-throughput load benchmark CLI")
    parser.add_argument("-n", "--requests", type=int, default=5000, help="Total number of requests (default: 5000)")
    parser.add_argument("-c", "--concurrency", type=int, default=50, help="Number of concurrent workers (default: 50)")
    parser.add_argument(
        "--scenario",
        choices=("tool_call", "tools_list"),
        default="tool_call",
        help="Benchmark scenario: tool_call or tools_list (default: tool_call)",
    )
    parser.add_argument(
        "--credential-scope",
        choices=("tenant", "user"),
        default="tenant",
        help="Credential scope for registered bench MCP server (default: tenant)",
    )
    parser.add_argument(
        "--cache",
        choices=("memory", "none"),
        default="memory",
        help="Portico CACHE_LAYER mode in local auto-spawn mode (default: memory)",
    )
    parser.add_argument("--workers", type=int, default=1, help="Uvicorn worker count in local mode (default: 1)")
    parser.add_argument("--warmup", type=int, default=50, help="Warmup request count before measurement (default: 50)")
    parser.add_argument("--url", default="", help="External Portico base URL (e.g. http://localhost:8001). Empty runs local mode")
    parser.add_argument("--secret", default=DEFAULT_SECRET, help="X-Gateway-Secret header value")
    parser.add_argument("--tenant-id", default="tenant_bench", help="X-Tenant-ID header value")
    parser.add_argument("--user-id", default="user_bench", help="X-User-ID header value")
    parser.add_argument("--scopes", default="bench:read", help="X-Scopes header value")
    parser.add_argument("--tool-name", default="bench_mcp__ping", help="Target namespaced tool name for tool_call")
    parser.add_argument("--json", action="store_true", help="Also emit JSON summary")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    summary = _run_benchmark(args)
    return 0 if summary["fail_count"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
