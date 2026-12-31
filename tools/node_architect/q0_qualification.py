"""Native Q0 runtime qualification, certification, and acceptance semantics.

Qualification and human acceptance are Universal Run concepts. This module is
pure: it creates deterministic receipts, never grants effect authority, and
never mutates a repository or starts the real workload.
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
import re
from datetime import datetime
from pathlib import Path
from typing import Any, Mapping

from tools.node_architect.q0_python_env import verify_native_load_proof
from tools.node_architect.universal_run_kernel import UNIVERSAL_PROFILE, transition_lifecycle
from tools.node_architect.universal_run_lifecycle import evaluate_transition
from tools.node_architect.universal_runtime_profile import load_universal_v2_default_profile

Q0_WORKFLOW_MODE = "q0_live_qualification"
Q0_RUNTIME_EPOCH = "UNIVERSAL_V2_DEVELOPMENT"
Q0_ACCEPTANCE_GATE = "UR.G6"
Q0_INTEGRATION_GATE = "UR.G4"
LOGIN_TARGET = "LOGIN_R00_PLUS"
SHA40 = re.compile(r"^[0-9a-f]{40}$")
SHA256 = re.compile(r"^sha256:[0-9a-f]{64}$")
SUPPORTED_Q0_CERTIFICATION_SCHEMA_VERSIONS = ("1.0", "1.1", "1.2")
CURRENT_Q0_CERTIFICATION_SCHEMA_VERSION = "1.2"

MANDATORY_QUALIFICATION_ENTRIES = (
    "fresh_boot", "default_route", "runtime_plan", "node_allocation",
    "node_architect_seam", "effect_authority", "exact_readback",
    "typed_continuation", "restart_recovery", "self_fix_replay",
    "stale_state_fail_closed", "deterministic_replay",
    "recursive_plan_dag_complete",
)

GATE_EVIDENCE = {
    "UR.G0": ("UNDERSTANDING_RECEIPT",),
    "UR.G1": ("PLAN_RECEIPT",),
    "UR.G2": ("EXECUTION_RECEIPT",),
    "UR.G3": ("VERIFICATION_RECEIPT",),
    "UR.G4": ("INTEGRATION_RECEIPT", "integration_outcome"),
    "UR.G5": ("TARGET_VALIDATION_RECEIPT",),
    "UR.G6": ("Q0_ACCEPTANCE_RECEIPT", "CLOSURE_RECEIPT", "HANDOFF_RECEIPT"),
}


class Q0QualificationError(ValueError):
    """Stable fail-closed Q0 semantic error."""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(code if not detail else f"{code}: {detail}")
        self.code = code


def _require(condition: bool, code: str, detail: str = "") -> None:
    if not condition:
        raise Q0QualificationError(code, detail)


def _digest(value: Any) -> str:
    raw = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return "sha256:" + hashlib.sha256(raw).hexdigest()


def _valid_sha(value: Any) -> bool:
    return isinstance(value, str) and bool(SHA40.fullmatch(value))


def _valid_digest(value: Any) -> bool:
    return isinstance(value, str) and bool(SHA256.fullmatch(value))


def _parse_utc(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def _sealed(artifact: dict[str, Any], field: str = "receipt_digest") -> dict[str, Any]:
    artifact[field] = _digest({k: v for k, v in artifact.items() if k != field})
    return artifact


def _verify_seal(artifact: Mapping[str, Any], field: str) -> bool:
    expected = artifact.get(field)
    return isinstance(expected, str) and expected == _digest({k: v for k, v in artifact.items() if k != field})


Q0_ACTIONS = {
    "UR.G0": "q0_understand",
    "UR.G1": "q0_plan_decompose",
    "UR.G2": "q0_execute_probe",
    "UR.G3": "q0_verify_evidence",
    "UR.G4": "q0_integrate_candidate",
    "UR.G5": "q0_validate_in_target",
    "UR.G6": "q0_accept_and_handoff",
}


Q0_REQUIRED_LOG_FIELDS = (
    "run_id", "runtime_epoch", "workflow_mode", "gate", "requested_action",
    "typed_next", "evidence_refs", "decision_digest",
)


def q0_qualification_profile() -> dict[str, Any]:
    """Load the digest-bound Q0 profile; fail closed on profile drift."""
    path = Path(__file__).resolve().parents[2] / "core/node-architect/q0-live-qualification-profile.json"
    try:
        profile = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise Q0QualificationError("Q0_PROFILE_UNAVAILABLE", str(exc)) from exc
    try:
        import jsonschema
        schema_path = Path(__file__).resolve().parents[2] / "schemas/q0-live-qualification-profile.schema.json"
        jsonschema.validate(profile, json.loads(schema_path.read_text(encoding="utf-8")))
    except Exception as exc:
        raise Q0QualificationError("Q0_PROFILE_SCHEMA_INVALID", str(exc)) from exc
    digest = profile.get("profile_digest")
    body = {k: copy.deepcopy(v) for k, v in profile.items() if k != "profile_digest"}
    _require(_valid_digest(digest) and digest == _digest(body), "Q0_PROFILE_DIGEST_INVALID")
    expected_nodes = {gate: {"node_id": "q0.qualification-campaign", "action": action} for gate, action in Q0_ACTIONS.items()}
    _require(profile.get("qualification_campaign") is True, "Q0_PROFILE_BINDING_INVALID")
    _require(profile.get("mandatory_qualification_entries") == list(MANDATORY_QUALIFICATION_ENTRIES), "Q0_PROFILE_MATRIX_MISMATCH")
    _require(profile.get("qualification_nodes") == expected_nodes, "Q0_PROFILE_NODE_MAP_INVALID")
    _require(profile.get("completion_evidence") == {k:list(v) for k,v in GATE_EVIDENCE.items()}, "Q0_PROFILE_EVIDENCE_MAP_INVALID")
    _require(tuple(profile.get("required_log_fields", [])) == Q0_REQUIRED_LOG_FIELDS, "Q0_PROFILE_LOG_CONTRACT_INVALID")
    _require(profile.get("workflow_mode") == Q0_WORKFLOW_MODE and profile.get("runtime_epoch") == Q0_RUNTIME_EPOCH, "Q0_PROFILE_BINDING_INVALID")
    _require(profile.get("runtime_profile") == UNIVERSAL_PROFILE, "Q0_UNIVERSAL_PROFILE_BINDING_INVALID")
    return profile


def validate_q0_route_context(context: Mapping[str, Any]) -> dict[str, Any]:
    """Validate Q0 runtime identity and its independent effect boundary."""
    payload = dict(context or {})
    if payload.get("workflow_mode") != Q0_WORKFLOW_MODE:
        return {"permitted": False, "reason_code": "Q0_WORKFLOW_MODE_REQUIRED"}
    if payload.get("runtime_epoch") != Q0_RUNTIME_EPOCH:
        return {"permitted": False, "reason_code": "Q0_RUNTIME_EPOCH_MISMATCH"}
    if str(payload.get("task_id")) != "SCRUM-781" or not str(payload.get("run_id", "")):
        return {"permitted": False, "reason_code": "Q0_RUN_BINDING_REQUIRED"}
    if payload.get("gate") not in {f"UR.G{i}" for i in range(7)}:
        return {"permitted": False, "reason_code": "Q0_UNIVERSAL_GATE_REQUIRED"}
    if payload.get("q0_profile") != q0_qualification_profile():
        return {"permitted": False, "reason_code": "Q0_PROFILE_BINDING_MISMATCH"}
    effect_class = payload.get("effect_class")
    if effect_class == "read_only":
        return {"permitted": True, "reason_code": "Q0_READ_ONLY_ROUTE", "authority_granted": False}
    if effect_class == "branch_local_write":
        decision = payload.get("q0_effect_authority_decision")
        exact = isinstance(decision, Mapping) and all((
            decision.get("status") == "AUTHORIZED",
            decision.get("task_id") == payload.get("task_id"),
            decision.get("run_id") == payload.get("run_id"),
            decision.get("action") == payload.get("requested_action"),
            decision.get("branch") == "fix/SCRUM-781-q0-canonical",
            decision.get("runtime_epoch") == Q0_RUNTIME_EPOCH,
        ))
        return {"permitted": bool(exact), "reason_code": "Q0_BRANCH_EFFECT_AUTHORIZED" if exact else "Q0_EFFECT_AUTHORITY_REQUIRED", "authority_granted": False}
    return {"permitted": False, "reason_code": "Q0_EXTERNAL_EFFECT_OUT_OF_SCOPE"}


def resolve_q0_qualification_node(context: Mapping[str, Any]) -> dict[str, Any]:
    """Resolve a Q0 gate to a qualification node in Node Architect's route surface."""
    payload = dict(context or {})
    authority = validate_q0_route_context(payload)
    if not authority.get("permitted"):
        return authority
    gate = str(payload.get("gate"))
    profile = q0_qualification_profile()
    node = profile["qualification_nodes"][gate]
    if payload.get("requested_action") != node["action"]:
        return {"permitted": False, "reason_code": "Q0_NODE_ACTION_MISMATCH"}
    return {
        "permitted": True, "reason_code": "Q0_QUALIFICATION_NODE_SELECTED",
        "workflow_mode": Q0_WORKFLOW_MODE, "runtime_epoch": Q0_RUNTIME_EPOCH,
        "profile_id": profile["profile_id"], "profile_revision": profile["revision"],
        "profile_digest": profile["profile_digest"], "gate": gate,
        "route_id": f"q0-{gate.lower().replace('.', '-')}",
        "current_node": node["node_id"], "requested_action": node["action"],
        "node_instruction_ref": "core/node-architect/node-instructions/q0/qualification-campaign.node-instruction.yaml",
        "node_descriptor_ref": "core/node-architect/q0/qualification-campaign.node.json",
        "implementation_ref": "tools/node_architect/q0_qualification.py:resolve_q0_qualification_node",
        "next_node": None, "next_action": "q0_continue_universal_lifecycle", "next_gate": None, "authority_granted": False,
        "log_contract_valid": tuple(profile.get("required_log_fields", [])) == Q0_REQUIRED_LOG_FIELDS,
        "evidence_contract_valid": profile.get("completion_evidence") == {k:list(v) for k,v in GATE_EVIDENCE.items()},
    }


def recover_child_before_parent_g1(
    *, parent: Mapping[str, Any], children: list[Mapping[str, Any]],
    canonical_planner, materializer, readback, reconcile_children,
    m2_status: str, g2_is_execution_predecessor: bool,
) -> dict[str, Any]:
    """Recover a child-before-parent G1 gap via canonical, durable readback.

    All effects are delegated to the canonical Universal Run planner/materializer
    and child reconciler. The deterministic idempotency key makes retries after
    restart resolve to the same successor revision; this function never writes
    repository files or treats planning as execution authority.
    """
    import hashlib

    if not isinstance(parent, Mapping) or not isinstance(parent.get("run_id"), str) or not parent["run_id"].strip():
        raise Q0QualificationError("PARENT_RUN_BINDING_REQUIRED")
    if not children or any(not isinstance(child, Mapping) or not isinstance(child.get("run_id"), str)
                           or not child["run_id"].strip() for child in children):
        raise Q0QualificationError("CHILD_RUN_BINDING_REQUIRED")
    if parent.get("goal_contract") is not None or parent.get("runtime_plan") is not None:
        raise Q0QualificationError("PARENT_PLAN_MATERIALIZATION_GAP_NOT_DETECTED")
    if parent.get("exists") is not True:
        raise Q0QualificationError("PARENT_RUN_IDENTITY_REQUIRED")
    if not all(callable(fn) for fn in (canonical_planner, materializer, readback, reconcile_children)):
        raise Q0QualificationError("PARENT_G1_RECOVERY_CAPABILITY_REQUIRED")

    child_ids = sorted(child["run_id"] for child in children)
    identity = {"parent_run_id": parent["run_id"], "child_run_ids": child_ids}
    idempotency_key = "parent-g1-recovery:" + hashlib.sha256(
        json.dumps(identity, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    planned = canonical_planner(parent=copy.deepcopy(dict(parent)),
                                children=copy.deepcopy(list(children)),
                                disposition="REPLAN_PARENT_G1", idempotency_key=idempotency_key)
    if not isinstance(planned, Mapping):
        raise Q0QualificationError("PARENT_G1_PLAN_INVALID")
    plan = copy.deepcopy(dict(planned))
    revision = plan.get("revision")
    prior_revision = parent.get("g1_revision", parent.get("revision", 0))
    if (not isinstance(revision, int) or isinstance(revision, bool) or revision < 1
            or not isinstance(prior_revision, int) or revision <= prior_revision):
        raise Q0QualificationError("PARENT_G1_REVISION_NOT_NEW")
    if plan.get("run_id") != parent["run_id"]:
        raise Q0QualificationError("PARENT_G1_RUN_BINDING_MISMATCH")
    contract, runtime_plan = plan.get("goal_contract"), plan.get("runtime_plan")
    if not isinstance(contract, Mapping) or not isinstance(runtime_plan, Mapping):
        raise Q0QualificationError("PARENT_G1_PLAN_INVALID")
    plan_digest = runtime_plan.get("digest")
    if not _valid_digest(plan_digest):
        raise Q0QualificationError("PARENT_G1_PLAN_DIGEST_INVALID")
    dag = plan.get("dependency_dag")
    runtime_dag = runtime_plan.get("dag")
    if not isinstance(dag, Mapping) or dag != runtime_dag:
        raise Q0QualificationError("PARENT_G1_DAG_BINDING_MISMATCH")
    dag_nodes = dag.get("nodes")
    dag_ids = {node.get("id") for node in dag_nodes if isinstance(node, Mapping)} if isinstance(dag_nodes, list) else set()
    if not set(child_ids).issubset(dag_ids):
        raise Q0QualificationError("PARENT_G1_CHILD_DAG_BINDING_MISMATCH")
    if plan.get("parent_bindings") != {"run_id": parent["run_id"]}:
        raise Q0QualificationError("PARENT_G1_PARENT_BINDING_MISMATCH")
    child_bindings = plan.get("child_bindings")
    if not isinstance(child_bindings, list) or sorted(
        item.get("run_id") for item in child_bindings if isinstance(item, Mapping)
    ) != child_ids:
        raise Q0QualificationError("PARENT_G1_CHILD_BINDING_MISMATCH")
    validator = plan.get("validator_evidence")
    if not isinstance(validator, Mapping) or validator.get("status") != "PASS" or not validator.get("ref"):
        raise Q0QualificationError("PARENT_G1_VALIDATOR_EVIDENCE_REQUIRED")

    materialized = materializer(parent_run_id=parent["run_id"], revision=revision,
                                plan=copy.deepcopy(plan), idempotency_key=idempotency_key)
    if not isinstance(materialized, Mapping) or materialized.get("durable") is not True:
        raise Q0QualificationError("PARENT_G1_MATERIALIZATION_FAILED")
    expected = {"parent_run_id": parent["run_id"], "revision": revision,
                "goal_contract": dict(contract), "runtime_plan": dict(runtime_plan),
                "runtime_plan_digest": plan_digest, "stored_digest": materialized.get("stored_digest"),
                "parent_bindings": plan["parent_bindings"], "child_bindings": child_bindings,
                "dependency_dag": dag, "validator_evidence": dict(validator)}
    if not _valid_digest(expected["stored_digest"]):
        raise Q0QualificationError("PARENT_G1_STORED_DIGEST_REQUIRED")
    observed = readback(parent_run_id=parent["run_id"], revision=revision,
                        expected=copy.deepcopy(expected))
    if not isinstance(observed, Mapping) or dict(observed) != expected:
        raise Q0QualificationError("PARENT_G1_READBACK_MISMATCH")
    reconciliation = reconcile_children(parent_run_id=parent["run_id"],
                                        parent_revision=revision,
                                        children=copy.deepcopy(list(children)),
                                        child_bindings=copy.deepcopy(child_bindings),
                                        runtime_plan_digest=plan_digest,
                                        idempotency_key=idempotency_key)
    reconciled_children = reconciliation.get("children") if isinstance(reconciliation, Mapping) else None
    reconciled_ids = sorted(item.get("run_id") for item in reconciled_children
                            if isinstance(item, Mapping)) if isinstance(reconciled_children, list) else []
    if (not isinstance(reconciliation, Mapping) or reconciliation.get("status") != "PASS"
            or reconciled_ids != child_ids):
        raise Q0QualificationError("PARENT_G1_CHILD_RECONCILIATION_FAILED")
    accepted = m2_status in {"PASS", "ACCEPTED", "EXACT_HEAD_ACCEPTED"}
    g2_blocked = bool(g2_is_execution_predecessor and not accepted)
    return {"disposition": "REPLAN_PARENT_G1", "event": "Q0_PARENT_G1_BINDING_ACCEPTED",
            "idempotency_key": idempotency_key, "parent_run_id": parent["run_id"],
            "parent_revision": revision, "goal_contract": dict(contract),
            "runtime_plan": dict(runtime_plan), "runtime_plan_digest": plan_digest,
            "stored_digest": expected["stored_digest"], "parent_bindings": plan["parent_bindings"],
            "child_bindings": copy.deepcopy(child_bindings), "dependency_dag": copy.deepcopy(dag),
            "validator_evidence": dict(validator), "child_reconciliation": dict(reconciliation),
            "readback_status": "PASS", "g1_status": "PASS", "g1_scope": "PLANNING_ONLY",
            "m2_status": m2_status, "g2_status": "BLOCKED" if g2_blocked else "ELIGIBLE",
            "authority_granted": False, "executed_effects": []}


def complete_q0_gate(
    *, gate: str, evidence: Mapping[str, Any], run_id: str | None = None,
    runtime_plan_digest: str | None = None, candidate_sha: str | None = None,
    node_allocation: Mapping[str, Any] | None = None,
    runtime_plan: Mapping[str, Any] | None = None, source_head: str | None = None,
) -> dict[str, Any]:
    """Validate the completion evidence for one namespaced Universal gate."""
    _require(gate in GATE_EVIDENCE, "Q0_GATE_UNKNOWN", str(gate))
    values = dict(evidence or {})
    required = GATE_EVIDENCE[gate]
    if gate == "UR.G1":
        from tools.node_architect.q0_native_g1_admission import (
            Q0NativeG1AdmissionError, validate_native_g1_plan_receipt,
        )
        receipt = values.get("PLAN_RECEIPT")
        _require(bool(receipt), "PLAN_RECEIPT_REQUIRED")
        if not isinstance(receipt, Mapping):
            raise Q0QualificationError("PLAN_RECEIPT_INVALID")
        _require(isinstance(node_allocation, Mapping) and isinstance(runtime_plan, Mapping), "PLAN_RECEIPT_BINDING_REQUIRED")
        bound_run_id = run_id if run_id is not None else receipt.get("run_id")
        bound_plan_digest = runtime_plan_digest if runtime_plan_digest is not None else receipt.get("runtime_plan_digest")
        bound_candidate_sha = candidate_sha if candidate_sha is not None else receipt.get("candidate_sha")
        bound_source_head = source_head if source_head is not None else bound_candidate_sha
        try:
            validate_native_g1_plan_receipt(
                receipt, run_id=bound_run_id, runtime_plan_digest=bound_plan_digest,
                candidate_sha=bound_candidate_sha, node_allocation=node_allocation,
                runtime_plan=runtime_plan, source_head=bound_source_head,
            )
        except Q0NativeG1AdmissionError as exc:
            raise Q0QualificationError("PLAN_RECEIPT_INVALID", exc.code) from exc
        return {"gate": gate, "gate_state": "PASSED", "evidence_kind": "PLAN_RECEIPT",
                "qualification_status": "NOT_QUALIFIED",
                "qualification_results": dict(receipt.get("qualification_results", {}))}
    if gate == "UR.G4":
        outcome = values.get("integration_outcome")
        receipt = values.get("INTEGRATION_RECEIPT")
        valid_outcome = outcome in {"INTEGRATED", "IN_PLACE", "NO_TRANSFER_REQUIRED", "DOMAIN_DEFINED"}
        _require(bool(receipt) or valid_outcome, "INTEGRATION_EVIDENCE_REQUIRED")
        return {"gate": gate, "gate_state": "PASSED", "evidence_kind": "INTEGRATION_RECEIPT" if receipt else outcome}
    if gate == "UR.G2":
        receipt = values.get("EXECUTION_RECEIPT")
        _require(bool(receipt), "EXECUTION_EVIDENCE_REQUIRED")
        valid_refs = (
            isinstance(receipt, Mapping)
            and isinstance(receipt.get("evidence_refs"), Mapping)
            and bool(receipt.get("evidence_refs"))
            and all(isinstance(ref, str) and bool(ref.strip()) for ref in receipt.get("evidence_refs", {}).values())
        )
        expected_node_id = q0_qualification_profile()["qualification_nodes"]["UR.G2"]["node_id"]
        valid_receipt = (
            isinstance(receipt, Mapping)
            and receipt.get("schema_id") == "gwc.universal-run.executor-action-receipt.v2"
            and receipt.get("schema_version") == 2
            and receipt.get("artifact_type") == "executor-action-receipt"
            and receipt.get("runtime_protocol") == "gwc.universal.controller/v2"
            and receipt.get("runtime_profile_digest") == load_universal_v2_default_profile()["profile_digest"]
            and receipt.get("gate") == "UR.G2"
            and receipt.get("runtime_epoch") == Q0_RUNTIME_EPOCH
            and receipt.get("route_id") == "UNIVERSAL_RUN_NEW_RUNTIME"
            and receipt.get("host_status") == "ACTION_COMPLETE"
            and _valid_digest(receipt.get("runtime_plan_digest"))
            and _valid_digest(receipt.get("host_result_digest"))
            and isinstance(receipt.get("run_id"), str) and bool(receipt.get("run_id"))
            and isinstance(receipt.get("node_id"), str) and receipt.get("node_id") == expected_node_id
            and isinstance(receipt.get("node_allocation_id"), str) and bool(receipt.get("node_allocation_id"))
            and _valid_digest(receipt.get("assignment_digest"))
            and isinstance(receipt.get("event_id"), str) and bool(receipt.get("event_id"))
            and not any(key in receipt for key in ("typed_next", "successor_run_state", "controller_decision", "next_gate"))
            and receipt.get("authority_granted") is False
            and receipt.get("executed_effects") == []
            and valid_refs
            and _verify_seal(receipt, "receipt_digest")
        )
        _require(valid_receipt, "EXECUTION_RECEIPT_INVALID")
        if not isinstance(receipt, Mapping):
            raise Q0QualificationError("EXECUTION_RECEIPT_INVALID")
        if run_id is not None:
            _require(receipt.get("run_id") == run_id, "EXECUTION_RECEIPT_RUN_MISMATCH")
        if runtime_plan_digest is not None:
            _require(receipt.get("runtime_plan_digest") == runtime_plan_digest, "EXECUTION_RECEIPT_PLAN_MISMATCH")
        return {"gate": gate, "gate_state": "PASSED", "evidence_kind": "EXECUTION_RECEIPT"}
    if gate == "UR.G3":
        receipt = values.get("VERIFICATION_RECEIPT")
        _require(isinstance(receipt, Mapping), "VERIFICATION_RECEIPT_INVALID")
        verify_q0_verification_receipt(
            receipt,
            run_id=run_id,
            runtime_plan_digest=runtime_plan_digest,
            candidate_sha=candidate_sha,
        )
        return {"gate": gate, "gate_state": "PASSED", "evidence_kind": "VERIFICATION_RECEIPT"}
    if gate == "UR.G6":
        acceptance = values.get("Q0_ACCEPTANCE_RECEIPT")
        closure = values.get("CLOSURE_RECEIPT")
        handoff = values.get("HANDOFF_RECEIPT")
        _require(isinstance(acceptance, Mapping) and acceptance.get("artifact_type") == "q0-acceptance-decision-receipt" and acceptance.get("decision") == "ACCEPT" and acceptance.get("decision_authority") == {"type":"human", "id":"NHAT"} and acceptance.get("effect_authority_granted") is False and acceptance.get("consumed") is True and _verify_seal(acceptance, "receipt_digest"), "Q0_ACCEPTANCE_RECEIPT_REQUIRED")
        _require(isinstance(closure, Mapping) and closure.get("artifact_type") == "closure-receipt" and closure.get("gate") == "UR.G6" and closure.get("closure_outcome") == "ACCEPTED" and _verify_seal(closure, "receipt_digest"), "CLOSURE_RECEIPT_REQUIRED")
        _require(isinstance(handoff, Mapping) and handoff.get("artifact_type") == "handoff-receipt" and handoff.get("target") == LOGIN_TARGET and handoff.get("status") == "Q0_ACCEPTED_AUTONOMOUS_HANDOFF" and _verify_seal(handoff, "receipt_digest"), "HANDOFF_RECEIPT_REQUIRED")
        _require(closure.get("acceptance_receipt_ref") == acceptance.get("receipt_digest") and handoff.get("acceptance_receipt_ref") == acceptance.get("receipt_digest") and handoff.get("closure_receipt_ref") == closure.get("receipt_digest"), "Q0_G6_RECEIPT_BINDING_MISMATCH")
        _require(acceptance.get("certified_q0_sha") == handoff.get("certified_q0_sha") and acceptance.get("run_id") == closure.get("run_id") == handoff.get("run_id"), "Q0_G6_RECEIPT_BINDING_MISMATCH")
        _require(run_id is None or acceptance.get("run_id") == run_id, "Q0_G6_RUN_MISMATCH")
        _require(candidate_sha is None or acceptance.get("certified_q0_sha") == candidate_sha, "Q0_G6_SHA_MISMATCH")
        return {"gate": gate, "gate_state": "PASSED", "evidence_kind": list(required)}
    reason = {
        "UR.G0": "UNDERSTANDING_RECEIPT_REQUIRED",
        "UR.G1": "PLAN_RECEIPT_REQUIRED",
        "UR.G2": "EXECUTION_EVIDENCE_REQUIRED",
        "UR.G3": "VERIFICATION_RECEIPT_REQUIRED",
        "UR.G5": "TARGET_VALIDATION_RECEIPT_REQUIRED",
    }[gate]
    _require(bool(values.get(required[0])), reason)
    return {"gate": gate, "gate_state": "PASSED", "evidence_kind": required[0]}


def _validate_q0_g3_inputs(
    *, run_id: str, runtime_plan_digest: str, candidate_sha: str,
    g2_execution_receipt: Mapping[str, Any], g2_execution_receipt_ref: str,
    g2_execution_receipt_bytes: bytes, controller_transition_receipt: Mapping[str, Any],
    v2_isolation_evidence: Mapping[str, Any], v1_quarantine_evidence: Mapping[str, Any],
    regression_evidence: Mapping[str, Any], created_at: str,
) -> str:
    _require(isinstance(g2_execution_receipt, Mapping), "EXECUTION_RECEIPT_INVALID")
    _require(isinstance(controller_transition_receipt, Mapping), "CONTROLLER_TRANSITION_RECEIPT_INVALID")
    _require(isinstance(v2_isolation_evidence, Mapping), "Q0_ISOLATION_EVIDENCE_INVALID")
    _require(isinstance(v1_quarantine_evidence, Mapping), "Q0_V1_QUARANTINE_MANIFEST_INVALID")
    _require(isinstance(regression_evidence, Mapping), "Q0_REGRESSION_EVIDENCE_INVALID")
    _require(bool(run_id), "Q0_BINDING_REQUIRED")
    _require(_valid_digest(runtime_plan_digest), "RUNTIME_PLAN_DIGEST_INVALID")
    _require(_valid_sha(candidate_sha), "Q0_CANDIDATE_SHA_INVALID")
    _require(isinstance(g2_execution_receipt_ref, str) and bool(g2_execution_receipt_ref.strip()), "EXECUTION_RECEIPT_REF_REQUIRED")
    _require(isinstance(g2_execution_receipt_bytes, (bytes, bytearray)), "EXECUTION_RECEIPT_BYTES_REQUIRED")
    try:
        parsed_g2_receipt = json.loads(bytes(g2_execution_receipt_bytes).decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise Q0QualificationError("EXECUTION_RECEIPT_BYTES_INVALID", str(exc)) from exc
    _require(parsed_g2_receipt == dict(g2_execution_receipt), "EXECUTION_RECEIPT_BYTES_MISMATCH")
    g2_execution_receipt_file_sha256 = hashlib.sha256(bytes(g2_execution_receipt_bytes)).hexdigest()
    complete_q0_gate(
        gate="UR.G2",
        evidence={"EXECUTION_RECEIPT": g2_execution_receipt},
        run_id=run_id,
        runtime_plan_digest=runtime_plan_digest,
    )
    transition = controller_transition_receipt
    _require(transition.get("schema_id") == "gwc.universal-run.controller-transition-receipt.v2", "CONTROLLER_TRANSITION_RECEIPT_INVALID")
    _require(transition.get("schema_version") == 2, "CONTROLLER_TRANSITION_RECEIPT_INVALID")
    _require(transition.get("run_id") == run_id, "CONTROLLER_TRANSITION_RUN_MISMATCH")
    _require(transition.get("runtime_plan_digest") == runtime_plan_digest, "CONTROLLER_TRANSITION_PLAN_MISMATCH")
    _require(transition.get("candidate_sha") == candidate_sha, "CONTROLLER_TRANSITION_CANDIDATE_MISMATCH")
    _require(transition.get("from_gate") == "UR.G2" and transition.get("to_gate") == "UR.G3", "CONTROLLER_TRANSITION_GATE_MISMATCH")
    _require(transition.get("consumed_receipt_digest") == g2_execution_receipt.get("receipt_digest"), "CONTROLLER_TRANSITION_RECEIPT_MISMATCH")
    _require(transition.get("idempotency_key") == g2_execution_receipt.get("event_id"), "CONTROLLER_TRANSITION_IDEMPOTENCY_MISMATCH")
    _require(isinstance(transition.get("transition_ref"), str) and bool(transition["transition_ref"].strip()), "CONTROLLER_TRANSITION_REF_REQUIRED")
    pre = transition.get("pre_state")
    post = transition.get("post_state")
    _require(isinstance(pre, Mapping) and isinstance(post, Mapping), "CONTROLLER_TRANSITION_STATE_BINDING_INVALID")
    _require(isinstance(pre.get("sequence"), int) and post.get("sequence") == pre.get("sequence") + 1, "CONTROLLER_TRANSITION_SEQUENCE_INVALID")
    _require(_valid_digest(pre.get("state_digest")) and _valid_digest(post.get("state_digest")), "CONTROLLER_TRANSITION_STATE_DIGEST_INVALID")
    _require(_verify_seal(transition, "transition_digest"), "CONTROLLER_TRANSITION_DIGEST_INVALID")
    _require(transition.get("authority_granted") is False and transition.get("executed_effects") == [], "CONTROLLER_TRANSITION_EFFECT_BOUNDARY_VIOLATION")
    _require(isinstance(transition.get("kernel_completion_receipt"), Mapping) and isinstance(transition.get("kernel_transition_receipt"), Mapping), "CONTROLLER_KERNEL_RECEIPTS_REQUIRED")
    _require(v2_isolation_evidence.get("candidate_sha") == candidate_sha, "Q0_ISOLATION_CANDIDATE_MISMATCH")
    _require(v2_isolation_evidence.get("result") == "UNIVERSAL_V2_CORE_ISOLATED_GWC_V1_QUARANTINED", "Q0_V2_ISOLATION_REQUIRED")
    _require(bool(v2_isolation_evidence.get("evidence_ref")) and re.fullmatch(r"[0-9a-f]{64}", str(v2_isolation_evidence.get("evidence_sha256", ""))) is not None, "Q0_ISOLATION_EVIDENCE_INVALID")
    _require(bool(v1_quarantine_evidence.get("manifest_ref")), "Q0_V1_QUARANTINE_MANIFEST_REQUIRED")
    _require(re.fullmatch(r"[0-9a-f]{64}", str(v1_quarantine_evidence.get("manifest_sha256", ""))) is not None, "Q0_V1_QUARANTINE_MANIFEST_INVALID")
    _require(isinstance(v1_quarantine_evidence.get("archived_sources_verified"), int) and v1_quarantine_evidence["archived_sources_verified"] > 0, "Q0_V1_ARCHIVE_VERIFICATION_REQUIRED")
    _require(v1_quarantine_evidence.get("fallback_forbidden") is True, "Q0_V1_FALLBACK_MUST_REMAIN_FORBIDDEN")
    _require(regression_evidence.get("candidate_sha") == candidate_sha, "Q0_REGRESSION_CANDIDATE_MISMATCH")
    _require(isinstance(regression_evidence.get("command"), str) and bool(regression_evidence["command"].strip()), "Q0_REGRESSION_COMMAND_REQUIRED")
    _require(regression_evidence.get("exit_code") == 0, "Q0_REGRESSION_NOT_PASSING")
    _require(isinstance(regression_evidence.get("tests_passed"), int) and regression_evidence["tests_passed"] > 0, "Q0_REGRESSION_TEST_COUNT_INVALID")
    _require(re.fullmatch(r"[0-9a-f]{64}", str(regression_evidence.get("result_sha256", ""))) is not None, "Q0_REGRESSION_RESULT_SHA_INVALID")
    _require(_parse_utc(created_at) is not None, "Q0_RECEIPT_TIMESTAMP_INVALID")
    return g2_execution_receipt_file_sha256


def create_q0_verification_receipt(
    *, run_id: str, runtime_plan_digest: str, candidate_sha: str,
    g2_execution_receipt: Mapping[str, Any], g2_execution_receipt_ref: str,
    g2_execution_receipt_bytes: bytes, controller_transition_receipt: Mapping[str, Any],
    v2_isolation_evidence: Mapping[str, Any], v1_quarantine_evidence: Mapping[str, Any],
    regression_evidence: Mapping[str, Any], created_at: str,
) -> dict[str, Any]:
    """Create a sealed UR.G3 receipt only from exact-candidate evidence bindings."""
    profile = load_universal_v2_default_profile()
    qualification_profile = q0_qualification_profile()
    g2_execution_receipt_file_sha256 = _validate_q0_g3_inputs(
        run_id=run_id,
        runtime_plan_digest=runtime_plan_digest,
        candidate_sha=candidate_sha,
        g2_execution_receipt=g2_execution_receipt,
        g2_execution_receipt_ref=g2_execution_receipt_ref,
        g2_execution_receipt_bytes=g2_execution_receipt_bytes,
        controller_transition_receipt=controller_transition_receipt,
        v2_isolation_evidence=v2_isolation_evidence,
        v1_quarantine_evidence=v1_quarantine_evidence,
        regression_evidence=regression_evidence,
        created_at=created_at,
    )
    transition = controller_transition_receipt
    receipt = {
        "schema_id": "dw.gwc.q0.verification-receipt/v1",
        "schema_version": 1,
        "artifact_type": "q0-verification-receipt",
        "run_id": run_id,
        "gate": "UR.G3",
        "runtime_epoch": Q0_RUNTIME_EPOCH,
        "runtime_plan_digest": runtime_plan_digest,
        "candidate_sha": candidate_sha,
        "runtime_profile_digest": profile["profile_digest"],
        "qualification_profile_digest": qualification_profile["profile_digest"],
        "verification_action": "q0_verify_evidence",
        "result": "PASS",
        "g2_chain": {
            "executor_receipt_ref": g2_execution_receipt_ref,
            "executor_receipt_digest": g2_execution_receipt["receipt_digest"],
            "executor_receipt_file_sha256": g2_execution_receipt_file_sha256,
            "idempotency_key": g2_execution_receipt["event_id"],
            "controller_transition_digest": transition["transition_digest"],
            "transition_ref": transition["transition_ref"],
            "controller_transition_receipt": copy.deepcopy(dict(transition)),
            "pre_state_sequence": transition["pre_state"]["sequence"],
            "pre_state_digest": transition["pre_state"]["state_digest"],
            "post_state_sequence": transition["post_state"]["sequence"],
            "post_state_digest": transition["post_state"]["state_digest"],
        },
        "v2_isolation": copy.deepcopy(dict(v2_isolation_evidence)),
        "v1_quarantine": copy.deepcopy(dict(v1_quarantine_evidence)),
        "regression": copy.deepcopy(dict(regression_evidence)),
        "target_validation_performed": False,
        "certification_claimed": False,
        "authority_granted": False,
        "executed_effects": [],
        "created_at": created_at,
    }
    receipt = _sealed(receipt)
    verify_q0_verification_receipt(
        receipt,
        run_id=run_id,
        runtime_plan_digest=runtime_plan_digest,
        candidate_sha=candidate_sha,
    )
    return receipt


def verify_q0_verification_receipt(
    receipt: Mapping[str, Any], *, run_id: str | None = None,
    runtime_plan_digest: str | None = None, candidate_sha: str | None = None,
) -> bool:
    """Validate the closed UR.G3 evidence schema, seal, and exact runtime binding."""
    _require(isinstance(receipt, Mapping), "VERIFICATION_RECEIPT_INVALID")
    schema_path = Path(__file__).resolve().parents[2] / "schemas/q0-verification-receipt.schema.json"
    try:
        import jsonschema
        schema = json.loads(schema_path.read_text(encoding="utf-8"))
        jsonschema.validate(dict(receipt), schema)
    except Exception as exc:
        raise Q0QualificationError("VERIFICATION_RECEIPT_INVALID", str(exc)) from exc
    _require(receipt.get("schema_id") == "dw.gwc.q0.verification-receipt/v1", "VERIFICATION_RECEIPT_INVALID")
    _require(receipt.get("artifact_type") == "q0-verification-receipt" and receipt.get("gate") == "UR.G3", "VERIFICATION_RECEIPT_INVALID")
    _require(receipt.get("runtime_epoch") == Q0_RUNTIME_EPOCH and receipt.get("verification_action") == "q0_verify_evidence", "VERIFICATION_RECEIPT_INVALID")
    _require(receipt.get("runtime_profile_digest") == load_universal_v2_default_profile()["profile_digest"], "VERIFICATION_RECEIPT_PROFILE_MISMATCH")
    _require(receipt.get("qualification_profile_digest") == q0_qualification_profile()["profile_digest"], "VERIFICATION_RECEIPT_PROFILE_MISMATCH")
    _require(receipt.get("result") == "PASS" and _verify_seal(receipt, "receipt_digest"), "VERIFICATION_RECEIPT_DIGEST_INVALID")
    _require(receipt.get("authority_granted") is False and receipt.get("executed_effects") == [], "VERIFICATION_RECEIPT_EFFECT_BOUNDARY_VIOLATION")
    _require(receipt.get("target_validation_performed") is False and receipt.get("certification_claimed") is False, "VERIFICATION_RECEIPT_SCOPE_VIOLATION")
    chain = receipt["g2_chain"]
    transition = chain["controller_transition_receipt"]
    _require(transition.get("transition_digest") == chain.get("controller_transition_digest"), "VERIFICATION_RECEIPT_TRANSITION_DIGEST_MISMATCH")
    _require(_verify_seal(transition, "transition_digest"), "VERIFICATION_RECEIPT_TRANSITION_SEAL_INVALID")
    _require(
        transition.get("run_id") == receipt.get("run_id")
        and transition.get("runtime_plan_digest") == receipt.get("runtime_plan_digest")
        and transition.get("candidate_sha") == receipt.get("candidate_sha"),
        "VERIFICATION_RECEIPT_TRANSITION_BINDING_MISMATCH",
    )
    _require(transition.get("transition_ref") == chain.get("transition_ref"), "VERIFICATION_RECEIPT_TRANSITION_REF_MISMATCH")
    _require(transition.get("consumed_receipt_digest") == chain.get("executor_receipt_digest"), "VERIFICATION_RECEIPT_EXECUTION_CHAIN_MISMATCH")
    _require(transition.get("idempotency_key") == chain.get("idempotency_key"), "VERIFICATION_RECEIPT_EXECUTION_CHAIN_MISMATCH")
    pre = transition["pre_state"]
    post = transition["post_state"]
    _require(
        pre.get("sequence") == chain.get("pre_state_sequence")
        and pre.get("state_digest") == chain.get("pre_state_digest")
        and post.get("sequence") == chain.get("post_state_sequence")
        and post.get("state_digest") == chain.get("post_state_digest")
        and post.get("sequence") == pre.get("sequence") + 1,
        "VERIFICATION_RECEIPT_STATE_CHAIN_MISMATCH",
    )
    _require(receipt["v2_isolation"].get("candidate_sha") == receipt.get("candidate_sha"), "VERIFICATION_RECEIPT_ISOLATION_BINDING_MISMATCH")
    _require(receipt["regression"].get("candidate_sha") == receipt.get("candidate_sha") and receipt["regression"].get("exit_code") == 0 and receipt["regression"].get("tests_passed", 0) > 0, "VERIFICATION_RECEIPT_REGRESSION_BINDING_MISMATCH")
    _require(receipt["v1_quarantine"].get("fallback_forbidden") is True and receipt["v1_quarantine"].get("archived_sources_verified", 0) > 0, "VERIFICATION_RECEIPT_QUARANTINE_INVALID")
    _require(_parse_utc(receipt.get("created_at")) is not None, "VERIFICATION_RECEIPT_TIMESTAMP_INVALID")
    if run_id is not None:
        _require(receipt.get("run_id") == run_id, "VERIFICATION_RECEIPT_RUN_MISMATCH")
    if runtime_plan_digest is not None:
        _require(receipt.get("runtime_plan_digest") == runtime_plan_digest, "VERIFICATION_RECEIPT_PLAN_MISMATCH")
    if candidate_sha is not None:
        _require(receipt.get("candidate_sha") == candidate_sha, "VERIFICATION_RECEIPT_CANDIDATE_MISMATCH")
    return True


def materialize_q0_verification_receipt(*, receipt: Mapping[str, Any], path: str | Path) -> dict[str, Any]:
    """Create one immutable receipt file, or verify an exact idempotent replay."""
    verify_q0_verification_receipt(receipt)
    target = Path(path)
    _require(not target.is_symlink(), "Q0_VERIFICATION_RECEIPT_PATH_SYMLINK")
    payload = (json.dumps(dict(receipt), sort_keys=True, separators=(",", ":"), ensure_ascii=False) + "\n").encode("utf-8")
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        descriptor = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        _require(not target.is_symlink(), "Q0_VERIFICATION_RECEIPT_PATH_SYMLINK")
        try:
            existing = target.read_bytes()
        except OSError as exc:
            raise Q0QualificationError("Q0_VERIFICATION_RECEIPT_READBACK_FAILED", str(exc)) from exc
        _require(existing == payload, "Q0_VERIFICATION_RECEIPT_CONFLICT")
        idempotent_replay = True
    except OSError as exc:
        raise Q0QualificationError("Q0_VERIFICATION_RECEIPT_WRITE_FAILED", str(exc)) from exc
    else:
        try:
            with os.fdopen(descriptor, "wb") as stream:
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
        except OSError as exc:
            raise Q0QualificationError("Q0_VERIFICATION_RECEIPT_WRITE_FAILED", str(exc)) from exc
        idempotent_replay = False
    try:
        readback = target.read_bytes()
        decoded = json.loads(readback)
    except (OSError, json.JSONDecodeError) as exc:
        raise Q0QualificationError("Q0_VERIFICATION_RECEIPT_READBACK_FAILED", str(exc)) from exc
    _require(readback == payload and decoded == dict(receipt), "Q0_VERIFICATION_RECEIPT_READBACK_MISMATCH")
    verify_q0_verification_receipt(
        decoded,
        run_id=receipt["run_id"],
        runtime_plan_digest=receipt["runtime_plan_digest"],
        candidate_sha=receipt["candidate_sha"],
    )
    return {
        "path": str(target),
        "file_sha256": hashlib.sha256(readback).hexdigest(),
        "receipt_digest": receipt["receipt_digest"],
        "idempotent_replay": idempotent_replay,
    }


def advance_qualification_gate(
    *, current_gate: str, current_state: str, evidence: Mapping[str, Any], sequence: int = 1,
    run_id: str | None = None, runtime_plan_digest: str | None = None,
    candidate_sha: str | None = None,
    node_allocation: Mapping[str, Any] | None = None,
    runtime_plan: Mapping[str, Any] | None = None, source_head: str | None = None,
) -> dict[str, Any]:
    """Use the shared Universal kernel lifecycle to complete then advance one gate."""
    complete_q0_gate(
        gate=current_gate, evidence=evidence, run_id=run_id,
        runtime_plan_digest=runtime_plan_digest, candidate_sha=candidate_sha,
        node_allocation=node_allocation, runtime_plan=runtime_plan, source_head=source_head,
    )
    gate = current_gate
    outcome = (evidence or {}).get("integration_outcome") if current_gate == "UR.G4" else None
    if current_gate == "UR.G4" and outcome is None and (evidence or {}).get("INTEGRATION_RECEIPT"):
        outcome = "INTEGRATED"
    completed = evaluate_transition(
        profile=UNIVERSAL_PROFILE, current_gate=gate, current_state=current_state,
        action="COMPLETE", explicit_outcome=outcome,
    ).to_dict()
    passed_state = completed["outcome"]["next_state"]
    # G6 completes in place; all earlier gates advance to the next position.
    advanced = completed if gate == Q0_ACCEPTANCE_GATE else evaluate_transition(
        profile=UNIVERSAL_PROFILE, current_gate=gate, current_state=passed_state,
        action="ADVANCE",
    ).to_dict()
    return {
        "current_gate": current_gate,
        "next_gate": advanced["outcome"]["next_gate"],
        "next_state": advanced["outcome"]["next_state"],
        "sequence_delta": 1,
        "transition_receipt": advanced["receipt"],
        "completion_receipt": completed["receipt"],
    }


def _validate_matrix_digest(matrix: Mapping[str, Any]) -> None:
    _require(isinstance(matrix, Mapping), "QUALIFICATION_MATRIX_REQUIRED")
    digest = matrix.get("digest")
    _require(_valid_digest(digest), "QUALIFICATION_MATRIX_DIGEST_INVALID")
    matrix_body = {k: copy.deepcopy(v) for k, v in matrix.items() if k != "digest"}
    _require(digest == _digest(matrix_body), "QUALIFICATION_MATRIX_DIGEST_MISMATCH")


def _validate_matrix(matrix: Mapping[str, Any]) -> None:
    _validate_matrix_digest(matrix)
    declared_mandatory = matrix.get("mandatory_entries")
    _require(isinstance(declared_mandatory, list) and tuple(declared_mandatory) == MANDATORY_QUALIFICATION_ENTRIES, "QUALIFICATION_MATRIX_PROFILE_MISMATCH")
    results = matrix.get("results")
    _require(isinstance(results, Mapping), "QUALIFICATION_MATRIX_INCOMPLETE")
    missing = [name for name in MANDATORY_QUALIFICATION_ENTRIES if results.get(name) != "PASS"]
    _require(not missing, "QUALIFICATION_MATRIX_INCOMPLETE", ",".join(missing))
    _require(not list(matrix.get("active_unresolved_defects") or []), "ACTIVE_Q0_DEFECTS")


def _validate_replay_provenance(replay_provenance: Any) -> dict[str, Any]:
    _require(isinstance(replay_provenance, Mapping), "REPLAY_PROVENANCE_INVALID")
    provenance = dict(replay_provenance)
    allowed_fields = {
        "subject", "scenario_id", "observed_prestate_ref", "observed_error_ref",
        "defect_class", "original_incident_replayed", "authorization_ref", "provenance_digest",
    }
    _require(set(provenance).issubset(allowed_fields), "REPLAY_PROVENANCE_FIELDS_INVALID")
    required_text = ("subject", "scenario_id", "observed_prestate_ref", "observed_error_ref", "defect_class")
    _require(all(isinstance(provenance.get(key), str) and bool(provenance[key].strip()) for key in required_text), "REPLAY_PROVENANCE_REQUIRED")
    subject = provenance["subject"]
    _require(subject in {"ORIGINAL_DWO", "APPROVED_DISTINCT_CONTROLLED", "SAFE_FORWARD_NO_INCIDENT"}, "REPLAY_PROVENANCE_SUBJECT_INVALID")
    _require(provenance["defect_class"] in {"GENUINE_GWC_RUNTIME_DEFECT", "INJECTED_FAULT_RESILIENCE", "NO_ACTIVE_RUNTIME_DEFECT"}, "REPLAY_PROVENANCE_DEFECT_CLASS_INVALID")
    original_replayed = provenance.get("original_incident_replayed")
    _require(type(original_replayed) is bool, "REPLAY_PROVENANCE_ORIGINAL_FLAG_REQUIRED")
    if subject == "APPROVED_DISTINCT_CONTROLLED":
        _require(isinstance(provenance.get("authorization_ref"), str) and bool(provenance["authorization_ref"].strip()), "REPLAY_PROVENANCE_AUTHORIZATION_REQUIRED")
        _require(original_replayed is False, "REPLAY_PROVENANCE_SUBJECT_MISMATCH")
    elif subject == "SAFE_FORWARD_NO_INCIDENT":
        _require(provenance["defect_class"] == "NO_ACTIVE_RUNTIME_DEFECT", "REPLAY_PROVENANCE_DEFECT_CLASS_MISMATCH")
        _require(original_replayed is False, "REPLAY_PROVENANCE_SUBJECT_MISMATCH")
        _require(not provenance.get("authorization_ref"), "REPLAY_PROVENANCE_AUTHORIZATION_FORBIDDEN")
    else:
        _require(original_replayed is True, "REPLAY_PROVENANCE_SUBJECT_MISMATCH")
    provenance_digest = provenance.get("provenance_digest")
    _require(_valid_digest(provenance_digest), "REPLAY_PROVENANCE_DIGEST_INVALID")
    provenance_body = {key: copy.deepcopy(value) for key, value in provenance.items() if key != "provenance_digest"}
    _require(provenance_digest == _digest(provenance_body), "REPLAY_PROVENANCE_DIGEST_MISMATCH")
    return copy.deepcopy(provenance)


def validate_q0_release_rebinding_evidence(
    rebinding_record: Mapping[str, Any] | None, *,
    affected_scope_requalification: Mapping[str, Any] | None,
    release_merge_receipt: Mapping[str, Any] | None,
    expected_prior_qualified_dev_sha: str,
    expected_released_gwc_main_sha: str,
    expected_repository: str = "nhatnguyenquang1838-coder/gwc",
) -> dict[str, Any]:
    """Validate explicit development-to-release rebinding without replacing history.

    The expectations are caller-supplied independently of these evidence objects so
    a self-consistent forged record cannot define its own binding. This validator
    records evidence validity only; it never grants release or production authority.
    """
    _require(isinstance(rebinding_record, Mapping), "RELEASE_REBINDING_RECORD_REQUIRED")
    _require(isinstance(affected_scope_requalification, Mapping), "AFFECTED_SCOPE_REQUALIFICATION_REQUIRED")
    _require(isinstance(release_merge_receipt, Mapping), "RELEASE_MERGE_RECEIPT_REQUIRED")
    _require(_valid_sha(expected_prior_qualified_dev_sha), "PRIOR_QUALIFIED_DEV_SHA_INVALID")
    _require(_valid_sha(expected_released_gwc_main_sha), "RELEASED_GWC_MAIN_SHA_INVALID")
    _require(expected_prior_qualified_dev_sha != expected_released_gwc_main_sha,
             "RELEASE_REBINDING_SHA_COLLAPSE")
    _require(isinstance(expected_repository, str) and bool(expected_repository.strip()),
             "RELEASE_REPOSITORY_REQUIRED")

    record = dict(rebinding_record)
    record_keys = {
        "schema_id", "schema_version", "artifact_type", "task_id", "repository",
        "prior_qualified_development_sha", "historical_development_source_sha",
        "released_gwc_main_sha", "affected_scope_requalification_ref",
        "release_merge_receipt_ref", "release_merge_receipt_digest", "attribution",
        "created_at", "record_digest",
    }
    _require(set(record) == record_keys, "RELEASE_REBINDING_RECORD_INVALID")
    _require(record.get("schema_id") == "gwc.q0.release-rebinding.v1"
             and record.get("schema_version") == 1
             and record.get("artifact_type") == "q0-release-rebinding-record",
             "RELEASE_REBINDING_SCHEMA_INVALID")
    _require(record.get("task_id") == "SCRUM-781" and record.get("repository") == expected_repository,
             "RELEASE_REBINDING_SUBJECT_MISMATCH")
    _require(record.get("prior_qualified_development_sha") == expected_prior_qualified_dev_sha
             and record.get("historical_development_source_sha") == expected_prior_qualified_dev_sha,
             "HISTORICAL_DEVELOPMENT_SOURCE_MISMATCH")
    _require(record.get("released_gwc_main_sha") == expected_released_gwc_main_sha,
             "RELEASED_GWC_MAIN_SHA_MISMATCH")
    record_digest = record.get("record_digest")
    _require(_valid_digest(record_digest) and record_digest == _digest(
        {key: value for key, value in record.items() if key != "record_digest"}),
        "RELEASE_REBINDING_DIGEST_MISMATCH")
    _require(_parse_utc(record.get("created_at")) is not None, "RELEASE_REBINDING_TIMESTAMP_INVALID")

    requalification = dict(affected_scope_requalification)
    requal_digest = requalification.get("receipt_digest")
    _require(requalification.get("schema_id") == "gwc.q0.affected-scope-requalification.v1"
             and requalification.get("artifact_type") == "affected-scope-requalification-receipt"
             and requalification.get("status") == "PASS",
             "AFFECTED_SCOPE_REQUALIFICATION_NOT_PASS")
    _require(requalification.get("repository") == expected_repository
             and requalification.get("prior_qualified_development_sha") == expected_prior_qualified_dev_sha
             and requalification.get("released_gwc_main_sha") == expected_released_gwc_main_sha,
             "AFFECTED_SCOPE_REQUALIFICATION_BINDING_MISMATCH")
    _require(isinstance(requalification.get("scope_ref"), str) and bool(requalification["scope_ref"].strip())
             and isinstance(requalification.get("evidence_refs"), list) and bool(requalification["evidence_refs"])
             and all(isinstance(ref, str) and bool(ref.strip()) for ref in requalification["evidence_refs"]),
             "AFFECTED_SCOPE_REQUALIFICATION_EVIDENCE_REQUIRED")
    _require(_valid_digest(requal_digest) and requal_digest == _digest(
        {key: value for key, value in requalification.items() if key != "receipt_digest"}),
        "AFFECTED_SCOPE_REQUALIFICATION_DIGEST_INVALID")
    _require(record.get("affected_scope_requalification_ref") == requalification.get("scope_ref"),
             "AFFECTED_SCOPE_REQUALIFICATION_REF_MISMATCH")

    release = dict(release_merge_receipt)
    _require(release.get("schema_id") == "gwc.q0.release-merge-receipt.v1"
             and release.get("artifact_type") == "release-merge-receipt",
             "RELEASE_MERGE_RECEIPT_INVALID")
    release_digest = release.get("receipt_digest")
    _require(_valid_digest(release_digest) and release_digest == _digest(
        {key: value for key, value in release.items() if key != "receipt_digest"}),
        "RELEASE_MERGE_RECEIPT_DIGEST_INVALID")
    _require(release.get("repository") == expected_repository
             and release.get("released_gwc_main_sha") == expected_released_gwc_main_sha,
             "RELEASE_MERGE_RECEIPT_BINDING_MISMATCH")
    _require(isinstance(release.get("durable_ref"), str) and bool(release["durable_ref"].strip())
             and record.get("release_merge_receipt_ref") == release.get("durable_ref")
             and record.get("release_merge_receipt_digest") == release_digest,
             "RELEASE_MERGE_RECEIPT_NOT_DURABLE")
    merged_by = release.get("merged_by")
    _require(isinstance(merged_by, Mapping) and isinstance(merged_by.get("id"), str)
             and bool(merged_by["id"].strip()) and isinstance(release.get("authority_ref"), str)
             and bool(release["authority_ref"].strip()), "RELEASE_MERGE_ATTRIBUTION_REQUIRED")
    _require(isinstance(release.get("merged_at"), str) and _parse_utc(release["merged_at"]) is not None,
             "RELEASE_MERGE_TIMESTAMP_INVALID")
    attribution = record.get("attribution")
    _require(isinstance(attribution, Mapping)
             and attribution.get("actor") == merged_by.get("id")
             and attribution.get("authority_ref") == release.get("authority_ref"),
             "RELEASE_REBINDING_ATTRIBUTION_MISMATCH")
    return {
        "valid": True,
        "prior_qualified_development_sha": expected_prior_qualified_dev_sha,
        "historical_development_source_sha": expected_prior_qualified_dev_sha,
        "released_gwc_main_sha": expected_released_gwc_main_sha,
        "affected_scope_requalification_ref": requalification["scope_ref"],
        "release_merge_receipt_ref": release["durable_ref"],
        "release_merge_receipt_digest": release_digest,
        "authority_granted": False,
    }


def certify_q0_runtime(
    *, run_id: str, task_id: str, runtime_epoch: str, qualification_profile: str,
    qualification_profile_digest: str, qualification_matrix: Mapping[str, Any], candidate_sha: str,
    loaded_runtime_identity: str, load_proof_ref: str, load_proof_evidence: Mapping[str, Any],
    incident_replay_refs: list[str], replay_result: str, replay_exact_readback: bool,
    replay_provenance: Mapping[str, Any],
    previous_failure_state: str, first_state_beyond_failure: str,
    forward_progress_refs: list[str], broader_regression_refs: list[str], broader_regression_result: str,
    stale_dependent_state: list[str], created_at: str, created_by: Mapping[str, Any],
) -> dict[str, Any]:
    """Certify only a complete, exact-identity Q0 campaign (L3)."""
    _require(bool(run_id and task_id), "Q0_BINDING_REQUIRED")
    _require(task_id == "SCRUM-781", "Q0_TASK_MISMATCH")
    _require(runtime_epoch == Q0_RUNTIME_EPOCH, "Q0_RUNTIME_EPOCH_MISMATCH")
    _require(qualification_profile == Q0_WORKFLOW_MODE, "Q0_PROFILE_MISMATCH")
    _require(_valid_digest(qualification_profile_digest) and qualification_profile_digest == q0_qualification_profile().get("profile_digest"), "Q0_PROFILE_DIGEST_MISMATCH")
    _require(_valid_sha(candidate_sha), "CANDIDATE_SHA_INVALID")
    _require(_valid_sha(loaded_runtime_identity), "RUNTIME_IDENTITY_INVALID")
    _require(loaded_runtime_identity == candidate_sha, "RUNTIME_IDENTITY_DRIFT")
    _require(bool(load_proof_ref), "LOAD_PROOF_REQUIRED")
    _validate_matrix_digest(qualification_matrix)
    validated_replay_provenance = _validate_replay_provenance(replay_provenance)
    matrix_results = qualification_matrix.get("results")
    _require(isinstance(matrix_results, Mapping), "QUALIFICATION_MATRIX_INCOMPLETE")
    self_fix_result = matrix_results.get("self_fix_replay")
    defect_class = validated_replay_provenance["defect_class"]
    if defect_class == "NO_ACTIVE_RUNTIME_DEFECT":
        _require(not incident_replay_refs, "SAFE_FORWARD_INCIDENT_REFS_FORBIDDEN")
        _require(replay_result == "NOT_APPLICABLE" and replay_exact_readback is False,
                 "SAFE_FORWARD_REPLAY_MUST_BE_NOT_APPLICABLE")
        _require(not previous_failure_state and not first_state_beyond_failure,
                 "SAFE_FORWARD_FAILURE_STATE_FORBIDDEN")
        _require(bool(forward_progress_refs), "FORWARD_PROGRESS_REQUIRED")
    elif defect_class == "INJECTED_FAULT_RESILIENCE":
        _require(self_fix_result != "PASS", "SELF_FIX_REPLAY_REQUIRES_GENUINE_DEFECT")
        _require(False, "INJECTED_FAULT_CANNOT_SATISFY_SELF_FIX_REPLAY")
    else:
        _require(bool(incident_replay_refs), "ORIGINAL_INCIDENT_REPLAY_REQUIRED")
        _require(replay_result == "PASS" and replay_exact_readback is True, "ORIGINAL_INCIDENT_REPLAY_FAILED")
        _require(bool(previous_failure_state) and bool(first_state_beyond_failure)
                 and first_state_beyond_failure != previous_failure_state, "FORWARD_PROGRESS_REQUIRED")
        _require(bool(forward_progress_refs), "FORWARD_PROGRESS_REQUIRED")
    _validate_matrix(qualification_matrix)
    _require(bool(broader_regression_refs) and broader_regression_result == "PASS", "BROADER_REGRESSION_REQUIRED")
    _require(not list(stale_dependent_state or []), "STALE_DEPENDENT_STATE_REMAINS")
    _require(isinstance(created_by, Mapping) and bool(created_by.get("id")), "Q0_CREATOR_REQUIRED")
    _require(_parse_utc(created_at) is not None, "Q0_CERTIFICATION_TIMESTAMP_INVALID")
    if not isinstance(load_proof_evidence, Mapping):
        raise Q0QualificationError("LOAD_PROOF_REQUIRED")
    activation_id = load_proof_evidence.get("activation_id")
    _require(isinstance(activation_id, str) and bool(activation_id.strip()),
             "LOAD_PROOF_REQUIRED")
    _require(bool(load_proof_evidence.get("runtime_session_id"))
             and bool(load_proof_evidence.get("runtime_process_id")),
             "LOAD_PROOF_PROCESS_IDENTITY_REQUIRED")
    _require(load_proof_evidence.get("loaded_profile_digest") == qualification_profile_digest,
             "LOAD_PROOF_PROFILE_IDENTITY_MISMATCH")
    _require(load_proof_evidence.get("candidate_sha") == candidate_sha
             and load_proof_evidence.get("loaded_source_sha") == candidate_sha,
             "LOAD_PROOF_IDENTITY_MISMATCH")
    module_identities = load_proof_evidence.get("module_identities")
    if not isinstance(module_identities, Mapping) or not module_identities:
        raise Q0QualificationError("LOAD_PROOF_MODULE_IDENTITIES_REQUIRED")
    _require(load_proof_evidence.get("loaded_module_identities") == module_identities,
             "LOAD_PROOF_MODULE_IDENTITIES_INVALID")
    _require(all(isinstance(path, str) and path and _valid_digest(digest)
                 for path, digest in module_identities.items()),
             "LOAD_PROOF_MODULE_IDENTITIES_INVALID")
    _require({"tools/node_architect/q0_qualification.py",
              "tools/node_architect/q0_python_env.py"}.issubset(module_identities),
             "LOAD_PROOF_REQUIRED_MODULE_IDENTITY")
    _require(verify_native_load_proof(
        load_proof_evidence, candidate_sha=candidate_sha,
        qualification_profile_digest=qualification_profile_digest,
        load_proof_ref=load_proof_ref), "LOAD_PROOF_NATIVE_VERIFICATION_FAILED")
    body = {
        "schema_version": CURRENT_Q0_CERTIFICATION_SCHEMA_VERSION, "artifact_type": "q0-certification-receipt",
        "run_id": run_id, "task_id": task_id, "runtime_epoch": runtime_epoch,
        "qualification_profile": qualification_profile,
        "qualification_profile_digest": qualification_profile_digest,
        "qualification_matrix_digest": qualification_matrix["digest"],
        "candidate_sha": candidate_sha, "loaded_runtime_identity": loaded_runtime_identity,
        "load_proof_ref": load_proof_ref,
        "load_proof_evidence": copy.deepcopy(dict(load_proof_evidence)),
        "incident_replay_refs": list(incident_replay_refs),
        "replay_result": replay_result, "replay_exact_readback": replay_exact_readback,
        "replay_provenance": validated_replay_provenance,
        "previous_failure_state": previous_failure_state,
        "first_state_beyond_failure": first_state_beyond_failure,
        "forward_progress_refs": list(forward_progress_refs),
        "broader_regression_refs": list(broader_regression_refs),
        "broader_regression_result": broader_regression_result,
        "stale_dependent_state": list(stale_dependent_state or []),
        "certified_q0_sha": candidate_sha, "certification_level": "L3",
        "certification_claimed": True, "authority_granted": True,
        "campaign_state": "CAMPAIGN_READY_RUNTIME", "created_at": created_at,
        "created_by": copy.deepcopy(dict(created_by)),
    }
    return _sealed(body)


def verify_q0_certification(receipt: Mapping[str, Any]) -> bool:
    try:
        if not isinstance(receipt, Mapping):
            return False
        version = receipt.get("schema_version")
        if version not in SUPPORTED_Q0_CERTIFICATION_SCHEMA_VERSIONS:
            return False
        if version in {"1.1", "1.2"}:
            validated_replay_provenance = _validate_replay_provenance(receipt.get("replay_provenance"))
        elif "replay_provenance" in receipt:
            return False
        valid = (
            receipt.get("artifact_type") == "q0-certification-receipt"
            and receipt.get("certification_level") == "L3"
            and receipt.get("campaign_state") == "CAMPAIGN_READY_RUNTIME"
            and receipt.get("certification_claimed") is True
            and receipt.get("authority_granted") is True
            and receipt.get("candidate_sha") == receipt.get("certified_q0_sha") == receipt.get("loaded_runtime_identity")
            and _verify_seal(receipt, "receipt_digest")
        )
        if not valid or version == "1.0":
            return valid
        if version == "1.2":
            defect_class = validated_replay_provenance["defect_class"]
            if defect_class == "NO_ACTIVE_RUNTIME_DEFECT":
                if (list(receipt.get("incident_replay_refs") or [])
                        or receipt.get("replay_result") != "NOT_APPLICABLE"
                        or receipt.get("replay_exact_readback") is not False
                        or bool(receipt.get("previous_failure_state"))
                        or bool(receipt.get("first_state_beyond_failure"))
                        or not list(receipt.get("forward_progress_refs") or [])):
                    return False
            elif defect_class == "INJECTED_FAULT_RESILIENCE":
                return False
            elif (not list(receipt.get("incident_replay_refs") or [])
                  or receipt.get("replay_result") != "PASS"
                  or receipt.get("replay_exact_readback") is not True
                  or not bool(receipt.get("previous_failure_state"))
                  or not bool(receipt.get("first_state_beyond_failure"))
                  or receipt.get("first_state_beyond_failure") == receipt.get("previous_failure_state")
                  or not list(receipt.get("forward_progress_refs") or [])):
                return False
        load_proof = receipt.get("load_proof_evidence")
        if not isinstance(load_proof, Mapping):
            return False
        module_identities = load_proof.get("module_identities")
        files = load_proof.get("files")
        if (not isinstance(module_identities, Mapping) or not module_identities
                or load_proof.get("loaded_module_identities") != module_identities
                or not isinstance(files, list) or not files
                or not {"tools/node_architect/q0_qualification.py",
                        "tools/node_architect/q0_python_env.py"}.issubset(module_identities)):
            return False
        file_identities = {}
        for item in files:
            if not isinstance(item, Mapping):
                return False
            path = item.get("path")
            committed = item.get("committed_module_sha256")
            if (not isinstance(path, str) or not path or path in file_identities
                    or not _valid_digest(module_identities.get(path))
                    or not _valid_digest("sha256:" + str(item.get("disk_sha256", "")))
                    or item.get("disk_sha256") != item.get("head_sha256")
                    or item.get("head_sha256") != committed
                    or module_identities.get(path) != "sha256:" + str(committed)
                    or item.get("match") is not True):
                return False
            file_identities[path] = committed
        if set(module_identities) != set(file_identities):
            return False
        return (
            receipt.get("runtime_epoch") == Q0_RUNTIME_EPOCH
            and receipt.get("qualification_profile") == Q0_WORKFLOW_MODE
            and _valid_digest(receipt.get("qualification_matrix_digest"))
            and receipt.get("qualification_profile_digest") == q0_qualification_profile().get("profile_digest")
            and load_proof.get("proof_type") == "NATIVE_LOAD_PROOF"
            and load_proof.get("load_proof_ref") == receipt.get("load_proof_ref")
            and bool(load_proof.get("activation_id"))
            and bool(load_proof.get("source_root"))
            and bool(load_proof.get("runtime_session_id"))
            and bool(load_proof.get("runtime_process_id"))
            and load_proof.get("candidate_sha") == receipt.get("candidate_sha")
            and load_proof.get("loaded_source_sha") == receipt.get("candidate_sha")
            and load_proof.get("head_sha") == receipt.get("candidate_sha")
            and load_proof.get("loaded_profile_digest") == receipt.get("qualification_profile_digest")
            and load_proof.get("committed_module_sha256") == files[0].get("committed_module_sha256")
        )
    except Exception:
        return False


def create_q0_acceptance_request(
    *, run_id: str, task_id: str, certified_q0_sha: str,
    q0_certification_receipt_ref: str, qualification_matrix_digest: str,
    target_handoff: str, decision_authority: Mapping[str, Any],
    captured_via: Mapping[str, Any], issued_at: str, expires_at: str,
) -> dict[str, Any]:
    _require(_valid_sha(certified_q0_sha), "CERTIFIED_SHA_INVALID")
    _require(bool(run_id and task_id) and task_id == "SCRUM-781", "Q0_ACCEPTANCE_BINDING_REQUIRED")
    _require(SHA256.fullmatch(q0_certification_receipt_ref) is not None, "Q0_CERTIFICATION_REF_INVALID")
    _require(_valid_digest(qualification_matrix_digest), "QUALIFICATION_MATRIX_DIGEST_INVALID")
    _require(target_handoff == LOGIN_TARGET, "Q0_HANDOFF_TARGET_INVALID")
    _require(dict(decision_authority or {}) == {"type": "human", "id": "NHAT"}, "Q0_DECISION_AUTHORITY_INVALID")
    _require(isinstance(captured_via, Mapping) and captured_via.get("type") in {"direct_chat", "approver_bot", "other_adapter"}, "Q0_CAPTURE_ADAPTER_INVALID")
    issued = _parse_utc(issued_at)
    expires = _parse_utc(expires_at)
    _require(issued is not None and expires is not None and expires > issued, "Q0_ACCEPTANCE_EXPIRY_INVALID")
    body = {
        "schema_version": "1.0", "artifact_type": "q0-acceptance-request",
        "run_id": run_id, "task_id": task_id, "certified_q0_sha": certified_q0_sha,
        "q0_certification_receipt_ref": q0_certification_receipt_ref,
        "qualification_matrix_digest": qualification_matrix_digest,
        "target_handoff": target_handoff,
        "decision_authority": dict(decision_authority), "captured_via": dict(captured_via),
        "issued_at": issued_at, "expires_at": expires_at,
        "effect_authority_granted": False,
    }
    return _sealed(body, "request_digest")


def decide_q0_acceptance(
    *, request: Mapping[str, Any], decision: str, actor: Mapping[str, Any],
    decided_at: str, current_certified_q0_sha: str,
    prior_receipt: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    _require(request.get("artifact_type") == "q0-acceptance-request" and _verify_seal(request, "request_digest"), "Q0_ACCEPTANCE_REQUEST_INVALID")
    _require(request.get("decision_authority") == {"type":"human", "id":"NHAT"} and request.get("target_handoff") == LOGIN_TARGET, "Q0_DECISION_AUTHORITY_INVALID")
    _require(dict(actor or {}) == {"type": "human", "id": "NHAT"}, "Q0_DECISION_ACTOR_INVALID")
    _require(_valid_sha(current_certified_q0_sha) and current_certified_q0_sha == request.get("certified_q0_sha"), "CERTIFIED_SHA_MISMATCH")
    if prior_receipt:
        same = prior_receipt.get("request_digest") == request.get("request_digest") and prior_receipt.get("decision") == decision
        _require(same, "ACCEPTANCE_ALREADY_CONSUMED")
        return copy.deepcopy(dict(prior_receipt))
    _require(decision in {"ACCEPT", "REJECT"}, "Q0_DECISION_INVALID")
    decided = _parse_utc(decided_at)
    issued = _parse_utc(request.get("issued_at"))
    expires = _parse_utc(request.get("expires_at"))
    _require(decided is not None and issued is not None and expires is not None and issued <= decided < expires, "Q0_ACCEPTANCE_REQUEST_EXPIRED")
    body = {
        "schema_version": "1.0", "artifact_type": "q0-acceptance-decision-receipt",
        "run_id": request["run_id"], "task_id": request["task_id"],
        "certified_q0_sha": request["certified_q0_sha"],
        "q0_certification_receipt_ref": request["q0_certification_receipt_ref"],
        "qualification_matrix_digest": request["qualification_matrix_digest"],
        "target_handoff": request["target_handoff"], "decision": decision,
        "decision_authority": dict(request["decision_authority"]),
        "decided_by": dict(actor), "captured_via": dict(request["captured_via"]),
        "decided_at": decided_at, "request_digest": request["request_digest"],
        "consumed": True, "effect_authority_granted": False,
    }
    return _sealed(body)


def create_q0_accepted_handoff(*, certification: Mapping[str, Any], acceptance: Mapping[str, Any], created_at: str) -> dict[str, Any]:
    _require(verify_q0_certification(certification), "Q0_CERTIFICATION_INVALID")
    _require(acceptance.get("artifact_type") == "q0-acceptance-decision-receipt" and acceptance.get("decision") == "ACCEPT" and _verify_seal(acceptance, "receipt_digest"), "Q0_ACCEPTANCE_RECEIPT_REQUIRED")
    _require(acceptance.get("certified_q0_sha") == certification.get("certified_q0_sha"), "CERTIFIED_SHA_MISMATCH")
    _require(acceptance.get("run_id") == certification.get("run_id") and acceptance.get("task_id") == certification.get("task_id"), "Q0_HANDOFF_BINDING_MISMATCH")
    _require(acceptance.get("q0_certification_receipt_ref") == certification.get("receipt_digest"), "Q0_CERTIFICATION_REF_MISMATCH")
    _require(acceptance.get("qualification_matrix_digest") == certification.get("qualification_matrix_digest"), "Q0_MATRIX_DIGEST_MISMATCH")
    _require(acceptance.get("decision_authority") == {"type": "human", "id": "NHAT"}, "Q0_DECISION_AUTHORITY_INVALID")
    _require(acceptance.get("decided_by") == {"type": "human", "id": "NHAT"}, "Q0_DECISION_ACTOR_INVALID")
    _require(acceptance.get("consumed") is True, "Q0_ACCEPTANCE_NOT_CONSUMED")
    _require(acceptance.get("effect_authority_granted") is False, "Q0_EFFECT_AUTHORITY_FORBIDDEN")
    consumed_acceptance = copy.deepcopy(dict(acceptance))
    closure = _sealed({
        "schema_version": "1.0", "artifact_type": "closure-receipt", "run_id": certification["run_id"],
        "gate": "UR.G6", "closure_outcome": "ACCEPTED", "acceptance_receipt_ref": consumed_acceptance["receipt_digest"],
        "closed_at": created_at,
    })
    handoff = _sealed({
        "schema_version": "1.0", "artifact_type": "handoff-receipt", "run_id": certification["run_id"],
        "target": LOGIN_TARGET, "certified_q0_sha": certification["certified_q0_sha"],
        "acceptance_receipt_ref": consumed_acceptance["receipt_digest"], "closure_receipt_ref": closure["receipt_digest"],
        "status": "Q0_ACCEPTED_AUTONOMOUS_HANDOFF", "created_at": created_at,
    })
    return {"acceptance": consumed_acceptance, "closure": closure, "handoff": handoff,
            "status": "Q0_ACCEPTED_AUTONOMOUS_HANDOFF", "effect_authority_granted": False}


def can_start_login_r00(*, certification: Mapping[str, Any], acceptance: Mapping[str, Any] | None) -> bool:
    _require(verify_q0_certification(certification), "CAMPAIGN_NOT_READY_L3")
    _require(certification.get("certification_level") == "L3", "CAMPAIGN_NOT_READY_L3")
    _require(isinstance(acceptance, Mapping) and acceptance.get("status") == "Q0_ACCEPTED_AUTONOMOUS_HANDOFF", "Q0_ACCEPTED_HANDOFF_REQUIRED")
    decision = acceptance.get("acceptance", {})
    handoff = acceptance.get("handoff", {})
    closure = acceptance.get("closure", {})
    _require(decision.get("decision") == "ACCEPT" and _verify_seal(decision, "receipt_digest"), "Q0_ACCEPTANCE_RECEIPT_REQUIRED")
    _require(decision.get("decision_authority") == {"type": "human", "id": "NHAT"} and decision.get("decided_by") == {"type": "human", "id": "NHAT"}, "Q0_DECISION_AUTHORITY_INVALID")
    _require(decision.get("consumed") is True, "Q0_ACCEPTANCE_NOT_CONSUMED")
    _require(decision.get("effect_authority_granted") is False, "Q0_EFFECT_AUTHORITY_FORBIDDEN")
    _require(decision.get("certified_q0_sha") == certification.get("certified_q0_sha") and decision.get("q0_certification_receipt_ref") == certification.get("receipt_digest") and decision.get("qualification_matrix_digest") == certification.get("qualification_matrix_digest"), "Q0_ACCEPTANCE_BINDING_MISMATCH")
    _require(handoff.get("target") == LOGIN_TARGET and handoff.get("certified_q0_sha") == certification.get("certified_q0_sha"), "Q0_HANDOFF_BINDING_MISMATCH")
    _require(decision.get("run_id") == certification.get("run_id") and decision.get("task_id") == certification.get("task_id"), "Q0_HANDOFF_BINDING_MISMATCH")
    _require(handoff.get("run_id") == certification.get("run_id") and handoff.get("acceptance_receipt_ref") == decision.get("receipt_digest"), "Q0_HANDOFF_BINDING_MISMATCH")
    _require(closure.get("run_id") == certification.get("run_id") and handoff.get("closure_receipt_ref") == closure.get("receipt_digest"), "Q0_CLOSURE_BINDING_MISMATCH")
    _require(closure.get("closure_outcome") == "ACCEPTED" and closure.get("gate") == "UR.G6" and _verify_seal(closure, "receipt_digest"), "Q0_CLOSURE_REQUIRED")
    _require(handoff.get("status") == "Q0_ACCEPTED_AUTONOMOUS_HANDOFF" and _verify_seal(handoff, "receipt_digest"), "Q0_HANDOFF_BINDING_MISMATCH")
    return True


__all__ = [
    "Q0_ACCEPTANCE_GATE", "Q0_INTEGRATION_GATE", "Q0QualificationError",
    "advance_qualification_gate", "can_start_login_r00", "certify_q0_runtime",
    "complete_q0_gate", "create_q0_acceptance_request", "create_q0_accepted_handoff",
    "decide_q0_acceptance", "q0_qualification_profile", "recover_child_before_parent_g1", "resolve_q0_qualification_node", "validate_q0_release_rebinding_evidence", "validate_q0_route_context", "verify_q0_certification",
]
