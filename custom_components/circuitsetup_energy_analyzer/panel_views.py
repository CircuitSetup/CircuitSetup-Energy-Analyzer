"""Authenticated Home Assistant HTTP views for the energy analyzer panel."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from aiohttp import web
from homeassistant.components.http import KEY_HASS, HomeAssistantView, require_admin

from .const import DOMAIN
from .panel_contracts import (
    APPLIANCE_DETAIL_API_PATH,
    APPLIANCE_INSIGHTS_API_PATH,
    EVIDENCE_API_PATH,
    HVAC_ASSOCIATIONS_API_PATH,
    NILM_INTERVAL_EVIDENCE_API_PATH,
    NILM_WORKSPACE_API_PATH,
    NILM_WORKSPACE_COLLECTION_API_PATH,
    NILM_WORKSPACE_HISTORY_API_PATH,
    NILM_WORKSPACE_ITEM_API_PATH,
    PREFERENCES_API_PATH,
    SETUP_HEALTH_API_PATH,
)


class PreferencesView(HomeAssistantView):
    """Admin-only management of settings and saved decisions, scoped by meter."""

    url = PREFERENCES_API_PATH
    name = f"api:{DOMAIN}:preferences"
    requires_auth = True

    @staticmethod
    def _meters(request: Any) -> dict[str, Any]:
        from . import panel

        return {
            key: item
            for item in panel._loaded_coordinators(request.app[KEY_HASS])
            if (key := panel._coordinator_entry_id(item))
        }

    @require_admin
    async def get(self, request: Any) -> Any:
        meters = self._meters(request)
        selected = request.query.get("entry_id")
        if selected and selected not in meters:
            return web.json_response({"error": "missing_meter"}, status=404)
        if request.query.get("view") == "automations":
            from .automation_panel import library_payload

            selected = selected or next(iter(meters), None)
            if not selected:
                return web.json_response({"meters": []})
            return web.json_response(
                await library_payload(request.app[KEY_HASS], meters, selected)
            )
        if request.query.get("view") == "settings":
            from homeassistant.loader import async_get_integration

            from .panel_settings import installed_version, settings_payload

            selected = selected or next(iter(meters), None)
            if not selected:
                return web.json_response({"meters": []})
            hass = request.app[KEY_HASS]
            registry = hass.config_entries
            integration = await async_get_integration(hass, DOMAIN)
            return web.json_response({
                **settings_payload(meters[selected]),
                "running_version": (
                    str(integration.version) if integration.version else None
                ),
                "installed_version": await hass.async_add_executor_job(
                    installed_version
                ),
                "entry_id": selected,
                "meters": [
                    {
                        "entry_id": key,
                        "name": getattr(registry.async_get_entry(key), "title", None)
                        or key,
                    }
                    for key in meters
                ],
            })
        return web.json_response({
            "items": [
                {**row, "entry_id": key}
                for key, meter in meters.items()
                if not selected or selected == key
                for row in meter.evidence_actions.saved_feedback()
            ]
        })

    @require_admin
    async def post(self, request: Any) -> Any:
        data = await request.json()
        meter = self._meters(request).get(request.query.get("entry_id"))
        if not meter or not isinstance(data, Mapping):
            return web.json_response({"error": "invalid_request"}, status=400)
        if request.query.get("view") == "automations":
            from .automation_panel import save_defaults

            status = await save_defaults(request.app[KEY_HASS], meter, data)
            return web.json_response(
                {"status": status},
                status={"ok": 200, "invalid": 400, "stale": 409}[status],
            )
        if request.query.get("view") == "settings":
            from .panel_settings import async_save_setting

            status = await async_save_setting(meter, data)
            return web.json_response(
                {"status": status},
                status={"ok": 200, "invalid": 400, "stale": 409}[status],
            )
        if data.get("action") != "clear_feedback":
            return web.json_response({"error": "invalid_action"}, status=400)
        if not await meter.evidence_actions.async_clear_feedback(
            data.get("id"), data.get("decided_at")
        ):
            return web.json_response({"error": "stale_feedback"}, status=409)
        return web.json_response({"status": "ok"})


class AlertEvidenceView(HomeAssistantView):
    """Authenticated API endpoint used by the dynamic alert evidence panel."""

    url = EVIDENCE_API_PATH
    name = f"api:{DOMAIN}:alert_evidence"
    requires_auth = True

    async def get(self, request: Any) -> Any:
        """Return alert evidence selected by query parameters."""
        from . import panel

        hass = request.app[KEY_HASS]
        payload = panel.alert_evidence_payload(
            panel._loaded_coordinators(hass),
            alert_id=request.query.get("alert_id"),
            circuit_id=request.query.get("circuit_id"),
            feature=request.query.get("feature"),
            recommendation_id=request.query.get(panel.ATTR_RECOMMENDATION_ID),
            entry_id=request.query.get(panel.ATTR_ENTRY_ID),
            review_suggested_settings=panel._truthy_query(
                request.query.get("review_suggested_settings")
            ),
            include_all_nilm=panel._truthy_query(request.query.get("include_all_nilm")),
        )
        return web.json_response(payload)


class HvacAssociationsView(HomeAssistantView):
    """Authenticated bounded HVAC thermostat association endpoint."""

    url = HVAC_ASSOCIATIONS_API_PATH
    name = f"api:{DOMAIN}:hvac_associations"
    requires_auth = True

    async def get(self, request: Any) -> Any:
        from . import panel

        hass = request.app[KEY_HASS]
        return web.json_response(
            panel.hvac_associations_payload(
                panel._loaded_coordinators(hass),
                entry_id=request.query.get(panel.ATTR_ENTRY_ID),
            )
        )


class ApplianceDetailView(HomeAssistantView):
    """Authenticated appliance-centered detail endpoint."""

    url = APPLIANCE_DETAIL_API_PATH
    name = f"api:{DOMAIN}:appliance_detail"
    requires_auth = True

    async def get(self, request: Any) -> Any:
        """Return appliance detail selected by circuit or NILM assignment."""
        from . import panel

        hass = request.app[KEY_HASS]
        payload = panel.appliance_detail_payload(
            panel._loaded_coordinators(hass),
            circuit_id=request.query.get("circuit_id"),
            assignment_id=request.query.get(panel.ATTR_ASSIGNMENT_ID),
            entry_id=request.query.get(panel.ATTR_ENTRY_ID),
        )
        return web.json_response(payload)

    @require_admin
    async def post(self, request: Any) -> Any:
        """Persist appliance preferences, schedule settings or a sensor decision."""
        from . import panel

        hass = request.app[KEY_HASS]
        payload = await request.json()
        if isinstance(payload, Mapping) and "sensor_association" in payload:
            values = payload["sensor_association"]
            entry_id = request.query.get(panel.ATTR_ENTRY_ID)
            meter = panel._setup_health_coordinator(
                panel._loaded_coordinators(hass), entry_id
            )
            if not entry_id or meter is None or not isinstance(values, Mapping):
                return web.json_response({"error": "invalid_target"}, status=400)
            try:
                await meter.associations.review(
                    request.query.get("circuit_id"), values.get("id"),
                    values.get("action"),
                )
            except ValueError:
                return web.json_response({"error": "stale_association"}, status=409)
            return web.json_response({"status": "ok"})
        if isinstance(payload, Mapping) and "expected_schedule" in payload:
            result = await panel.async_set_appliance_expected_schedule(
                panel._loaded_coordinators(hass),
                circuit_id=request.query.get("circuit_id"),
                assignment_id=request.query.get(panel.ATTR_ASSIGNMENT_ID),
                values=payload.get("expected_schedule"),
                entry_id=request.query.get(panel.ATTR_ENTRY_ID),
            )
        else:
            result = await panel.async_set_appliance_notification_preferences(
                panel._loaded_coordinators(hass),
                circuit_id=request.query.get("circuit_id"),
                assignment_id=request.query.get(panel.ATTR_ASSIGNMENT_ID),
                values=payload,
                entry_id=request.query.get(panel.ATTR_ENTRY_ID),
            )
        return web.json_response(result)


class ApplianceInsightsView(HomeAssistantView):
    """Authenticated integration-level appliance index endpoint."""

    url = APPLIANCE_INSIGHTS_API_PATH
    name = f"api:{DOMAIN}:appliance_insights"
    requires_auth = True

    async def get(self, request: Any) -> Any:
        """Return bounded direct and NILM appliance insights."""
        from . import panel

        hass = request.app[KEY_HASS]
        query = request.query
        try:
            offset = (
                max(0, int(query.get("offset", 0)))
                if query.get("view") == "attention"
                else 0
            )
        except ValueError:
            return web.json_response({"error": "Invalid offset"}, status=400)
        return web.json_response(
            panel.appliance_insights_payload(
                panel._loaded_coordinators(hass),
                view=query.get("view"),
                entry_id=query.get("entry_id"),
                offset=offset,
                sort=query.get("sort", "default"),
                **{
                    flag: query.get(flag, "").lower() in {"1", "true"}
                    for flag in (
                        "running",
                        "nilm_estimated",
                        "learning",
                        "data_problem",
                    )
                },
            )
        )


class SetupHealthView(HomeAssistantView):
    """Authenticated read-only Setup Health endpoint."""

    url = SETUP_HEALTH_API_PATH
    name = f"api:{DOMAIN}:setup_health"
    requires_auth = True

    async def get(self, request: Any) -> Any:
        """Return the current integration setup checklist."""
        from . import panel

        hass = request.app[KEY_HASS]
        payload = panel.setup_health_payload(
            panel._loaded_coordinators(hass),
            entry_id=request.query.get(panel.ATTR_ENTRY_ID),
        )
        return web.json_response(payload)

    @require_admin
    async def post(self, request: Any) -> Any:
        """Update the generated dashboard or weekly digest settings."""
        from . import panel

        hass = request.app[KEY_HASS]
        values = await request.json()
        meters = panel._loaded_coordinators(hass)
        entry_id = request.query.get(panel.ATTR_ENTRY_ID)
        if isinstance(values, Mapping) and values.get("action") == "update_dashboard":
            meter = (
                panel._setup_health_coordinator(meters, entry_id) if entry_id else None
            )
            if meter is None:
                return web.json_response({"error": "missing_meter"}, status=404)
            return web.json_response(await meter.async_create_dashboard())
        result = await panel.async_set_weekly_digest_settings(
            meters,
            entry_id=entry_id,
            values=values,
        )
        return web.json_response(result)


class NilmWorkspaceView(HomeAssistantView):
    """Authenticated read-only NILM workspace payload."""

    url = NILM_WORKSPACE_API_PATH
    name = f"api:{DOMAIN}:nilm_workspace"
    requires_auth = True

    async def get(self, request: Any) -> Any:
        """Return bounded NILM workspace data selected by query parameters."""
        from . import panel
        from .panel_nilm import async_nilm_workspace_payload

        hass = request.app[KEY_HASS]
        payload = await async_nilm_workspace_payload(
            hass,
            panel._loaded_coordinators(hass),
            circuit_id=request.query.get("circuit_id"),
            hours=request.query.get("hours"),
            entry_id=request.query.get(panel.ATTR_ENTRY_ID),
        )
        return web.json_response(payload)


class NilmWorkspaceCollectionView(HomeAssistantView):
    """Authenticated bounded, read-only NILM collection endpoint."""

    url = NILM_WORKSPACE_COLLECTION_API_PATH
    name = f"api:{DOMAIN}:nilm_workspace_collection"
    requires_auth = True

    async def get(self, request: Any) -> Any:
        """Return an explicitly whitelisted NILM collection."""
        from . import panel
        from .panel_nilm import async_nilm_workspace_collection_payload

        hass = request.app[KEY_HASS]
        payload = await async_nilm_workspace_collection_payload(
            hass,
            panel._loaded_coordinators(hass),
            collection=request.query.get("collection"),
            circuit_id=request.query.get("circuit_id"),
            entry_id=request.query.get(panel.ATTR_ENTRY_ID),
            group_id=request.query.get("group_id"),
            cursor=request.query.get("cursor"),
            limit=request.query.get("limit"),
            view=request.query.get("view"),
        )
        return web.json_response(payload)


class NilmWorkspaceItemView(HomeAssistantView):
    """Authenticated read-only exact-item NILM workspace endpoint."""

    url = NILM_WORKSPACE_ITEM_API_PATH
    name = f"api:{DOMAIN}:nilm_workspace_item"
    requires_auth = True

    async def get(self, request: Any) -> Any:
        """Return one safe exact NILM item selected by stable ID."""
        from . import panel
        from .panel_nilm import async_nilm_workspace_item_payload

        hass = request.app[KEY_HASS]
        payload = await async_nilm_workspace_item_payload(
            hass,
            panel._loaded_coordinators(hass),
            kind=request.query.get("kind"),
            item_id=request.query.get("id"),
            circuit_id=request.query.get("circuit_id"),
            entry_id=request.query.get(panel.ATTR_ENTRY_ID),
        )
        return web.json_response(payload)


class NilmWorkspaceHistoryView(HomeAssistantView):
    """Authenticated bounded history endpoint for the NILM workspace."""

    url = NILM_WORKSPACE_HISTORY_API_PATH
    name = f"api:{DOMAIN}:nilm_workspace_history"
    requires_auth = True

    async def get(self, request: Any) -> Any:
        """Return capped recorder history for NILM workspace charting."""
        from . import panel

        hass = request.app[KEY_HASS]
        payload = await panel.nilm_workspace_history_payload(
            hass,
            panel._loaded_coordinators(hass),
            circuit_id=request.query.get("circuit_id"),
            hours=request.query.get("hours"),
            start=request.query.get("start"),
            end=request.query.get("end"),
            entry_id=request.query.get(panel.ATTR_ENTRY_ID),
            helper_circuit_ids=(
                request.query.getall("helper_circuit_id", [])
                if hasattr(request.query, "getall")
                else []
            ),
        )
        return web.json_response(payload)

    @require_admin
    async def post(self, request: Any) -> Any:
        """Schedule a bounded comparison, read progress or approve a preview."""
        from . import panel
        from .models import CircuitMode
        from .nilm_history_ha import history_action

        hass = request.app[KEY_HASS]
        data = await request.json()
        if not isinstance(data, Mapping) or not all(
            isinstance(data.get(k), str) and data[k].strip()
            for k in ("entry_id", "circuit_id", "action")
        ):
            return web.json_response({"status": "invalid"}, status=400)
        target = panel._nilm_workspace_target(
            panel._loaded_coordinators(hass),
            data["circuit_id"],
            entry_id=data["entry_id"],
        )
        if target is None or target[1].mode is not CircuitMode.MAINS_NILM:
            return web.json_response({"status": "missing"}, status=404)
        coordinator, config, _ = target
        result = await history_action(
            hass, coordinator, config, data["action"], data.get("token")
        )
        return web.json_response(result)


class NilmIntervalEvidenceView(HomeAssistantView):
    """Authenticated bounded preview of manual NILM interval evidence."""

    url = NILM_INTERVAL_EVIDENCE_API_PATH
    name = f"api:{DOMAIN}:nilm_interval_evidence"
    requires_auth = True

    async def get(self, request: Any) -> Any:
        """Return backend-derived manual evidence for one selected interval."""
        from . import panel

        hass = request.app[KEY_HASS]
        payload = await panel.nilm_interval_evidence_payload(
            hass,
            panel._loaded_coordinators(hass),
            circuit_id=request.query.get("circuit_id"),
            start=request.query.get("start"),
            end=request.query.get("end"),
            entry_id=request.query.get(panel.ATTR_ENTRY_ID),
        )
        return web.json_response(payload)
