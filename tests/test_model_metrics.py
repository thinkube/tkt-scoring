# Copyright Alejandro Martínez Corriá and the Thinkube contributors
# SPDX-License-Identifier: MIT

import json

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.settings import gateway_url

HYPS = ["el gato", "un perro", "la casa"]
SRCS = ["the cat", "a dog", "the house"]
REFS = [["el gato"], ["el perro"], ["la casa"]]


@pytest.fixture
def client():
    with TestClient(app) as c:
        yield c


@pytest.fixture
def comet(fake_gateway):
    """The gateway lists comet, which scores 0.9 where hypothesis and
    reference are equal and 0.5 elsewhere."""
    fake_gateway.models = ["Unbabel/wmt22-comet-da", "comet"]
    fake_gateway.quality["comet"] = lambda body: [
        0.9 if h == r else 0.5 for h, r in zip(body["hypotheses"], body["references"])]
    return fake_gateway


def _quality_calls(fake):
    return [json.loads(c.content) for c in fake.calls if c.url.path == "/v1/translation-quality"]


# The LLM gateway's address is required, as Control's is.
def test_the_gateway_address_is_required():
    with pytest.raises(ValueError, match="LLM_GATEWAY_URL"):
        gateway_url({})
    assert gateway_url({"LLM_GATEWAY_URL": "https://llm.example.org/"}) == "https://llm.example.org"


# A metric the gateway lists is scored by its model, with the sources, one
# reference per item and the caller's token; the answer carries the model's
# system score, its provenance and how many inputs it cut.
def test_text_scores_a_model_metric_through_the_gateway(client, comet):
    res = client.post("/api/v1/text", headers={"Authorization": "Bearer tk_caller"}, json={
        "hypotheses": HYPS, "references": REFS, "sources": SRCS, "metrics": ["chrf", "comet"]})
    assert res.status_code == 200, res.text
    metric = res.json()["metrics"]["comet"]
    assert metric["score"] == pytest.approx((0.9 + 0.5 + 0.9) / 3)
    assert metric["provenance"] == "comet (MLflow version 1)"
    assert metric["truncated"] == 0
    assert "truncated" not in res.json()["metrics"]["chrf"]
    sent = _quality_calls(comet)
    assert sent == [{"model": "comet", "hypotheses": HYPS, "sources": SRCS,
                     "references": ["el gato", "el perro", "la casa"]}]
    assert all(c.headers["Authorization"] == "Bearer tk_caller" for c in comet.calls)


# A large set goes to the gateway in parts of PART hypotheses, each with its
# own sources and references; the scores come back in order, and the system
# score is the mean over all of them.
def test_a_large_set_is_scored_in_parts(client, comet, monkeypatch):
    from app import gateway

    monkeypatch.setattr(gateway, "PART", 2)
    hyps = HYPS + ["el gato"]
    refs = REFS + [["un gato"]]
    res = client.post("/api/v1/text", headers={"Authorization": "Bearer tk_caller"}, json={
        "hypotheses": hyps, "references": refs, "sources": SRCS + ["a cat"], "metrics": ["comet"]})
    assert res.status_code == 200, res.text
    assert res.json()["metrics"]["comet"]["score"] == pytest.approx((0.9 + 0.5 + 0.9 + 0.5) / 4)
    sent = _quality_calls(comet)
    assert [c["hypotheses"] for c in sent] == [hyps[:2], hyps[2:]]
    assert [c["sources"] for c in sent] == [SRCS[:2], [SRCS[2], "a cat"]]
    assert [c["references"] for c in sent] == [["el gato", "el perro"], ["la casa", "un gato"]]


# A name the gateway does not list is an unknown metric, and nothing is scored.
def test_text_refuses_a_name_the_gateway_does_not_list(client, fake_gateway):
    res = client.post("/api/v1/text", json={
        "hypotheses": HYPS, "references": REFS, "sources": SRCS, "metrics": ["comet"]})
    assert res.status_code == 422
    assert "unknown metric(s) requested: comet" in res.json()["detail"]
    assert _quality_calls(fake_gateway) == []


# The service's own metrics never ask the gateway.
def test_own_metrics_do_not_ask_the_gateway(client, fake_gateway):
    res = client.post("/api/v1/text", json={"hypotheses": HYPS, "references": REFS, "metrics": ["bleu"]})
    assert res.status_code == 200
    assert fake_gateway.calls == []


# A model metric reads one reference per item.
def test_a_model_metric_refuses_several_references_per_item(client, comet):
    refs = [["el gato", "un gato"], ["el perro"], ["la casa"]]
    res = client.post("/api/v1/text", json={
        "hypotheses": HYPS, "references": refs, "sources": SRCS, "metrics": ["comet"]})
    assert res.status_code == 422
    assert "one reference per item" in res.json()["detail"]
    assert _quality_calls(comet) == []


# A model that reads no reference (quality estimation) is asked with empty
# references, and none are sent on.
def test_a_model_metric_without_references(client, fake_gateway):
    fake_gateway.models = ["cometkiwi"]
    fake_gateway.quality["cometkiwi"] = lambda body: [0.7 for _ in body["hypotheses"]]
    res = client.post("/api/v1/text", json={
        "hypotheses": HYPS, "references": [], "sources": SRCS, "metrics": ["cometkiwi"]})
    assert res.status_code == 200, res.text
    assert "references" not in _quality_calls(fake_gateway)[0]


# Sources must line up with the hypotheses.
def test_sources_must_line_up(client, comet):
    res = client.post("/api/v1/text", json={
        "hypotheses": HYPS, "references": REFS, "sources": SRCS[:2], "metrics": ["comet"]})
    assert res.status_code == 422
    assert "sources (2)" in res.json()["detail"]


# The model's refusal (here: no sources for a model that reads them) reaches
# the caller as a 422 with its message.
def test_the_models_refusal_is_passed_on(client, fake_gateway):
    fake_gateway.models = ["comet"]
    fake_gateway.quality["comet"] = (400, "Unbabel/wmt22-comet-da reads the source of each hypothesis: send sources")
    res = client.post("/api/v1/text", json={"hypotheses": HYPS, "references": REFS, "metrics": ["comet"]})
    assert res.status_code == 422
    assert "send sources" in res.json()["detail"]


# A gateway that cannot be reached is a 503 that says so.
def test_an_unreachable_gateway_is_a_503(client, fake_gateway):
    import httpx
    from app.gateway import gateway_client

    def broken(request):
        raise httpx.ConnectError("refused")

    app.dependency_overrides[gateway_client] = lambda: httpx.Client(transport=httpx.MockTransport(broken))
    res = client.post("/api/v1/text", json={"hypotheses": HYPS, "references": REFS, "metrics": ["comet"]})
    assert res.status_code == 503
    assert "LLM gateway" in res.json()["detail"]


# Compare scores each system once through the model and bootstraps the
# per-item scores: the first system, right on every item, beats the second.
def test_compare_bootstraps_a_model_metrics_item_scores(client, comet):
    res = client.post("/api/v1/compare", json={
        "hypotheses_a": ["el gato", "el perro", "la casa"], "hypotheses_b": HYPS,
        "references": REFS, "sources": SRCS, "metric": "comet", "samples": 200, "seed": 7})
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["system_a"]["score"] == pytest.approx(0.9)
    assert body["system_b"]["score"] == pytest.approx((0.9 + 0.5 + 0.9) / 3)
    assert body["difference"]["score"] == pytest.approx(0.4 / 3)
    assert body["provenance"] == "comet (MLflow version 1)"
    assert len(_quality_calls(comet)) == 2
    assert 0 < body["share_a_beats_b"] <= 1


# A compare whose caller closed its connection sends the model no part.
def test_compare_sends_no_part_for_a_gone_caller(client, comet, monkeypatch):
    from starlette.requests import Request

    async def gone(self):
        return True

    monkeypatch.setattr(Request, "is_disconnected", gone)
    res = client.post("/api/v1/compare", json={
        "hypotheses_a": ["el gato", "el perro", "la casa"], "hypotheses_b": HYPS,
        "references": REFS, "sources": SRCS, "metric": "comet", "samples": 200, "seed": 7})
    assert res.status_code == 499, res.text
    assert _quality_calls(comet) == []


# The same seed gives the same numbers.
def test_compare_with_a_model_metric_is_repeatable(client, comet):
    payload = {"hypotheses_a": ["el gato", "el perro", "la casa"], "hypotheses_b": HYPS,
               "references": REFS, "sources": SRCS, "metric": "comet", "samples": 100, "seed": 3}
    first = client.post("/api/v1/compare", json=payload).json()
    second = client.post("/api/v1/compare", json=payload).json()
    assert first == second


# An unknown compare metric is still refused naming the accepted keys, after
# the gateway was asked.
def test_compare_refuses_a_name_the_gateway_does_not_list(client, fake_gateway):
    res = client.post("/api/v1/compare", json={
        "hypotheses_a": HYPS, "hypotheses_b": HYPS, "references": REFS,
        "metric": "comet", "samples": 10, "seed": 1})
    assert res.status_code == 422
    assert "unknown metric 'comet'" in res.json()["detail"]
    assert "chrf" in res.json()["detail"]


# With segments, a model metric's answer holds each hypothesis's score in order.
def test_text_gives_the_score_of_each_hypothesis_on_request(client, comet):
    res = client.post("/api/v1/text", headers={"Authorization": "Bearer tk_caller"}, json={
        "hypotheses": HYPS, "references": REFS, "sources": SRCS, "metrics": ["comet"], "segments": True})
    assert res.status_code == 200, res.text
    assert res.json()["metrics"]["comet"]["segment_scores"] == pytest.approx([0.9, 0.5, 0.9])
    plain = client.post("/api/v1/text", headers={"Authorization": "Bearer tk_caller"}, json={
        "hypotheses": HYPS, "references": REFS, "sources": SRCS, "metrics": ["comet"]})
    assert "segment_scores" not in plain.json()["metrics"]["comet"]


# Kept per-item scores are compared by the same bootstrap as outputs the model
# scores, and no model is asked.
def test_compare_takes_per_item_scores_and_asks_no_model(client, comet):
    hyps_b = ["el gato", "el perro", "una casa"]
    by_outputs = client.post("/api/v1/compare", headers={"Authorization": "Bearer tk_caller"}, json={
        "hypotheses_a": HYPS, "hypotheses_b": hyps_b, "references": REFS, "sources": SRCS,
        "metric": "comet", "samples": 200, "seed": 13}).json()
    asked = len(comet.calls)
    by_scores = client.post("/api/v1/compare", headers={"Authorization": "Bearer tk_caller"}, json={
        "scores_a": [0.9, 0.5, 0.9], "scores_b": [0.9, 0.9, 0.5], "metric": "comet", "samples": 200,
        "seed": 13, "provenance": by_outputs["provenance"]}).json()
    assert len(comet.calls) == asked
    for key in ("system_a", "system_b", "difference", "share_a_beats_b", "significant", "provenance"):
        assert by_scores[key] == by_outputs[key]


@pytest.mark.parametrize("body, message", [
    ({"scores_a": [0.5]}, "both scores_a and scores_b"),
    ({"scores_a": [0.5], "scores_b": [0.4], "hypotheses_a": ["x"], "hypotheses_b": ["y"]}, "not both"),
    ({"scores_a": [0.5], "scores_b": [0.4]}, "provenance is required"),
    ({"scores_a": [0.5], "scores_b": [0.4, 0.3], "provenance": "comet"}, "same number of scores"),
    ({"scores_a": [], "scores_b": [], "provenance": "comet"}, "scores must not be empty"),
])
def test_compare_with_scores_refuses_what_it_cannot_run(client, body, message):
    res = client.post("/api/v1/compare", headers={"Authorization": "Bearer tk_caller"},
                      json={"metric": "comet", "samples": 10, "seed": 13, **body})
    assert res.status_code == 422
    assert message in res.json()["detail"]


# A caller that closed its connection gets no more parts sent to the model: the
# parts already sent are the only ones the gateway receives.
def test_a_gone_caller_stops_the_parts(comet):
    from app.gateway import PART, score_segments
    asked = []

    def gone():
        asked.append(True)
        return len(asked) > 1

    hyps = ["el gato"] * (PART * 3)
    with comet.client() as http:
        with pytest.raises(Exception) as stopped:
            score_segments("http://gateway", http, "Bearer tk_caller", "comet", hyps, hyps, hyps, caller_gone=gone)
    assert stopped.value.status_code == 499
    assert "stopped after 1 of 3 parts" in stopped.value.detail
    assert len(_quality_calls(comet)) == 1
