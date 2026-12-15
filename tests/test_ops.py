"""
システム・運用系エンドポイント (/healthz, /livez, /readyz, /metrics, OpenAPI/Docs, CORS) のテスト
"""

from __future__ import annotations

import importlib

from fastapi.testclient import TestClient

from portico.main import app

client = TestClient(app)


def test_healthz():
    """総合ヘルスチェック /healthz が DB 疎通込みで 200 OK を返し、旧パス /health は 404 となること"""
    res = client.get("/healthz")
    assert res.status_code == 200
    data = res.json()
    assert data["status"] == "ok"
    assert data["service"] == "portico"
    assert data["database"] == "connected"
    assert "mock" in data

    res_old = client.get("/health")
    assert res_old.status_code == 404


def test_healthz_unhealthy_returns_503(monkeypatch):
    """ストレージ疎通失敗時は /healthz も 503 を返すこと"""

    async def _fail_ping() -> bool:
        return False

    monkeypatch.setattr("portico.api.routes.ops.ping_storage", _fail_ping)
    res = client.get("/healthz")
    assert res.status_code == 503


def test_liveness():
    """Liveness プローブ (/livez) が status=alive, service=portico で 200 OK を返し、旧パスは 404 となること"""
    res = client.get("/livez")
    assert res.status_code == 200
    assert res.json()["status"] == "alive"
    assert res.json()["service"] == "portico"

    res_old = client.get("/health/live")
    assert res_old.status_code == 404


def test_readiness():
    """Readiness プローブ (/readyz) が status=ready, database=connected で 200 OK を返し、旧パスは 404 となること"""
    res = client.get("/readyz")
    assert res.status_code == 200
    data = res.json()
    assert data["status"] == "ready"
    assert data["service"] == "portico"
    assert data["database"] == "connected"

    res_old = client.get("/health/ready")
    assert res_old.status_code == 404


def test_metrics(monkeypatch):
    """Prometheus 互換メトリクス /metrics がストレージ疎通に応じて portico_ready を反映すること"""
    res = client.get("/metrics")
    assert res.status_code == 200
    assert "text/plain" in res.headers.get("content-type", "")
    assert "portico_up 1" in res.text
    assert "portico_ready 1" in res.text

    async def _fail_ping() -> bool:
        return False

    monkeypatch.setattr("portico.api.routes.ops.ping_storage", _fail_ping)
    res_down = client.get("/metrics")
    assert res_down.status_code == 200
    assert "portico_ready 0" in res_down.text


def test_openapi_and_docs_disabled_by_default():
    """既定では OPENAPI_PATH / DOCS_PATH が空 (無効) で 404 を返すこと"""
    assert client.get("/openapi.json").status_code == 404
    assert client.get("/docs").status_code == 404


def test_resolve_url_helper():
    """_resolve_url ヘルパーの None/無効文字列判定"""
    from portico.main import _resolve_url

    assert _resolve_url(None) is None
    assert _resolve_url("") is None
    assert _resolve_url("  ") is None
    assert _resolve_url("none") is None
    assert _resolve_url("false") is None
    assert _resolve_url("null") is None
    assert _resolve_url("/custom/openapi.json") == "/custom/openapi.json"


def test_docs_and_scalar_endpoints_when_enabled(monkeypatch):
    """OPENAPI_PATH と DOCS_PATH が設定されている場合、OpenAPI JSON と Scalar UI が 200 OK で返ること"""
    import portico.core.config as config
    import portico.main as main_mod

    monkeypatch.setattr(config, "DOCS_PATH", "/docs")
    monkeypatch.setattr(config, "SCALAR_URL", "/scalar")
    monkeypatch.setattr(config, "OPENAPI_PATH", "/openapi.json")
    monkeypatch.setattr(config, "ROOT_PATH", "/gateway")

    reloaded_main = importlib.reload(main_mod)
    test_client = TestClient(reloaded_main.app)

    res_oa = test_client.get("/openapi.json")
    assert res_oa.status_code == 200
    assert res_oa.json()["info"]["title"] == "Portico — MCP Gateway"

    for path in ("/docs", "/scalar"):
        res = test_client.get(path)
        assert res.status_code == 200
        assert "text/html" in res.headers.get("content-type", "")
        assert "@scalar/api-reference" in res.text
        assert "/gateway/openapi.json" in res.text

    monkeypatch.undo()
    importlib.reload(main_mod)


def test_cors_disabled_by_default_and_enabled_when_configured(monkeypatch):
    """CORS_ALLOWED_ORIGINS 未設定時は CORS 無効、設定時は指定オリジンを許可すること"""
    import portico.core.config as config
    import portico.main as main_mod

    res_default = client.options(
        "/livez",
        headers={"Origin": "http://localhost:5173", "Access-Control-Request-Method": "GET"},
    )
    assert "access-control-allow-origin" not in res_default.headers

    monkeypatch.setattr(config, "CORS_ALLOWED_ORIGINS", ["http://localhost:5173"])
    reloaded = importlib.reload(main_mod)
    cors_client = TestClient(reloaded.app)
    res_allowed = cors_client.options(
        "/livez",
        headers={"Origin": "http://localhost:5173", "Access-Control-Request-Method": "GET"},
    )
    assert res_allowed.status_code == 200
    assert res_allowed.headers.get("access-control-allow-origin") == "http://localhost:5173"

    res_denied = cors_client.options(
        "/livez",
        headers={"Origin": "https://evil.example.com", "Access-Control-Request-Method": "GET"},
    )
    assert "access-control-allow-origin" not in res_denied.headers

    monkeypatch.undo()
    importlib.reload(main_mod)


def test_request_id_middleware_generates_and_propagates():
    """X-Request-ID 未指定時は UUID を自動生成し、指定時はそのままレスポンスヘッダーへ返却すること"""
    res_auto = client.get("/livez")
    assert res_auto.status_code == 200
    auto_id = res_auto.headers.get("x-request-id")
    assert auto_id and len(auto_id) >= 32

    res_custom = client.get("/livez", headers={"X-Request-ID": "req-custom-12345"})
    assert res_custom.status_code == 200
    assert res_custom.headers.get("x-request-id") == "req-custom-12345"


def test_custom_gateway_secret_header_and_insecure_warning(monkeypatch, caplog):
    """GATEWAY_SECRET_HEADER カスタムヘッダーの実参照と INSECURE_NO_GATEWAY_AUTH 警告ログ出力"""
    import logging

    import portico.core.config as cfg

    monkeypatch.setattr("portico.core.config.INSECURE_NO_GATEWAY_AUTH", False)
    monkeypatch.setattr("portico.api.deps.INSECURE_NO_GATEWAY_AUTH", False)
    monkeypatch.setattr("portico.core.config.GATEWAY_SHARED_SECRET", "custom-gw-secret-0123456789abcdef")
    monkeypatch.setattr("portico.api.deps.GATEWAY_SECRET_HEADER", "X-Custom-Gateway-Auth")

    assert client.get("/v1/servers").status_code == 401
    resp_ok = client.get("/v1/servers", headers={"X-Custom-Gateway-Auth": "custom-gw-secret-0123456789abcdef"})
    assert resp_ok.status_code == 200

    monkeypatch.setattr(cfg, "INSECURE_NO_GATEWAY_AUTH", True)
    with caplog.at_level(logging.WARNING, logger="portico.core.config"):
        cfg.validate_gateway_auth_config()
    assert any("INSECURE_NO_GATEWAY_AUTH is enabled" in r.message for r in caplog.records)


def test_graceful_shutdown_returns_503_on_readyz_and_healthz():
    """シャットダウン移行中は /readyz・/healthz が 503、/livez は 200、/metrics は portico_ready 0 となること"""
    from portico.api.routes.ops import set_shutting_down

    set_shutting_down(True)
    try:
        assert client.get("/livez").status_code == 200
        assert client.get("/readyz").status_code == 503
        assert client.get("/healthz").status_code == 503
        assert "portico_ready 0" in client.get("/metrics").text
    finally:
        set_shutting_down(False)


def test_prometheus_metrics_records_http_auth_and_tool_executions(monkeypatch):
    """HTTP リクエスト・認証失敗・ツール実行の各メトリクスが /metrics に記録されること"""
    from portico.services.metrics import record_tool_execution, reset_metrics

    reset_metrics()
    monkeypatch.setattr("portico.api.deps.ADMIN_API_KEY", "test-admin-secret")

    # HTTP 200 リクエスト
    assert client.get("/livez").status_code == 200
    # Admin 認証失敗
    assert client.get("/v1/admin/servers").status_code == 401
    # ツール実行メトリクス記録
    record_tool_execution(success=True, duration_seconds=0.042)
    record_tool_execution(success=False, duration_seconds=0.15)

    res = client.get("/metrics")
    assert res.status_code == 200
    body = res.text
    assert 'portico_http_requests_total{method="GET",path="/livez",status="200"} 1' in body
    assert 'portico_http_requests_total{method="GET",path="/v1/admin/servers",status="401"} 1' in body
    assert 'portico_http_request_duration_seconds_count{method="GET",path="/livez"} 1' in body
    assert 'portico_auth_failures_total{type="admin"} 1' in body
    assert 'portico_tool_executions_total{status="success"} 1' in body
    assert 'portico_tool_executions_total{status="error"} 1' in body
    assert "portico_tool_execution_duration_seconds_count 2" in body
    # /metrics 自体は HTTP カウンターに計上しない
    assert 'path="/metrics"' not in body


def test_rfc9457_problem_json_error_responses(monkeypatch):
    """401 / 404 / 422 エラーが RFC 9457 (application/problem+json) 形式で返ること"""
    monkeypatch.setattr("portico.api.deps.ADMIN_API_KEY", "test-admin-secret")

    res_401 = client.get("/v1/admin/servers")
    assert res_401.status_code == 401
    assert res_401.headers["content-type"].startswith("application/problem+json")
    body_401 = res_401.json()
    assert body_401["status"] == 401
    assert body_401["title"] == "Unauthorized"
    assert "detail" in body_401

    res_404 = client.get("/nonexistent-endpoint")
    assert res_404.status_code == 404
    assert res_404.headers["content-type"].startswith("application/problem+json")
    body_404 = res_404.json()
    assert body_404["status"] == 404
    assert body_404["title"] == "Not Found"
    assert "detail" in body_404

    res_422 = client.post("/v1/servers", json={"invalid": True})
    assert res_422.status_code == 422
    assert res_422.headers["content-type"].startswith("application/problem+json")
    body_422 = res_422.json()
    assert body_422["status"] == 422
    assert body_422["title"] == "Unprocessable Content" or body_422["title"] == "Unprocessable Entity"
    assert isinstance(body_422["detail"], list)
    assert body_422["errors"] == body_422["detail"]
