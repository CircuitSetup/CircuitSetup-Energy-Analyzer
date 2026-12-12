"""Settings panel snapshots, validation and preservation guarantees."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from custom_components.circuitsetup_energy_analyzer import panel_settings


@pytest.fixture
def meter(monkeypatch):
    monkeypatch.setattr(
        panel_settings,
        "appliance_detail_for_circuit",
        lambda *args, **kwargs: SimpleNamespace(appliance_key="circuit:dryer"),
    )
    controller = SimpleNamespace(
        default_sensitivity="balanced",
        sensitivity_for_circuit=lambda circuit_id: "quiet",
        energy_goal_settings_for_config=lambda *args: SimpleNamespace(daily_goal_kwh=3),
        async_set_circuit_sensitivity=AsyncMock(),
        async_set_energy_goal_settings=AsyncMock(),
    )
    return SimpleNamespace(
        entry_id="meter",
        circuit_configs=[SimpleNamespace(circuit_id="dryer", name="Dryer")],
        settings_controller=controller,
        store_data=SimpleNamespace(
            appliance_notification_preferences={
                "circuit:dryer": {
                    "cooldown_minutes": 150,
                    "quiet_hours_start": "22:00:00",
                    "quiet_hours_end": "07:00:00",
                    "minimum_confidence": 0.8,
                    "electrical_issue": False,
                },
                "circuit:other": {"delivery_mode": "disabled"},
            },
            weekly_digest_settings={"latest_report": {"week": "old"}},
        ),
        store_persistence=SimpleNamespace(
            mark_dirty=lambda: None, async_save_if_dirty=AsyncMock()
        ),
    )


def _request(meter, action, value, **extra):
    return {
        "revision": panel_settings.settings_payload(meter)["revision"],
        "action": action,
        "circuit_id": "dryer",
        "value": value,
        **extra,
    }


def test_snapshot_defaults_and_revision_ignore_readings(meter):
    before = panel_settings.settings_payload(meter)
    assert before["digest"] == {
        "enabled": False,
        "delivery": "panel_only",
        "notify_service": "",
    }
    assert before["circuits"][0]["notifications"]["finished_running"] is False
    meter.state = SimpleNamespace(power=4000)
    meter.store_data.weekly_digest_settings["latest_report"] = {"week": "new"}
    assert panel_settings.settings_payload(meter)["revision"] == before["revision"]
    meter.store_data.appliance_notification_preferences["circuit:dryer"][
        "cooldown_minutes"
    ] = 200
    assert panel_settings.settings_payload(meter)["revision"] != before["revision"]


@pytest.mark.asyncio
async def test_stale_settings_rejected_without_writes(meter):
    request = _request(meter, "goal", 0)
    meter.store_data.weekly_digest_settings["enabled"] = True
    assert await panel_settings.async_save_setting(meter, request) == "stale"
    meter.settings_controller.async_set_energy_goal_settings.assert_not_awaited()
    meter.store_persistence.async_save_if_dirty.assert_not_awaited()


@pytest.mark.asyncio
async def test_goal_off_delegates_without_changing_hidden_goal_options(meter):
    assert (
        await panel_settings.async_save_setting(meter, _request(meter, "goal", 0))
        == "ok"
    )
    meter.settings_controller.async_set_energy_goal_settings.assert_awaited_once_with(
        "dryer", daily_goal_kwh=0
    )


@pytest.mark.asyncio
async def test_partial_notifications_preserve_hidden_fields_and_other_circuit(
    meter, monkeypatch
):
    from custom_components.circuitsetup_energy_analyzer import panel

    monkeypatch.setattr(
        panel,
        "appliance_detail_for_circuit",
        panel_settings.appliance_detail_for_circuit,
    )
    assert (
        await panel_settings.async_save_setting(
            meter, _request(meter, "notifications", {"finished_running": True})
        )
        == "ok"
    )
    saved = meter.store_data.appliance_notification_preferences["circuit:dryer"]
    assert saved["finished_running"] is True
    assert saved["electrical_issue"] is False
    assert saved["cooldown_minutes"] == 150
    assert saved["minimum_confidence"] == 0.8
    assert saved["quiet_hours_start"] == "22:00"
    assert saved["quiet_hours_end"] == "07:00"
    assert meter.store_data.appliance_notification_preferences["circuit:other"] == {
        "delivery_mode": "disabled"
    }


@pytest.mark.asyncio
async def test_digest_preserves_latest_report(meter):
    assert (
        await panel_settings.async_save_setting(
            meter,
            _request(
                meter,
                "digest",
                {
                    "enabled": True,
                    "delivery": "panel_only",
                    "notify_service": "",
                },
            ),
        )
        == "ok"
    )
    assert meter.store_data.weekly_digest_settings["latest_report"] == {"week": "old"}


@pytest.mark.parametrize(
    "action,value",
    [
        ("sensitivity", "unknown"),
        ("sensitivity", []),
        ("goal", float("nan")),
        ("goal", float("inf")),
        ("goal", -1),
        ("goal", 100_001),
        ("goal", True),
        ("notifications", {"minimum_confidence": 0.1}),
        ("notifications", {"finished_running": "false"}),
        ("notifications", {"delivery_mode": []}),
        ("digest", {"enabled": True, "delivery": "bad", "notify_service": ""}),
    ],
)
@pytest.mark.asyncio
async def test_invalid_values_never_write(meter, action, value):
    assert (
        await panel_settings.async_save_setting(meter, _request(meter, action, value))
        == "invalid"
    )
    meter.store_persistence.async_save_if_dirty.assert_not_awaited()
    meter.settings_controller.async_set_energy_goal_settings.assert_not_awaited()
    meter.settings_controller.async_set_circuit_sensitivity.assert_not_awaited()


def test_installed_version_rereads_manifest_and_handles_partial_update(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(panel_settings, "__file__", str(tmp_path / "panel_settings.py"))
    manifest = tmp_path / "manifest.json"
    assert panel_settings.installed_version() is None
    manifest.write_text('{"version": "1.2.3"}', encoding="utf-8")
    assert panel_settings.installed_version() == "1.2.3"
    manifest.write_text('{"version":', encoding="utf-8")
    assert panel_settings.installed_version() is None
    manifest.write_text('{"version": "1.2.4"}', encoding="utf-8")
    assert panel_settings.installed_version() == "1.2.4"
