from __future__ import annotations

import inspect
from collections.abc import Iterable, Mapping
from typing import Any

from .config_parsing import circuit_configs_from_entry_data
from .const import DOMAIN
from .ids import tuple_id as _tuple_id
from .models import Severity

REPAIR_OPEN_PATH = "/config/integrations/integration/circuitsetup_energy_analyzer"

_REPAIR_FIXES: dict[str, str] = {
    "missing_source_entities": "Add at least one source sensor in integration options.",
    "missing_required_sensor": (
        "Review circuit assignments and replace the missing source sensor."
    ),
    "invalid_source_sensor": (
        "Restore valid numeric data from the unavailable or invalid source sensor."
    ),
    "invalid_source_timestamp": (
        "Correct the source sensor update timestamp before using it for analysis."
    ),
    "phase_mismatch": "Review the selected split-phase channels and CT orientation.",
    "stale_source_sensor": "Restore updates from the stale source sensor.",
    "missing_energy_source": "Add a cumulative kWh source for this circuit.",
    "missing_mains_source": "Add aggregate mains or whole-home source sensors.",
    "missing_electrical_metrics": (
        "Add the supporting watts, amps, voltage, apparent power, or power factor "
        "inputs for this circuit."
    ),
    "check_ct_direction": "Review CT direction and the configured power-flow mode.",
    "dual_phase_missing_leg": "Review the selected leg A and leg B source sensors.",
    "missing_rain_context_source": (
        "Add a rain source or disable rain-pump context for this circuit."
    ),
    "missing_water_flow_source": (
        "Add a water-flow source or disable water-flow context for this circuit."
    ),
    "hvac_thermostat_source": (
        "Restore the selected thermostat or temperature sensor, or update the "
        "thermostat mapping."
    ),
    "hvac_response_slower": (
        "Inspect HVAC operating conditions, filters, airflow, and service needs."
    ),
    "utility_comparison_source_mismatch": (
        "Review utility comparison source and measured kWh settings."
    ),
    "utility_comparison_missing_utility_source": (
        "Add or repair the utility, Opower, or recorder statistics kWh source."
    ),
    "utility_comparison_missing_measured_source": (
        "Add or repair the local measured cumulative kWh source."
    ),
    "unexpected_negative_real_power": (
        "Check CT orientation or change the circuit power-flow mode if export is "
        "expected."
    ),
    "missing_mains_nilm_sensor": "Review mains NILM source sensors.",
    "low_nilm_confidence": (
        "Review overlapping NILM events before acting on signatures."
    ),
}


def issue_id_for_circuit_problem(entry_id: str, circuit_id: str, problem: str) -> str:
    """Return a stable Repairs issue id for a circuit setup/data-quality problem."""
    return _tuple_id(DOMAIN, entry_id, circuit_id, problem)


def _issue_registry(hass: Any) -> Any:
    from homeassistant.helpers import issue_registry as ir

    get_registry = getattr(ir, "async_get", None)
    if get_registry is None:
        return None

    try:
        return get_registry(hass)
    except (AttributeError, TypeError):
        return None


async def async_retire_removed_circuit_issues(
    hass: Any, entry_id: str, active: set[str]
) -> None:
    """Only retire issues whose complete scoped ID matches this entry."""
    issues = getattr(_issue_registry(hass), "issues", {})
    for (domain, issue_id), issue in tuple(issues.items()):
        if domain != DOMAIN or not isinstance(issue.data, Mapping):
            continue
        circuit = issue.data.get("circuit_id")
        problem = issue.data.get("problem")
        if (
            isinstance(circuit, str)
            and circuit not in active
            and isinstance(problem, str)
            and issue_id == issue_id_for_circuit_problem(entry_id, circuit, problem)
        ):
            await async_delete_circuit_issue(hass, circuit, problem, entry_id=entry_id)


def retire_legacy_circuit_issues(
    hass: Any, entry_id: str, circuit_id: str, problems: Iterable[str]
) -> None:
    """Retire unscoped issues once every possible owner has reconciled them."""
    from homeassistant.helpers import issue_registry as ir

    registry = _issue_registry(hass)
    if registry is None:
        return
    legacy_ids = [_tuple_id(DOMAIN, circuit_id, problem) for problem in problems]
    existing = [key for key in legacy_ids if registry.async_get_issue(DOMAIN, key)]
    if not existing:
        return

    owners = {
        entry.entry_id
        for entry in hass.config_entries.async_entries(DOMAIN)
        if any(
            config.circuit_id == circuit_id
            for config in circuit_configs_from_entry_data(entry.data, entry.options)
        )
    }
    checked = hass.data.setdefault(f"{DOMAIN}_legacy_repair_checks", {})
    for key in existing:
        checked.setdefault(key, set()).add(entry_id)
        if owners <= checked[key]:
            ir.async_delete_issue(hass, DOMAIN, key)
            del checked[key]


def existing_circuit_problem_issues(
    hass: Any,
    circuit_id: str,
    problems: Iterable[str],
    *,
    entry_id: str,
) -> set[tuple[str, str]]:
    """Return known circuit problem issues currently present in HA Repairs."""
    get_issue = getattr(_issue_registry(hass), "async_get_issue", None)
    if get_issue is None:
        return set()

    existing: set[tuple[str, str]] = set()
    for problem in problems:
        problem_text = str(problem or "").strip()
        if not problem_text:
            continue
        if get_issue(
            DOMAIN, issue_id_for_circuit_problem(entry_id, circuit_id, problem_text)
        ):
            existing.add((circuit_id, problem_text))
    return existing


async def async_create_data_quality_issue(
    hass: Any,
    circuit_id: str,
    problem: str,
    severity: Severity | str = Severity.WARNING,
    source_entities: Iterable[str] = (),
    data: Mapping[str, Any] | None = None,
    *,
    entry_id: str,
) -> None:
    """Create a Home Assistant Repairs issue for data quality/config problems."""
    await async_create_circuit_issue(
        hass,
        circuit_id,
        problem,
        severity=severity,
        source_entities=source_entities,
        data=data,
        entry_id=entry_id,
    )


async def async_create_circuit_issue(
    hass: Any,
    circuit_id: str,
    problem: str,
    severity: Severity | str = Severity.WARNING,
    source_entities: Iterable[str] = (),
    data: Mapping[str, Any] | None = None,
    *,
    entry_id: str,
) -> None:
    """Create a Home Assistant Repairs issue for one circuit problem."""
    from homeassistant.helpers import issue_registry as ir

    create_issue = getattr(ir, "async_create_issue", None)
    if create_issue is None:
        return

    issue_severity = _ha_issue_severity(ir, severity)
    issue_data = _repair_issue_data(
        circuit_id,
        problem,
        source_entities=source_entities,
        data=data,
    )
    kwargs: dict[str, Any] = {
        "is_fixable": False,
        "is_persistent": True,
        "severity": issue_severity,
        "translation_key": problem,
        "data": issue_data,
    }
    if _call_accepts_keyword(create_issue, "translation_placeholders"):
        kwargs["translation_placeholders"] = _repair_translation_placeholders(
            issue_data
        )

    _call_issue_registry(
        create_issue,
        hass,
        DOMAIN,
        issue_id_for_circuit_problem(entry_id, circuit_id, problem),
        **kwargs,
    )


async def async_delete_data_quality_issue(
    hass: Any,
    circuit_id: str,
    problem: str,
    *,
    entry_id: str,
) -> None:
    """Delete a Home Assistant Repairs issue for a resolved data-quality problem."""
    await async_delete_circuit_issue(hass, circuit_id, problem, entry_id=entry_id)


async def async_delete_circuit_issue(
    hass: Any,
    circuit_id: str,
    problem: str,
    *,
    entry_id: str,
) -> None:
    """Delete a Home Assistant Repairs issue for a resolved circuit problem."""
    from homeassistant.helpers import issue_registry as ir

    delete_issue = getattr(ir, "async_delete_issue", None)
    if delete_issue is None:
        return

    _call_issue_registry(
        delete_issue,
        hass,
        DOMAIN,
        issue_id_for_circuit_problem(entry_id, circuit_id, problem),
    )


def _call_issue_registry(call: Any, hass: Any, *args: Any, **kwargs: Any) -> None:
    try:
        call(hass, *args, **kwargs)
    except (AttributeError, TypeError):
        if getattr(hass, "config", None) is None:
            return
        raise


def _ha_issue_severity(issue_registry: Any, severity: Severity | str) -> Any:
    issue_severity = getattr(issue_registry, "IssueSeverity", None)
    value = severity.value if isinstance(severity, Severity) else str(severity)
    if value not in {Severity.WARNING.value, Severity.ERROR.value}:
        value = Severity.WARNING.value
    if issue_severity is None:
        return value

    return getattr(issue_severity, value.upper(), value)


def _repair_issue_data(
    circuit_id: str,
    problem: str,
    *,
    source_entities: Iterable[str] = (),
    data: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    fix = _REPAIR_FIXES.get(
        problem,
        "Review this circuit in integration options.",
    )
    issue_data = {
        "circuit_id": circuit_id,
        "circuit_name": circuit_id,
        "problem": problem,
        "fix": fix,
        "open_path": REPAIR_OPEN_PATH,
        "recommended_action": fix,
        "source_entities": _dedupe_strings(source_entities),
    }
    if data is not None:
        issue_data.update(dict(data))
    return issue_data


def _repair_translation_placeholders(issue_data: Mapping[str, Any]) -> dict[str, str]:
    source_entities = issue_data.get("source_entities", ())
    source_text = (
        ", ".join(str(entity_id) for entity_id in source_entities)
        if source_entities
        else "none"
    )
    return {
        "circuit_id": str(issue_data.get("circuit_id", "")),
        "circuit_name": str(issue_data.get("circuit_name", "")),
        "fix": str(issue_data.get("fix", "")),
        "open_path": str(issue_data.get("open_path", "")),
        "reason": str(issue_data.get("reason", "")),
        "recommended_action": str(issue_data.get("recommended_action", "")),
        "source_entities": source_text,
    }


def _dedupe_strings(values: Iterable[str]) -> list[str]:
    result: list[str] = []
    for value in values:
        if isinstance(value, str) and value and value not in result:
            result.append(value)
    return result


def _call_accepts_keyword(callable_obj: Any, keyword: str) -> bool:
    try:
        parameters = inspect.signature(callable_obj).parameters.values()
    except (TypeError, ValueError):
        return True
    return any(
        parameter.kind is inspect.Parameter.VAR_KEYWORD or parameter.name == keyword
        for parameter in parameters
    )
