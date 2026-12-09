from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from ucm_accept.engine.base import Endpoint
from ucm_accept.engine.chat import ChatClient

DEAD_PROXY = "http://127.0.0.1:9"  # 端口 9 没人监听，连接必失败


class _StubHandler(BaseHTTPRequestHandler):
    """最小 OpenAI 兼容桩：/v1/models + /v1/chat/completions。"""

    protocol_version = "HTTP/1.1"

    def log_message(self, *args) -> None:  # noqa: A003 - 测试里静音
        pass

    def _send(self, payload: dict, status: int = 200) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802
        if self.path.rstrip("/").endswith("/models"):
            self._send({"object": "list",
                        "data": [{"id": "stub-model", "max_model_len": 32768}]})
        else:
            self._send({"error": "not found"}, 404)

    def do_POST(self) -> None:  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        if length:
            self.rfile.read(length)
        self._send({
            "id": "chatcmpl-stub",
            "choices": [{"index": 0,
                         "message": {"role": "assistant", "content": "pong"},
                         "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        })


@pytest.fixture
def stub_base_url() -> str:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _StubHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}/v1"
    finally:
        server.shutdown()
        server.server_close()


def _dead_proxy_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
        monkeypatch.setenv(name, DEAD_PROXY)
    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.delenv(name, raising=False)


def test_probe_really_connects_with_dead_proxy(stub_base_url: str,
                                               monkeypatch: pytest.MonkeyPatch):
    """真实发一次请求：环境挂着打不通的代理，no_proxy=True 必须照样直连成功。

    只断言 opener 里有没有 ProxyHandler 是不够的——v1.5.5 就是构造对了、
    一发请求就 TypeError（OpenerDirector.open 不接受 context 关键字）。
    """
    _dead_proxy_env(monkeypatch)
    client = ChatClient(Endpoint(base_url=stub_base_url, model="stub-model", no_proxy=True))
    result = client.probe()
    assert result.connected, result.message
    assert result.context_window == 32768


def test_chat_really_connects_with_dead_proxy(stub_base_url: str,
                                              monkeypatch: pytest.MonkeyPatch):
    """对话请求同样走直连（POST 路径与 GET 路径共用 _request）。"""
    _dead_proxy_env(monkeypatch)
    client = ChatClient(Endpoint(base_url=stub_base_url, model="stub-model", no_proxy=True))
    response = client.chat([{"role": "user", "content": "ping"}], max_tokens=1)
    assert response.content == "pong"


def test_probe_without_bypass_hits_dead_proxy(stub_base_url: str,
                                              monkeypatch: pytest.MonkeyPatch):
    """对照：no_proxy=False 时走系统代理，打不通就该判不连通。"""
    _dead_proxy_env(monkeypatch)
    client = ChatClient(Endpoint(base_url=stub_base_url, model="stub-model", no_proxy=False))
    result = client.probe()
    assert not result.connected, "no_proxy=False 应被死代理拦住"
