"""Describe measured pump-circuit activity without inferring motor speed or a leak."""

from __future__ import annotations

from math import isfinite
from typing import Any

from .models import BaselineStats
from .normalize import STALE_AFTER
from .operating_detection import PUMP_EVIDENCE_MESSAGES

START_WINDOW = 15 * 60
SHORT_STARTS = 4
CLEAR_SECONDS = 5 * 60
ROW_PERIOD = 5 * 60
MAX_ROWS = 96


def learned_pattern(
    duration: BaselineStats | None,
    interval: BaselineStats | None,
    *,
    minimum_cycles: int,
    lower_power: BaselineStats | None = None,
) -> dict | None:
    """Convert this pump's completed-cycle statistics to incident criteria."""
    if (
        duration is None
        or duration.sample_count < minimum_cycles
        or duration.median <= 0
    ):
        return None
    pattern = {
        "run_samples": duration.sample_count,
        "typical_run_s": duration.median,
        "long_run_s": duration.p90 + max(duration.median / 2, 3 * duration.mad),
        "short_run_s": duration.p10,
    }
    if interval and interval.sample_count >= minimum_cycles - 1 and interval.p10 > 0:
        pattern.update(
            interval_samples=interval.sample_count,
            typical_interval_s=interval.median,
            fast_interval_s=interval.p10 / 2,
        )
    if lower_power and lower_power.sample_count >= minimum_cycles:
        pattern["lower_running_w"] = lower_power.p10
    return pattern


def _minutes(seconds: float) -> str:
    if seconds < 60:
        return f"{seconds:.0f} s"
    return f"{seconds / 60:.1f}".removesuffix(".0") + " min"


def context_message(flow: bool | None, contacts: dict) -> str:
    parts = [
        {
            True: "Water flow is active.",
            False: "Water flow reads zero or inactive.",
            None: "Water flow is unavailable.",
        }[flow]
    ]
    for contact in contacts.values():
        status = {True: "wet", False: "dry", None: "unavailable"}[contact["wet"]]
        parts.append(f"{contact['name']} is {status}.")
    if not contacts:
        parts.append("No leak contact is configured.")
    return " ".join(parts)


def _append_row(rows: list, row: dict, *, force: bool = False) -> None:
    if rows and not force:
        last = rows[-1]
        if row["at"] - last["at"] < ROW_PERIOD and all(
            last[key] == row[key]
            for key in ("running", "flow_readings", "flow", "contacts", "starts")
        ):
            if row["watts"] is not None:
                last["min_w"] = min(last.get("min_w", row["watts"]), row["watts"])
                last["max_w"] = max(last.get("max_w", row["watts"]), row["watts"])
            return
    if row["watts"] is not None:
        row["min_w"] = row["max_w"] = row["watts"]
    rows.append(row)
    # Preserve the start and notification marker when a long timeline fills up.
    if len(rows) > MAX_ROWS:
        index = next(
            i
            for i, item in enumerate(rows)
            if i and "phase" not in item and "pattern" not in item
        )
        removed = rows.pop(index)
        rows[index]["omitted_before"] = (
            rows[index].get("omitted_before", 0) + removed.get("omitted_before", 0) + 1
        )


def observe(
    state: dict[str, Any],
    *,
    pattern: dict | None,
    transition_at: float | None,
    settled: bool = True,
    now: float,
    power_at: float | None,
    watts: float | None,
    running: bool | None,
    pump_evidence: str | None = None,
    flow: bool | None,
    flow_readings: dict,
    contacts: dict,
) -> tuple[str, str] | None:
    """Advance a circuit record and return an opening or clearing transition."""
    if now < state.get("seen_at", now):
        return None
    last_power_at = state.get("power_at")
    if power_at is not None and last_power_at is not None and power_at < last_power_at:
        return None
    incident = state.get("incident", {})
    active = incident.get("status") == "open"
    if active:
        pattern = incident.get("baseline")
    max_gap = STALE_AFTER.total_seconds()
    measured = (
        watts is not None
        and isfinite(watts)
        and power_at is not None
        and 0 <= now - power_at <= max_gap
    )
    if not measured:
        running = None
        watts = None
    gap = measured and last_power_at is not None and power_at - last_power_at > max_gap
    previous = None if gap else state.get("running")
    seconds = now - state.get("seen_at", now)
    draw_seconds = (
        seconds
        if previous is True and running is not None and seconds <= max_gap
        else 0
    )
    coverage = state.setdefault("draw_coverage", {})
    if running is True and previous is not True:
        coverage.clear()
    flow_key = {True: "active", False: "inactive", None: "unknown"}[state.get("flow")]
    coverage[flow_key] = coverage.get(flow_key, 0) + draw_seconds
    if gap or running is None:
        state.pop("since", None)
        state["starts"] = []
        state["completed_runs"] = []
        state["observed_start"] = False
        state["quiet_since"] = now
    if measured:
        state["power_at"] = power_at
    starts = state["starts"] = [
        t for t in state.get("starts", []) if now - t < START_WINDOW
    ]
    completed = state.setdefault("completed_runs", [])
    fast_cycle = False
    if running is not None and (running != previous or "since" not in state):
        # Historical cycles use the start of the classifier's confirmed dwell.
        confirmed = (
            previous is not None
            and transition_at is not None
            and state.get("since", transition_at) <= transition_at <= power_at
        )
        boundary = transition_at if confirmed else power_at
        if not confirmed:
            completed.clear()
        if running and confirmed:
            starts.append(boundary)
        if (
            running is False
            and previous is True
            and state.get("observed_start")
            and confirmed
            and boundary > state["since"]
        ):
            completed.append([state["since"], boundary])
            del completed[:-SHORT_STARTS]
            if pattern and boundary - state["since"] <= pattern["short_run_s"]:
                state["quiet_since"] = boundary
            if (
                pattern
                and "fast_interval_s" in pattern
                and len(completed) == SHORT_STARTS
            ):
                fast_cycle = all(
                    stop - start <= pattern["short_run_s"] for start, stop in completed
                ) and all(
                    second[0] - first[0] <= pattern["fast_interval_s"]
                    for first, second in zip(completed, completed[1:], strict=False)
                )
        state["observed_start"] = running is True and confirmed
        state["since"] = boundary
    state.update(seen_at=now, running=running, flow=flow)
    elapsed = power_at - state["since"] if running is not None else 0
    row = {
        "at": now,
        "watts": round(watts, 1) if watts is not None else None,
        "running": running,
        "flow": flow,
        "flow_readings": flow_readings,
        "contacts": contacts,
        "starts": len(starts),
    }
    sustained = (
        settled
        and running is True
        and pattern is not None
        and elapsed >= pattern["long_run_s"]
    )
    if not active:
        if not pattern:
            state.pop("pending", None)
            state.pop("pending_water", None)
            return None
        pending = state.setdefault("pending", [])
        # Capture the lead-up, including starts that occurred before the opening.
        earliest = min(state.get("since", now), completed[0][0] if completed else now)
        pending[:] = [item for item in pending if item["at"] >= earliest]
        if gap or running is None:
            pending.clear()
            state.pop("pending_water", None)
        # A brief wet contact or flow pulse can outlive its row in a long timeline.
        water = state.setdefault("pending_water", {})
        if flow is True:
            water["flow_at"] = now
        wet_at = water["wet_at"] = {
            name: stamp for name, stamp in water.get("wet_at", {}).items()
            if stamp >= earliest
        }
        for contact in contacts.values():
            if contact["wet"]:
                wet_at[contact["name"]] = now
        _append_row(pending, row)
        if sustained:
            kind = "sustained_draw"
            since = state["since"]
            duration = (
                f"{int(elapsed // 60)} minutes" if elapsed >= 60 else _minutes(elapsed)
            )
            description = f"Pump circuit draw has persisted for {duration}."
            if pump_evidence in PUMP_EVIDENCE_MESSAGES:
                description += f" {PUMP_EVIDENCE_MESSAGES[pump_evidence]}"
        elif fast_cycle:
            kind = "short_cycling"
            since = completed[0][0]
            duration = _minutes(completed[-1][1] - since)
            description = f"{len(completed)} short starts completed in {duration}."
        else:
            return None
        message = f"{description} {context_message(flow, contacts)}"
        message += f" This pump typically runs for {_minutes(pattern['typical_run_s'])}"
        if "typical_interval_s" in pattern:
            message += (
                f" and typically starts every {_minutes(pattern['typical_interval_s'])}"
            )
        message += "."
        if watts is not None:
            message += f" Circuit power reads {watts:.0f} W."
        if kind == "sustained_draw":
            lower_w = pattern.get("lower_running_w")
            if lower_w is not None and watts < lower_w:
                message += (
                    f" This reading is below this pump circuit's learned running range"
                    f" (lower reference {lower_w:.0f} W)."
                )
            message += _flow_duration_message(coverage)
            if pump_evidence not in {"matched", "water_pattern"}:
                message += " Check whether another load shares this circuit."
        if incident:
            history = state.setdefault("history", [])
            history.append(incident)
            del history[:-5]
        incident = state["incident"] = {
            "status": "open",
            "baseline": dict(pattern),
            "kind": kind,
            "since": since,
            "opened_at": now,
            "message": message,
            "timeline": [item for item in pending if item["at"] >= since],
            "flow_seen": water.get("flow_at") is not None and water["flow_at"] >= since,
            "wet_contacts": [name for name, stamp in wet_at.items() if stamp >= since],
            "power_gap": False,
            "patterns": [kind],
            "draw_coverage": dict(coverage) if kind == "sustained_draw" else {},
        }
        state.pop("pending")
        state.pop("pending_water")
        for item in incident["timeline"]:
            _update_evidence(incident, item)
        _update_evidence(incident, row)
        row["phase"] = "opened"
        if not incident["timeline"] or incident["timeline"][-1]["at"] != now:
            _append_row(incident["timeline"], row, force=True)
        return "opened", message

    patterns = incident["patterns"]
    if sustained and "sustained_draw" not in patterns:
        row["pattern"] = "sustained_draw"
        incident["draw_coverage"] = dict(coverage)
    else:
        totals = incident["draw_coverage"]
        totals[flow_key] = totals.get(flow_key, 0) + draw_seconds
        if fast_cycle and "short_cycling" not in patterns:
            row["pattern"] = "short_cycling"
    if "pattern" in row:
        patterns.append(row["pattern"])
    _append_row(incident["timeline"], row, force=bool(gap) or "pattern" in row)
    _update_evidence(incident, row)
    incident["power_gap"] |= bool(gap)
    # Previously saved incidents used a 15-minute quiet period.
    quiet_seconds = (pattern or {}).get("fast_interval_s", START_WINDOW)
    if (
        not settled
        or running is not False
        or elapsed < CLEAR_SECONDS
        or (
            "short_cycling" in patterns
            and power_at - state.get("quiet_since", state["since"]) < quiet_seconds
        )
    ):
        return None
    duration = int((now - incident["since"]) // 60)
    message = (
        f"Pump circuit incident cleared after {duration} minutes. "
        f"Classified idle for {int(elapsed // 60)} minutes. "
        f"{context_message(flow, contacts)}"
    )
    if incident["flow_seen"]:
        message += " Water flow was observed during the incident."
    if len(patterns) > 1:
        message += " The circuit showed both frequent short starts and sustained draw."
    if "sustained_draw" in patterns:
        message += _flow_duration_message(incident["draw_coverage"])
    if incident["wet_contacts"]:
        message += (
            " Wet during the incident: " + ", ".join(incident["wet_contacts"]) + "."
        )
    if incident["power_gap"]:
        message += " Circuit power evidence had a gap."
    incident.update(status="cleared", cleared_at=now, message=message)
    row["phase"] = "cleared"
    if incident["timeline"][-1]["at"] != now:
        _append_row(incident["timeline"], row, force=True)
    return "cleared", message


def _flow_duration_message(coverage: dict) -> str:
    total = sum(coverage.values())
    unknown = coverage.get("unknown", 0)
    if total <= unknown:
        return ""
    active_minutes = round(coverage.get("active", 0) / 60, 1)
    message = (
        f" Flow was active for {active_minutes:g} of {round(total / 60, 1):g} "
        "measured draw minutes."
    )
    if unknown:
        message += f" Flow was unavailable for {round(unknown / 60, 1):g} minutes."
    return message


def _update_evidence(incident: dict, row: dict) -> None:
    incident["flow_seen"] |= row["flow"] is True
    incident["power_gap"] |= row["running"] is None
    for contact in row["contacts"].values():
        if contact["wet"] and contact["name"] not in incident["wet_contacts"]:
            incident["wet_contacts"].append(contact["name"])
