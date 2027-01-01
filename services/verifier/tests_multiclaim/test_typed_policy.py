import asyncio
from dataclasses import FrozenInstanceError
from datetime import datetime, timezone

import pytest
from pydantic import ValidationError

from verifier.multiclaim.policies import (
    POLICY_VERSION,
    PYPI_POLICY,
    PYTHON_POLICY,
    REGISTRY,
    CompiledPolicy,
    VersionEvaluator,
    make_claim,
)
from verifier.multiclaim.typed_policy import (
    Claim,
    DuplicatePolicy,
    Evaluation,
    Evidence,
    Outcome,
    StaticPolicyRegistry,
    UnknownPolicy,
)

NOW = datetime(2026, 11, 12, 12, tzinfo=timezone.utc)
SOURCE_ID = "fixture://test-source"


class NeverSource:
    async def retrieve(self):
        raise AssertionError("the registry must reject before retrieval")


class FixedAdapter:
    def __init__(self, evidence):
        self.evidence = evidence

    async def collect(self, claim, source, *, fixture, clock):
        return self.evidence


class FixedEvaluator:
    def __init__(self, transform=lambda claim, evidence: Evaluation(
            claim_id=claim.claim_id, policy_id=claim.policy_id,
            policy_version=claim.policy_version, outcome=Outcome.SUPPORTED,
            reason_code="MATCHED", evidence=evidence)):
        self.transform = transform

    def evaluate(self, claim, evidence):
        return self.transform(claim, evidence)


def evidence(**overrides):
    values = {
        "source_id": SOURCE_ID,
        "subject": "pkg:test",
        "observed_value": "2.0.0",
        "retrieval_mode": "fixture",
        "retrieval_id": "fixture-1",
        "content_sha256": "a" * 64,
        "retrieved_at": NOW,
        "observed_at": NOW,
    }
    values.update(overrides)
    return Evidence(**values)


def claim(**overrides):
    values = {
        "claim_id": "c001",
        "policy_id": "test-policy",
        "policy_version": 1,
        "subject": "pkg:test",
        "predicate": "reported-version",
        "asserted_value": "2.0.0",
    }
    values.update(overrides)
    return Claim(**values)


def compiled_policy(*, adapter=None, evaluator=None, policy_id="test-policy", version=1):
    return CompiledPolicy(policy_id=policy_id, version=version, subject="pkg:test",
                          predicate="reported-version", source_id=SOURCE_ID,
                          adapter=adapter or FixedAdapter(evidence()),
                          evaluator=evaluator or FixedEvaluator())


def evaluate(registry, requested_claim):
    return asyncio.run(registry.evaluate(requested_claim, NeverSource(), fixture=True,
                                         clock=lambda: NOW))


def test_builtin_registry_contains_both_explicit_versions():
    assert REGISTRY.resolve(PYTHON_POLICY, POLICY_VERSION).policy_id == PYTHON_POLICY
    assert REGISTRY.resolve(PYPI_POLICY, POLICY_VERSION).policy_id == PYPI_POLICY
    with pytest.raises(UnknownPolicy):
        REGISTRY.resolve("untrusted-policy", POLICY_VERSION)
    with pytest.raises(UnknownPolicy):
        REGISTRY.resolve(PYPI_POLICY, POLICY_VERSION + 1)


def test_policy_composition_explicitly_receives_adapter_and_evaluator():
    adapter, evaluator = FixedAdapter(evidence()), FixedEvaluator()
    policy = compiled_policy(adapter=adapter, evaluator=evaluator, policy_id="any-static-id")
    assert policy.adapter is adapter
    assert policy.evaluator is evaluator
    registry = StaticPolicyRegistry((policy,)).freeze()
    assert evaluate(registry, claim(policy_id="any-static-id")).outcome == Outcome.SUPPORTED


def test_registry_rejects_duplicate_identity_version_and_registration_after_freeze():
    policy = compiled_policy()
    registry = StaticPolicyRegistry((policy,))
    with pytest.raises(DuplicatePolicy):
        registry.register(policy)
    registry.freeze()
    with pytest.raises(RuntimeError):
        registry.register(compiled_policy(policy_id="other-policy"))
    with pytest.raises(TypeError):
        registry._policies[("other-policy", 1)] = policy


def test_registered_policy_definition_is_immutable():
    policy = compiled_policy()
    registry = StaticPolicyRegistry((policy,)).freeze()
    with pytest.raises(FrozenInstanceError):
        policy.subject = "attacker-subject"
    with pytest.raises(FrozenInstanceError):
        policy.evaluator = FixedEvaluator()
    assert registry.resolve("test-policy", 1).subject == "pkg:test"


def test_typed_claim_requires_complete_identity_and_registry_semantics():
    assert claim().subject == "pkg:test"
    with pytest.raises(ValidationError):
        claim(subject="")
    with pytest.raises(ValidationError):
        claim(asserted_value="2.0")
    registry = StaticPolicyRegistry((compiled_policy(),)).freeze()
    with pytest.raises(ValueError, match="registered policy semantics"):
        evaluate(registry, claim(subject="pypi:attacker-selected"))
    with pytest.raises(ValueError, match="registered policy semantics"):
        evaluate(registry, claim(predicate="arbitrary-assertion"))


def test_unknown_policy_fails_before_source_access():
    registry = StaticPolicyRegistry().freeze()
    with pytest.raises(UnknownPolicy):
        evaluate(registry, claim(policy_id="untrusted-policy"))


@pytest.mark.parametrize("field,value", [
    ("claim_id", "c999"),
    ("policy_id", "other-policy"),
    ("policy_version", 2),
])
def test_registry_rejects_evaluation_identity_substitution(field, value):
    def substitute(requested, collected):
        return Evaluation(claim_id=value if field == "claim_id" else requested.claim_id,
                          policy_id=value if field == "policy_id" else requested.policy_id,
                          policy_version=value if field == "policy_version" else requested.policy_version,
                          outcome=Outcome.SUPPORTED, reason_code="MATCHED", evidence=collected)

    registry = StaticPolicyRegistry((compiled_policy(evaluator=FixedEvaluator(substitute)),)).freeze()
    with pytest.raises(ValueError, match="mismatched evaluation"):
        evaluate(registry, claim())


def test_registry_rejects_evaluator_substitution_of_unrelated_evidence():
    def substitute(requested, collected):
        return Evaluation(claim_id=requested.claim_id, policy_id=requested.policy_id,
                          policy_version=requested.policy_version, outcome=Outcome.SUPPORTED,
                          reason_code="MATCHED", evidence=evidence(retrieval_id="other-record"))

    registry = StaticPolicyRegistry((compiled_policy(evaluator=FixedEvaluator(substitute)),)).freeze()
    with pytest.raises(ValueError, match="evidence not collected"):
        evaluate(registry, claim())


@pytest.mark.parametrize("override", [
    {"subject": "other-subject"},
    {"source_id": "fixture://other-source"},
])
def test_registry_rejects_evaluator_evidence_with_wrong_subject_or_source(override):
    def substitute(requested, collected):
        altered = evidence(**{**{
            "source_id": collected.source_id,
            "subject": collected.subject,
            "observed_value": collected.observed_value,
            "retrieval_mode": collected.retrieval_mode,
            "retrieval_id": collected.retrieval_id,
            "content_sha256": collected.content_sha256,
            "retrieved_at": collected.retrieved_at,
            "observed_at": collected.observed_at,
        }, **override})
        return Evaluation(claim_id=requested.claim_id, policy_id=requested.policy_id,
                          policy_version=requested.policy_version, outcome=Outcome.SUPPORTED,
                          reason_code="MATCHED", evidence=altered)

    registry = StaticPolicyRegistry((compiled_policy(evaluator=FixedEvaluator(substitute)),)).freeze()
    with pytest.raises(ValueError, match="evidence not collected"):
        evaluate(registry, claim())


@pytest.mark.parametrize("override", [
    {"subject": "other-subject"},
    {"source_id": "fixture://other-source"},
])
def test_registry_checks_adapter_evidence_against_policy_source_contract(override):
    collected = evidence(**override)
    registry = StaticPolicyRegistry((compiled_policy(adapter=FixedAdapter(collected)),)).freeze()
    with pytest.raises(ValueError, match="registered policy source"):
        evaluate(registry, claim())


@pytest.mark.parametrize("asserted,outcome,reason", [
    ("2.0.0", Outcome.SUPPORTED, "MATCHED"),
    ("1.0.0", Outcome.CONTRADICTED, "OLDER"),
    ("3.0.0", Outcome.INSUFFICIENT, "CLAIM_AHEAD_OF_SOURCE"),
])
def test_version_evaluator_preserves_supported_contradicted_and_insufficient(asserted, outcome, reason):
    evaluator = VersionEvaluator(source_id=SOURCE_ID, supported_reason="MATCHED",
                                 contradicted_reason="OLDER")
    requested = claim(asserted_value=asserted)
    result = evaluator.evaluate(requested, evidence())
    assert result.outcome == outcome
    assert result.reason_code == reason
    assert result.evidence == evidence()


def test_conclusive_evaluation_requires_evidence_and_evidence_is_typed():
    with pytest.raises(ValidationError):
        Evaluation(claim_id="c001", policy_id="test-policy", policy_version=1,
                   outcome=Outcome.SUPPORTED, reason_code="MATCHED", evidence=None)
    with pytest.raises(ValidationError):
        evidence(content_sha256="not-a-digest")


def test_trusted_claim_mapping_uses_registry_subject_and_predicate():
    class BoundClaim:
        source = type("Source", (), {"claim_id": "c001"})()
        policy_id = PYPI_POLICY
        version = "2.0.0"

    normalized = make_claim(BoundClaim())
    assert (normalized.policy_id, normalized.policy_version, normalized.subject, normalized.predicate) == (
        PYPI_POLICY, 1, "pypi:requests", "reported-project-version"
    )
