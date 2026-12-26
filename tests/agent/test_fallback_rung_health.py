"""Regression for #176659: a recently failed fallback rung is not repaid every turn."""

from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import threading
from types import SimpleNamespace

import pytest

from agent.error_classifier import FailoverReason
from agent.fallback_cooldown import (
    _fallback_rung_key,
    _fallback_rung_skip_text,
    _remember_active_fallback_failure,
)
from hermes_cli.fallback_config import apply_fallback_chain_to_agent
from run_agent import AIAgent


class _Provider(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        model = body.get("model")
        if not model:
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self.server.calls[model] += 1
        if model in self.server.unhealthy_models:
            data = json.dumps({
                "error": {
                    "message": f"{model} is rate limited",
                    "type": "rate_limit_error",
                    "code": "rate_limit_exceeded",
                }
            }).encode()
            self.send_response(429)
            self.send_header("Content-Type", "application/json")
            self.send_header("Retry-After", "0")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        chunks = [
            {"choices": [{"index": 0, "delta": {"role": "assistant", "content": "ok"}, "finish_reason": None}]},
            {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
        ]
        data = b"".join(
            b"data: " + json.dumps({
                "id": "x", "object": "chat.completion.chunk", "created": 0, "model": model, **chunk,
            }).encode() + b"\n\n"
            for chunk in chunks
        ) + b"data: [DONE]\n\n"
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


@pytest.fixture
def failed_rung_agent():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Provider)
    server.calls = Counter()
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_port}/v1"
    server.unhealthy_models = {"primary-model", "fallback-a"}
    shown = []
    agent = AIAgent(
        model="primary-model",
        provider="custom",
        base_url=url,
        api_key="test-key",
        api_mode="chat_completions",
        fallback_model=[
            {
                "provider": "custom", "model": "fallback-a", "base_url": url,
                "api_key": "test-key", "api_mode": "chat_completions",
            },
            {
                "provider": "custom", "model": "fallback-b", "base_url": url,
                "api_key": "test-key", "api_mode": "chat_completions",
            },
        ],
        enabled_toolsets=[],
        quiet_mode=True,
        skip_context_files=True,
        skip_memory=True,
        status_callback=lambda _kind, text: shown.append(str(text)),
    )
    agent.compression_enabled = False
    yield agent, server, shown
    server.shutdown()
    server.server_close()


def _turn(agent):
    result = agent.run_conversation("check", conversation_history=[])
    assert result["final_response"] == "ok"


def test_recently_rate_limited_rung_is_skipped_until_it_recovers(
    failed_rung_agent, monkeypatch,
):
    agent, server, shown = failed_rung_agent
    clock = [1_000.0]
    monkeypatch.setattr("hermes_time.deadline_clock", lambda: clock[0])

    _turn(agent)
    first_rung_calls = server.calls["fallback-a"]
    assert first_rung_calls > 0

    agent._rate_limited_until = 0
    shown.clear()
    _turn(agent)

    assert server.calls["fallback-a"] == first_rung_calls
    assert any(
        "Skipped:" in notice and "fallback-a via custom" in notice
        for notice in shown
    )

    clock[0] += 601
    server.unhealthy_models.remove("fallback-a")
    agent._rate_limited_until = 0
    _turn(agent)

    assert server.calls["fallback-a"] == first_rung_calls + 1
    assert agent.model == "fallback-a"
    assert not agent._fallback_rung_health


@pytest.mark.parametrize(
    ("reason", "skip_fragment"),
    [
        (FailoverReason.rate_limit, "retry in ~10 min"),
        (FailoverReason.server_error, "retry in ~5 min"),
        (FailoverReason.timeout, "retry in ~5 min"),
        (FailoverReason.auth_permanent, "until fallback config changes"),
        (FailoverReason.billing, "until fallback config changes"),
    ],
)
def test_only_route_health_failures_bench_a_fallback_rung(
    monkeypatch, reason, skip_fragment,
):
    entry = {
        "provider": "custom", "model": "fallback-a", "base_url": "https://a.example/v1",
    }
    agent = SimpleNamespace(
        _active_fallback_key=_fallback_rung_key(entry),
        _fallback_rung_health={},
    )
    monkeypatch.setattr("hermes_time.deadline_clock", lambda: 1_000.0)

    _remember_active_fallback_failure(agent, reason)

    assert skip_fragment in _fallback_rung_skip_text(agent, entry)


def test_request_specific_failure_does_not_bench_the_rung(monkeypatch):
    entry = {
        "provider": "custom", "model": "fallback-a", "base_url": "https://a.example/v1",
    }
    agent = SimpleNamespace(
        _active_fallback_key=_fallback_rung_key(entry),
        _fallback_rung_health={},
    )
    monkeypatch.setattr("hermes_time.deadline_clock", lambda: 1_000.0)

    _remember_active_fallback_failure(agent, FailoverReason.content_policy_blocked)

    assert _fallback_rung_skip_text(agent, entry) is None


def test_chain_edit_re_admits_a_sticky_auth_failure(monkeypatch):
    entry = {
        "provider": "custom", "model": "fallback-a", "base_url": "https://a.example/v1",
    }
    agent = SimpleNamespace(
        _active_fallback_key=_fallback_rung_key(entry),
        _fallback_rung_health={},
        _fallback_chain=[entry],
        _fallback_model=entry,
        _fallback_index=0,
        _fallback_activated=False,
        _rate_limited_until=0,
        _unavailable_fallback_keys=set(),
    )
    monkeypatch.setattr("hermes_time.deadline_clock", lambda: 1_000.0)
    _remember_active_fallback_failure(agent, FailoverReason.auth_permanent)
    assert _fallback_rung_skip_text(agent, entry) is not None

    changed = [{**entry, "api_key": "replacement-key"}]
    apply_fallback_chain_to_agent(agent, changed)

    assert _fallback_rung_skip_text(agent, changed[0]) is None
