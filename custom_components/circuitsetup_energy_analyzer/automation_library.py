"""Configurable Analyzer triggers. Each attached HA automation owns its history."""

from __future__ import annotations

import math
from collections import deque
from collections.abc import Callable
from datetime import datetime
from typing import Any

from homeassistant.core import valid_entity_id
from homeassistant.util import dt as dt_util

from .discovery import sensor_metadata_role_conflict, sensor_role_from_metadata
from .models import SensorRole
from .normalize import normalize_sensor_value

PUMPS = {"pressure_pump", "sump_pump"}
RUN_MONITORS = PUMPS | {
    "hvac",
    "refrigeration",
    "left_on",
    "water_heater",
    "finished",
    "ev_charging",
}
TITLES = {
    "pressure_pump": "Pressure or well pump",
    "sump_pump": "Sump pump",
    "finished": "Appliance finished",
    "refrigeration": "Refrigerator or freezer",
    "hvac": "HVAC operation",
    "water_heater": "Water heater",
    "ev_charging": "EV charging",
    "left_on": "Appliance left on",
    "power_quality": "Power quality",
    "energy_budget": "Energy budget",
    "standby": "Overnight standby",
    "recovery": "Equipment recovery",
}
DESCRIPTIONS = {
    "pressure_pump": "Frequent starts or a sustained run without measured flow.",
    "sump_pump": "Frequent starts, extended operation or inactivity during rain.",
    "finished": "Cycle completion after a pause, with an optional reminder.",
    "refrigeration": "Long compressor runs or extended inactivity.",
    "hvac": "Short cycling or excessive continuous operation.",
    "water_heater": "Extended heating or activity during selected hours.",
    "ev_charging": "Charging stopped, interrupted or below the expected rate.",
    "left_on": "A load that stays on longer than expected.",
    "power_quality": "Sustained high or low voltage, or imbalance between two legs.",
    "energy_budget": "Daily consumption or projected billing cycle use above a limit.",
    "standby": "Power above a threshold during selected hours.",
    "recovery": "A confirmed Analyzer warning clears.",
}


def number(name, default, maximum, unit="", minimum=0, step=1):
    selector = {"min": minimum, "max": maximum, "step": step, "mode": "box"}
    if unit:
        selector["unit_of_measurement"] = unit
    return {"name": name, "default": default, "selector": {"number": selector}}


def entity(name, *domains):
    return {
        "name": name,
        "default": "",
        "selector": {"entity": {"filter": [{"domain": list(domains or ("sensor",))}]}},
    }


def toggle(name, default=False):
    return {"name": name, "default": default, "selector": {"boolean": {}}}


def fields_for(kind: str) -> dict:
    """Share typed inputs, limits and defaults between the panel and blueprints."""
    pressure = kind == "pressure_pump"
    fields = {
        "source": entity(
            {
                "sump_pump": "Pump current (A)",
                "energy_budget": "Analyzer energy summary",
                "power_quality": "Voltage (V)",
                "recovery": "Analyzer health summary",
            }.get(kind, "Circuit power (W)")
        ),
        "health": entity("Analyzer health summary (maintenance and data quality)"),
        "max_age": number("Maximum reading age", 90, 86400, "s", 5),
        "cooldown": number("Minimum time between similar alerts", 10, 10080, "min"),
        "label": {"name": "Appliance name", "default": "", "selector": {"text": {}}},
        "link": {
            "name": "Analyzer detail path",
            "default": "",
            "selector": {"text": {}},
        },
    }
    if kind in PUMPS:
        fields.update(
            starts=number("Starts to alert on (0 disables)", 6 if pressure else 3, 100),
            window=number("Rolling window", 5 if pressure else 10, 1440, "min", 1),
            runtime=number(
                "Run without flow (0 disables)"
                if pressure
                else "Continuous run (0 disables)",
                10 if pressure else 2,
                10080,
                "min",
            ),
            adaptive=toggle("Use Analyzer running detection"),
            activity=entity(
                "Analyzer activity summary or running sensor", "sensor", "binary_sensor"
            ),
            start=number(
                "Start above",
                0 if pressure else 1.2,
                100000,
                "W" if pressure else "A",
                0 if pressure else 0.01,
                0.01,
            ),
            stop=number(
                "Stop below",
                0 if pressure else 0.8,
                100000,
                "W" if pressure else "A",
                0,
                0.01,
            ),
            on_delay=number("Confirm start after", 2 if pressure else 0, 600, "s"),
            off_delay=number("Confirm stop after", 15 if pressure else 0, 600, "s"),
        )
    if pressure:
        fields.update(
            factor=entity("Power factor for a shared circuit"),
            min_pf=number("Minimum power factor", 0, 1, step=0.01),
            split=number("Upper band starts at (0 disables)", 0, 100000, "W"),
            upper_pf=number("Minimum power factor in upper band", 0, 1, step=0.01),
            bypass=number(
                "Ignore power factor at or above (0 disables)", 0, 100000, "W"
            ),
            flow=entity("Flow rate or flowing sensor", "sensor", "binary_sensor"),
            flowing=entity(
                "Also require this flow indicator to be off", "binary_sensor"
            ),
            flow_age=number("Maximum flow reading age", 180, 86400, "s", 5),
            pressure=entity("Water pressure"),
            valve=entity(
                "Valve status (view only)", "switch", "valve", "binary_sensor"
            ),
            mismatch=entity("Analyzer flow mismatch", "binary_sensor"),
        )
    if kind == "sump_pump":
        fields.update(
            rain=entity(
                "Rain or Analyzer rain correlation",
                "binary_sensor",
                "weather",
                "sensor",
            ),
            leak=entity("Moisture sensor", "binary_sensor"),
            rain_idle=number(
                "Idle during continuous rain (0 disables)", 0, 1440, "min"
            ),
        )
    if kind in RUN_MONITORS - PUMPS:
        fields.update(
            adaptive=toggle("Use Analyzer running detection"),
            activity=entity(
                "Analyzer activity summary or running sensor", "sensor", "binary_sensor"
            ),
            start=number("Start above", 10, 100000, "W", 0.01, 0.01),
            stop=number("Stop below", 5, 100000, "W", 0, 0.01),
        )
    if kind in {"refrigeration", "hvac", "water_heater", "left_on"}:
        fields["runtime"] = number("Continuous run", 60, 10080, "min", 1)
    if kind == "hvac":
        fields.update(
            starts=number("Starts to alert on", 4, 100, minimum=1),
            window=number("Rolling window", 30, 1440, "min", 1),
        )
    if kind == "refrigeration":
        fields["idle"] = number("Maximum idle time", 120, 10080, "min", 1)
    if kind in {"finished", "ev_charging"}:
        fields.update(
            minimum=number("Minimum run before completion", 1, 1440, "min"),
            pause=number("Confirm completion after", 3, 1440, "min", 1),
        )
    if kind == "finished":
        fields["reminder"] = number(
            "One reminder after completion (0 disables)", 0, 1440, "min"
        )
    if kind == "ev_charging":
        fields.update(
            complete=entity("Charge complete indicator", "binary_sensor"),
            slow=number("Slow charging below (0 disables)", 0, 100000, "W"),
            hold=number("Slow charging duration", 10, 1440, "min", 1),
        )
    if kind in {"water_heater", "standby"}:
        fields.update(
            from_hour=number("From hour (local)", 0, 23),
            to_hour=number("Until hour (local)", 5, 23),
            hold=number("Duration in this period", 10, 1440, "min", 1),
        )
        if kind == "standby":
            fields["watts"] = number("Power above", 25, 100000, "W")
        else:
            fields["night"] = toggle("Also warn during selected hours")
    if kind == "power_quality":
        fields.update(
            low=number("Minimum voltage", 110, 1000, "V"),
            high=number("Maximum voltage", 130, 1000, "V"),
            second_leg=entity("Second voltage sensor"),
            imbalance=number(
                "Difference from mean between legs", 5, 100, "%", 0.1, 0.1
            ),
            hold=number("Sustained for", 1, 1440, "min", 1),
        )
    if kind in {"energy_budget", "recovery"}:
        fields["max_age"]["default"] = 900
    if kind == "energy_budget":
        fields.update(
            daily=number("Daily limit (0 disables)", 10, 100000, "kWh", step=0.1),
            monthly=number(
                "Billing forecast limit (0 disables)", 0, 1000000, "kWh", step=0.1
            ),
        )
    return fields


def validate_options(kind: str, values: dict) -> dict:
    if kind not in TITLES:
        raise ValueError("Unknown Analyzer automation")
    fields = fields_for(kind)
    if values.keys() - fields.keys():
        raise ValueError("Unknown automation setting")
    result = {}
    for key, field in fields.items():
        value = values.get(key, field["default"])
        selector = field["selector"]
        if "number" in selector:
            spec = selector["number"]
            valid = (
                type(value) in (float, int)
                and spec["min"] <= value <= spec["max"]
                and (spec["step"] != 1 or int(value) == value)
            )
        elif "entity" in selector:
            domains = selector["entity"]["filter"][0]["domain"]
            valid = isinstance(value, str) and (
                not value
                or (valid_entity_id(value) and value.partition(".")[0] in domains)
            )
        elif "boolean" in selector:
            valid = isinstance(value, bool)
        else:
            valid = isinstance(value, str) and len(value) <= 512
        if not valid:
            raise ValueError(f"Check {field['name']}")
        result[key] = value
    if not result["source"]:
        raise ValueError("Select a source sensor")
    if result["link"] and not result["link"].startswith(
        "/circuitsetup-energy-analyzer-evidence?"
    ):
        raise ValueError("Select an Analyzer detail link")
    if result.get("adaptive") and not result["activity"]:
        raise ValueError("Select an activity summary for Analyzer detection")
    if kind in PUMPS and not (
        result["starts"] or result["runtime"] or result.get("rain_idle")
    ):
        raise ValueError("Enable at least one alert")
    if kind == "pressure_pump" and result["runtime"] and not result["flow"]:
        raise ValueError("Select a flow sensor or set the no-flow time to zero")
    if "start" in result and not result["adaptive"]:
        if not 0 < result["stop"] < result["start"]:
            raise ValueError("Set a positive stop threshold below the start threshold")
        if result.get("factor") and (
            not result["min_pf"] or (result["split"] and not result["upper_pf"])
        ):
            raise ValueError("Set a minimum power factor for each active band")
    if result.get("rain_idle") and not result["rain"]:
        raise ValueError("Select a rain sensor or disable the rain check")
    if kind == "power_quality" and result["low"] >= result["high"]:
        raise ValueError("Minimum voltage must be lower than maximum")
    if kind == "energy_budget" and not (result["daily"] or result["monthly"]):
        raise ValueError("Set a daily or forecast limit")
    if "from_hour" in result and result["from_hour"] == result["to_hour"]:
        raise ValueError("Choose different start and end hours")
    return result


def _known(state: Any) -> bool:
    return state is not None and state.state.lower() not in {
        "unknown",
        "unavailable",
        "",
    }


def _fresh(state: Any, now: datetime, limit: float) -> bool:
    # HA and the event loop can round the same Windows timestamp differently.
    return _known(state) and -1 <= (now - state.last_reported).total_seconds() < limit


def _numeric(raw: Any) -> float | None:
    try:
        value = float(raw)
    except (ValueError, TypeError):
        return None
    return value if math.isfinite(value) else None


def _number(state: Any, role: SensorRole) -> float | None:
    value = _numeric(state.state)
    if value is None:
        return None
    metadata = {
        "device_class": state.attributes.get("device_class"),
        "unit": state.attributes.get("unit_of_measurement"),
    }
    if sensor_metadata_role_conflict(**metadata) or sensor_role_from_metadata(
        **metadata
    ) not in (None, role):
        return None
    value = normalize_sensor_value(
        value, role, state.attributes.get("unit_of_measurement")
    )
    return value if math.isfinite(value) else None


class Monitor:
    """Track confirmed transitions and elapsed time, never backfill an outage."""

    def __init__(self, kind: str, options: dict):
        self.kind = kind
        self.options = validate_options(kind, options)
        self.entity_keys = [
            key
            for key, field in fields_for(kind).items()
            if "entity" in field["selector"]
        ]
        self.sent: dict[str, float] = {}
        self.reset()

    def reset(self):
        self.running: bool | None = None
        self.pending: float | None = None
        self.changed = 0.0
        self.qualified = False
        self.finished_at = None
        self.warning = False
        self.starts: deque[float] = deque(maxlen=100)
        self.since: dict[str, float] = {}
        self.active: set[str] = set()

    def _held(self, key, condition, seconds):
        if not condition:
            self.since.pop(key, None)
            return False
        return self.t - self.since.setdefault(key, self.t) >= seconds

    def _transition(self, running):
        p = self.options
        if self.running is None:
            self.running = running
            self.changed = self.t
        if running == self.running:
            self.pending = None
            return
        if self.pending is None:
            self.pending = self.t + p.get("on_delay" if running else "off_delay", 0)
        if self.t < self.pending:
            return
        confirmed_at = self.pending
        self.pending = None
        if not running and "minimum" in p:
            self.qualified |= self.t - self.changed >= p["minimum"] * 60
        self.running = running
        self.changed = confirmed_at
        if running:
            self.starts.append(confirmed_at)
            self.finished_at = None

    def _detection(self, value, states, now):
        p = self.options
        if p.get("adaptive"):
            activity = states.get("activity")
            if not _known(activity):
                return None
            # Binary indicators and Analyzer summaries publish transitions,
            # not heartbeats. Their electrical source must still be fresh.
            if activity.attributes.get("operating_state") in {"unknown", "unavailable"}:
                return None
            if (
                not p["activity"].startswith("binary_sensor.")
                and "operating_state" not in activity.attributes
                and "run_cycle_status" not in activity.attributes
                and not _fresh(activity, now, p["max_age"])
            ):
                return None
            if activity.attributes.get("pump_evidence") == "background":
                return False
            if activity.state in ("on", "off"):
                return activity.state == "on"
            flag = activity.attributes.get("is_running")
            return flag if isinstance(flag, bool) else None
        on = value >= p["stop"] if self.running else value > p["start"]
        if not on or not p.get("factor") or (p["bypass"] and value >= p["bypass"]):
            return on
        pf = states.get("factor")
        if not _fresh(pf, now, p["max_age"]):
            return None
        factor = _number(pf, SensorRole.POWER_FACTOR)
        if factor is None or not 0 <= factor <= 1:
            return None
        high = p["split"] and value >= p["split"]
        return factor >= (p["upper_pf"] if high else p["min_pf"])

    def _cycling(self, alerts):
        p = self.options
        while self.starts and self.t - self.starts[0] >= p["window"] * 60:
            self.starts.popleft()
        if p["starts"] and len(self.starts) >= p["starts"] and self.running:
            alerts["cycling"] = f"{len(self.starts)} starts in {p['window']} min"

    def _pump(self, states, now, alerts, unconfirmed_load):
        p = self.options
        pressure = self.kind == "pressure_pump"
        eligible = self.running or unconfirmed_load
        if pressure:
            flow = states.get("flow")
            indicator = states.get("flowing")
            # A binary flow switch can remain off for hours without a new
            # report. Only a numeric meter needs periodic samples of zero.
            no_flow = (
                _known(flow) and flow.state == "off"
                if p["flow"].startswith("binary_sensor.")
                else _fresh(flow, now, p["flow_age"]) and _numeric(flow.state) == 0
            )
            eligible = (
                eligible
                and no_flow
                and (
                    not p["flowing"] or (_known(indicator) and indicator.state == "off")
                )
            )
        if p["runtime"] and self._held("run", eligible, p["runtime"] * 60):
            alerts["run"] = (
                f"Sustained load for {p['runtime']} min with no measured flow"
                if pressure
                else f"Running for {p['runtime']} min"
            )
        if p.get("rain_idle"):
            rain = states.get("rain")
            # Weather, binary sensors and Analyzer rain summaries publish on
            # change. A separate reporting sensor must keep sending readings.
            wet = (
                _known(rain)
                and (
                    not p["rain"].startswith("sensor.")
                    or "rain_state" in rain.attributes
                    or _fresh(rain, now, p["max_age"])
                )
                and str(rain.attributes.get("rain_state", rain.state)).lower()
                in {
                    "on",
                    "rain",
                    "rainy",
                    "raining",
                    "pouring",
                    "wet",
                    "lightning-rainy",
                }
            )
            if self._held("rain", wet and not self.running, p["rain_idle"] * 60):
                alerts["rain"] = f"No run detected during {p['rain_idle']} min of rain"

    def _completion(self, value, states, alerts):
        p = self.options
        if self.running and self.t - self.changed >= p["minimum"] * 60:
            self.qualified = True
        if (
            not self.running
            and self.qualified
            and self.t - self.changed >= p["pause"] * 60
        ):
            self.qualified = False
            self.finished_at = self.t
            if self.kind == "finished":
                alerts["finished"] = "Cycle finished"
            elif _known(complete := states.get("complete")) and complete.state == "off":
                alerts["interrupted"] = "Charging stopped before completion"
            else:
                alerts["finished"] = (
                    "Charging complete" if _known(complete) else "Charging stopped"
                )
        if (
            p.get("reminder")
            and self.finished_at is not None
            and self.t - self.finished_at >= p["reminder"] * 60
        ):
            alerts["reminder"] = "Reminder to unload the appliance"
            self.finished_at = None
        if p.get("slow") and self._held(
            "slow", self.running and value < p["slow"], p["hold"] * 60
        ):
            alerts["slow"] = f"Charging below {p['slow']} W"

    def _summary(self, source, alerts):
        p = self.options
        attrs = source.attributes
        if self.kind == "recovery":
            confirmed = attrs.get("alert_confirmed")
            if self.warning and confirmed is False and not attrs.get("learning"):
                alerts["recovery"] = "Analyzer warning cleared"
            self.warning = confirmed is True and not attrs.get("learning")
            return
        for key, attr, label in (
            ("daily", "daily_energy_usage_kwh", "Daily consumption"),
            ("monthly", "billing_cycle_forecast_kwh", "Billing cycle forecast"),
        ):
            value = _numeric(attrs.get(attr))
            if p[key] and value is not None and value >= p[key]:
                alerts[key] = f"{label} {value:.2f} kWh reached {p[key]} kWh"

    def _voltage(self, value, states, now, alerts):
        p = self.options
        other = states.get("second_leg")
        second = (
            _number(other, SensorRole.VOLTAGE)
            if _fresh(other, now, p["max_age"])
            else None
        )
        outside = any(
            v < p["low"] or v > p["high"] for v in (value, second) if v is not None
        )
        if self._held("voltage", outside, p["hold"] * 60):
            alerts["voltage"] = f"Voltage outside {p['low']}–{p['high']} V"
        imbalance = (
            200 * abs(value - second) / (value + second)
            if second is not None and value + second > 0
            else 0
        )
        if self._held("imbalance", imbalance >= p["imbalance"], p["hold"] * 60):
            alerts["imbalance"] = f"Voltage difference {imbalance:.1f}% of mean"

    def _evaluate(self, states, now, alerts):
        p = self.options
        source = states["source"]
        if self.kind in {"recovery", "energy_budget"}:
            self._summary(source, alerts)
            return
        role = {
            "sump_pump": SensorRole.CURRENT,
            "power_quality": SensorRole.VOLTAGE,
        }.get(self.kind, SensorRole.REAL_POWER)
        value = _number(source, role)
        if value is None:
            self.reset()
            return
        if self.kind == "power_quality":
            self._voltage(value, states, now, alerts)
            return
        unconfirmed_load = False
        if self.kind in RUN_MONITORS:
            running = self._detection(value, states, now)
            if running is None:
                self.reset()
                return
            if (
                self.kind == "pressure_pump"
                and p["adaptive"]
                and running
                and states["activity"].attributes.get("pump_evidence") == "power_only"
            ):
                # An ambiguous load is still relevant to the independent
                # no-flow warning. It cannot start or stop a confirmed cycle.
                unconfirmed_load = True
                self.pending = None
            else:
                self._transition(running)
        if "starts" in p:
            self._cycling(alerts)
        if self.kind in PUMPS:
            self._pump(states, now, alerts, unconfirmed_load)
            return
        if "pause" in p:
            self._completion(value, states, alerts)
        if (
            "runtime" in p
            and self.running
            and self.t - self.changed >= p["runtime"] * 60
        ):
            alerts["run"] = f"Running for {p['runtime']} min"
        if "idle" in p and not self.running and self.t - self.changed >= p["idle"] * 60:
            alerts["idle"] = f"No compressor activity for {p['idle']} min"
        if self.kind == "standby" or p.get("night"):
            hour = dt_util.as_local(now).hour
            within = (hour - p["from_hour"]) % 24 < (p["to_hour"] - p["from_hour"]) % 24
            high = value > p["watts"] if self.kind == "standby" else self.running
            if self._held("period", within and high, p["hold"] * 60):
                alerts["standby"] = f"Unexpected consumption for {p['hold']} min"

    def observe(self, get: Callable, now: datetime) -> dict | None:
        p = self.options
        self.t = now.timestamp()
        states = {key: get(p[key]) for key in self.entity_keys if p[key]}
        source = states["source"]
        health = source if self.kind == "recovery" else states.get("health")
        if not _fresh(source, now, p["max_age"]) or (
            health
            and (
                health.attributes.get("maintenance_active")
                or health.attributes.get("data_quality_problem")
            )
        ):
            self.reset()
            return None
        alerts = {}
        self._evaluate(states, now, alerts)
        new = [
            key
            for key in alerts
            if key not in self.active
            and self.t - self.sent.get(key, -math.inf) >= p["cooldown"] * 60
        ]
        # Latch only delivered alerts. A new sustained episode can qualify
        # during cooldown and must be reconsidered if it is still active later.
        self.active.intersection_update(alerts)
        self.active.update(new)
        if not new:
            return None
        self.sent.update(dict.fromkeys(new, self.t))
        return self._notice(states, ". ".join(alerts[key] for key in new), new[0])

    def _notice(self, states, message, reason):
        p = self.options
        source = states["source"]
        title = (
            p["label"] or source.attributes.get("friendly_name") or TITLES[self.kind]
        )
        parts = [message]
        actions = []
        for key, label in (
            ("source", "Reading"),
            ("second_leg", "Second leg"),
            ("flow", "Water flow"),
            ("pressure", "Pressure"),
            ("valve", "View valve"),
            ("mismatch", "Mismatch"),
            ("rain", "Rain"),
            ("leak", "Moisture"),
        ):
            if key not in states:
                continue
            state = states[key]
            reading = "unavailable"
            if _known(state):
                reading = str(state.attributes.get("rain_state", state.state))
                reading += " " + str(state.attributes.get("unit_of_measurement", ""))
            parts.append(f"{label} {reading.strip()}")
            if key in ("flow", "valve") or (
                key == "source" and self.kind == "sump_pump"
            ):
                actions.append(
                    {
                        "action": "URI",
                        "title": "Pump current" if key == "source" else label,
                        "uri": "entityId:" + p[key],
                    }
                )
        data = {"actions": actions} if actions else {}
        if p["link"]:
            data.update(url=p["link"], clickAction=p["link"])
        return {
            "title": title,
            "message": ". ".join(parts),
            "data": data,
            "reason": reason,
            "starts": len(self.starts),
            "running": self.running,
        }
