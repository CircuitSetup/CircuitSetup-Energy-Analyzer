from types import SimpleNamespace

import pytest

from custom_components.circuitsetup_energy_analyzer.state import circuit_is_learning


@pytest.mark.parametrize("status", ["learning", "waiting_for_delta"])
def test_comparable_energy_relearning_does_not_reset_mature_circuit(status) -> None:
    state = SimpleNamespace(
        learning_by_circuit={"fridge": False},
        energy_usage_evidence_by_circuit={
            "fridge": {"status": status, "learning_complete": True},
        },
    )
    assert circuit_is_learning(state, "fridge") is False
    state.learning_by_circuit["fridge"] = True
    assert circuit_is_learning(state, "fridge") is True


@pytest.mark.parametrize("evidence", [
    {"status": "learning"},
    {"status": "waiting_for_delta"},
    {"status": "learning", "learning_complete": False},
])
def test_incomplete_energy_observations_still_gate_circuit_learning(evidence) -> None:
    state = SimpleNamespace(
        learning_by_circuit={"fridge": False},
        energy_usage_evidence_by_circuit={"fridge": evidence},
    )
    assert circuit_is_learning(state, "fridge") is True
