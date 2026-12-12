"""Stable frontend and authenticated API paths exposed by the panel."""

from .const import DOMAIN

PANEL_URL_PATH = "circuitsetup-energy-analyzer-evidence"
PANEL_ELEMENT_NAME = "circuitsetup-energy-analyzer-panel"
STATIC_URL_PATH = "/circuitsetup_energy_analyzer_static"
PANEL_MODULE_NAME = "energy-analyzer-panel.js"

PANEL_MODULE_VERSION = "20261211-7"
PREFERENCES_API_PATH = f"/api/{DOMAIN}/preferences"
EVIDENCE_API_PATH = f"/api/{DOMAIN}/alert_evidence"
HVAC_ASSOCIATIONS_API_PATH = f"/api/{DOMAIN}/hvac_associations"
APPLIANCE_DETAIL_API_PATH = f"/api/{DOMAIN}/appliance_detail"
APPLIANCE_INSIGHTS_API_PATH = f"/api/{DOMAIN}/appliance_insights"
SETUP_HEALTH_API_PATH = f"/api/{DOMAIN}/setup_health"
NILM_WORKSPACE_API_PATH = f"/api/{DOMAIN}/nilm_workspace"
NILM_WORKSPACE_COLLECTION_API_PATH = f"/api/{DOMAIN}/nilm_workspace/collection"
NILM_WORKSPACE_ITEM_API_PATH = f"/api/{DOMAIN}/nilm_workspace/item"
NILM_WORKSPACE_HISTORY_API_PATH = f"/api/{DOMAIN}/nilm_workspace_history"
NILM_INTERVAL_EVIDENCE_API_PATH = f"/api/{DOMAIN}/nilm_interval_evidence"
