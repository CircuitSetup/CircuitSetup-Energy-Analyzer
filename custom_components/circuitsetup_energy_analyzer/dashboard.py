from __future__ import annotations

import math
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlencode

from .alert_links import DEFAULT_ALERT_EVIDENCE_PATH, appliance_detail_path
from .appliance_metadata import appliance_icon_for_profile
from .const import (
    DASHBOARD_LAYOUT_EXPERT,
    DASHBOARD_LAYOUT_STANDARD,
    DASHBOARD_LAYOUTS,
    DEFAULT_DASHBOARD_LAYOUT,
    DOMAIN,
)
from .localized_text import translation_section, translation_text
from .managers.source_samples import normalized_leg
from .profiles import nilm_detection_enabled, nilm_source_kind


def _dashboard_text(*keys: str) -> str:
    return translation_text("dashboard", *keys)


DASHBOARD_TITLE = _dashboard_text("title")
DASHBOARD_URL_PATH = "circuitsetup-energy-analyzer"
DASHBOARD_ICON = "mdi:home-lightning-bolt-outline"
DASHBOARD_COLUMNS = 4
NILM_DASHBOARD_GRAPHS_CARD = "custom:circuitsetup-energy-analyzer-dashboard-graphs"
HOUSE_FLOW_CARD = "custom:circuitsetup-energy-analyzer-house-flow"
APPLIANCE_GRID_CARD = "custom:circuitsetup-energy-analyzer-appliance-grid"
ENERGY_COST_CARD = "custom:circuitsetup-energy-analyzer-energy-cost"
CONTEXT_GRAPH_CARD = "custom:circuitsetup-energy-analyzer-context-graph"
DATE_RANGE_CARD = "custom:circuitsetup-energy-analyzer-date-range"
SUMMARY_CARD = "custom:circuitsetup-energy-analyzer-summary"
HVAC_ASSOCIATIONS_CARD = "custom:circuitsetup-energy-analyzer-hvac-associations"
SECTIONS_FOOTER_MIN_VERSION = (2026, 3)
DASHBOARD_CUSTOM_CARD_TYPES = (
    HOUSE_FLOW_CARD,
    APPLIANCE_GRID_CARD,
    ENERGY_COST_CARD,
    CONTEXT_GRAPH_CARD,
    DATE_RANGE_CARD,
    SUMMARY_CARD,
    HVAC_ASSOCIATIONS_CARD,
    NILM_DASHBOARD_GRAPHS_CARD,
)
NILM_ESTIMATED_POWER_KEY = "estimated_power"

_DASHBOARD_ENTITY_DOMAINS = {
    "activity_summary": "sensor",
    "average_cost_per_day": "sensor",
    "average_kwh_per_day": "sensor",
    "balance_power": "sensor",
    "billing_cycle_usage": "sensor",
    "cost_cycle": "sensor",
    "cost_cycle_forecast": "sensor",
    "cost_today": "sensor",
    "daily_energy_usage": "sensor",
    "energy_summary": "sensor",
    "health_summary": "sensor",
    "monitored_coverage": "sensor",
    "monitored_power": "sensor",
    "nilm_signature_count": "sensor",
    "nilm_unknown_loads": "sensor",
    "solar_flow_status": "sensor",
    "solar_surplus_power": "sensor",
    "utility_comparison_status": "sensor",
    "water_flow_correlation": "sensor",
    "weather_context": "sensor",
}


@dataclass(frozen=True, slots=True)
class DashboardCircuit:
    """Registry-resolved circuit data used by every generated view."""

    circuit_id: str
    name: str
    profile: str
    mode: str
    area: str | None
    is_mains: bool
    is_hvac: bool
    nilm_detection_enabled: bool
    detail_path: str
    power_entities: tuple[str, ...]
    chart_power_entities: tuple[str, ...]
    power_legs: tuple[str | None, ...]
    current_entities: tuple[str, ...]
    current_legs: tuple[str | None, ...]
    voltage_entities: tuple[str, ...]
    voltage_legs: tuple[str | None, ...]
    power_factor_entities: tuple[str, ...]
    power_factor_legs: tuple[str | None, ...]
    entities: Mapping[str, str]


@dataclass(frozen=True, slots=True)
class DashboardContext:
    """One semantic model for the generated dashboard."""

    circuits: tuple[DashboardCircuit, ...]
    appliances: tuple[DashboardCircuit, ...]
    mains: tuple[DashboardCircuit, ...]
    hvac: tuple[DashboardCircuit, ...]
    primary_mains: DashboardCircuit | None
    setup_health_entity: str | None
    registry_lookup: Mapping[str, Any] | None
    entry_id: str | None
    outdoor_temperature_entity: str | None
    mains_voltage_entities: tuple[str, ...]
    layout: str
    has_weather: bool
    has_water: bool

WATER_FLOW_PROFILES = {
    "sump_pump",
    "washer",
    "dishwasher",
    "water_heater",
    "water_pump",
    "well_pump",
}
HVAC_WEATHER_PROFILES = {
    "hvac",
    "hvac_compressor",
    "heat_pump",
    "mini_split",
    "hvac_blower",
    "electric_heat",
}


def normalize_dashboard_layout(value: Any) -> str:
    """Return a supported recommended-dashboard layout."""
    normalized = str(value or "").strip().lower()
    if normalized in DASHBOARD_LAYOUTS:
        return normalized
    return DEFAULT_DASHBOARD_LAYOUT


def build_recommended_dashboard(
    circuits: Iterable[Any],
    layout: Any,
    *,
    hass: Any | None = None,
    entry_id: str | None = None,
    outdoor_temperature_entity: str | None = None,
    mains_voltage_entities: Iterable[str] = (),
) -> dict[str, Any]:
    """Build a recommended Lovelace dashboard config for analyzer circuits."""
    context = _dashboard_context(
        circuits,
        layout,
        hass=hass,
        entry_id=entry_id,
        outdoor_temperature_entity=outdoor_temperature_entity,
        mains_voltage_entities=mains_voltage_entities,
    )
    home_view = _build_home_view(context)
    home_cards = home_view["sections"][0]["cards"]
    if voltage_card := _line_voltage_card(context, hass=hass):
        summary_card = home_cards.pop()
        home_cards.append(
            {
                "type": "grid",
                "columns": 1,
                "square": False,
                "cards": [summary_card, voltage_card],
                "grid_options": {"columns": 12},
            }
        )
    home_cards.insert(
        0,
        {
            "type": SUMMARY_CARD,
            "today_summary": True,
            "entry_id": context.entry_id,
            "api_path": f"{DOMAIN}/appliance_insights",
            "labels": dict(translation_section("dashboard", "live_cards")),
            "grid_options": {"columns": 12},
        },
    )
    if context.appliances:
        home_cards.extend(
            _build_appliances_view(context)["sections"][0]["cards"]
        )
    if context.appliances or context.primary_mains is not None:
        home_cards.append(
            {
                "type": ENERGY_COST_CARD,
                "title": _dashboard_text("cards", "energy_and_costs"),
                "entry_id": context.entry_id,
                "api_path": f"{DOMAIN}/appliance_insights",
                "primary_mains": _dashboard_circuit_payload(
                    context.primary_mains,
                    ("daily_energy_usage", "cost_today"),
                    live_context=context,
                ),
                "appliances": [
                    _appliance_card_payload(circuit, live_context=context)
                    for circuit in context.appliances
                ],
                "labels": dict(translation_section("dashboard", "live_cards")),
                "grid_options": {"columns": 12},
            }
        )
    contextual_cards: list[dict[str, Any]] = []
    if (
        context.layout in {DASHBOARD_LAYOUT_STANDARD, DASHBOARD_LAYOUT_EXPERT}
        and (context.has_weather or context.has_water)
    ):
        contextual_cards = _build_insights_view(context)["sections"][0]["cards"]
    contextual_graphs = [
        card for card in contextual_cards if card.get("type") == CONTEXT_GRAPH_CARD
    ]
    contextual_insights = [
        card for card in contextual_cards if card.get("type") != CONTEXT_GRAPH_CARD
    ]
    views = [home_view]
    energy_costs_view = _build_energy_costs_view(
        context,
        contextual_graphs=contextual_graphs,
    )
    if energy_costs_view["sections"][0]["cards"]:
        views.append(energy_costs_view)
    insight_cards: list[dict[str, Any]] = []
    if (
        context.layout in {DASHBOARD_LAYOUT_STANDARD, DASHBOARD_LAYOUT_EXPERT}
        and _nilm_sources(context)
    ):
        insight_cards.extend(
            _build_mains_nilm_view(context)["sections"][0]["cards"]
        )
    insight_cards.extend(contextual_insights)
    if context.layout == DASHBOARD_LAYOUT_EXPERT and context.circuits:
        insight_cards.extend(
            _build_diagnostics_view(context)["sections"][0]["cards"]
        )
    if context.layout in {DASHBOARD_LAYOUT_STANDARD, DASHBOARD_LAYOUT_EXPERT}:
        billing_rows = _billing_cycle_rows(context)
        if billing_rows:
            insight_cards.append(
                _summary_card(
                    _dashboard_text("cards", "billing_cycle"),
                    entities=billing_rows,
                )
            )
    if insight_cards:
        views.append(
            _dashboard_view(
                title=_dashboard_text("views", "insights"),
                path="insights",
                icon="mdi:lightbulb-on-outline",
                cards=insight_cards,
            )
        )
    for view in views:
        cards = view["sections"][0]["cards"]
        content_card_count = len(cards)
        date_card = {
            "type": DATE_RANGE_CARD,
            "entry_id": context.entry_id,
            "api_path": f"{DOMAIN}/appliance_insights",
            "labels": dict(translation_section("dashboard", "live_cards")),
        }
        if _sections_footer_supported():
            view["footer"] = {"card": date_card}
        else:
            view["sections"].append(
                {
                    "type": "grid",
                    "column_span": DASHBOARD_COLUMNS,
                    "cards": [
                        {
                            **date_card,
                            "grid_options": {"columns": "full"},
                        }
                    ],
                }
            )
        # A full-width section has 12 card cells for each spanned view column.
        card_columns = (
            24
            if view["path"] == "energy-costs"
            or (view["path"] == "overview" and content_card_count > 1)
            else (DASHBOARD_COLUMNS * 12)
            // min(
                DASHBOARD_COLUMNS,
                max(1, content_card_count),
            )
        )
        for card in cards:
            if view["path"] == "overview":
                card["grid_options"]["columns"] = 24
            else:
                card["grid_options"]["columns"] = card_columns
    return {
        "title": DASHBOARD_TITLE,
        "views": views,
    }


def _sections_footer_supported() -> bool:
    try:
        from homeassistant.const import __version__

        year, month = (int(part) for part in str(__version__).split(".")[:2])
    except (ImportError, TypeError, ValueError):
        return False
    return (year, month) >= SECTIONS_FOOTER_MIN_VERSION


def _dashboard_context(
    circuits: Iterable[Any],
    layout: Any,
    *,
    hass: Any | None,
    entry_id: str | None,
    outdoor_temperature_entity: str | None,
    mains_voltage_entities: Iterable[str],
) -> DashboardContext:
    registry_lookup = _registry_entity_lookup(hass, entry_id)
    resolved = tuple(
        _dashboard_circuit(
            circuit,
            registry_lookup=registry_lookup,
            hass=hass,
            entry_id=entry_id,
        )
        for circuit in circuits
        if _circuit_id(circuit)
    )
    appliances = tuple(circuit for circuit in resolved if not circuit.is_mains)
    mains = tuple(circuit for circuit in resolved if circuit.is_mains)
    hvac = tuple(circuit for circuit in appliances if circuit.is_hvac)
    outdoor_entity = str(outdoor_temperature_entity or "").strip() or None
    has_registry = registry_lookup is not None
    has_weather = bool(outdoor_entity) or (
        has_registry
        and any(circuit.entities.get("weather_context") for circuit in hvac)
    )
    water_profiles = {_normalized_value(profile) for profile in WATER_FLOW_PROFILES}
    has_water = any(
        circuit.profile in water_profiles
        and (
            circuit.entities.get("water_flow_correlation")
            if has_registry
            else False
        )
        for circuit in appliances
    )
    return DashboardContext(
        circuits=resolved,
        appliances=appliances,
        mains=mains,
        hvac=hvac,
        primary_mains=mains[0] if mains else None,
        setup_health_entity=_resolved_setup_health_entity_id(
            registry_lookup=registry_lookup,
            hass=hass,
            entry_id=entry_id,
        ),
        registry_lookup=registry_lookup,
        entry_id=entry_id,
        outdoor_temperature_entity=outdoor_entity,
        mains_voltage_entities=tuple(
            _dedupe(
                sorted(
                    str(entity_id).strip()
                    for entity_id in mains_voltage_entities
                    if str(entity_id).strip()
                )
            )
        ),
        layout=normalize_dashboard_layout(layout),
        has_weather=has_weather,
        has_water=has_water,
    )


def _dashboard_circuit(
    circuit: Any,
    *,
    registry_lookup: Mapping[str, Any] | None,
    hass: Any | None,
    entry_id: str | None,
) -> DashboardCircuit:
    circuit_id = _circuit_id(circuit)
    is_mains = _is_mains_circuit(circuit)
    source_refs = {
        role: _source_refs_for_role(circuit, role, hass=hass)
        for role in ("real_power", "current", "voltage", "power_factor")
    }
    power_entities = tuple(entity_id for entity_id, _leg in source_refs["real_power"])
    current_entities = tuple(entity_id for entity_id, _leg in source_refs["current"])
    voltage_entities = tuple(entity_id for entity_id, _leg in source_refs["voltage"])
    power_factor_entities = tuple(
        entity_id for entity_id, _leg in source_refs["power_factor"]
    )
    entities = {}
    for entity_key, entity_domain in _DASHBOARD_ENTITY_DOMAINS.items():
        entity_id = _resolved_entity_id(
            circuit_id,
            (entity_domain, entity_key, entity_key),
            registry_lookup=registry_lookup,
            hass=hass,
            entry_id=entry_id,
        )
        if entity_id:
            entities[entity_key] = entity_id
    return DashboardCircuit(
        circuit_id=circuit_id,
        name=_circuit_name(circuit),
        profile=_circuit_profile(circuit),
        mode=_circuit_mode(circuit),
        area=str(_circuit_value(circuit, "area") or "").strip() or None,
        is_mains=is_mains,
        is_hvac=_is_hvac_circuit(circuit),
        nilm_detection_enabled=nilm_detection_enabled(circuit),
        detail_path=appliance_detail_path(entry_id, circuit_id=circuit_id),
        power_entities=power_entities,
        chart_power_entities=(
            _mains_chart_power_entities(power_entities, hass=hass)
            if is_mains
            else power_entities
        ),
        power_legs=tuple(leg for _entity_id, leg in source_refs["real_power"]),
        current_entities=current_entities,
        current_legs=tuple(leg for _entity_id, leg in source_refs["current"]),
        voltage_entities=voltage_entities,
        voltage_legs=tuple(leg for _entity_id, leg in source_refs["voltage"]),
        power_factor_entities=power_factor_entities,
        power_factor_legs=tuple(
            leg for _entity_id, leg in source_refs["power_factor"]
        ),
        entities=entities,
    )


def _source_refs_for_role(
    circuit: Any,
    role: str,
    *,
    hass: Any | None,
) -> tuple[tuple[str, str | None], ...]:
    sensors = _circuit_value(circuit, "sensors") or ()
    refs: list[tuple[str, str | None]] = []
    seen: set[str] = set()
    for sensor in sensors:
        sensor_role = _entry_value(sensor, "role")
        if _normalized_value(sensor_role) != role:
            continue
        entity_id = str(_entry_value(sensor, "entity_id") or "").strip()
        if (
            entity_id
            and entity_id not in seen
            and not _entity_is_apparent_or_reactive_power(hass, entity_id)
        ):
            leg = normalized_leg(_entry_value(sensor, "leg"))
            refs.append((entity_id, leg))
            seen.add(entity_id)
    return tuple(refs)


def _mains_chart_power_entities(
    entity_ids: Iterable[str],
    *,
    hass: Any | None,
) -> tuple[str, ...]:
    excluded = ("voltage", "frequency")
    included = ("watts", "active power")
    accepted = []
    for entity_id in entity_ids:
        label = _mains_chart_power_label(hass, entity_id)
        unit, device_class = _entity_power_metadata(hass, entity_id)
        if "harmonic" in label:
            continue
        if unit and unit not in {"w", "kw", "mw"}:
            continue
        if any(token in label for token in included):
            accepted.append(entity_id)
            continue
        if any(token in label for token in excluded):
            continue
        if "power" in label or unit in {"w", "kw"} or device_class == "power":
            accepted.append(entity_id)
    return tuple(accepted)


def _mains_chart_power_label(hass: Any | None, entity_id: str) -> str:
    friendly_name = ""
    states = getattr(hass, "states", None)
    get_state = getattr(states, "get", None)
    if callable(get_state):
        state = get_state(entity_id)
        friendly_name = str(
            (getattr(state, "attributes", {}) or {}).get("friendly_name", "")
        )
    return re.sub(r"[^a-z0-9]+", " ", f"{entity_id} {friendly_name}".lower())


def _build_home_view(context: DashboardContext) -> dict[str, Any]:
    summary = {
        "type": HOUSE_FLOW_CARD,
        "title": _dashboard_text("cards", "home_summary"),
        "entry_id": context.entry_id,
        "api_path": f"{DOMAIN}/appliance_insights",
        "setup_health_entity": context.setup_health_entity,
        "setup_health_path": _setup_health_panel_path(context.entry_id),
        "primary_mains": _dashboard_circuit_payload(
            context.primary_mains,
            (
                "daily_energy_usage",
                "cost_today",
                "average_kwh_per_day",
                "average_cost_per_day",
                "monitored_power",
                "balance_power",
                "monitored_coverage",
                "nilm_unknown_loads",
                "solar_flow_status",
                "solar_surplus_power",
            ),
            live_context=context,
        ),
        "appliances": [
            _appliance_card_payload(circuit, live_context=context)
            for circuit in context.appliances
        ],
        "labels": dict(translation_section("dashboard", "live_cards")),
    }
    cards = []
    mains_rows = _mains_power_current_rows(context.primary_mains)
    if mains_rows:
        cards.append(
            {
                "type": CONTEXT_GRAPH_CARD,
                "title": _dashboard_text("cards", "mains_total_power_and_amps"),
                "y_axis_label": (
                    "W"
                    if _mains_power_sources_available(context.primary_mains)
                    else "A"
                ),
                "entities": mains_rows,
                "labels": dict(translation_section("dashboard", "live_cards")),
            }
        )
    power_rows = _appliance_power_rows(context)
    if power_rows:
        cards.append(
            {
                "type": CONTEXT_GRAPH_CARD,
                "title": _dashboard_text("cards", "all_appliance_power"),
                "y_axis_label": "W",
                "entities": power_rows,
                "labels": dict(translation_section("dashboard", "live_cards")),
            }
        )
    cards.append(summary)
    return _dashboard_view(
        title=_dashboard_text("views", "home"),
        path="overview",
        icon=DASHBOARD_ICON,
        cards=cards,
    )


def _mains_power_current_rows(
    mains: DashboardCircuit | None,
) -> list[dict[str, Any]]:
    if mains is None:
        return []
    calculated_power = _mains_calculated_power_available(mains)
    current_axis = "right" if mains.chart_power_entities or calculated_power else "left"
    rows: list[dict[str, Any]] = [
        *[
            {
                "entity": entity_id,
                "name": _dashboard_text("live_cards", "mains_total_power"),
                "series_id": "mains:power",
                "axis": "left",
            }
            for entity_id in mains.chart_power_entities
        ],
        *[
            {
                "entity": entity_id,
                "name": _dashboard_text("live_cards", "total_amps"),
                "series_id": "mains:current",
                "axis": current_axis,
                **_source_leg_field(mains.current_legs, index),
            }
            for index, entity_id in enumerate(mains.current_entities)
        ],
    ]
    if calculated_power:
        rows.extend(
            {
                "entity": entity_id,
                "name": "Mains voltage",
                "series_id": "mains:voltage",
                "axis": "left",
                "hidden": True,
                **_source_leg_field(mains.voltage_legs, index),
            }
            for index, entity_id in enumerate(mains.voltage_entities)
        )
        rows.extend(
            {
                "entity": entity_id,
                "name": "Mains power factor",
                "series_id": "mains:power_factor",
                "axis": "left",
                "hidden": True,
                **_source_leg_field(mains.power_factor_legs, index),
            }
            for index, entity_id in enumerate(mains.power_factor_entities)
        )
    return rows


def _source_leg_field(
    legs: tuple[str | None, ...],
    index: int,
) -> dict[str, str]:
    leg = legs[index] if index < len(legs) else None
    return {"leg": leg} if leg else {}


def _mains_calculated_power_available(mains: DashboardCircuit | None) -> bool:
    return bool(
        mains
        and mains.current_entities
        and mains.voltage_entities
        and mains.power_factor_entities
    )


def _mains_power_sources_available(mains: DashboardCircuit | None) -> bool:
    return bool(
        mains
        and (mains.chart_power_entities or _mains_calculated_power_available(mains))
    )


def _line_voltage_card(
    context: DashboardContext,
    *,
    hass: Any | None,
) -> dict[str, Any] | None:
    if not context.mains_voltage_entities:
        return None
    gauges = []
    for entity_id in context.mains_voltage_entities:
        minimum, maximum = _voltage_gauge_bounds(hass, entity_id)
        gauges.append(
            {
                "type": "gauge",
                "entity": entity_id,
                "needle": True,
                "min": minimum,
                "max": maximum,
            }
        )
    return {
        "type": "grid",
        "title": _dashboard_text("cards", "line_voltage"),
        "columns": min(2, len(gauges)),
        "square": False,
        "cards": gauges,
        "grid_options": {"columns": 12},
    }


def _voltage_gauge_bounds(hass: Any | None, entity_id: str) -> tuple[int, int]:
    states = getattr(hass, "states", None)
    get_state = getattr(states, "get", None)
    state = get_state(entity_id) if callable(get_state) else None
    try:
        value = float(getattr(state, "state", None))
    except (TypeError, ValueError):
        return 0, 300
    if not math.isfinite(value) or value <= 0:
        return 0, 300
    margin = max(10.0, value * 0.2)
    return (
        max(0, math.floor((value - margin) / 5) * 5),
        math.ceil((value + margin) / 5) * 5,
    )


def _appliance_power_rows(context: DashboardContext) -> list[dict[str, str]]:
    rows = [
        {
            "entity": entity_id,
            "name": circuit.name,
            "series_id": f"circuit:{circuit.circuit_id}",
            "axis": "left",
        }
        for circuit in context.appliances
        for entity_id in circuit.power_entities
    ]
    rows.extend(
        {
            **row,
            "series_id": f"nilm:{row['entity']}",
            "axis": "left",
        }
        for row in _published_nilm_power_rows(
            context.registry_lookup,
            context.entry_id,
        )
    )
    return rows


def _build_appliances_view(context: DashboardContext) -> dict[str, Any]:
    return _dashboard_view(
        title=_dashboard_text("views", "appliances"),
        path="appliances",
        icon="mdi:devices",
        cards=[
            {
                "type": APPLIANCE_GRID_CARD,
                "title": _dashboard_text("cards", "appliances"),
                "entry_id": context.entry_id,
                "api_path": f"{DOMAIN}/appliance_insights",
                "columns": 2,
                "appliances": [
                    _appliance_card_payload(circuit, live_context=context)
                    for circuit in context.appliances
                ],
                "labels": dict(translation_section("dashboard", "live_cards")),
            }
        ],
    )


def _build_energy_costs_view(
    context: DashboardContext,
    *,
    contextual_graphs: Sequence[dict[str, Any]] = (),
) -> dict[str, Any]:
    cards = list(contextual_graphs)
    if context.hvac:
        cards.append(
            {
                "type": HVAC_ASSOCIATIONS_CARD,
                "title": _dashboard_text("cards", "hvac_associations"),
                "entry_id": context.entry_id,
                "api_path": f"{DOMAIN}/hvac_associations",
                "revision_entities": [
                    circuit.entities["health_summary"]
                    for circuit in context.hvac
                    if circuit.entities.get("health_summary")
                ],
                "labels": dict(translation_section("dashboard", "live_cards")),
            }
        )
    appliance_power_rows = _published_nilm_power_rows(
        context.registry_lookup,
        context.entry_id,
    )
    if context.primary_mains is not None and appliance_power_rows:
        cards.append(
            {
                "type": CONTEXT_GRAPH_CARD,
                "title": _dashboard_text(
                    "cards",
                    "defined_nilm_appliance_power",
                ),
                "y_axis_label": "W",
                "entities": [
                    {
                        **row,
                        "series_id": f"nilm:{row['entity']}",
                        "axis": "left",
                    }
                    for row in appliance_power_rows
                ],
                "labels": dict(translation_section("dashboard", "live_cards")),
            }
        )
    return _dashboard_view(
        title=_dashboard_text("views", "energy_costs"),
        path="energy-costs",
        icon="mdi:chart-bar",
        cards=cards,
    )


def _build_mains_nilm_view(context: DashboardContext) -> dict[str, Any]:
    sources = _nilm_sources(context)
    primary = context.primary_mains
    cards: list[dict[str, Any]] = []
    if primary is not None:
        cards.append(
            {
            "type": HOUSE_FLOW_CARD,
            "mode": "mains",
            "title": _dashboard_text("cards", "mains_and_nilm"),
            "primary_mains": _dashboard_circuit_payload(
                primary,
                (
                    "monitored_power",
                    "balance_power",
                    "monitored_coverage",
                    "nilm_unknown_loads",
                    "nilm_signature_count",
                    "solar_flow_status",
                    "solar_surplus_power",
                    "utility_comparison_status",
                ),
            ),
            "secondary_mains": [
                {
                    "circuit_id": circuit.circuit_id,
                    "name": circuit.name,
                    "power_entities": list(circuit.power_entities),
                    "chart_power_entities": list(circuit.chart_power_entities),
                }
                for circuit in context.mains[1:]
            ],
            "labels": dict(translation_section("dashboard", "live_cards")),
            }
        )
    if len(sources) == 1:
        source = sources[0]
        cards.append(
            {
                "type": "button",
                "name": _dashboard_text("cards", "review_nilm_assignments"),
                "icon": "mdi:playlist-check",
                "tap_action": {
                    "action": "navigate",
                    "navigation_path": _nilm_dashboard_path(
                        context.entry_id, source.circuit_id
                    ),
                },
            }
        )
    else:
        cards.extend(
            {
                "type": "button",
                "name": _dashboard_text(
                    "cards", "open_load_separation_for_source"
                ).format(name=source.name),
                "icon": "mdi:playlist-check",
                "tap_action": {
                    "action": "navigate",
                    "navigation_path": _nilm_dashboard_path(
                        context.entry_id, source.circuit_id
                    ),
                },
            }
            for source in sources
        )
    return _dashboard_view(
        title=_dashboard_text("views", "mains_nilm"),
        path="mains-nilm",
        icon="mdi:transmission-tower",
        cards=cards,
    )


def _nilm_sources(context: DashboardContext) -> tuple[DashboardCircuit, ...]:
    return tuple(
        circuit
        for circuit in context.circuits
        if circuit.nilm_detection_enabled
        and nilm_source_kind(
            {"mode": circuit.mode, "appliance_profile": circuit.profile}
        )
        is not None
    )


def _nilm_dashboard_path(entry_id: str | None, circuit_id: str) -> str:
    return f"{DEFAULT_ALERT_EVIDENCE_PATH}?" + urlencode(
        {
            "nilm_workspace": "1",
            "entry_id": entry_id or "",
            "circuit_id": circuit_id,
        }
    )


def _build_insights_view(context: DashboardContext) -> dict[str, Any]:
    cards: list[dict[str, Any]] = []
    history_rows: list[dict[str, str]] = []
    weather_rows: list[dict[str, str]] = []
    for circuit in context.hvac:
        for entity_id in circuit.power_entities:
            history_rows.append(
                {
                    "entity": entity_id,
                    "name": f"{circuit.name} power",
                    "series_id": f"circuit:{circuit.circuit_id}",
                    "axis": "left",
                }
            )
        if entity_id := circuit.entities.get("weather_context"):
            weather_rows.append({"entity": entity_id, "name": circuit.name})
    if context.outdoor_temperature_entity:
        history_rows.append(
            {
                "entity": context.outdoor_temperature_entity,
                "name": _dashboard_text("entity_labels", "outdoor_temperature"),
                "axis": "right",
            }
        )
    if history_rows:
        cards.append(
            {
                "type": CONTEXT_GRAPH_CARD,
                "title": _dashboard_text("cards", "hvac_weather_correlation"),
                "entities": list(_dedupe_entity_rows(history_rows)),
                "labels": dict(translation_section("dashboard", "live_cards")),
            }
        )
    if weather_rows:
        cards.append(
            _summary_card(
                _dashboard_text("cards", "hvac_weather_status"),
                entities=weather_rows,
            )
        )
    water_contexts = [
        {
            "name": circuit.name,
            "series_id": f"circuit:{circuit.circuit_id}",
            "correlation_entity": entity_id,
            "power_entities": list(circuit.power_entities),
        }
        for circuit in context.appliances
        if circuit.profile in WATER_FLOW_PROFILES
        and (entity_id := circuit.entities.get("water_flow_correlation"))
    ]
    if water_contexts:
        cards.append(
            {
                "type": CONTEXT_GRAPH_CARD,
                "title": _dashboard_text("cards", "water_flow_context"),
                "water_contexts": water_contexts,
                "labels": dict(translation_section("dashboard", "live_cards")),
            }
        )
    return _dashboard_view(
        title=_dashboard_text("views", "insights"),
        path="insights",
        icon="mdi:lightbulb-on-outline",
        cards=cards,
    )


def _build_diagnostics_view(context: DashboardContext) -> dict[str, Any]:
    return _dashboard_view(
        title=_dashboard_text("views", "diagnostics"),
        path="diagnostics",
        icon="mdi:tools",
        cards=[
            _summary_card(
                _dashboard_text("expert", "heading"),
                description=_dashboard_text("expert", "description"),
                links=[
                    {
                        "name": _dashboard_text("expert", "link_label").format(
                            name=circuit.name
                        ),
                        "path": circuit.detail_path,
                    }
                    for circuit in context.appliances
                ],
            )
        ],
    )


def _dashboard_view(
    *,
    title: str,
    path: str,
    icon: str,
    cards: Sequence[dict[str, Any]],
) -> dict[str, Any]:
    return {
        "title": title,
        "path": path,
        "icon": icon,
        "type": "sections",
        "max_columns": DASHBOARD_COLUMNS,
        "dense_section_placement": True,
        "sections": [
            {
                "type": "grid",
                "column_span": DASHBOARD_COLUMNS,
                "cards": [
                    {
                        **card,
                        "grid_options": {
                            **card.get("grid_options", {}),
                            "columns": 12,
                        },
                    }
                    for card in cards
                ],
            }
        ],
    }


def _appliance_card_payload(
    circuit: DashboardCircuit,
    *,
    live_context: DashboardContext | None = None,
) -> dict[str, Any]:
    payload = {
        "circuit_id": circuit.circuit_id,
        "name": circuit.name,
        "profile": circuit.profile,
        "icon": appliance_icon_for_profile(circuit.profile) or "mdi:power-plug-outline",
        "area": circuit.area,
        "detail_path": circuit.detail_path,
        "power_entities": list(circuit.power_entities),
        "current_entities": list(circuit.current_entities),
        "voltage_entities": list(circuit.voltage_entities),
        "power_factor_entities": list(circuit.power_factor_entities),
        **_source_leg_payload(circuit),
        **_named_entities(
            circuit,
            {
                "activity_summary": "activity_entity",
                "daily_energy_usage": "energy_today_entity",
                "cost_today": "cost_today_entity",
                "health_summary": "health_entity",
            },
        ),
    }
    if live_context is not None:
        payload.update(_live_today_entity_payload(live_context, circuit))
    return payload


def _source_leg_payload(circuit: DashboardCircuit) -> dict[str, list[str | None]]:
    return {
        key: list(legs)
        for key, legs in (
            ("power_legs", circuit.power_legs),
            ("current_legs", circuit.current_legs),
            ("voltage_legs", circuit.voltage_legs),
            ("power_factor_legs", circuit.power_factor_legs),
        )
        if any(leg is not None for leg in legs)
    }


def _summary_card(
    title: str,
    *,
    entities: Sequence[Mapping[str, str]] = (),
    description: str | None = None,
    links: Sequence[Mapping[str, str]] = (),
) -> dict[str, Any]:
    return {
        "type": SUMMARY_CARD,
        "title": title,
        "entities": [dict(row) for row in entities],
        "description": description,
        "links": [dict(link) for link in links],
    }


def _dashboard_circuit_payload(
    circuit: DashboardCircuit | None,
    keys: Sequence[str],
    *,
    live_context: DashboardContext | None = None,
) -> dict[str, Any] | None:
    if circuit is None:
        return None
    payload = {
        "circuit_id": circuit.circuit_id,
        "name": circuit.name,
        "power_entities": list(circuit.power_entities),
        "current_entities": list(circuit.current_entities),
        "voltage_entities": list(circuit.voltage_entities),
        "power_factor_entities": list(circuit.power_factor_entities),
        "chart_power_entities": list(circuit.chart_power_entities),
        **_source_leg_payload(circuit),
        **_named_entities(circuit, {key: f"{key}_entity" for key in keys}),
    }
    if live_context is not None:
        payload.update(_live_today_entity_payload(live_context, circuit))
    return payload


def _live_today_entity_payload(
    context: DashboardContext,
    circuit: DashboardCircuit,
) -> dict[str, str]:
    payload: dict[str, str] = {}
    for entity_key, output_name in (
        ("daily_energy_usage", "energy_today_entity"),
        ("cost_today", "cost_today_entity"),
    ):
        entity_id = circuit.entities.get(entity_key) or _resolved_entity_id(
            circuit.circuit_id,
            ("sensor", entity_key, entity_key),
            registry_lookup=context.registry_lookup,
            hass=None,
            entry_id=context.entry_id,
        )
        if entity_id:
            payload[output_name] = entity_id
    return payload


def _named_entities(
    circuit: DashboardCircuit,
    names: Mapping[str, str],
) -> dict[str, str]:
    return {
        output_name: entity_id
        for entity_key, output_name in names.items()
        if (entity_id := circuit.entities.get(entity_key))
    }


def _billing_cycle_rows(context: DashboardContext) -> list[dict[str, str]]:
    circuits = (
        (context.primary_mains,)
        if context.primary_mains is not None
        else context.appliances
    )
    rows = []
    for circuit in circuits:
        if circuit is None:
            continue
        for key, label in (
            ("billing_cycle_usage", _dashboard_text("entity_labels", "billing_usage")),
            ("cost_cycle", _dashboard_text("entity_labels", "cost_so_far")),
            ("cost_cycle_forecast", _dashboard_text("entity_labels", "projected_cost")),
        ):
            if entity_id := circuit.entities.get(key):
                rows.append(
                    {
                        "entity": entity_id,
                        "name": f"{circuit.name} {label}",
                    }
                )
    return rows


def dashboard_storage_payload(
    circuits: Iterable[Any],
    layout: Any,
    *,
    hass: Any | None = None,
    entry_id: str | None = None,
    outdoor_temperature_entity: str | None = None,
    mains_voltage_entities: Iterable[str] = (),
) -> dict[str, Any]:
    """Return the payload used to create/update a Home Assistant dashboard."""
    return {
        "url_path": DASHBOARD_URL_PATH,
        "mode": "storage",
        "title": DASHBOARD_TITLE,
        "icon": DASHBOARD_ICON,
        "show_in_sidebar": True,
        "require_admin": False,
        "config": build_recommended_dashboard(
            circuits,
            layout,
            hass=hass,
            entry_id=entry_id,
            outdoor_temperature_entity=outdoor_temperature_entity,
            mains_voltage_entities=mains_voltage_entities,
        ),
    }


def _resolved_entity_id(
    circuit_id: str,
    spec: tuple[str, str, str],
    *,
    registry_lookup: Mapping[str, Any] | None,
    hass: Any | None,
    entry_id: str | None,
) -> str | None:
    rows, _notes = _resolved_entity_rows(
        circuit_id,
        (spec,),
        registry_lookup=registry_lookup,
        hass=hass,
        entry_id=entry_id,
        include_names=False,
    )
    if not rows:
        return None
    return rows[0]["entity"]


def _published_nilm_power_rows(
    registry_lookup: Mapping[str, Any] | None,
    entry_id: str | None,
) -> list[dict[str, str]]:
    if not registry_lookup or not entry_id:
        return []

    prefix = f"{entry_id}_nilm_"
    suffix = f"_{NILM_ESTIMATED_POWER_KEY}"
    rows: list[dict[str, str]] = []
    for entry in registry_lookup.values():
        unique_id = str(_entry_value(entry, "unique_id") or "").strip()
        if not unique_id.startswith(prefix) or not unique_id.endswith(suffix):
            continue
        if _entry_value(entry, "disabled_by"):
            continue
        entity_id = str(_entry_value(entry, "entity_id") or "").strip()
        if not entity_id.startswith("sensor."):
            continue
        assignment_id = unique_id[len(prefix) : -len(suffix)]
        rows.append(
            {
                "entity": entity_id,
                "name": _nilm_power_graph_label(entry, assignment_id),
            }
        )

    return list(_dedupe_entity_rows(sorted(rows, key=lambda row: row["entity"])))


def _setup_health_panel_path(entry_id: str | None) -> str:
    params = {"setup_health": "1"}
    if entry_id:
        params["entry_id"] = entry_id
    return f"{DEFAULT_ALERT_EVIDENCE_PATH}?{urlencode(params)}"


def _resolved_setup_health_entity_id(
    *,
    registry_lookup: Mapping[str, Any] | None,
    hass: Any | None,
    entry_id: str | None,
) -> str | None:
    if not entry_id or registry_lookup is None:
        return "sensor.circuitsetup_energy_analyzer_setup_health"

    entry = registry_lookup.get(f"{entry_id}_setup_health")
    if entry is None:
        matches = [
            value
            for value in registry_lookup.values()
            if _entry_value(value, "entity_key", "key") == "setup_health"
            or str(_entry_value(value, "unique_id") or "").endswith("_setup_health")
        ]
        entry = matches[0] if len(matches) == 1 else None
    if entry is None or _entry_value(entry, "disabled_by"):
        return None
    entity_id = str(_entry_value(entry, "entity_id") or "").strip()
    if not entity_id.startswith("sensor.") or _entity_is_unavailable(hass, entity_id):
        return None
    return entity_id


def _nilm_power_graph_label(entry: Any, assignment_id: str) -> str:
    raw_label = (
        _entry_value(entry, "name")
        or _entry_value(entry, "original_name")
        or assignment_id
    )
    label = str(raw_label or "").replace("_", " ").replace("-", " ").strip()
    suffix = " estimated power"
    if label.lower().endswith(suffix):
        label = label[: -len(suffix)].strip()
    return label or assignment_id.replace("_", " ").title()


def _resolved_entity_rows(
    circuit_id: str,
    specs: Iterable[tuple[str, str, str]],
    *,
    registry_lookup: Mapping[str, Any] | None,
    hass: Any | None,
    entry_id: str | None,
    include_names: bool = True,
) -> tuple[list[dict[str, str]], list[str]]:
    if not entry_id or registry_lookup is None:
        return [
            _entity_row(
                _guessed_entity_id(circuit_id, entity_domain, entity_key),
                label,
                include_name=include_names,
            )
            for entity_domain, entity_key, label in specs
        ], []

    rows: list[dict[str, str]] = []
    missing_labels: list[str] = []
    disabled_labels: list[str] = []
    unavailable_labels: list[str] = []
    ambiguous_labels: list[str] = []
    for entity_domain, entity_key, label in specs:
        entry, resolution_issue = _registry_entry_for_spec(
            registry_lookup,
            entry_id=entry_id,
            circuit_id=circuit_id,
            entity_domain=entity_domain,
            entity_key=entity_key,
        )
        if resolution_issue == "ambiguous":
            ambiguous_labels.append(label)
            continue
        if entry is None:
            missing_labels.append(label)
            continue
        if getattr(entry, "disabled_by", None):
            disabled_labels.append(label)
            continue
        entity_id = str(getattr(entry, "entity_id", "")).strip()
        if not entity_id or not entity_id.startswith(f"{entity_domain}."):
            missing_labels.append(label)
            continue
        if _entity_is_unavailable(hass, entity_id):
            unavailable_labels.append(label)
            continue
        rows.append(_entity_row(entity_id, label, include_name=include_names))

    notes: list[str] = []
    if disabled_labels:
        notes.append(_dashboard_gap_note("disabled", disabled_labels))
    if missing_labels:
        notes.append(_dashboard_gap_note("missing", missing_labels))
    if unavailable_labels:
        notes.append(_dashboard_gap_note("unavailable", unavailable_labels))
    if ambiguous_labels:
        notes.append(_dashboard_gap_note("ambiguous", ambiguous_labels))
    return list(_dedupe_entity_rows(rows)), notes


def _entity_row(
    entity_id: str,
    name: str,
    *,
    include_name: bool,
) -> dict[str, str]:
    row = {"entity": entity_id}
    if include_name:
        row["name"] = name
    return row


def _dedupe_entity_rows(
    rows: Iterable[dict[str, str]],
) -> tuple[dict[str, str], ...]:
    seen: set[str] = set()
    result: list[dict[str, str]] = []
    for row in rows:
        entity_id = row.get("entity", "")
        if not entity_id or entity_id in seen:
            continue
        seen.add(entity_id)
        result.append(row)
    return tuple(result)


def _circuit_id(circuit: Any) -> str:
    return str(_circuit_value(circuit, "circuit_id") or "").strip()


def _circuit_name(circuit: Any) -> str:
    circuit_id = _circuit_id(circuit)
    return str(_circuit_value(circuit, "name") or circuit_id).strip() or circuit_id


def _circuit_profile(circuit: Any) -> str:
    return _normalized_value(_circuit_value(circuit, "appliance_profile"))


def _circuit_mode(circuit: Any) -> str:
    return _normalized_value(_circuit_value(circuit, "mode"))


def _is_mains_circuit(circuit: Any) -> bool:
    return "mains_nilm" in {
        _circuit_profile(circuit),
        _circuit_mode(circuit),
        _circuit_id(circuit),
    }


def _is_hvac_circuit(circuit: Any) -> bool:
    return _circuit_profile(circuit) in HVAC_WEATHER_PROFILES


def _normalized_value(value: Any) -> str:
    return str(getattr(value, "value", value) or "").strip().lower()


def _circuit_value(circuit: Any, key: str) -> Any:
    if isinstance(circuit, Mapping):
        return circuit.get(key)
    return getattr(circuit, key, None)


def _registry_entity_lookup(
    hass: Any | None,
    entry_id: str | None,
) -> dict[str, Any] | None:
    if hass is None or not entry_id:
        return None
    registry = getattr(hass, "entity_registry", None)
    if registry is None:
        try:
            from homeassistant.helpers import entity_registry as er
        except ImportError:
            registry = None
        else:
            try:
                registry = er.async_get(hass)
            except (AttributeError, TypeError):
                registry = None
    if registry is None:
        return None

    entries = getattr(registry, "entities", {})
    values = entries.values() if hasattr(entries, "values") else entries
    return {
        unique_id: entry
        for entry in values
        if getattr(entry, "config_entry_id", None) == entry_id
        and getattr(entry, "platform", None) == DOMAIN
        and (unique_id := str(getattr(entry, "unique_id", "")).strip())
    }


def _entity_is_unavailable(hass: Any | None, entity_id: str) -> bool:
    states = getattr(hass, "states", None)
    if states is None:
        return False
    get_state = getattr(states, "get", None)
    if not callable(get_state):
        return False
    state = get_state(entity_id)
    state_value = str(getattr(state, "state", "")).strip().lower()
    return state_value in {"unknown", "unavailable"}


def _entity_is_apparent_or_reactive_power(
    hass: Any | None,
    entity_id: str,
) -> bool:
    unit, device_class = _entity_power_metadata(hass, entity_id)
    return (
        unit.endswith("va")
        or unit.endswith("var")
        or device_class in {"apparent_power", "reactive_power"}
    )


def _entity_power_metadata(
    hass: Any | None,
    entity_id: str,
) -> tuple[str, str]:
    states = getattr(hass, "states", None)
    get_state = getattr(states, "get", None)
    if not callable(get_state):
        return "", ""
    state = get_state(entity_id)
    attributes = getattr(state, "attributes", {}) or {}
    unit = str(attributes.get("unit_of_measurement", "")).strip().lower()
    device_class = str(attributes.get("device_class", "")).strip().lower()
    return unit, device_class


def _dashboard_gap_note(reason: str, labels: Iterable[str]) -> str:
    label_text = ", ".join(labels)
    if reason == "ambiguous":
        template = _dashboard_text("gap_notes", "ambiguous")
        return template.format(labels=label_text)
    if reason == "disabled":
        template = _dashboard_text("gap_notes", "disabled")
        return template.format(labels=label_text)
    if reason == "unavailable":
        template = _dashboard_text("gap_notes", "unavailable")
        return template.format(labels=label_text)
    template = _dashboard_text("gap_notes", "missing")
    return template.format(labels=label_text)


def _expected_unique_id(entry_id: str, circuit_id: str, entity_key: str) -> str:
    return f"{entry_id}_{circuit_id}_{entity_key}"


def _registry_entry_for_spec(
    registry_lookup: Mapping[str, Any],
    *,
    entry_id: str,
    circuit_id: str,
    entity_domain: str,
    entity_key: str,
) -> tuple[Any | None, str | None]:
    exact = registry_lookup.get(_expected_unique_id(entry_id, circuit_id, entity_key))
    if exact is not None:
        return exact, None

    candidates = [
        entry
        for entry in registry_lookup.values()
        if _entry_entity_domain(entry) == entity_domain
        and _entry_matches_circuit_key(entry, entry_id, circuit_id, entity_key)
    ]
    if len(candidates) == 1:
        return candidates[0], None
    if len(candidates) > 1:
        return None, "ambiguous"
    return None, None


def _entry_matches_circuit_key(
    entry: Any,
    entry_id: str,
    circuit_id: str,
    entity_key: str,
) -> bool:
    entry_circuit = _entry_value(entry, "circuit_id", "circuit")
    entry_key = _entry_value(
        entry,
        "entity_key",
        "description_key",
        "translation_key",
        "key",
    )
    if entry_circuit == circuit_id and entry_key == entity_key:
        return True

    unique_id = str(_entry_value(entry, "unique_id") or "").strip()
    return unique_id == _expected_unique_id(entry_id, circuit_id, entity_key)


def _entry_entity_domain(entry: Any) -> str:
    entity_id = str(_entry_value(entry, "entity_id") or "").strip()
    return entity_id.split(".", 1)[0] if "." in entity_id else ""


def _entry_value(entry: Any, *keys: str) -> Any:
    for key in keys:
        if isinstance(entry, Mapping) and key in entry:
            return entry[key]
        value = getattr(entry, key, None)
        if value is not None:
            return value
    return None


def _dashboard_contains_card_type(cards: object, card_type: str) -> bool:
    if isinstance(cards, Mapping):
        if cards.get("type") == card_type:
            return True
        return any(
            _dashboard_contains_card_type(value, card_type) for value in cards.values()
        )
    if isinstance(cards, list):
        return any(_dashboard_contains_card_type(value, card_type) for value in cards)
    return False


def dashboard_includes_nilm_graph_card(config: object) -> bool:
    """Return whether a dashboard config needs the first-party card module."""
    return any(
        _dashboard_contains_card_type(config, card_type)
        for card_type in DASHBOARD_CUSTOM_CARD_TYPES
    )


def dashboard_graph_module_resource() -> dict[str, str]:
    """Return the Lovelace module resource for the custom dashboard graph card."""
    from .panel import PANEL_MODULE_NAME, PANEL_MODULE_VERSION, STATIC_URL_PATH

    return {
        "type": "module",
        "url": f"{STATIC_URL_PATH}/{PANEL_MODULE_NAME}?v={PANEL_MODULE_VERSION}",
    }


def _guessed_entity_id(circuit_id: str, entity_domain: str, entity_key: str) -> str:
    return f"{entity_domain}.{circuit_id}_{entity_key}"


def _dedupe(values: Iterable[str]) -> tuple[str, ...]:
    seen: set[str] = set()
    result: list[str] = []
    for value in values:
        if value in seen:
            continue
        seen.add(value)
        result.append(value)
    return tuple(result)
