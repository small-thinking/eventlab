import sys
import types

import pytest

from eventlab.reasoning import build_pipeline


def market(**changes):
    value = {
        "venue": "sample",
        "event": "Will it rain?",
        "title": "Rain",
        "ticker": "RAIN",
        "rules": "Private exchange rules",
        "volume": 200,
        "closes_at": 1_000_000,
        "yes_ask": 0.4,
    }
    value.update(changes)
    return value


def evidence(signal, *, available_at=100, published_at=90, version="1", url="a"):
    return {
        "event": "Will it rain?",
        "source": "fixture",
        "url": url,
        "text": "Forecast",
        "published_at": published_at,
        "available_at": available_at,
        "version": version,
        "signal": signal,
    }


def test_offline_screen_and_point_in_time_versions():
    pipeline = build_pipeline("offline", replay=True)
    assert pipeline.screen(market(volume=99), 100)["action"] == "skip"
    assert pipeline.screen(market(closes_at=100 + 8 * 86400), 100) == {
        "action": "defer",
        "reason": "more than seven days to close",
        "delay_seconds": 3600,
    }
    assert pipeline.screen(market(closes_at=100 + 7 * 86400), 100)["action"] == "research"
    rows = [
        evidence(0.2),
        evidence(0.8, available_at=200, version="2"),
        evidence(0.6, url="b"),
        evidence(0.9, url="c", published_at=200),
    ]
    features = pipeline.research(market(), rows, 100)
    assert [r["url"] for r in features["evidence"]] == ["a", "b"]
    assert features["evidence"][0]["version"] == "1"
    assert pipeline.predict(market(), features, 100) == pytest.approx(0.4)
    assert pipeline.predict(market(), pipeline.research(market(), [], 100), 100) == 0.5
    unknown_publish = evidence(0.9, url="d")
    unknown_publish["published_at"] = None
    assert pipeline.research(market(), [unknown_publish], 100)["evidence"] == []


def test_replay_openai_backend_never_imports_sdk_or_uses_live_source(monkeypatch):
    monkeypatch.setitem(sys.modules, "openai", None)
    pipeline = build_pipeline("openai", replay=True)

    class ForbiddenSource:
        external = True

        def fetch(self, market, now):
            raise AssertionError("network source called in replay")

    pipeline.add_source(ForbiddenSource())
    features = pipeline.research(market(venue="kalshi"), [evidence(0.7)], 100)
    assert pipeline.predict(market(venue="kalshi"), features, 100) == 0.7


def test_mocked_live_sdk_structured_features_and_citations(monkeypatch):
    calls = []

    class Responses:
        def create(self, **kwargs):
            calls.append(("create", kwargs))
            citation = types.SimpleNamespace(
                type="url_citation", url="https://example.com/story", title="Story"
            )
            part = types.SimpleNamespace(
                type="output_text", text="Public reported fact", annotations=[citation]
            )
            item = types.SimpleNamespace(type="message", content=[part])
            return types.SimpleNamespace(output=[item])

        def parse(self, **kwargs):
            calls.append(("parse", kwargs))
            if len([name for name, _ in calls if name == "parse"]) == 1:
                value = {
                    "summary": "Forecast supports rain",
                    "factors_for": ["Forecast"],
                    "factors_against": [],
                    "evidence_ids": ["e1"],
                }
            else:
                value = {"yes_probability": 0.65, "rationale": "Forecast"}
            return types.SimpleNamespace(status="completed", output_parsed=value)

    responses = Responses()
    monkeypatch.setitem(
        sys.modules,
        "openai",
        types.SimpleNamespace(OpenAI=lambda **kwargs: types.SimpleNamespace(responses=responses)),
    )
    monkeypatch.setenv("OPENAI_API_KEY", "test-only")
    monkeypatch.setenv("OPENAI_MODEL", "fallback")
    monkeypatch.setenv("OPENAI_RESEARCH_MODEL", "web")
    monkeypatch.setenv("OPENAI_FEATURE_MODEL", "  ")
    monkeypatch.setenv("OPENAI_PROBABILITY_MODEL", "predictor")
    pipeline = build_pipeline("openai", replay=False)
    item = market(event="opaque-event-id", title="Will the city report rain tomorrow?")
    features = pipeline.research(item, [], 100)
    assert features["citations"][0]["url"] == "https://example.com/story"
    assert features["evidence"][0]["event"] == "opaque-event-id"
    assert features["evidence"][0]["published_at"] is None
    assert features["summary"] == "Forecast supports rain"
    assert pipeline.predict(item, features, 100) == 0.65
    assert [args["model"] for _, args in calls] == ["web", "fallback", "predictor"]
    assert features["stage_models"] == {
        "research": "web",
        "feature": "fallback",
        "probability": "predictor",
    }
    assert calls[0][1]["tools"] == [{"type": "web_search", "search_context_size": "low"}]
    assert "Will the city report rain tomorrow?" in calls[0][1]["input"]
    assert "opaque-event-id" not in str(calls)
    assert "Private exchange rules" not in str(calls)
    assert "yes_ask" not in str(calls)


def test_kalshi_live_fails_before_external_calls(monkeypatch):
    calls = []
    monkeypatch.setitem(
        sys.modules,
        "openai",
        types.SimpleNamespace(
            OpenAI=lambda **kwargs: types.SimpleNamespace(
                responses=types.SimpleNamespace(create=lambda **kwargs: calls.append(kwargs))
            )
        ),
    )
    monkeypatch.setenv("OPENAI_API_KEY", "test-only")
    pipeline = build_pipeline("openai", replay=False)
    with pytest.raises(ValueError, match="Kalshi"):
        pipeline.research(market(venue="kalshi"), [], 100)
    with pytest.raises(ValueError, match="Kalshi"):
        pipeline.screen(market(venue="kalshi", closes_at=1000), 100)
    assert calls == []


def test_empty_live_evidence_does_not_invoke_prediction_model(monkeypatch):
    class Responses:
        def create(self, **kwargs):
            return types.SimpleNamespace(output=[])

        def parse(self, **kwargs):
            raise AssertionError("model called without evidence")

    monkeypatch.setitem(
        sys.modules,
        "openai",
        types.SimpleNamespace(OpenAI=lambda **kwargs: types.SimpleNamespace(responses=Responses())),
    )
    monkeypatch.setenv("OPENAI_API_KEY", "test-only")
    pipeline = build_pipeline("openai", replay=False)
    features = pipeline.research(market(), [], 100)
    assert pipeline.predict(market(), features, 100) == 0.5


def test_live_screen_uses_structured_decision_after_rule_filter(monkeypatch):
    calls = []

    class Responses:
        def parse(self, **kwargs):
            calls.append(kwargs)
            return types.SimpleNamespace(
                status="completed",
                output_parsed={
                    "action": "defer",
                    "reason": "await official announcement",
                    "delay_seconds": 600,
                },
            )

    monkeypatch.setitem(
        sys.modules,
        "openai",
        types.SimpleNamespace(OpenAI=lambda **kwargs: types.SimpleNamespace(responses=Responses())),
    )
    monkeypatch.setenv("OPENAI_API_KEY", "test-only")
    monkeypatch.setenv("OPENAI_SCREENING_MODEL", "triage")
    pipeline = build_pipeline("openai", replay=False)
    assert pipeline.screen(market(volume=50), 100)["action"] == "skip"
    assert calls == []
    decision = pipeline.screen(
        market(event="opaque", title="Will rain be reported?", closes_at=1000), 100
    )
    assert decision == {
        "model": "triage",
        "action": "defer",
        "reason": "await official announcement",
        "delay_seconds": 600,
    }
    assert calls[0]["text_format"].__name__ == "ScreeningDecision"
    assert decision["model"] == calls[0]["model"] == "triage"
    assert "opaque" not in str(calls)


def test_us_question_uses_contract_criteria_without_sending_private_fields():
    from eventlab.reasoning import _public_question

    item = market(venue="polymarket_us", title="Range on Dec 25?", rules="Dec 25, 2026 using BRTI")
    question = _public_question(item)
    assert item["rules"] in question
    assert "0.4" not in question and item["ticker"] not in question
    assert item["rules"] not in _public_question({**item, "venue": "kalshi"})
