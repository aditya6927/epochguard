"""Typed internal policy contracts and a closed, startup-built registry.

These records are deliberately separate from the 004B/004G wire contracts.
Only trusted grammar code constructs claims; only registered compiled policies
can collect evidence or evaluate them.
"""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from types import MappingProxyType
from typing import Protocol

from pydantic import Field, model_validator

from .contract import Strict


class Outcome(StrEnum):
    SUPPORTED = "SUPPORTED"
    CONTRADICTED = "CONTRADICTED"
    INSUFFICIENT = "INSUFFICIENT"


class Claim(Strict):
    claim_id: str = Field(pattern=r"^c[0-9]{3}$")
    policy_id: str
    policy_version: int = Field(ge=1)
    subject: str = Field(min_length=1, max_length=256)
    predicate: str = Field(min_length=1, max_length=128)
    asserted_value: str = Field(pattern=r"^(0|[1-9][0-9]{0,2})\.(0|[1-9][0-9]{0,2})\.(0|[1-9][0-9]{0,2})$")


class Evidence(Strict):
    source_id: str
    subject: str = Field(min_length=1, max_length=256)
    observed_value: str = Field(pattern=r"^(0|[1-9][0-9]{0,2})\.(0|[1-9][0-9]{0,2})\.(0|[1-9][0-9]{0,2})$")
    retrieval_mode: str
    retrieval_id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,128}$")
    content_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    retrieved_at: datetime
    observed_at: datetime

    @model_validator(mode="after")
    def timestamps(self):
        if self.retrieved_at.tzinfo is None or self.observed_at != self.retrieved_at:
            raise ValueError("invalid evidence observation time")
        return self


class Evaluation(Strict):
    claim_id: str = Field(pattern=r"^c[0-9]{3}$")
    policy_id: str
    policy_version: int = Field(ge=1)
    outcome: Outcome
    reason_code: str = Field(min_length=1, max_length=64)
    evidence: Evidence | None

    @model_validator(mode="after")
    def evidence_binding(self):
        if self.outcome != Outcome.INSUFFICIENT and self.evidence is None:
            raise ValueError("conclusive evaluation requires evidence")
        return self


class EvidenceAdapter(Protocol):
    async def collect(self, claim: Claim, source, *, fixture: bool, clock) -> Evidence: ...


class Evaluator(Protocol):
    def evaluate(self, claim: Claim, evidence: Evidence) -> Evaluation: ...


class Policy(Protocol):
    policy_id: str
    version: int
    subject: str
    predicate: str
    source_id: str
    adapter: EvidenceAdapter
    evaluator: Evaluator


class UnknownPolicy(ValueError):
    """The trusted registry has no implementation for this identity/version."""


class DuplicatePolicy(ValueError):
    """A policy identity/version was registered more than once."""


class PolicyFailure(Exception):
    """A bounded, non-sensitive reason why policy evaluation was unavailable."""

    def __init__(self, reason_code: str):
        self.reason_code = reason_code
        super().__init__(reason_code)


class StaticPolicyRegistry:
    """Closed registry populated explicitly by trusted application code."""

    def __init__(self, policies=()):
        self._policies: dict[tuple[str, int], Policy] = {}
        self._frozen = False
        for policy in policies:
            self.register(policy)

    def register(self, policy: Policy) -> None:
        if self._frozen:
            raise RuntimeError("policy registry is frozen")
        if not isinstance(policy.policy_id, str) or not policy.policy_id or type(policy.version) is not int or policy.version < 1:
            raise ValueError("invalid policy identity")
        key = (policy.policy_id, policy.version)
        if key in self._policies:
            raise DuplicatePolicy("duplicate policy identity/version")
        self._policies[key] = policy

    def freeze(self) -> StaticPolicyRegistry:
        if not self._frozen:
            self._policies = MappingProxyType(dict(self._policies))
        self._frozen = True
        return self

    def resolve(self, policy_id: str, version: int) -> Policy:
        try:
            return self._policies[(policy_id, version)]
        except (KeyError, TypeError):
            raise UnknownPolicy("unknown policy identity/version") from None

    async def evaluate(self, claim: Claim, source, *, fixture: bool, clock) -> Evaluation:
        policy = self.resolve(claim.policy_id, claim.policy_version)
        if claim.subject != policy.subject or claim.predicate != policy.predicate:
            raise ValueError("claim does not match registered policy semantics")
        evidence = await policy.adapter.collect(claim, source, fixture=fixture, clock=clock)
        evaluation = policy.evaluator.evaluate(claim, evidence)
        # Treat even in-process policy output as untrusted until its binding is
        # checked against the registry key and requested claim.
        evaluation = Evaluation.model_validate(evaluation.model_dump(warnings=False))
        if (evaluation.claim_id, evaluation.policy_id, evaluation.policy_version) != (
            claim.claim_id, policy.policy_id, policy.version
        ):
            raise ValueError("policy returned mismatched evaluation")
        if evaluation.evidence != evidence:
            raise ValueError("policy returned evidence not collected for claim")
        if evidence.subject != policy.subject or evidence.source_id != policy.source_id:
            raise ValueError("collected evidence does not match registered policy source")
        return evaluation

