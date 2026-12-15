# Copyright Alejandro Martínez Corriá and the Thinkube contributors
# SPDX-License-Identifier: MIT

"""The scoring service: scores AI system outputs against references."""

import os
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator

import anyio.from_thread
import httpx
from fastapi import Depends, FastAPI, Header, HTTPException, Request
from pydantic import BaseModel

from app.auth import require_thinkube_token
from app.answers import NORMALISATION, score_answers
from app.classification import score_classification
from app.compare import ACCEPTED_METRICS, compare_segment_scores, compare_systems, check_run
from app.gateway import gateway_client, score_segments, served_names, single_references
from app.rouge_metrics import ROUGE_METRICS, score_rouge
from app.retrieval import DEFINITIONS, score_retrieval
from app.sacrebleu_metrics import SACREBLEU_METRICS, score_sacrebleu
from app.settings import control_url, gateway_url

TEXT_METRICS = SACREBLEU_METRICS | ROUGE_METRICS



@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Refuses to start without THINKUBE_CONTROL_URL or LLM_GATEWAY_URL."""
    app.state.control_url = control_url(os.environ)
    app.state.gateway_url = gateway_url(os.environ)
    yield


app = FastAPI(title="Thinkube scoring", lifespan=lifespan)

# Every route but /health carries this; the documentation stays open.
AUTH = [Depends(require_thinkube_token)]


@app.get("/health")
def health() -> dict:
    """Answers when the service is up; the platform's health check calls it."""
    return {"status": "ok"}


class TextScoreRequest(BaseModel):
    hypotheses: list[str]
    references: list[list[str]]
    metrics: list[str]
    # The source of each hypothesis, for the model metrics that read it.
    sources: list[str] | None = None
    # True: a model metric's answer also holds the score of each hypothesis.
    segments: bool = False


class MetricScore(BaseModel):
    score: float
    provenance: str
    # Model metrics only: the hypotheses whose inputs the model's encoder cut.
    truncated: int | None = None
    # Model metrics, when the request asks for segments: each hypothesis's score, in order.
    segment_scores: list[float] | None = None


class TextScoreResponse(BaseModel):
    metrics: dict[str, MetricScore]


def _model_metrics(
    names: list[str],
    request: Request,
    client: httpx.Client,
    authorization: str,
) -> set[str]:
    """The names, among those that are not the service's own metrics, that
    the LLM gateway lists as a model or an alias. Asks the gateway only when
    there is such a name."""
    asked = [n for n in names if n not in TEXT_METRICS and n not in ACCEPTED_METRICS]
    if not asked:
        return set()
    return set(asked) & served_names(request.app.state.gateway_url, client, authorization)


def _check_sources(sources: list[str] | None, count: int) -> None:
    if sources is not None and len(sources) != count:
        raise HTTPException(
            status_code=422,
            detail=(
                f"the number of sources ({len(sources)}) must match the "
                f"number of hypotheses ({count})"
            ),
        )


@app.post("/api/v1/text", dependencies=AUTH, response_model_exclude_none=True)
def score_text(
    request: TextScoreRequest,
    http_request: Request,
    authorization: str | None = Header(None),
    gateway: httpx.Client = Depends(gateway_client),
) -> TextScoreResponse:
    """Scores a corpus of hypotheses against their references.

    `references[i]` is the list of references for `hypotheses[i]`, of
    length one when there is a single reference. Answers one corpus score
    per metric asked, each paired with what produced it. A metric that is
    not one of the service's own is a translation quality model the LLM
    gateway serves (such as `comet`); `sources` go to it, and `references`
    may be empty when only such metrics are asked.
    """
    if not request.hypotheses:
        raise HTTPException(status_code=422, detail="hypotheses must not be empty")

    if not request.metrics:
        raise HTTPException(
            status_code=422,
            detail="metrics must not be empty: send at least one metric",
        )

    own = [name for name in request.metrics if name in TEXT_METRICS]
    if (own or request.references) and len(request.references) != len(request.hypotheses):
        raise HTTPException(
            status_code=422,
            detail=(
                "the number of reference groups "
                f"({len(request.references)}) must match the number of "
                f"hypotheses ({len(request.hypotheses)})"
            ),
        )

    for position, group in enumerate(request.references):
        if not group:
            raise HTTPException(
                status_code=422,
                detail=(
                    f"reference group at position {position} (counting from "
                    "0) is empty: send at least one reference per item"
                ),
            )

    _check_sources(request.sources, len(request.hypotheses))

    models = _model_metrics(request.metrics, http_request, gateway, authorization)
    unknown = [name for name in request.metrics if name not in TEXT_METRICS and name not in models]
    if unknown:
        raise HTTPException(
            status_code=422,
            detail=(
                f"unknown metric(s) requested: {', '.join(unknown)}; a metric "
                f"is one of {', '.join(sorted(TEXT_METRICS))}, or a translation "
                "quality model the LLM gateway serves, such as comet"
            ),
        )
    for name in models:
        single_references(name, request.references)

    scores: dict[str, MetricScore] = {}
    for name in request.metrics:
        if name in models:
            result = score_segments(
                http_request.app.state.gateway_url, gateway, authorization, name,
                request.hypotheses, request.sources,
                single_references(name, request.references),
                caller_gone=lambda: anyio.from_thread.run(http_request.is_disconnected),
            )
            scores[name] = MetricScore(
                score=result.system_score,
                provenance=result.provenance,
                truncated=result.truncated,
                segment_scores=result.scores if request.segments else None,
            )
            continue
        if name in SACREBLEU_METRICS:
            value, provenance = score_sacrebleu(
                name, request.hypotheses, request.references
            )
        else:
            value, provenance = score_rouge(
                name, request.hypotheses, request.references
            )
        scores[name] = MetricScore(score=value, provenance=provenance)

    return TextScoreResponse(metrics=scores)


class AnswersItem(BaseModel):
    prediction: str
    answers: list[str]


class AnswersRequest(BaseModel):
    items: list[AnswersItem]


class AnswersResponse(BaseModel):
    exact_match: float
    token_f1: float
    count: int
    normalisation: str


@app.post("/api/v1/answers", dependencies=AUTH)
def score_answers_route(payload: AnswersRequest) -> AnswersResponse:
    """Scores a set of predictions against their accepted answers.

    Each item pairs a prediction with the answers accepted for it.
    Answers with the set's exact match and token F1, on the 0-100
    scale SQuAD reports, the number of predictions scored, and the
    normalisation that was applied.
    """
    if not payload.items:
        raise HTTPException(status_code=422, detail="items must not be empty")

    for position, item in enumerate(payload.items):
        if not item.answers:
            raise HTTPException(
                status_code=422,
                detail=(
                    f"item at position {position} (counting from 0) has no "
                    "accepted answers: send at least one answer per item"
                ),
            )

    scores = score_answers(
        [(item.prediction, item.answers) for item in payload.items]
    )

    return AnswersResponse(
        exact_match=scores["exact_match"],
        token_f1=scores["token_f1"],
        count=scores["count"],
        normalisation=NORMALISATION,
    )


class ClassificationRequest(BaseModel):
    # Absent fields default to empty so the route can refuse them in one
    # message that says what to send.
    predicted: list[str] = []
    true_labels: list[str] = []


class LabelScore(BaseModel):
    precision: float
    recall: float
    f1: float


class ClassificationResponse(BaseModel):
    accuracy: float
    per_label: dict[str, LabelScore]
    macro: LabelScore
    micro: LabelScore
    labels: list[str]
    confusion_matrix: list[list[int]]
    statement: str


@app.post("/api/v1/classification", dependencies=AUTH)
def score_classification_route(
    payload: ClassificationRequest,
) -> ClassificationResponse:
    """Scores predicted labels against true labels.

    Answers accuracy, per-label precision, recall and F1, their macro and
    micro averages, and the confusion matrix with the label order it is
    written in. Nothing of the request is kept.
    """
    if not payload.predicted or not payload.true_labels:
        raise HTTPException(
            status_code=422,
            detail=(
                "predicted and true_labels are both required (true labels "
                "are sent as 'true_labels'); each must be a non-empty list "
                "of the same length"
            ),
        )

    try:
        scores = score_classification(payload.predicted, payload.true_labels)
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error))

    return ClassificationResponse(**scores)


class CompareRequest(BaseModel):
    hypotheses_a: list[str] = []
    hypotheses_b: list[str] = []
    references: list[list[str]] = []
    # The source of each item, for the model metrics that read it.
    sources: list[str] | None = None
    metric: str
    # Any, so a bad sample count or seed is refused with a 422 that says what
    # to send. No default: a request without a seed is refused.
    samples: Any
    seed: Any
    # Per-item scores of a model metric, from /api/v1/text with segments, in
    # place of the outputs: the samples resample them and no model is asked.
    # `provenance` then says what produced them.
    scores_a: list[float] | None = None
    scores_b: list[float] | None = None
    provenance: str | None = None


class IntervalScore(BaseModel):
    score: float
    lower: float
    upper: float


class CompareResponse(BaseModel):
    metric: str
    samples: int
    seed: int
    system_a: IntervalScore
    system_b: IntervalScore
    difference: IntervalScore
    share_a_beats_b: float
    significant: bool
    provenance: str
    method: str


@app.post("/api/v1/compare", dependencies=AUTH)
def compare_route(
    payload: CompareRequest,
    http_request: Request,
    authorization: str | None = Header(None),
    gateway: httpx.Client = Depends(gateway_client),
) -> CompareResponse:
    """Compares two systems on one metric by paired bootstrap.

    Answers each system's score with its 95% interval, the difference
    (first minus second) with its interval, the share of samples in which
    the first beats the second, the significance, the provenance of the
    metric and the method. Nothing of the request is kept. A metric that is
    not one of the service's own is a translation quality model the LLM
    gateway serves (such as `comet`): each system's items are scored once
    by the model, and the samples resample those scores.
    """
    if payload.scores_a is not None or payload.scores_b is not None:
        if payload.scores_a is None or payload.scores_b is None:
            raise HTTPException(status_code=422, detail="send both scores_a and scores_b")
        if payload.hypotheses_a or payload.hypotheses_b or payload.references:
            raise HTTPException(
                status_code=422,
                detail="send either scores (scores_a, scores_b) or outputs to score, not both")
        if not payload.provenance:
            raise HTTPException(
                status_code=422,
                detail="provenance is required with scores: send what produced them, as /api/v1/text names it")
        try:
            check_run([""] * len(payload.scores_a), [""] * len(payload.scores_b), [],
                      payload.samples, payload.seed, references_required=False)
        except ValueError as error:
            raise HTTPException(status_code=422, detail=str(error).replace("outputs", "scores"))
        return CompareResponse(**compare_segment_scores(
            payload.metric, payload.scores_a, payload.scores_b, payload.samples, payload.seed,
            payload.provenance))

    if payload.metric not in ACCEPTED_METRICS:
        try:
            check_run(payload.hypotheses_a, payload.hypotheses_b, payload.references,
                      payload.samples, payload.seed, references_required=False)
        except ValueError as error:
            raise HTTPException(status_code=422, detail=str(error))
        _check_sources(payload.sources, len(payload.hypotheses_a))
        if payload.metric not in _model_metrics([payload.metric], http_request, gateway, authorization):
            raise HTTPException(
                status_code=422,
                detail=(
                    f"unknown metric '{payload.metric}': send one of "
                    f"{', '.join(ACCEPTED_METRICS)}, or a translation quality "
                    "model the LLM gateway serves, such as comet"
                ),
            )
        references = single_references(payload.metric, payload.references)
        url = http_request.app.state.gateway_url
        gone = lambda: anyio.from_thread.run(http_request.is_disconnected)  # noqa: E731
        a = score_segments(url, gateway, authorization, payload.metric,
                           payload.hypotheses_a, payload.sources, references, caller_gone=gone)
        b = score_segments(url, gateway, authorization, payload.metric,
                           payload.hypotheses_b, payload.sources, references, caller_gone=gone)
        return CompareResponse(**compare_segment_scores(
            payload.metric, a.scores, b.scores, payload.samples, payload.seed, a.provenance))

    try:
        result = compare_systems(
            payload.metric,
            payload.hypotheses_a,
            payload.hypotheses_b,
            payload.references,
            payload.samples,
            payload.seed,
        )
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error))

    return CompareResponse(**result)


class RelevantId(BaseModel):
    id: str
    grade: float = 1.0


class RetrievalQuery(BaseModel):
    retrieved: list[str]
    relevant: list[RelevantId]


class RetrievalRequest(BaseModel):
    queries: list[RetrievalQuery]
    k: list[int]


class RetrievalResponse(BaseModel):
    recall_at_k: dict[int, float]
    precision_at_k: dict[int, float]
    ndcg_at_k: dict[int, float]
    mrr: float
    count: int
    definitions: str


@app.post("/api/v1/retrieval", dependencies=AUTH)
def score_retrieval_route(payload: RetrievalRequest) -> RetrievalResponse:
    """Scores ranked ids against relevant ids, per query, averaged.

    Answers recall@k, precision@k and nDCG@k for each cut-off asked, MRR,
    the number of queries scored and the definitions used. Nothing of the
    request is kept.
    """
    if not payload.queries:
        raise HTTPException(
            status_code=422,
            detail="queries must not be empty: send at least one query",
        )
    if not payload.k:
        raise HTTPException(
            status_code=422,
            detail="k must not be empty: send at least one cut-off",
        )

    try:
        scores = score_retrieval(
            [
                (query.retrieved, {r.id: r.grade for r in query.relevant})
                for query in payload.queries
            ],
            payload.k,
        )
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error))

    return RetrievalResponse(**scores, definitions=DEFINITIONS)
