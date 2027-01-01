import asyncio
from datetime import datetime, timezone

import pytest
from pydantic import ValidationError

from verifier.multiclaim.policies import (
    POLICY_VERSION,
    PYPI_POLICY,
    PYTHON_POLICY,
    REGISTRY,
    CompiledPolicy,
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


class NeverSource:
    async def retrieve(self):
        raise AssertionError("unknown policies must not retrieve evidence")


def test_builtin_registry_is_closed_and_has_explicit_versions():
    assert REGISTRY.resolve(PYTHON_POLICY, POLICY_VERSION).policy_id == PYTHON_POLICY
    assert REGISTRY.resolve(PYPI_POLICY, POLICY_VERSION).policy_id == PYPI_POLICY
    with pytest.raises(UnknownPolicy):
        REGISTRY.resolve("untrusted-policy", POLICY_VERSION)
    with pytest.raises(UnknownPolicy):
        REGISTRY.resolve(PYPI_POLICY, POLICY_VERSION + 1)
    with pytest.raises(RuntimeError):
        REGISTRY.register(CompiledPolicy("untrusted-policy", "x", "y", "a", "b"))


def test_registry_rejects_duplicate_identity_and_version():
    policy = CompiledPolicy("test-policy", "subject", "predicate", "MATCH", "OLDER")
    registry = StaticPolicyRegistry((policy,))
    with pytest.raises(DuplicatePolicy):
        registry.register(policy)


def test_typed_claim_requires_complete_normalized_identity():
    claim = Claim(claim_id="c001", policy_id=PYPI_POLICY, policy_version=1,
                  subject="pypi:requests", predicate="reported-project-version",
                  asserted_value="2.0.0")
    assert claim.subject == "pypi:requests"
    with pytest.raises(ValidationError):
        Claim(claim_id="c001", policy_id=PYPI_POLICY, policy_version=1,
              subject="", predicate="reported-project-version", asserted_value="2.0.0")
    with pytest.raises(ValidationError):
        Claim(claim_id="c001", policy_id=PYPI_POLICY, policy_version=1,
              subject="pypi:requests", predicate="reported-project-version", asserted_value="2.0")


def test_conclusive_evaluation_requires_typed_evidence():
    with pytest.raises(ValidationError):
        Evaluation(claim_id="c001", policy_id=PYPI_POLICY, policy_version=1,
                   outcome=Outcome.SUPPORTED, reason_code="MATCHED_PYPI_VERSION", evidence=None)


def test_policy_claim_construction_comes_from_trusted_registry():
    class SourceClaim:
        claim_id = "c001"
        source = type("Source", (), {"claim_id": "c001"})()
        policy_id = PYPI_POLICY
        version = "2.0.0"

    claim = make_claim(SourceClaim())
    assert (claim.policy_id, claim.policy_version, claim.subject, claim.predicate) == (
        PYPI_POLICY, 1, "pypi:requests", "reported-project-version"
    )


def test_unknown_typed_policy_fails_before_source_access():
    registry = StaticPolicyRegistry()
    claim = Claim(claim_id="c001", policy_id="untrusted-policy", policy_version=1,
                  subject="subject", predicate="predicate", asserted_value="1.0.0")
    with pytest.raises(UnknownPolicy):
        asyncio.run(registry.evaluate(claim, NeverSource(), fixture=True,
                                      clock=lambda: datetime.now(timezone.utc)))


def test_claim_cannot_override_registered_subject_or_predicate():
    claim = Claim(claim_id="c001", policy_id=PYPI_POLICY, policy_version=POLICY_VERSION,
                  subject="pypi:attacker-selected", predicate="arbitrary-assertion",
                  asserted_value="1.0.0")
    with pytest.raises(ValueError, match="registered policy semantics"):
        asyncio.run(REGISTRY.evaluate(claim, NeverSource(), fixture=True,
                                      clock=lambda: datetime.now(timezone.utc)))


def test_evidence_requires_a_valid_observation_binding_shape():
    now = datetime.now(timezone.utc)
    evidence = Evidence(source_id="https://pypi.org/pypi/requests/json", subject="pypi:requests",
                        observed_value="2.0.0", retrieval_mode="fixture", retrieval_id="fixture-1",
                        content_sha256="a" * 64, retrieved_at=now, observed_at=now)
    assert evidence.observed_value == "2.0.0"
    with pytest.raises(ValidationError):
        Evidence(source_id="https://pypi.org/pypi/requests/json", subject="pypi:requests",
                 observed_value="2.0.0", retrieval_mode="fixture", retrieval_id="fixture-1",
                 content_sha256="a" * 64, retrieved_at=now.replace(tzinfo=None),
                 observed_at=now.replace(tzinfo=None))
