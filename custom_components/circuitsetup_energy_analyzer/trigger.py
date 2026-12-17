"""Home Assistant trigger platform for the Analyzer automation library."""

from datetime import timedelta

from homeassistant.core import HassJob, callback
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.event import (
    async_track_state_change_event,
    async_track_time_interval,
)
from homeassistant.util import dt as dt_util

from .automation_library import Monitor, validate_options
from .const import DOMAIN

try:
    from homeassistant.helpers.config_validation import probatio as vol
except ImportError:
    import voluptuous as vol

_SCHEMA = cv.TRIGGER_BASE_SCHEMA.extend(
    {"kind": str, "settings": dict, "phones": [str]}
)


def TRIGGER_SCHEMA(config):
    """Reject invalid combinations before HA saves an automation."""
    config = _SCHEMA(config)
    try:
        validate_options(config["kind"], config["settings"])
    except (KeyError, ValueError) as err:
        raise vol.Invalid(str(err)) from err
    return config


async def async_attach_trigger(hass, config, action, trigger_info):
    """Count short cycles from state events. A timer also covers steady readings."""
    monitor = Monitor(config["kind"], config["settings"])
    job = HassJob(action)
    subscriptions = {monitor.options[key] for key in monitor.entity_keys} - {""}

    @callback
    def check(now, get_state=hass.states.get):
        notice = monitor.observe(get_state, now)
        if notice:
            # A removed phone raises ServiceNotFound, which HA deliberately
            # propagates even with continue_on_error. Skip it before dispatch.
            phones = [
                name
                for name in dict.fromkeys(config.get("phones", []))
                if name.startswith("mobile_app_")
                and hass.services.has_service("notify", name)
            ]
            trigger = {
                **trigger_info["trigger_data"],
                **notice,
                "platform": DOMAIN,
                "phones": phones,
                "description": notice["message"],
            }
            hass.async_run_hass_job(job, {"trigger": trigger})

    @callback
    def changed(event):
        # Later readings may already be in the state machine when a batch of
        # changes is dispatched. Preserve each edge, including unavailability.
        def get_state(entity_id):
            if entity_id == event.data["entity_id"]:
                return event.data["new_state"]
            return hass.states.get(entity_id)

        check(event.time_fired, get_state)

    check(dt_util.utcnow())
    unsubscribe = async_track_state_change_event(hass, subscriptions, changed)
    cancel = async_track_time_interval(
        hass, check, timedelta(seconds=2), cancel_on_shutdown=True
    )

    @callback
    def detach():
        unsubscribe()
        cancel()

    return detach
