"""
Portico — ゼロ依存 Prometheus メトリクス収集モジュール (C-3)
HTTP リクエスト・認証失敗・ツール実行のカウンターとレイテンシヒストグラムを
スレッドセーフに集計し、Prometheus text exposition format (0.0.4) で出力する。
"""

from __future__ import annotations

import threading
from collections import defaultdict

DURATION_BUCKETS: tuple[float, ...] = (
    0.005,
    0.01,
    0.025,
    0.05,
    0.1,
    0.25,
    0.5,
    1.0,
    2.5,
    5.0,
)

_lock = threading.Lock()

# (method, path, status_str) -> count
_http_requests_total: dict[tuple[str, str, str], int] = defaultdict(int)
# (method, path) -> list of bucket counts (len == len(DURATION_BUCKETS) + 1 for +Inf)
_http_duration_buckets: dict[tuple[str, str], list[int]] = {}
_http_duration_sum: dict[tuple[str, str], float] = defaultdict(float)
_http_duration_count: dict[tuple[str, str], int] = defaultdict(int)

# auth_type ("gateway" | "admin") -> count
_auth_failures_total: dict[str, int] = defaultdict(int)

# status ("success" | "error") -> count
_tool_executions_total: dict[str, int] = defaultdict(int)
_tool_duration_buckets: list[int] = [0] * (len(DURATION_BUCKETS) + 1)
_tool_duration_sum: float = 0.0
_tool_duration_count: int = 0


def _escape_label(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def record_http_request(method: str, path: str, status_code: int, duration_seconds: float) -> None:
    """HTTP リクエストのカウントおよび処理時間ヒストグラムを記録する。"""
    m = method.upper()
    s = str(status_code)
    dur = max(0.0, float(duration_seconds))
    key = (m, path)

    with _lock:
        _http_requests_total[(m, path, s)] += 1
        buckets = _http_duration_buckets.get(key)
        if buckets is None:
            buckets = [0] * (len(DURATION_BUCKETS) + 1)
            _http_duration_buckets[key] = buckets
        for idx, bound in enumerate(DURATION_BUCKETS):
            if dur <= bound:
                buckets[idx] += 1
        buckets[-1] += 1  # +Inf
        _http_duration_sum[key] += dur
        _http_duration_count[key] += 1


def record_auth_failure(auth_type: str) -> None:
    """認証失敗回数を種別 (gateway / admin) ごとに記録する。"""
    with _lock:
        _auth_failures_total[auth_type] += 1


def record_tool_execution(success: bool, duration_seconds: float) -> None:
    """MCP ツール実行の成否および処理時間ヒストグラムを記録する。"""
    global _tool_duration_sum, _tool_duration_count
    status_label = "success" if success else "error"
    dur = max(0.0, float(duration_seconds))

    with _lock:
        _tool_executions_total[status_label] += 1
        for idx, bound in enumerate(DURATION_BUCKETS):
            if dur <= bound:
                _tool_duration_buckets[idx] += 1
        _tool_duration_buckets[-1] += 1  # +Inf
        _tool_duration_sum += dur
        _tool_duration_count += 1


def reset_metrics() -> None:
    """テスト用: 全メトリクスカウンターを初期化する。"""
    global _tool_duration_buckets, _tool_duration_sum, _tool_duration_count
    with _lock:
        _http_requests_total.clear()
        _http_duration_buckets.clear()
        _http_duration_sum.clear()
        _http_duration_count.clear()
        _auth_failures_total.clear()
        _tool_executions_total.clear()
        _tool_duration_buckets = [0] * (len(DURATION_BUCKETS) + 1)
        _tool_duration_sum = 0.0
        _tool_duration_count = 0


def render_prometheus_metrics(ready_val: int) -> str:
    """現在のメトリクススナップショットを Prometheus テキスト形式で生成する。"""
    lines: list[str] = [
        "# HELP portico_up Process availability",
        "# TYPE portico_up gauge",
        "portico_up 1",
        "# HELP portico_ready Storage readiness status",
        "# TYPE portico_ready gauge",
        f"portico_ready {ready_val}",
    ]

    with _lock:
        http_req_snap = sorted(_http_requests_total.items())
        http_dur_keys = sorted(_http_duration_buckets.keys())
        http_dur_buckets_snap = {k: list(_http_duration_buckets[k]) for k in http_dur_keys}
        http_dur_sum_snap = {k: _http_duration_sum[k] for k in http_dur_keys}
        http_dur_cnt_snap = {k: _http_duration_count[k] for k in http_dur_keys}
        auth_fail_snap = sorted(_auth_failures_total.items())
        tool_exec_snap = sorted(_tool_executions_total.items())
        tool_dur_buckets_snap = list(_tool_duration_buckets)
        tool_dur_sum_snap = _tool_duration_sum
        tool_dur_cnt_snap = _tool_duration_count

    lines.append("# HELP portico_http_requests_total Total number of HTTP requests handled")
    lines.append("# TYPE portico_http_requests_total counter")
    for (method, path, status_str), count in http_req_snap:
        lines.append(f'portico_http_requests_total{{method="{_escape_label(method)}",path="{_escape_label(path)}",status="{_escape_label(status_str)}"}} {count}')

    lines.append("# HELP portico_http_request_duration_seconds HTTP request latency in seconds")
    lines.append("# TYPE portico_http_request_duration_seconds histogram")
    for key in http_dur_keys:
        method, path = key
        m_esc = _escape_label(method)
        p_esc = _escape_label(path)
        buckets = http_dur_buckets_snap[key]
        for idx, bound in enumerate(DURATION_BUCKETS):
            lines.append(f'portico_http_request_duration_seconds_bucket{{method="{m_esc}",path="{p_esc}",le="{bound}"}} {buckets[idx]}')
        lines.append(f'portico_http_request_duration_seconds_bucket{{method="{m_esc}",path="{p_esc}",le="+Inf"}} {buckets[-1]}')
        lines.append(f'portico_http_request_duration_seconds_sum{{method="{m_esc}",path="{p_esc}"}} {http_dur_sum_snap[key]:.6f}')
        lines.append(f'portico_http_request_duration_seconds_count{{method="{m_esc}",path="{p_esc}"}} {http_dur_cnt_snap[key]}')

    lines.append("# HELP portico_auth_failures_total Total number of authentication failures")
    lines.append("# TYPE portico_auth_failures_total counter")
    for auth_type, count in auth_fail_snap:
        lines.append(f'portico_auth_failures_total{{type="{_escape_label(auth_type)}"}} {count}')

    lines.append("# HELP portico_tool_executions_total Total number of MCP tool executions")
    lines.append("# TYPE portico_tool_executions_total counter")
    for status_label, count in tool_exec_snap:
        lines.append(f'portico_tool_executions_total{{status="{_escape_label(status_label)}"}} {count}')

    lines.append("# HELP portico_tool_execution_duration_seconds MCP tool execution latency in seconds")
    lines.append("# TYPE portico_tool_execution_duration_seconds histogram")
    for idx, bound in enumerate(DURATION_BUCKETS):
        lines.append(f'portico_tool_execution_duration_seconds_bucket{{le="{bound}"}} {tool_dur_buckets_snap[idx]}')
    lines.append(f'portico_tool_execution_duration_seconds_bucket{{le="+Inf"}} {tool_dur_buckets_snap[-1]}')
    lines.append(f"portico_tool_execution_duration_seconds_sum {tool_dur_sum_snap:.6f}")
    lines.append(f"portico_tool_execution_duration_seconds_count {tool_dur_cnt_snap}")

    return "\n".join(lines) + "\n"
