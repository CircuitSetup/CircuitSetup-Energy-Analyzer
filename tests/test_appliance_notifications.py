from __future__ import annotations

from datetime import UTC, datetime, time
from zoneinfo import ZoneInfo

import pytest

from custom_components.circuitsetup_energy_analyzer.appliance_notifications import (
    ApplianceNotificationPreferences,
    alert_notification_category,
    decide_notification_delivery,
    preferences_from_dict,
)

LOCAL = ZoneInfo("America/New_York")


def test_default_preferences_use_safe_defaults_and_category_choices() -> None:
    preferences = preferences_from_dict({}, appliance_key="circuit:fridge")

    assert preferences == ApplianceNotificationPreferences(
        appliance_key="circuit:fridge"
    )
    assert preferences.finished_running is False
    assert preferences.lifecycle_update is False
    assert preferences.electrical_issue is True
    assert preferences.appliance_health_issue is True
    assert preferences.data_quality_issue is True
    assert preferences.other_issue is True
    assert "other_issue" in preferences.as_dict()
    assert preferences.delivery_mode == "immediate"

    now = datetime(2026, 7, 13, 12, 0, tzinfo=LOCAL)
    assert decide_notification_delivery(
        preferences,
        category="finished_running",
        now=now,
        source_type="direct_meter",
    ).action == "suppress"
    assert decide_notification_delivery(
        preferences,
        category="lifecycle_update",
        now=now,
        source_type="direct_meter",
    ).action == "suppress"
    assert decide_notification_delivery(
        preferences_from_dict(
            {"lifecycle_update": True},
            appliance_key="circuit:fridge",
        ),
        category="lifecycle_update",
        now=now,
        source_type="direct_meter",
    ).action == "send"
    assert decide_notification_delivery(
        preferences,
        category="electrical_issue",
        now=now,
        source_type="direct_meter",
    ).action == "send"


@pytest.mark.parametrize(
    ("mode", "action"),
    [
        ("daily_summary", "queue_daily"),
        ("weekly_digest", "queue_weekly"),
        ("disabled", "suppress"),
    ],
)
def test_delivery_modes(mode: str, action: str) -> None:
    decision = decide_notification_delivery(
        ApplianceNotificationPreferences(
            appliance_key="circuit:dryer",
            delivery_mode=mode,
        ),
        category="unusual_runtime",
        now=datetime(2026, 7, 13, 12, 0, tzinfo=LOCAL),
        source_type="direct_meter",
    )

    assert decision.action == action


def test_cross_midnight_quiet_hours_defer_and_cooldown_suppresses() -> None:
    preferences = ApplianceNotificationPreferences(
        appliance_key="circuit:dryer",
        quiet_hours_start=time(22, 0),
        quiet_hours_end=time(7, 0),
        cooldown_minutes=60,
    )
    now = datetime(2026, 7, 13, 23, 30, tzinfo=LOCAL)

    quiet = decide_notification_delivery(
        preferences,
        category="unusual_runtime",
        now=now,
        source_type="direct_meter",
    )
    cooldown = decide_notification_delivery(
        preferences,
        category="unusual_runtime",
        now=datetime(2026, 7, 14, 12, 0, tzinfo=LOCAL),
        source_type="direct_meter",
        last_sent_at=datetime(2026, 7, 14, 11, 30, tzinfo=LOCAL),
    )

    assert quiet.action == "defer"
    assert quiet.defer_until == datetime(2026, 7, 14, 7, 0, tzinfo=LOCAL)
    assert cooldown.action == "suppress"
    assert cooldown.reason == "cooldown"


def test_minimum_confidence_applies_only_to_nilm() -> None:
    preferences = ApplianceNotificationPreferences(appliance_key="circuit:dryer")
    now = datetime(2026, 7, 13, 12, 0, tzinfo=LOCAL)

    nilm = decide_notification_delivery(
        preferences,
        category="unusual_runtime",
        now=now,
        source_type="nilm_estimate",
        confidence=0.5,
    )
    direct = decide_notification_delivery(
        preferences,
        category="unusual_runtime",
        now=now,
        source_type="direct_meter",
        confidence=0.5,
    )

    assert nilm.action == "suppress"
    assert nilm.reason == "below_minimum_confidence"
    assert direct.action == "send"


def test_nilm_alert_categories_remain_independent() -> None:
    assert alert_notification_category("nilm_appliance_finished") == (
        "finished_running"
    )
    assert alert_notification_category("nilm_unusual_runtime") == "unusual_runtime"
    assert alert_notification_category("nilm_high_daily_energy") == (
        "high_daily_energy"
    )
    assert alert_notification_category("nilm_appliance_unusual_energy") == (
        "high_daily_energy"
    )
    assert alert_notification_category("nilm_low_confidence_change") == (
        "nilm_review_needed"
    )


def test_cold_storage_signature_uses_unusual_runtime_preference() -> None:
    assert (
        alert_notification_category("cold_storage_cycle_signature_change")
        == "unusual_runtime"
    )


@pytest.mark.parametrize(
    ("feature", "category"),
    [
        ("billing_cycle_budget", "high_daily_energy"),
        ("utility_energy_mismatch", "data_quality_issue"),
        ("always_on_power", "high_daily_energy"),
        ("activity_left_on", "unusual_runtime"),
        ("activity_inactive_too_long", "unusual_runtime"),
        ("run_cycle_duration_s", "unusual_runtime"),
        ("efficiency_degradation", "appliance_health_issue"),
        ("repeated_short_cycle", "appliance_health_issue"),
        ("breaker_capacity", "capacity_demand_issue"),
        ("future_feature", "other_issue"),
    ],
)
def test_alert_features_use_semantic_notification_categories(
    feature: str,
    category: str,
) -> None:
    assert alert_notification_category(feature) == category


@pytest.mark.parametrize(
    "feature",
    [
        "reactive_shift_under_stable_real_power",
        "power_factor_shift_under_load",
        "apparent_power_shift",
        "motor_relationship_changed",
        "split_phase_relationship_changed",
        "resistive_load_became_reactive",
    ],
)
def test_power_quality_alerts_use_electrical_issue_category(feature: str) -> None:
    assert alert_notification_category(feature) == "electrical_issue"

@pytest.mark.parametrize(
    ("mode", "action"),
    [
        ("disabled", "suppress"),
        ("daily_summary", "queue_daily"),
        ("weekly_digest", "queue_weekly"),
    ],
)
def test_quiet_hours_preserve_non_immediate_delivery_modes(mode, action) -> None:
    preferences = preferences_from_dict(
        {
            "delivery_mode": mode,
            "quiet_hours_start": "22:00",
            "quiet_hours_end": "07:00",
        },
        appliance_key="circuit:dryer",
    )
    assert decide_notification_delivery(
        preferences,
        category="unusual_runtime",
        now=datetime(2026, 7, 14, 1, tzinfo=UTC),
        source_type="direct_meter",
    ).action == action
