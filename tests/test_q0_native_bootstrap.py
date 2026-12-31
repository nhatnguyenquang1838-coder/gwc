"""Synthetic bootstrap regressions, never campaign acceptance evidence."""
import copy
import json
from pathlib import Path

import pytest


def _inputs():
    root = Path(__file__).resolve().parents[1]
    plan = json.loads((root / "core/node-architect/scrum781-q0-controlled-failure-execution-plan-r3.json").read_text(encoding="utf-8"))
    plan["run_id"] = "scrum781-q0-unit-bootstrap"
    plan["branch"] = "fix/SCRUM-781-q0-unit-bootstrap"
    return dict(execution_plan=plan, execution_plan_ref="unit:verified-execution-plan",
                candidate_sha="b" * 40, base_sha="a" * 40,
                dag={"nodes": [{"id": f"W{i}", "predecessors": [] if i == 1 else [f"W{i-1}"]} for i in range(1, 7)]},
                created_at="2026-10-25T00:00:00Z", created_by={"profile": "unit-test"})


def test_bootstrap_starts_at_unpassed_g0_without_copying_projected_g2():
    from tools.node_architect.q0_native_bootstrap import build_native_q0_bootstrap
    from tools.node_architect.universal_run_controller import UniversalController
    binding = build_native_q0_bootstrap(**_inputs())
    state = binding["run_state"]
    assert state["sequence"] == 1 and state["active_gate"] == "UR.G0"
    assert state["consumed_receipts"] == [] and state["gate_evidence"] == {}
    assert state["terminal_state"] == "OPEN"
    assert state["bootstrap_provenance"]["execution_plan_projected_gate"] == "UR.G2"
    controller = UniversalController.from_manifest(profile=binding["profile"], manifest=binding)
    assert controller.assign_current_action()["gate"] == "UR.G0"
    assert state["authority_granted"] is False and state["executed_effects"] == []


@pytest.mark.parametrize("field,value", [("run_id", "foreign-run"), ("runtime_epoch", "LEGACY"), ("contract_mode", "PLAN")])
def test_bootstrap_rejects_wrong_lane_contract(field, value):
    from tools.node_architect.q0_native_bootstrap import build_native_q0_bootstrap
    args = _inputs()
    args["execution_plan"][field] = value
    with pytest.raises(ValueError):
        build_native_q0_bootstrap(**args)


def test_bootstrap_materialization_is_immutable_and_source_bound(tmp_path):
    from tools.node_architect.q0_native_bootstrap import build_native_q0_bootstrap, materialize_native_q0_bootstrap
    binding = build_native_q0_bootstrap(**_inputs())
    path = tmp_path / "native-genesis.json"
    first = materialize_native_q0_bootstrap(binding=binding, path=path)
    original = path.read_bytes()
    assert json.loads(original)["run_state"] == binding["run_state"]
    assert materialize_native_q0_bootstrap(binding=binding, path=path)["idempotent_replay"] is True
    other = copy.deepcopy(binding)
    other["run_state"]["sequence"] = 2
    with pytest.raises(ValueError):
        materialize_native_q0_bootstrap(binding=other, path=path)
    assert path.read_bytes() == original
    assert first["idempotent_replay"] is False


def test_real_g0_g1_continuation_assigns_g2_to_executor(tmp_path):
    from tools.node_architect.q0_native_bootstrap import build_native_q0_bootstrap
    from tools.node_architect.q0_native_g1_admission import build_native_g1_plan_receipt
    from tools.node_architect.universal_run_controller import UniversalController
    from tools.node_architect.universal_run_execution import UniversalExecutor

    class UnitProvider:
        name = "unit-understanding"

        def run(self, request):
            return {"outcome": "PASS", "source": "synthetic unit understanding"}

    binding = build_native_q0_bootstrap(**_inputs())
    controller = UniversalController.from_manifest(profile=binding["profile"], manifest=binding)
    assignment = controller.assign_current_action()
    receipt = UniversalExecutor().execute(assignment=assignment, provider=UnitProvider(), event={}, evidence_root=tmp_path)
    g0 = controller.consume_executor_receipt(receipt, evidence_artifacts={"UNDERSTANDING_RECEIPT": {"ref": "unit:understood"}})
    assert g0["next_gate"] == "UR.G1"
    controller.assign_current_action()
    plan = binding["runtime_plan"]
    g1_receipt = build_native_g1_plan_receipt(
        run_id=plan["run_id"], runtime_plan_digest=plan["digest"], candidate_sha="b" * 40,
        source_head="b" * 40, runtime_plan=plan, node_allocation=binding["node_allocation"],
        provenance_ref="unit:plan", decision_ref="unit:decomposed",
    )
    g1 = controller.complete_controller_owned_gate(evidence={"PLAN_RECEIPT": g1_receipt})
    assert g1["next_gate"] == "UR.G2"
    assert g1["next_owner"] == "EXECUTOR"
    assert controller.assign_current_action()["actor"] == "EXECUTOR"



def test_bootstrap_observation_runs_after_materialization(tmp_path, monkeypatch):
    from tools.node_architect import observation_publisher
    from tools.node_architect.q0_native_bootstrap import build_native_q0_bootstrap, materialize_native_q0_bootstrap

    seen = {}
    monkeypatch.setattr(
        observation_publisher,
        "observe_run_state_from_env",
        lambda **kwargs: seen.update(kwargs) or {"status": "OBSERVED", "authority_granted": False, "executed_effects": []},
    )
    binding = build_native_q0_bootstrap(**_inputs())
    path = tmp_path / "native-genesis-observed.json"
    result = materialize_native_q0_bootstrap(binding=binding, path=path)

    assert path.is_file()
    assert seen["run_state"]["sequence"] == 1
    assert seen["run_state"]["active_gate"] == "UR.G0"
    assert result["observation_projection"]["status"] == "OBSERVED"


def test_native_genesis_enters_observation_outbox_with_source_identity(tmp_path, monkeypatch):
    from tools.node_architect import observation_publisher

    def receiver_offline(*args, **kwargs):
        raise observation_publisher.DwoTransportError("offline")

    monkeypatch.setattr(observation_publisher, "send_event", receiver_offline)
    from tools.node_architect.q0_native_bootstrap import build_native_q0_bootstrap, materialize_native_q0_bootstrap

    for key, value in {
        "GWC_DWO_OBSERVATION_ENDPOINT": "https://dwo.invalid/ingest",
        "GWC_DWO_MACHINE_SECRET": "x" * 32,
        "GWC_DWO_KEY_ID": "unit-key",
        "GWC_DWO_SOURCE_ID": "unit-source",
        "GWC_DWO_OUTBOX_PATH": str(tmp_path / "outbox.sqlite"),
    }.items():
        monkeypatch.setenv(key, value)

    binding = build_native_q0_bootstrap(**_inputs())
    path = tmp_path / "genesis.json"
    projection = materialize_native_q0_bootstrap(binding=binding, path=path)["observation_projection"]
    assert projection["status"] == "QUEUED"
    event = projection["event"]
    assert event["event_type"] == "RUN_CREATED"
    assert event["sequence"] == 1
    assert event["runtime"]["gate"] == "UR.G0"
    assert event["runtime"]["node_id"] == "q0.qualification-campaign"
    assert event["source_digest"] == binding["run_state"]["state_digest"]
    assert event["source"]["sha"] == _inputs()["candidate_sha"]
    repeated = materialize_native_q0_bootstrap(binding=binding, path=path)["observation_projection"]
    assert repeated["event"] == event


def test_controller_closes_g6_without_advancing_past_final_gate(monkeypatch):
    from test_q0_universal_qualification import _acceptance, _cert_inputs
    from tools.node_architect.observation_event import build_controller_decision_observation_event
    from tools.node_architect.q0_native_bootstrap import build_native_q0_bootstrap
    from tools.node_architect.q0_qualification import certify_q0_runtime, create_q0_accepted_handoff
    from tools.node_architect.universal_run_controller import UniversalController, UniversalControllerError, _digest

    cert_inputs = _cert_inputs()
    inputs = _inputs()
    inputs["execution_plan"]["run_id"] = cert_inputs["run_id"]
    inputs["candidate_sha"] = cert_inputs["candidate_sha"]
    binding = build_native_q0_bootstrap(**inputs)
    state = binding["run_state"]
    state.update(sequence=7, active_gate="UR.G6", next_owner="CONTROLLER",
                 typed_next="CONTINUE_UNIVERSAL_LANE_REMEDIATION")
    state["state_digest"] = _digest(state, "state_digest")
    controller = UniversalController.from_manifest(profile=binding["profile"], manifest=binding)
    controller.assign_current_action()

    monkeypatch.setattr("tools.node_architect.q0_qualification.verify_native_load_proof", lambda *_a, **_k: True)
    cert = certify_q0_runtime(**cert_inputs)
    acceptance = _acceptance(cert)["acceptance"]
    bundle = create_q0_accepted_handoff(certification=cert, acceptance=acceptance,
                                       created_at="2026-10-02T14:03:00Z")
    evidence = {
        "Q0_ACCEPTANCE_RECEIPT": bundle["acceptance"],
        "CLOSURE_RECEIPT": bundle["closure"],
        "HANDOFF_RECEIPT": bundle["handoff"],
    }
    decision = controller.complete_controller_owned_gate(evidence=evidence)
    assert decision["gate_advanced"] is False
    assert decision["typed_next"] == "TERMINAL"
    assert controller.run_state["sequence"] == 8
    assert controller.run_state["terminal_state"] == "ACCEPTED"
    with pytest.raises(UniversalControllerError, match="RUN_STATE_TERMINAL"):
        controller.assign_current_action()
    assert controller.complete_controller_owned_gate(evidence=evidence, expected_sequence=7)["idempotent_replay"]

    event = build_controller_decision_observation_event(
        decision, source_repository=inputs["execution_plan"]["source_repo"],
        source_sha=inputs["candidate_sha"], runtime_epoch=binding["profile"]["runtime_epoch"],
        emitted_at="2026-10-02T14:03:00Z",
    )
    assert event["runtime"]["gate"] == "UR.G6"
    assert event["runtime"]["state"] == "PASSED"
    assert event["payload"]["terminal_state"] == "ACCEPTED"
    assert event["authority_ref"] is None
