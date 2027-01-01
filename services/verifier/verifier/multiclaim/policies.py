"""Compiled policy adapters and compatibility mapping for the 004B contract."""

import json
import re
from dataclasses import dataclass

from pydantic import TypeAdapter

from verifier.contract import SOURCE_URL
from verifier.policy import digest, primary_label, MissingLabel
from verifier.retrieval import Page, RetrievalFailure, RetrievalTimeout

from .contract import (
    ClaimResult,
    Evidence as WireEvidence,
    NumericVersion,
    PYPI_POLICY,
    PYPI_URL,
    PYTHON_POLICY,
)
from .retrieval import MAX_EVIDENCE_BYTES
from .typed_policy import (
    Claim,
    EvidenceAdapter,
    Evaluation,
    Evidence,
    Evaluator,
    Outcome,
    PolicyFailure,
    StaticPolicyRegistry,
    UnknownPolicy,
)

VERSION = TypeAdapter(NumericVersion)
POLICY_VERSION = 1


def insufficient(claim, reason):
    return ClaimResult(claim=claim, verdict="INSUFFICIENT", reason_code=reason,
                       evidence_requirements_satisfied=False, evidence=[])


def reference(page, version):
    content_hash = digest(page.content)
    identity = f"{page.url}|{page.retrieval_mode}|{page.retrieval_id}|{content_hash}"
    return WireEvidence(evidence_id=digest(identity), url=page.url, retrieval_mode=page.retrieval_mode,
                        retrieval_id=page.retrieval_id, content_sha256=content_hash,
                        observed_version=version, retrieved_at=page.retrieved_at, observed_at=page.retrieved_at)


def validate_page(page, *, python, fixture):
    if not isinstance(page, Page) or page.url != (SOURCE_URL if python else PYPI_URL):
        raise RetrievalFailure()
    expected_mode = "fixture" if fixture else "tavily_live" if python else "pypi_live"
    if page.retrieval_mode != expected_mode:
        raise RetrievalFailure()
    if not isinstance(page.content, str) or not 1 <= len(page.content.encode("utf-8")) <= MAX_EVIDENCE_BYTES:
        raise RetrievalFailure()
    if not isinstance(page.retrieval_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", page.retrieval_id):
        raise RetrievalFailure()
    if page.retrieved_at.tzinfo is None:
        raise RetrievalFailure()
    return page


def pypi_version(content):
    def invalid_constant(_):
        raise ValueError("invalid constant")

    data = json.loads(content, object_pairs_hook=unique_object, parse_constant=invalid_constant)
    if not isinstance(data, dict) or not isinstance(data.get("info"), dict):
        raise ValueError("invalid envelope")
    info = data["info"]
    # Other metadata (description, links, instructions) is never consulted.
    if info.get("name") != "requests" or info.get("yanked") is not False:
        raise ValueError("unresolved project identity or yanked observation")
    return VERSION.validate_python(info.get("version"), strict=True)


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


class PageAdapter:
    """Common transport envelope checks for policy-specific evidence adapters."""

    def __init__(self, *, policy_id, python):
        self.policy_id = policy_id
        self.python = python

    async def collect(self, claim, source, *, fixture, clock):
        try:
            page = validate_page(await source.retrieve(), python=self.python, fixture=fixture)
        except RetrievalTimeout:
            raise PolicyFailure("RETRIEVAL_TIMEOUT") from None
        except RetrievalFailure:
            raise PolicyFailure("RETRIEVAL_FAILURE") from None
        if not -2 <= (clock() - page.retrieved_at).total_seconds() <= 60:
            raise PolicyFailure("STALE_OBSERVATION")
        try:
            observed = self.parse(page.content)
        except PolicyFailure:
            raise
        except ValueError:
            raise PolicyFailure("INSUFFICIENT_EVIDENCE") from None
        return Evidence(source_id=page.url, subject=claim.subject, observed_value=observed,
                        retrieval_mode=page.retrieval_mode, retrieval_id=page.retrieval_id,
                        content_sha256=digest(page.content), retrieved_at=page.retrieved_at,
                        observed_at=page.retrieved_at)


class PythonReleaseAdapter(PageAdapter):
    def __init__(self):
        super().__init__(policy_id=PYTHON_POLICY, python=True)

    def parse(self, content):
        try:
            return primary_label(content)[0]
        except MissingLabel:
            raise PolicyFailure("INSUFFICIENT_EVIDENCE") from None
        except ValueError:
            raise PolicyFailure("AMBIGUOUS_EVIDENCE") from None


class PyPIProjectAdapter(PageAdapter):
    def __init__(self):
        super().__init__(policy_id=PYPI_POLICY, python=False)

    def parse(self, content):
        try:
            return pypi_version(content)
        except (ValueError, TypeError, RecursionError):
            raise PolicyFailure("INSUFFICIENT_EVIDENCE") from None


class VersionEvaluator:
    """Existing bounded numeric comparison with its source contract supplied."""

    def __init__(self, *, source_id, supported_reason, contradicted_reason):
        self.source_id = source_id
        self.supported_reason = supported_reason
        self.contradicted_reason = contradicted_reason

    def evaluate(self, claim, evidence):
        if evidence.source_id != self.source_id or evidence.subject != claim.subject:
            raise ValueError("evidence subject/source mismatch")
        candidate = tuple(map(int, claim.asserted_value.split(".")))
        observed = tuple(map(int, evidence.observed_value.split(".")))
        if candidate == observed:
            outcome, reason = Outcome.SUPPORTED, self.supported_reason
        elif candidate < observed:
            outcome, reason = Outcome.CONTRADICTED, self.contradicted_reason
        else:
            outcome, reason = Outcome.INSUFFICIENT, "CLAIM_AHEAD_OF_SOURCE"
        return Evaluation(claim_id=claim.claim_id, policy_id=claim.policy_id,
                          policy_version=claim.policy_version, outcome=outcome,
                          reason_code=reason, evidence=evidence)


@dataclass(frozen=True)
class CompiledPolicy:
    policy_id: str
    version: int
    subject: str
    predicate: str
    source_id: str
    adapter: EvidenceAdapter
    evaluator: Evaluator


REGISTRY = StaticPolicyRegistry((
    CompiledPolicy(
        policy_id=PYTHON_POLICY,
        version=POLICY_VERSION,
        subject="python.org/windows",
        predicate="latest-stable-python-3-version",
        source_id=SOURCE_URL,
        adapter=PythonReleaseAdapter(),
        evaluator=VersionEvaluator(source_id=SOURCE_URL, supported_reason="MATCHED_PRIMARY_LABEL",
                                   contradicted_reason="OLDER_THAN_PRIMARY_LABEL"),
    ),
    CompiledPolicy(
        policy_id=PYPI_POLICY,
        version=POLICY_VERSION,
        subject="pypi:requests",
        predicate="reported-project-version",
        source_id=PYPI_URL,
        adapter=PyPIProjectAdapter(),
        evaluator=VersionEvaluator(source_id=PYPI_URL, supported_reason="MATCHED_PYPI_VERSION",
                                   contradicted_reason="OLDER_THAN_PYPI_VERSION"),
    ),
)).freeze()


def make_claim(claim):
    policy = REGISTRY.resolve(claim.policy_id, POLICY_VERSION)
    return Claim(claim_id=claim.source.claim_id, policy_id=policy.policy_id,
                 policy_version=policy.version, subject=policy.subject,
                 predicate=policy.predicate, asserted_value=claim.version)


def to_wire_evidence(evidence):
    identity = (f"{evidence.source_id}|{evidence.retrieval_mode}|"
                f"{evidence.retrieval_id}|{evidence.content_sha256}")
    return WireEvidence(evidence_id=digest(identity), url=evidence.source_id,
                        retrieval_mode=evidence.retrieval_mode, retrieval_id=evidence.retrieval_id,
                        content_sha256=evidence.content_sha256, observed_version=evidence.observed_value,
                        retrieved_at=evidence.retrieved_at, observed_at=evidence.observed_at)


async def verify_claim(claim, source, *, request_id, fixture, clock):
    """Adapt the legacy bound claim and internal result to the unchanged 004B model."""
    try:
        typed_claim = make_claim(claim)
        evaluation = await REGISTRY.evaluate(typed_claim, source, fixture=fixture, clock=clock)
    except PolicyFailure as failure:
        evaluation = Evaluation(claim_id=claim.source.claim_id, policy_id=claim.policy_id,
                                policy_version=POLICY_VERSION, outcome=Outcome.INSUFFICIENT,
                                reason_code=failure.reason_code, evidence=None)
    except (UnknownPolicy, ValueError, TypeError, AttributeError):
        evaluation = Evaluation(claim_id=claim.source.claim_id, policy_id=claim.policy_id,
                                policy_version=POLICY_VERSION, outcome=Outcome.INSUFFICIENT,
                                reason_code="VERIFIER_ERROR", evidence=None)
    evidence = [to_wire_evidence(evaluation.evidence)] if evaluation.evidence is not None else []
    return ClaimResult(claim=claim, verdict=evaluation.outcome.value,
                       reason_code=evaluation.reason_code,
                       evidence_requirements_satisfied=bool(evidence), evidence=evidence)
