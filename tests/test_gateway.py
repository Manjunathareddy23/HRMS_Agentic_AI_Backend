"""The Portkey path through LangChain, exercised against a fake gateway: request shape, caching, parsing and retry."""

import json

import httpx2
import pytest
from pydantic import BaseModel

from app.config import get_settings
from app.llm import gateway, langchain_claude

TOGGLES = dict.fromkeys(("exact_cache", "prompt_cache", "model_routing", "compression"), True)


class Out(BaseModel):
    category: str


@pytest.fixture
def fake_portkey(monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "portkey_api_key", "pk-test")
    monkeypatch.setattr(settings, "portkey_virtual_key", "vk-test")
    calls, replies = [], []

    def handle(request):
        calls.append({"url": str(request.url), "body": json.loads(request.content), "headers": request.headers})
        status, text, cache = replies.pop(0)
        return httpx2.Response(status, headers={"x-portkey-cache-status": cache}, json={
            "id": "msg_1", "type": "message", "role": "assistant", "model": "claude", "stop_reason": "end_turn",
            "content": [{"type": "thinking", "thinking": "...", "signature": "s"}, {"type": "text", "text": text}],
            "usage": {"input_tokens": 100, "output_tokens": 10, "cache_read_input_tokens": 50},
        })

    monkeypatch.setattr(langchain_claude, "TRANSPORT", httpx2.MockTransport(handle))
    return calls, replies


def ask(workload="triage"):
    prompt = gateway.Prompt("You classify.", [{"role": "user", "content": "hi"}], ["policy text"])
    return gateway.complete(workload, prompt, Out, lambda: {}, toggles=TOGGLES, metadata={"agent": "intake_triage"})


def test_request_carries_routing_caching_and_metadata(fake_portkey):
    calls, replies = fake_portkey
    replies.append((200, '{"category": "leave"}', "MISS"))
    result = ask()
    call = calls[0]
    assert call["url"].endswith("/v1/messages") and call["body"]["model"] == "claude-haiku-5-5"
    assert "temperature" not in call["body"] and call["body"]["output_config"] == {"effort": "low"}
    assert all(block["cache_control"] == {"type": "ephemeral"} for block in call["body"]["system"])
    assert json.loads(call["headers"]["x-portkey-config"])["cache"]["mode"] == "simple"
    assert json.loads(call["headers"]["x-portkey-metadata"])["agent"] == "intake_triage"
    assert (result.data.category, result.input_tokens, result.cache_read_tokens) == ("leave", 100, 50)
    assert result.cost_usd > 0 and not result.simulated


def test_older_models_receive_temperature(fake_portkey, monkeypatch):
    calls, replies = fake_portkey
    monkeypatch.setattr(get_settings(), "llm_model_haiku", "claude-haiku-4-5")
    replies.append((200, '{"category": "leave"}', "MISS"))
    ask("faq")
    assert calls[0]["body"]["temperature"] == 0.2 and "output_config" not in calls[0]["body"]


def test_organisation_gateway_uses_its_provider_and_bedrock_pricing(fake_portkey, monkeypatch):
    calls, replies = fake_portkey
    monkeypatch.setattr(get_settings(), "portkey_provider", "@org-bedrock")
    monkeypatch.setattr(get_settings(), "llm_model_haiku", "us.anthropic.claude-haiku-4-5-20251001-v1:0")
    replies.append((200, '{"category": "leave"}', "MISS"))
    result = ask()
    headers = calls[0]["headers"]
    assert headers["x-portkey-provider"] == "@org-bedrock"
    assert "x-portkey-virtual-key" not in headers and "x-api-key" not in headers
    assert calls[0]["body"]["temperature"] == 0.0
    assert result.cost_usd == pytest.approx((100 * 1.0 + 10 * 5.0 + 50 * 0.10) / 1e6 * 1.1)


def test_invalid_output_is_retried_once_and_cache_hits_are_free(fake_portkey):
    calls, replies = fake_portkey
    replies += [(200, "not json", "MISS"), (200, '{"category": "tax"}', "MISS"), (200, '{"category": "tax"}', "HIT")]
    assert ask().data.category == "tax" and len(calls) == 2
    hit = ask()
    assert hit.cache_hit and hit.cost_usd == 0


def test_repeated_gateway_errors_open_the_circuit(fake_portkey):
    _calls, replies = fake_portkey
    replies += [(503, "", "MISS")] * 3
    for _ in range(3):
        with pytest.raises(gateway.LLMUnavailable):
            ask()
    assert gateway.is_degraded()


def test_machine_credentials_are_never_sent_to_the_gateway(fake_portkey, monkeypatch):
    calls, replies = fake_portkey
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-from-the-machine")
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "token-from-the-machine")
    monkeypatch.setattr(get_settings(), "portkey_base_url", "https://gateway.example/v1")
    replies.append((200, '{"category": "leave"}', "MISS"))
    ask()
    assert calls[0]["url"] == "https://gateway.example/v1/messages"
    assert "authorization" not in calls[0]["headers"] and "x-api-key" not in calls[0]["headers"]


def test_direct_anthropic_key_is_sent_when_no_provider_is_configured(fake_portkey, monkeypatch):
    calls, replies = fake_portkey
    monkeypatch.setattr(get_settings(), "portkey_virtual_key", "")
    monkeypatch.setattr(get_settings(), "anthropic_api_key", "sk-ant-test")
    replies.append((200, '{"category": "leave"}', "MISS"))
    ask()
    assert calls[0]["headers"]["x-api-key"] == "sk-ant-test"
    assert calls[0]["headers"]["x-portkey-provider"] == "anthropic"


def test_cut_off_output_is_rejected_not_completed(fake_portkey):
    _calls, replies = fake_portkey
    replies += [(200, '{"category": "lea', "MISS")] * 3
    with pytest.raises(gateway.OutputInvalid):
        ask()
