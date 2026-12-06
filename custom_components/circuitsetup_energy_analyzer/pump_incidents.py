"""Describe measured pump-circuit activity without inferring motor speed or a leak."""

from __future__ import annotations

from math import isfinite
from typing import Any

from .normalize import STALE_AFTER

SUSTAINED_SECONDS = 45 * 60
SHORT_SECONDS = 2 * 60
START_WINDOW = 15 * 60
SHORT_STARTS = 4
CLEAR_SECONDS = 5 * 60
ROW_PERIOD = 5 * 60
MAX_ROWS = 96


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
            i for i, item in enumerate(rows)
            if i and "phase" not in item and "pattern" not in item
        )
        removed = rows.pop(index)
        rows[index]["omitted_before"] = (
            rows[index].get("omitted_before", 0) + removed.get("omitted_before", 0) + 1
        )


def observe(
    state: dict[str, Any],
    *,
    now: float,
    power_at: float | None,
    watts: float | None,
    running: bool | None,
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
        state["short_runs"] = []
        state["observed_start"] = False
        state["quiet_since"] = now
    if measured:
        state["power_at"] = power_at
    starts = state["starts"] = [
        t for t in state.get("starts", []) if now - t < START_WINDOW
    ]
    shorts = state["short_runs"] = [
        pair for pair in state.get("short_runs", []) if now - pair[0] < START_WINDOW
    ]
    if running is not None and (running != previous or "since" not in state):
        if running and previous is False:
            starts.append(power_at)
        if (
            running is False
            and previous is True
            and state.get("observed_start")
            and 0 < power_at - state["since"] <= SHORT_SECONDS
        ):
            shorts.append([state["since"], power_at])
            state["quiet_since"] = power_at
        state["observed_start"] = running is True and previous is False
        state["since"] = power_at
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
    incident = state.get("incident", {})
    active = incident.get("status") == "open"
    if not active:
        pending = state.setdefault("pending", [])
        # Capture the lead-up, including starts that occurred before the opening.
        pending[:] = [
            item
            for item in pending
            if now - item["at"] <= SUSTAINED_SECONDS + ROW_PERIOD
        ]
        if gap or running is None:
            pending.clear()
        _append_row(pending, row)
        if running and elapsed >= SUSTAINED_SECONDS:
            kind = "sustained_draw"
            since = state["since"]
            description = (
                f"Pump circuit draw has persisted for {int(elapsed // 60)} minutes."
            )
        elif len(shorts) >= SHORT_STARTS:
            kind = "short_cycling"
            since = shorts[0][0]
            description = (
                f"{len(shorts)} short circuit starts completed within 15 minutes."
            )
        else:
            return None
        message = f"{description} {context_message(flow, contacts)}"
        if watts is not None:
            message += f" Circuit power reads {watts:.0f} W."
        if kind == "sustained_draw":
            message += _flow_duration_message(coverage)
            message += " Check whether another load shares this circuit."
        if incident:
            history = state.setdefault("history", [])
            history.append(incident)
            del history[:-5]
        incident = state["incident"] = {
            "status": "open",
            "kind": kind,
            "since": since,
            "opened_at": now,
            "message": message,
            "timeline": [item for item in pending if item["at"] >= since],
            "flow_seen": False,
            "wet_contacts": [],
            "power_gap": False,
            "patterns": [kind],
            "draw_coverage": dict(coverage) if kind == "sustained_draw" else {},
        }
        state.pop("pending")
        for item in incident["timeline"]:
            _update_evidence(incident, item)
        _update_evidence(incident, row)
        row["phase"] = "opened"
        if not incident["timeline"] or incident["timeline"][-1]["at"] != now:
            _append_row(incident["timeline"], row, force=True)
        return "opened", message

    patterns = incident["patterns"]
    if running and elapsed >= SUSTAINED_SECONDS and "sustained_draw" not in patterns:
        row["pattern"] = "sustained_draw"
        incident["draw_coverage"] = dict(coverage)
    else:
        totals = incident["draw_coverage"]
        totals[flow_key] = totals.get(flow_key, 0) + draw_seconds
        if len(shorts) >= SHORT_STARTS and "short_cycling" not in patterns:
            row["pattern"] = "short_cycling"
    if "pattern" in row:
        patterns.append(row["pattern"])
    _append_row(incident["timeline"], row, force=bool(gap) or "pattern" in row)
    _update_evidence(incident, row)
    incident["power_gap"] |= bool(gap)
    quiet = now - state.get("quiet_since", now) >= START_WINDOW
    if (
        running is not False
        or elapsed < CLEAR_SECONDS
        or ("short_cycling" in patterns and not quiet)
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
