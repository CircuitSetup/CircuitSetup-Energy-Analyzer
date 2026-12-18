from __future__ import annotations

import asyncio
import logging
import os
from pathlib import Path
from typing import Any

import pytest
from aiohttp import TCPConnector
from aiohttp.resolver import ThreadedResolver
from homeassistant.setup import async_setup_component
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.circuitsetup_energy_analyzer.const import DOMAIN
from custom_components.circuitsetup_energy_analyzer.models import (
    AlertEvidence,
    BaselineStats,
    Severity,
)
from custom_components.circuitsetup_energy_analyzer.notifications import (
    notification_id_for_alert,
)


@pytest.mark.usefixtures("enable_custom_integrations", "socket_enabled")
@pytest.mark.asyncio
async def test_disposable_home_assistant_panel(
    hass: Any,
    hass_access_token: str,
    hass_admin_user: Any,
    aiohttp_client: Any,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Render the shipped panel against a real disposable HA HTTP server."""
    caplog.set_level(logging.INFO)
    _point_custom_components_at_worktree(monkeypatch)
    hass.config.config_dir = str(tmp_path)
    if os.name == "nt":
        # Core 2025.1 assumes a UTF-8 locale and os.fchmod. Keep the atomic
        # replacement in the disposable directory without POSIX mode bits.
        from homeassistant.components.config import view
        from homeassistant.util.file import write_utf8_file_atomic

        def write_config(path, contents):
            write_utf8_file_atomic(
                path, contents.encode("utf-8"), private=True, mode="wb"
            )

        monkeypatch.setattr(view, "write_utf8_file_atomic", write_config)
    (tmp_path / "configuration.yaml").write_text(
        "automation: !include automations.yaml\n", encoding="utf-8"
    )
    (tmp_path / "automations.yaml").write_text("[]\n", encoding="utf-8")
    assert await async_setup_component(hass, "frontend", {})
    assert await async_setup_component(hass, "config", {})
    assert await async_setup_component(hass, "automation", {})
    sent = []

    async def record_notice(call):
        sent.append(call.service)

    for name in ("mobile_app_phone_one", "mobile_app_phone_two"):
        hass.services.async_register("notify", name, record_notice)
    hass.data["onboarding"].onboarded = True
    hass.states.async_set(
        "binary_sensor.basement_moisture", "off", {"friendly_name": "Basement moisture"}
    )
    hass.states.async_set(
        "binary_sensor.outdoor_rain", "off", {"friendly_name": "Outdoor rain sensor"}
    )
    for helper in ("fridge", "kitchen_fridge", "well", "sump_pump", "backup_well"):
        hass.states.async_set(f"binary_sensor.{helper}_running", "off")
    hass.states.async_set("binary_sensor.well_load_pattern", "off")
    hass.states.async_set(
        "sensor.well_power",
        "0",
        {
            "friendly_name": "Well pump power",
            "unit_of_measurement": "W",
            "device_class": "power",
        },
    )
    hass.states.async_set(
        "sensor.sump_amps",
        "0",
        {
            "friendly_name": "Sump current",
            "unit_of_measurement": "A",
            "device_class": "current",
        },
    )
    pumps = [
        {
            "circuit_id": "well",
            "name": "Well pump",
            "mode": "single_phase",
            "appliance_profile": "well_pump",
            "sensors": [{"entity_id": "sensor.well_power", "role": "real_power"}],
        },
        {
            "circuit_id": "sump",
            "name": "Sump pump",
            "mode": "single_phase",
            "appliance_profile": "sump_pump",
            "sensors": [{"entity_id": "sensor.sump_amps", "role": "current"}],
        },
    ]
    for location in ("Kitchen", "Garage"):
        entity_id = f"sensor.{location.lower()}_fridge_power"
        hass.states.async_set(
            entity_id, "84", {"unit_of_measurement": "W", "device_class": "power"}
        )
        entry = MockConfigEntry(
            domain=DOMAIN,
            entry_id=f"browser-{location.lower()}",
            title="Home meter" if location == "Kitchen" else "Garage meter",
            data={
                "source_entities": [entity_id]
                + (
                    ["sensor.well_power", "sensor.sump_amps"]
                    if location == "Kitchen"
                    else []
                ),
                "circuits": [
                    {
                        "circuit_id": "fridge",
                        "name": f"{location} Fridge",
                        "mode": "single_phase",
                        "appliance_profile": "refrigerator",
                        "sensors": [{"entity_id": entity_id, "role": "real_power"}],
                    }
                ]
                + (pumps if location == "Kitchen" else []),
            },
        )
        entry.add_to_hass(hass)
        assert await hass.config_entries.async_setup(entry.entry_id)
        meter = hass.data[DOMAIN][entry.entry_id]
        alert = AlertEvidence(
            timestamp=meter.current_time(),
            circuit_id="fridge",
            feature="daily_energy",
            severity=Severity.WARNING,
            message=f"{location} Fridge used more energy than usual.",
        )
        meter.store_data.alerts.append(alert)
        meter.state.active_alerts_by_circuit["fridge"] = [alert]
        meter.state.learning_by_circuit["fridge"] = False
    await hass.async_block_till_done()
    client = await aiohttp_client(
        hass.http.app,
        connector=TCPConnector(resolver=ThreadedResolver()),
    )
    base_url = str(client.make_url("/")).rstrip("/")
    refresh_token = next(iter(hass_admin_user.refresh_tokens.values()))
    coordinator = hass.data[DOMAIN]["browser-kitchen"]
    coordinator.store_data.baselines["fridge:real_power"] = BaselineStats(
        feature="real_power",
        sample_count=5,
        median=84.0,
        mad=2.0,
        p10=80.0,
        p90=88.0,
        confidence=0.8,
    )
    before = dict(coordinator.store_data.baselines)

    env = {
        **os.environ,
        "HA_BASE_URL": base_url,
        "HA_ACCESS_TOKEN": hass_access_token,
        "HA_REFRESH_TOKEN": refresh_token.token,
        "HA_CLIENT_ID": refresh_token.client_id or base_url,
        "HA_CONFIG_ENTRY_ID": coordinator.entry_id,
        "HA_SHARED_ALERT_ID": notification_id_for_alert(alert),
    }
    root = Path(__file__).parents[1]
    process = await asyncio.create_subprocess_exec(
        "node",
        str(root / "node_modules" / "@playwright" / "test" / "cli.js"),
        "test",
        "tests/e2e/ha-panel.spec.js",
        "--project=Home Assistant Chromium",
        cwd=root,
        env=env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    timed_out = False
    try:
        stdout, _ = await asyncio.wait_for(process.communicate(), timeout=90)
    except TimeoutError:
        process.kill()
        stdout, _ = await process.communicate()
        timed_out = True
    active_coordinator = hass.data[DOMAIN][coordinator.entry_id]
    mutated = active_coordinator.store_data.baselines == {}
    dashboard_action = active_coordinator.store_data.dashboard_status.get("action")
    if dashboard_action is not None:
        await active_coordinator.async_remove_dashboard()
    active_coordinator.store_data.baselines = before
    await active_coordinator._store.async_save()
    error_records = [
        record
        for record in caplog.records
        if record.levelno >= logging.ERROR
        # The HA frontend loads the camera module even with no cameras. The
        # optional JPEG accelerator is absent in the test environment.
        and not (
            record.name == "homeassistant.components.camera.img_util"
            and record.getMessage().startswith("Error loading libturbojpeg;")
        )
    ]
    log_path = root / "test-results" / "browser" / "ha" / "home-assistant.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_path.write_text(
        "\n".join(record.getMessage() for record in caplog.records),
        encoding="utf-8",
    )
    if timed_out:
        pytest.fail(f"Playwright timed out:\n{stdout.decode(errors='replace')}")
    assert process.returncode == 0, stdout.decode(errors="replace")
    assert sorted(sent) == ["mobile_app_phone_one", "mobile_app_phone_two"]
    assert mutated
    assert dashboard_action == "updated"
    assert not active_coordinator.store_data.alert_feedback
    garage = hass.data[DOMAIN]["browser-garage"]
    assert any(
        record["action"] == "expected"
        and record["source_alert_id"] == env["HA_SHARED_ALERT_ID"]
        for record in garage.store_data.alert_feedback.values()
    )
    assert not error_records


def _point_custom_components_at_worktree(monkeypatch: pytest.MonkeyPatch) -> None:
    import custom_components

    monkeypatch.setattr(
        custom_components,
        "__path__",
        [str(Path(__file__).parents[1] / "custom_components")],
    )
