"""Settings snapshots and validated, optimistic panel updates."""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from .appliance_detail import appliance_detail_for_circuit
from .appliance_notifications import (
    DELIVERY_MODES,
    NOTIFICATION_CATEGORIES,
    preferences_from_dict,
)
from .const import DEFAULT_DASHBOARD_LAYOUT, DEFAULT_RETENTION_MODE
from .ux import SENSITIVITY_VALUES

DIGEST_DELIVERIES = frozenset(
    {"panel_only", "persistent_notification", "mobile_notification"}
)


def installed_version() -> str | None:
    """Read the installed manifest off the event loop, even during a staged update."""
    try:
        manifest = json.loads(
            Path(__file__).with_name("manifest.json").read_text(encoding="utf-8")
        )
    except (OSError, ValueError):
        return None
    version = manifest.get("version") if isinstance(manifest, dict) else None
    return version.strip() if isinstance(version, str) and version.strip() else None


def _notification_key(meter: Any, circuit_id: str) -> str:
    detail = appliance_detail_for_circuit(meter, circuit_id, include_timeline=False)
    return (detail.appliance_key if detail else None) or f"circuit:{circuit_id}"


def settings_payload(meter: Any) -> dict[str, Any]:
    """Return effective settings and a revision independent of live readings."""
    controller = meter.settings_controller
    preferences = getattr(meter.store_data, "appliance_notification_preferences", {})
    circuits = []
    for config in meter.circuit_configs:
        key = _notification_key(meter, config.circuit_id)
        circuits.append(
            {
                "circuit_id": config.circuit_id,
                "name": config.name,
                "sensitivity": controller.sensitivity_for_circuit(config.circuit_id),
                "default_sensitivity": controller.default_sensitivity,
                "daily_goal_kwh": controller.energy_goal_settings_for_config(
                    config, config.circuit_id
                ).daily_goal_kwh
                or 0.0,
                "notifications": preferences_from_dict(
                    preferences.get(key), appliance_key=key
                ).as_dict(),
            }
        )
    digest = getattr(meter.store_data, "weekly_digest_settings", {})
    payload = {
        "circuits": circuits,
        "digest": {
            "enabled": digest.get("enabled") is True,
            "delivery": digest.get("delivery") or "panel_only",
            "notify_service": digest.get("notify_service") or "",
        },
        "layout": getattr(meter, "dashboard_layout", DEFAULT_DASHBOARD_LAYOUT),
        "retention": getattr(meter, "_entry_retention_mode", DEFAULT_RETENTION_MODE),
    }
    payload["revision"] = hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    return payload


async def async_save_setting(meter: Any, data: Any) -> str:
    """Validate one update and refuse a snapshot superseded by another edit."""
    if not isinstance(data, Mapping):
        return "invalid"
    snapshot = settings_payload(meter)
    if not isinstance(data.get("revision"), str):
        return "invalid"
    if data["revision"] != snapshot["revision"]:
        return "stale"
    action, value = data.get("action"), data.get("value")
    if action == "digest":
        if (
            not isinstance(value, Mapping)
            or set(value) != {"enabled", "delivery", "notify_service"}
            or not isinstance(value["enabled"], bool)
            or not isinstance(value["delivery"], str)
            or value["delivery"] not in DIGEST_DELIVERIES
            or not isinstance(value["notify_service"], str)
        ):
            return "invalid"
        from .panel import async_set_weekly_digest_settings

        result = await async_set_weekly_digest_settings(
            (meter,), entry_id=meter.entry_id, values=value
        )
        return "ok" if result["status"] == "saved" else "invalid"
    circuit_id = data.get("circuit_id")
    circuit = next(
        (item for item in snapshot["circuits"] if item["circuit_id"] == circuit_id),
        None,
    )
    if circuit is None:
        return "invalid"
    if action == "sensitivity":
        if not isinstance(value, str) or value not in SENSITIVITY_VALUES:
            return "invalid"
        await meter.settings_controller.async_set_circuit_sensitivity(circuit_id, value)
    elif action == "goal":
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or (isinstance(value, float) and not math.isfinite(value))
            or not 0 <= value <= 100_000
        ):
            return "invalid"
        await meter.settings_controller.async_set_energy_goal_settings(
            circuit_id, daily_goal_kwh=value
        )
    elif action == "notifications":
        if not isinstance(value, Mapping) or not value:
            return "invalid"
        for key, setting in value.items():
            if key == "delivery_mode":
                if not isinstance(setting, str) or setting not in DELIVERY_MODES:
                    return "invalid"
            elif key not in NOTIFICATION_CATEGORIES or not isinstance(setting, bool):
                return "invalid"
        from .panel import async_set_appliance_notification_preferences

        result = await async_set_appliance_notification_preferences(
            (meter,),
            circuit_id=circuit_id,
            assignment_id=None,
            entry_id=meter.entry_id,
            values=circuit["notifications"] | dict(value),
        )
        return "ok" if result["status"] == "saved" else "invalid"
    else:
        return "invalid"
    return "ok"
