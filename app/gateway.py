# Copyright Alejandro Martínez Corriá and the Thinkube contributors
# SPDX-License-Identifier: MIT

"""Model metrics: translation quality models (COMET) the LLM gateway serves.

A metric that is not one of the service's own is the name of a model, or of a
model's alias, that the LLM gateway lists, such as `comet`. Its scores come
from the gateway's POST /v1/translation-quality, which answers a score per
hypothesis, the system score (their mean), how many inputs the model's
encoder cut, and what produced the scores. The caller's token is sent on to
the gateway, which checks it with Thinkube Control as this service does.
"""

from dataclasses import dataclass
from typing import Callable

import httpx
from fastapi import HTTPException

MODELS_PATH = "/v1/models"
QUALITY_PATH = "/v1/translation-quality"
# Hypotheses per request to the gateway: the gateway waits a limited time for its backend, and a large model
# (XCOMET-XL) scores a few hundred items in a minute or two
PART = 200


@dataclass
class SegmentScores:
    scores: list[float]
    system_score: float
    truncated: int
    provenance: str


def gateway_client():
    """A fresh HTTP client for one request's calls to the gateway.

    A model scores about a thousand paragraphs in minutes, not seconds.
    """
    client = httpx.Client(timeout=900.0)
    try:
        yield client
    finally:
        client.close()


def _unavailable(detail: str) -> HTTPException:
    return HTTPException(status_code=503, detail=f"The LLM gateway is unavailable: {detail}")


def _answer_text(response: httpx.Response) -> str:
    try:
        body = response.json()
    except ValueError:
        return response.text[:500]
    if isinstance(body, dict):
        error = body.get("error")
        if isinstance(error, dict) and error.get("message"):
            return str(error["message"])
        if body.get("detail"):
            return str(body["detail"])
    return response.text[:500]


def served_names(gateway_url: str, client: httpx.Client, authorization: str) -> set[str]:
    """The model ids and aliases the gateway lists."""
    try:
        response = client.get(gateway_url + MODELS_PATH, headers={"Authorization": authorization})
    except httpx.HTTPError as error:
        raise _unavailable(f"{type(error).__name__}: {error}")
    if response.status_code != 200:
        raise _unavailable(f"its model list answered HTTP {response.status_code}: {_answer_text(response)}")
    return {entry["id"] for entry in response.json().get("data", [])}


def score_segments(
    gateway_url: str,
    client: httpx.Client,
    authorization: str,
    metric: str,
    hypotheses: list[str],
    sources: list[str] | None,
    references: list[str] | None,
    caller_gone: Callable[[], bool] = lambda: False,
) -> SegmentScores:
    """Scores each hypothesis with the model the metric names.

    The hypotheses go to the gateway in parts of PART, with their sources and
    references; the system score is the mean of all the per-hypothesis
    scores, as the model's own system score is. A refusal of the gateway or
    the model (a model that is not loaded, an input the model needs or does
    not read) is a 422 carrying its message. Before each part `caller_gone`
    is asked whether the caller closed its connection; when it did, no more
    parts are sent, so a stopped caller does not keep the model busy.
    """
    starts = range(0, len(hypotheses), PART)
    parts = []
    for done, start in enumerate(starts):
        if caller_gone():
            raise HTTPException(status_code=499, detail=f"the caller closed the connection: the metric {metric} "
                                                        f"stopped after {done} of {len(starts)} parts")
        parts.append(_score_part(gateway_url, client, authorization, metric, hypotheses[start:start + PART],
                                 None if sources is None else sources[start:start + PART],
                                 None if references is None else references[start:start + PART]))
    provenances = {p.provenance for p in parts}
    if len(provenances) > 1:
        raise HTTPException(status_code=502, detail=f"the metric {metric} was answered by different models while "
                                                    f"one request was scored: {sorted(provenances)}")
    scores = [score for p in parts for score in p.scores]
    return SegmentScores(scores=scores, system_score=sum(scores) / len(scores),
                         truncated=sum(p.truncated for p in parts), provenance=parts[0].provenance)


def _score_part(gateway_url, client, authorization, metric, hypotheses, sources, references) -> SegmentScores:
    """One request of score_segments to the gateway."""
    body: dict = {"model": metric, "hypotheses": hypotheses}
    if sources is not None:
        body["sources"] = sources
    if references is not None:
        body["references"] = references
    try:
        response = client.post(gateway_url + QUALITY_PATH, json=body,
                               headers={"Authorization": authorization})
    except httpx.HTTPError as error:
        raise _unavailable(f"{type(error).__name__}: {error}")
    if response.status_code >= 500:
        raise HTTPException(
            status_code=502,
            detail=f"The LLM gateway answered HTTP {response.status_code} for the metric {metric}: "
                   f"{_answer_text(response)}",
        )
    if response.status_code != 200:
        raise HTTPException(
            status_code=422,
            detail=f"the metric {metric} was refused by the LLM gateway (HTTP "
                   f"{response.status_code}): {_answer_text(response)}",
        )
    answer = response.json()
    return SegmentScores(
        scores=[float(s) for s in answer["scores"]],
        system_score=float(answer["system_score"]),
        truncated=int(answer["truncated"]),
        provenance=str(answer["provenance"]),
    )


def single_references(metric: str, references: list[list[str]]) -> list[str] | None:
    """The one reference per item a model metric takes; None when none are sent."""
    if not references:
        return None
    for position, group in enumerate(references):
        if len(group) != 1:
            raise HTTPException(
                status_code=422,
                detail=(
                    f"the metric {metric} takes one reference per item; the "
                    f"reference group at position {position} (counting from 0) "
                    f"has {len(group)}"
                ),
            )
    return [group[0] for group in references]
