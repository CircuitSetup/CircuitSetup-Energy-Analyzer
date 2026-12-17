export const EVIDENCE_API_PATH = "/api/circuitsetup_energy_analyzer/alert_evidence";
export const EVIDENCE_CALL_API_PATH = "circuitsetup_energy_analyzer/alert_evidence";
export const NILM_WORKSPACE_API_PATH = "/api/circuitsetup_energy_analyzer/nilm_workspace";
export const NILM_WORKSPACE_CALL_API_PATH = "circuitsetup_energy_analyzer/nilm_workspace";
export const NILM_WORKSPACE_COLLECTION_API_PATH = "/api/circuitsetup_energy_analyzer/nilm_workspace/collection";
export const NILM_WORKSPACE_ITEM_API_PATH = "/api/circuitsetup_energy_analyzer/nilm_workspace/item";
export const NILM_INTERVAL_EVIDENCE_API_PATH = "/api/circuitsetup_energy_analyzer/nilm_interval_evidence";
export const APPLIANCE_DETAIL_API_PATH = "/api/circuitsetup_energy_analyzer/appliance_detail";
export const APPLIANCE_DETAIL_CALL_API_PATH = "circuitsetup_energy_analyzer/appliance_detail";
export const APPLIANCE_INSIGHTS_API_PATH = "/api/circuitsetup_energy_analyzer/appliance_insights";
export const APPLIANCE_INSIGHTS_CALL_API_PATH = "circuitsetup_energy_analyzer/appliance_insights";
export const SETUP_HEALTH_API_PATH = "/api/circuitsetup_energy_analyzer/setup_health";
export const SETUP_HEALTH_CALL_API_PATH = "circuitsetup_energy_analyzer/setup_health";
export const HISTORY_CALL_API_PREFIX = "history/period";
export const MAX_CHART_POINTS_PER_SERIES = 240;
export const MAX_NILM_CHART_POINTS_PER_SERIES = 2160;
export const NILM_LOW_CONFIDENCE_THRESHOLD = 0.8;
export const EXPAND_NILM_QUERY_PARAM = "include_all_nilm";
export const NILM_WORKSPACE_QUERY_PARAM = "nilm_workspace";
export const APPLIANCE_DETAIL_QUERY_PARAM = "appliance_detail";
export const APPLIANCE_INSIGHTS_QUERY_PARAM = "appliance_insights";
export const SETUP_HEALTH_QUERY_PARAM = "setup_health";
export const PANEL_URL_PATH = "circuitsetup-energy-analyzer-evidence";
export const REVIEW_SUGGESTED_SETTINGS_QUERY_PARAM = "review_suggested_settings";
export const LAST_ACTION_MESSAGE_STORAGE_KEY = "circuitsetupEnergyAnalyzerLastActionMessage";
export const ROUTE_CHANGE_EVENT = "circuitsetup-energy-analyzer-route-change";
export const ROUTE_CHANGE_INSTALL_KEY = "__circuitsetupEnergyAnalyzerRouteChangeInstalled";
export const NILM_EDGE_SNAP_MS = 5 * 60 * 1000;
const PANEL_TRANSLATION_CATEGORY = "config_panel";
const PANEL_TRANSLATION_DOMAIN = "circuitsetup_energy_analyzer";
export const ACTION_SERVICE_NAMES = {
  acknowledge: "acknowledge_alert",
  mark_expected: "mark_alert_expected",
  mark_confirmed: "mark_alert_confirmed",
  mark_unhelpful: "mark_alert_unhelpful",
  pause_alerts: "pause_alerts",
  relearn_baseline: "relearn_baseline",
  mark_circuit_mixed: "mark_circuit_mixed",
  apply_setting_recommendation: "apply_setting_recommendation",
  dismiss_setting_recommendation: "dismiss_setting_recommendation",
  undo_setting_recommendation: "undo_setting_recommendation",
  reset_setting_recommendation: "reset_setting_recommendation",
};
export const CHART_COLORS = Array.from(
  { length: 32 },
  (_item, index) => `hsl(${(210 + index * 137.508) % 360} ${62 + index % 3 * 8}% ${42 + Math.floor(index / 3) % 3 * 8}%)`,
);
export const PANEL_METHOD_DEPENDENCIES = {
  APPLIANCE_DETAIL_API_PATH,
  APPLIANCE_DETAIL_CALL_API_PATH,
  APPLIANCE_INSIGHTS_API_PATH,
  APPLIANCE_INSIGHTS_CALL_API_PATH,
  SETUP_HEALTH_API_PATH,
  SETUP_HEALTH_CALL_API_PATH,
  NILM_WORKSPACE_API_PATH,
  NILM_WORKSPACE_CALL_API_PATH,
  NILM_WORKSPACE_COLLECTION_API_PATH,
  NILM_WORKSPACE_ITEM_API_PATH,
  NILM_INTERVAL_EVIDENCE_API_PATH,
  HISTORY_CALL_API_PREFIX,
  MAX_CHART_POINTS_PER_SERIES,
  MAX_NILM_CHART_POINTS_PER_SERIES,
  NILM_LOW_CONFIDENCE_THRESHOLD,
  EXPAND_NILM_QUERY_PARAM,
  NILM_WORKSPACE_QUERY_PARAM,
  APPLIANCE_DETAIL_QUERY_PARAM,
  APPLIANCE_INSIGHTS_QUERY_PARAM,
  SETUP_HEALTH_QUERY_PARAM,
  PANEL_URL_PATH,
  NILM_EDGE_SNAP_MS,
  CHART_COLORS,
};

const DATETIME_LOCAL_PATTERN = /^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2})(?::(\d{2})(?:\.(\d{1,3}))?)?$/;
const ABSOLUTE_DATETIME_PATTERN =
  /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:\d{2})$/i;
const DATETIME_LOCAL_FORMATTERS = new Map();

function datetimeLocalPartsToUtcMillis(parts) {
  const date = new Date(0);
  date.setUTCFullYear(parts.year, parts.month - 1, parts.day);
  date.setUTCHours(parts.hour, parts.minute, parts.second, parts.millisecond);
  return date.getTime();
}

function parseDatetimeLocal(value) {
  const raw = String(value || "").trim();
  const match = DATETIME_LOCAL_PATTERN.exec(raw);
  if (!match) return null;
  const parts = {
    year: Number(match[1]),
    month: Number(match[2]),
    day: Number(match[3]),
    hour: Number(match[4]),
    minute: Number(match[5]),
    second: Number(match[6] || 0),
    millisecond: Number(String(match[7] || "0").padEnd(3, "0")),
    hasSecond: match[6] !== undefined,
    hasMillisecond: match[7] !== undefined,
  };
  const date = new Date(datetimeLocalPartsToUtcMillis(parts));
  return date.getUTCFullYear() === parts.year
    && date.getUTCMonth() + 1 === parts.month
    && date.getUTCDate() === parts.day
    && date.getUTCHours() === parts.hour
    && date.getUTCMinutes() === parts.minute
    && date.getUTCSeconds() === parts.second
    && date.getUTCMilliseconds() === parts.millisecond
    ? parts
    : null;
}

function datetimeLocalFormatter(timeZone) {
  const key = String(timeZone || "");
  if (!DATETIME_LOCAL_FORMATTERS.has(key)) {
    DATETIME_LOCAL_FORMATTERS.set(key, new Intl.DateTimeFormat("en-US-u-ca-gregory-nu-latn", {
      timeZone: key,
      year: "numeric",
      month: "2-digit",
      day: "2-digit",
      hour: "2-digit",
      minute: "2-digit",
      second: "2-digit",
      hourCycle: "h23",
    }));
  }
  return DATETIME_LOCAL_FORMATTERS.get(key);
}

function zonedDateTimeParts(value, timeZone) {
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) throw new RangeError("Invalid date");
  const formatted = Object.fromEntries(
    datetimeLocalFormatter(timeZone).formatToParts(date).map((part) => [part.type, part.value]),
  );
  return {
    year: Number(formatted.year),
    month: Number(formatted.month),
    day: Number(formatted.day),
    hour: Number(formatted.hour) === 24 ? 0 : Number(formatted.hour),
    minute: Number(formatted.minute),
    second: Number(formatted.second),
    millisecond: date.getUTCMilliseconds(),
  };
}

function browserDateTimeParts(value) {
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) throw new RangeError("Invalid date");
  return {
    year: date.getFullYear(),
    month: date.getMonth() + 1,
    day: date.getDate(),
    hour: date.getHours(),
    minute: date.getMinutes(),
    second: date.getSeconds(),
    millisecond: date.getMilliseconds(),
  };
}

function datetimeLocalPartsMatch(left, right) {
  return left.year === right.year
    && left.month === right.month
    && left.day === right.day
    && left.hour === right.hour
    && left.minute === right.minute
    && left.second === right.second
    && left.millisecond === right.millisecond;
}

function datetimeLocalPreferredMatch(displayed, requested) {
  return displayed.year === requested.year
    && displayed.month === requested.month
    && displayed.day === requested.day
    && displayed.hour === requested.hour
    && displayed.minute === requested.minute
    && (!requested.hasSecond || displayed.second === requested.second)
    && (!requested.hasMillisecond || displayed.millisecond === requested.millisecond);
}

function browserLocalMillis(parts, preferredMillis = Number.NaN) {
  if (Number.isFinite(preferredMillis)
      && datetimeLocalPreferredMatch(browserDateTimeParts(preferredMillis), parts)) {
    return preferredMillis;
  }
  const date = new Date(0);
  date.setFullYear(parts.year, parts.month - 1, parts.day);
  date.setHours(parts.hour, parts.minute, parts.second, parts.millisecond);
  return datetimeLocalPartsMatch(browserDateTimeParts(date), parts)
    ? date.getTime()
    : Number.NaN;
}

function datetimeLocalToMillis(value, timeZone, preferredMillis = Number.NaN) {
  const raw = String(value || "").trim();
  const parts = parseDatetimeLocal(raw);

  if (!parts) {
    // Backend timestamps already identify an absolute instant. Do not
    // reinterpret them in either the browser or Home Assistant timezone.
    if (!ABSOLUTE_DATETIME_PATTERN.test(raw)) {
      return Number.NaN;
    }

    const absoluteMillis = Date.parse(raw);
    return Number.isFinite(absoluteMillis)
      ? absoluteMillis
      : Number.NaN;
  }
  const preferred = preferredMillis === null || preferredMillis === undefined || preferredMillis === ""
    ? Number.NaN
    : Number(preferredMillis);
  try {
    // datetime-local has no UTC offset. Preserve an original instant when its
    // visible fields still match; otherwise choose the earlier DST-fold match.
    if (Number.isFinite(preferred)
        && datetimeLocalPreferredMatch(zonedDateTimeParts(preferred, timeZone), parts)) {
      return preferred;
    }
    const wallTime = datetimeLocalPartsToUtcMillis(parts);
    const offsets = new Set();
    for (const hours of [-48, -36, -24, -12, 0, 12, 24, 36, 48]) {
      const sample = wallTime + hours * 60 * 60 * 1000;
      const sampleParts = zonedDateTimeParts(sample, timeZone);
      offsets.add(datetimeLocalPartsToUtcMillis(sampleParts) - sample);
    }
    const candidates = [...offsets]
      .map((offset) => wallTime - offset)
      .filter((candidate) => datetimeLocalPartsMatch(zonedDateTimeParts(candidate, timeZone), parts))
      .sort((left, right) => left - right);
    return candidates[0] ?? Number.NaN;
  } catch (_error) {
    // Preserve the previous browser-local behavior when Home Assistant does
    // not provide a usable IANA time zone, while still rejecting invalid gaps.
    return browserLocalMillis(parts, preferred);
  }
}

function datetimeLocalFromMillis(value, timeZone) {
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return "";
  const pad = (number) => String(number).padStart(2, "0");
  try {
    const parts = zonedDateTimeParts(date, timeZone);
    return `${String(parts.year).padStart(4, "0")}-${pad(parts.month)}-${pad(parts.day)}T${pad(parts.hour)}:${pad(parts.minute)}`;
  } catch (_error) {
    return `${String(date.getFullYear()).padStart(4, "0")}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}T${pad(date.getHours())}:${pad(date.getMinutes())}`;
  }
}
function installRouteChangeDispatcher() {
  if (window[ROUTE_CHANGE_INSTALL_KEY]) {
    return;
  }
  window[ROUTE_CHANGE_INSTALL_KEY] = true;

  const dispatchRouteChange = () => {
    window.dispatchEvent(new Event(ROUTE_CHANGE_EVENT));
  };
  const originalPushState = history.pushState;
  const originalReplaceState = history.replaceState;

  history.pushState = function pushState(...args) {
    const result = originalPushState.apply(this, args);
    dispatchRouteChange();
    return result;
  };
  history.replaceState = function replaceState(...args) {
    const result = originalReplaceState.apply(this, args);
    dispatchRouteChange();
    return result;
  };
  window.addEventListener("popstate", dispatchRouteChange);
}

class CircuitSetupEnergyAnalyzerPanel extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({ mode: "open" });
    this._hass = null;
    this._panelEnglishText = null;
    this._panelTranslationLanguage = null;
    this._panelTranslationGeneration = 0;
    this._panelTranslationLocalize = null;
    this._panelTranslationRenderControl = null;
    this._payload = null;
    this._historySeries = [];
    this._nilmWorkspace = null;
    this._nilmAmbiguityAuditExpanded = false;
    this._nilmAmbiguityAuditLoading = false;
    this._nilmAmbiguityAuditError = "";
    this._nilmAmbiguityAuditItems = [];
    this._nilmAmbiguityAuditFetchedPath = "";
    this._nilmAmbiguityAuditNextCursor = null;
    this._nilmAmbiguityAuditTruncated = false;
    this._nilmAmbiguityAuditExpandedGroups = new Set();
    this._nilmAmbiguityAuditGroupResults = new Map();
    this._nilmAmbiguityAuditGroupSummaries = new Map();
    this._nilmAmbiguityAuditGroupSummariesLoading = false;
    this._nilmAmbiguityAuditGroupSummariesError = "";
    this._nilmAmbiguityAuditGroupSummariesNextCursor = null;
    this._nilmAmbiguityAuditGroupSummariesFetched = false;
    this._nilmAmbiguityAuditRequestToken = 0;
    this._nilmFocusedAmbiguitySession = null;
    this._applianceDetail = null;
    this._applianceInsights = null;
    this._applianceInsightsFilters = {
      running: false,
      needs_attention: false,
      nilm_estimated: false,
      learning: false,
      data_problem: false,
    };
    this._applianceInsightsSort = "default";
    this._applianceDetailHistorySeries = [];
    this._applianceDetailChartSeries = [];
    this._applianceDetailHistoryParsed = false;
    this._applianceDetailHistoryHours = 0;
    this._applianceDetailHistoryCurrentEnd = Number.NaN;
    this._applianceDetailDailyPeriodDays = 30;
    this._applianceDetailHistoryBounds = null;
    this._applianceDetailHistoryWindow = null;
    this._sumpDriverAnalysis = null;
    this._sumpDriverHistoryLoading = false;
    this._sumpDriverHistoryError = "";
    this._sumpDriverHiddenLayers = new Set();
    this._setupHealth = null;
    this._nilmWorkspaceHistorySeries = [];
    this._loading = true;
    this._historyLoading = false;
    this._nilmWorkspaceLoading = false;
    this._nilmWorkspaceHistoryLoading = false;
    this._applianceDetailLoading = false;
    this._applianceInsightsLoading = false;
    this._applianceDetailHistoryLoading = false;
    this._setupHealthLoading = false;
    this._error = "";
    this._historyError = "";
    this._nilmWorkspaceError = "";
    this._nilmWorkspaceHistoryError = "";
    this._nilmWorkspaceHistoryFailedRequest = null;
    this._applianceDetailError = "";
    this._applianceInsightsError = "";
    this._applianceDetailHistoryError = "";
    this._setupHealthError = "";
    this._busyAction = "";
    this._lastActionMessage = "";
    this._alertDecision = "";
    this._inlineFeedback = { scope: "", kind: "", message: "" };
    this._pendingConfirmationAction = "";
    this._pendingNilmWorkspaceAction = null;
    this._loadedRouteKey = "";
    this._evidenceRequestId = 0;
    this._nilmWorkspaceMutationId = 0;
    this._nilmWorkspaceRefreshCycle = null;
    this._nilmFocusedHistoryToken = 0;
    this._listeningForRouteChanges = false;
    this._nilmLabelDrafts = new Map();
    this._nilmDecisionDrafts = new Map();
    this._nilmSessionLabelDrafts = new Map();
    this._nilmSessionAssignmentDrafts = new Map();
    this._nilmAssignmentDrafts = new Map();
    this._nilmReferenceDrafts = new Map();
    this._nilmFocusedSignature = "";
    this._nilmFocusedOccurrenceIndex = -1;
    this._nilmActiveLane = "needs_review";
    this._nilmSecondaryDetailsOpen = false;
    this._nilmSelectedReviewKey = "";
    this._nilmGraphWindow = null;
    this._nilmFocusedInterval = null;
    this._nilmIntervalGraphSnapshot = null;
    this._nilmIntervalEditorOpen = false;
    this._nilmLabelIntervalDraft = this._emptyNilmLabelIntervalDraft();
    this._nilmActiveIntervalIndex = 0;
    this._nilmIntervalFailedAction = "";
    this._nilmIntervalFailedIndex = -1;
    this._nilmIntervalRefreshSuccessMessage = "";
    this._refreshVisibleInsights = () => {
      if (!document.hidden && new URL(this._routeKey(), window.location.origin).searchParams.get("needs_attention") === "1") {
        this._loadEvidenceIfRouteChanged({ force: true });
      }
    };
    this._handleRouteChange = () => this._loadEvidenceIfRouteChanged();
  }

  set hass(hass) {
    this._hass = hass;
    this._requestPanelTranslations(hass);
    if (this.isConnected) {
      this._loadEvidenceIfRouteChanged();
      if (this._findingSensorAvailability !== undefined
          && this._findingSensorAvailability !== this._findingSensorsKey()) this._render();
    }
  }

  set panel(panel) {
    this._panel = panel;
    const text = panel && panel.config && panel.config.text;
    if (this._panelEnglishText === null && text && typeof text === "object" && !Array.isArray(text)) {
      try {
        const snapshot = JSON.parse(JSON.stringify(text));
        if (snapshot && typeof snapshot === "object" && !Array.isArray(snapshot)) {
          this._panelEnglishText = snapshot;
        }
      } catch (_error) {
        // Keep source discovery as the fallback if the bundled text is not JSON-safe.
      }
    }
  }

  connectedCallback() {
    installRouteChangeDispatcher();
    this._restoreStoredActionMessage();
    this._addRouteListeners();
    const recoveredHass = this._upgradeProperty("hass");
    this._upgradeProperty("panel");
    this._requestPanelTranslations(this._hass);
    if (!recoveredHass && this._hass && this._hass.callApi) {
      this._loadEvidenceIfRouteChanged({ force: true });
    }
  }

  _upgradeProperty(name) {
    if (!Object.prototype.hasOwnProperty.call(this, name)) {
      return false;
    }
    const value = this[name];
    delete this[name];
    this[name] = value;
    return true;
  }

  disconnectedCallback() {
    this._chartResizeObserver?.disconnect();
    this._cancelAlertDecision();
    this._evidenceRequestId++;
    this._panelTranslationGeneration += 1;
    this._panelTranslationLanguage = null;
    this._panelTranslationLocalize = null;
    this._panelTranslationRenderControl = null;
    this._removeRouteListeners();
  }

  _requestPanelTranslations(hass) {
    const language = hass && (hass.language ?? (hass.locale && hass.locale.language));
    const languageKey = language ? String(language) : "";
    if (languageKey === this._panelTranslationLanguage) {
      return;
    }
    const generation = ++this._panelTranslationGeneration;
    this._panelTranslationLanguage = languageKey;
    this._panelTranslationLocalize = null;
    if (!languageKey || !hass || typeof hass.loadBackendTranslation !== "function") {
      return;
    }
    let request;
    try {
      request = hass.loadBackendTranslation(PANEL_TRANSLATION_CATEGORY, PANEL_TRANSLATION_DOMAIN);
    } catch (_error) {
      return;
    }
    Promise.resolve(request).then((localize) => {
      if (
        generation !== this._panelTranslationGeneration
        || languageKey !== this._panelTranslationLanguage
        || typeof localize !== "function"
      ) {
        return;
      }
      this._panelTranslationLocalize = localize;
      if (this.isConnected) {
        this._renderAfterPanelTranslation();
      }
    }).catch(() => {});
  }

  _renderAfterPanelTranslation() {
    const active = this.shadowRoot && this.shadowRoot.activeElement;
    if (!active || typeof active.matches !== "function" || !active.matches("input, select, textarea")) {
      this._render();
      return;
    }
    if (typeof this._resumeAfterControlBlur === "function") {
      this._deferredHassRender = true;
      this._resumeAfterControlBlur(active);
      return;
    }
    if (this._panelTranslationRenderControl === active || typeof active.addEventListener !== "function") {
      return;
    }
    this._panelTranslationRenderControl = active;
    active.addEventListener("blur", () => {
      if (this._panelTranslationRenderControl === active) {
        this._panelTranslationRenderControl = null;
      }
      Promise.resolve().then(() => {
        const current = this.shadowRoot && this.shadowRoot.activeElement;
        if (current && typeof current.matches === "function" && current.matches("input, select, textarea")) {
          this._renderAfterPanelTranslation();
          return;
        }
        this._render();
      });
    }, { once: true });
  }

  _addRouteListeners() {
    if (this._listeningForRouteChanges) {
      return;
    }
    window.addEventListener(ROUTE_CHANGE_EVENT, this._handleRouteChange);
    window.addEventListener("location-changed", this._handleRouteChange);
    document.addEventListener("visibilitychange", this._refreshVisibleInsights);
    this._listeningForRouteChanges = true;
  }

  _removeRouteListeners() {
    if (!this._listeningForRouteChanges) {
      return;
    }
    document.removeEventListener("visibilitychange", this._refreshVisibleInsights);
    window.removeEventListener(ROUTE_CHANGE_EVENT, this._handleRouteChange);
    window.removeEventListener("location-changed", this._handleRouteChange);
    this._listeningForRouteChanges = false;
  }

  _loadEvidenceIfRouteChanged(options = {}) {
    const routeKey = this._routeKey();
    if (!options.force && routeKey === this._loadedRouteKey) {
      return;
    }
    if (this._loadedRouteKey && routeKey !== this._loadedRouteKey) {
      this._lastActionMessage = "";
      this._alertDecision = "";
      this._inlineFeedback = { scope: "", kind: "", message: "" };
    }
    this._loadEvidence({ routeKey });
  }

  async _loadEvidence(options = {}) {
    this._cancelAlertDecision();
    const routeKey = options.routeKey || this._routeKey();
    const routeChanged = options.routeChanged
      ?? Boolean(this._loadedRouteKey && routeKey !== this._loadedRouteKey);
    const requestId = this._evidenceRequestId + 1;
    this._evidenceRequestId = requestId;
    this._invalidateNilmFocusedHistoryRequests();
    if (routeChanged) {
      this._pendingConfirmationAction = "";
      this._pendingNilmWorkspaceAction = null;
      this._busyAction = "";
      this._historyLoading = false;
      this._nilmActiveLane = "needs_review";
      this._nilmSecondaryDetailsOpen = false;
      this._nilmSelectedReviewKey = "";
      this._nilmFocusedInterval = null;
      this._nilmFocusedAmbiguitySession = null;
      this._nilmIntervalGraphSnapshot = null;
    }
    this._findingSensorAvailability = undefined;
    this._loadedRouteKey = routeKey;
    this._loading = true;
    this._payload = null;
    this._error = "";
    this._historyError = "";
    this._historySeries = [];
    this._nilmWorkspaceHistoryLoading = false;
    this._nilmWorkspace = null;
    this._resetNilmAmbiguityAudit();
    this._applianceDetail = null;
    this._applianceDetailHistorySeries = [];
    this._applianceDetailHistoryHours = 0;
    this._applianceDetailHistoryCurrentEnd = Number.NaN;
    this._applianceDetailDailyPeriodDays = 30;
    this._applianceDetailHistoryBounds = null;
    this._applianceDetailHistoryWindow = null;
    this._sumpDriverAnalysis = null;
    this._sumpDriverHistoryLoading = false;
    this._sumpDriverHistoryError = "";
    this._sumpDriverHiddenLayers.clear();
    this._setupHealth = null;
    this._nilmWorkspaceError = "";
    this._nilmWorkspaceHistoryError = "";
    this._nilmWorkspaceHistoryFailedRequest = null;
    this._applianceDetailError = "";
    this._applianceDetailHistoryError = "";
    this._applianceDetailHistoryLoading = false;
    this._setupHealthError = "";
    this._setupHealthLoading = false;
    this._nilmWorkspaceHistorySeries = [];
    this._nilmLabelDrafts.clear();
    this._nilmDecisionDrafts.clear();
    this._nilmSessionLabelDrafts.clear();
    this._nilmSessionAssignmentDrafts.clear();
    this._nilmAssignmentDrafts.clear();
    this._nilmReferenceDrafts.clear();
    this._nilmFocusedSignature = "";
    this._nilmFocusedOccurrenceIndex = -1;
    this._nilmFocusedAmbiguitySession = null;
    this._nilmGraphWindow = null;
    this._nilmFocusedInterval = null;
    this._nilmIntervalGraphSnapshot = null;
    this._nilmIntervalEditorOpen = false;
    this._nilmLabelIntervalDraft = this._emptyNilmLabelIntervalDraft();
    this._nilmActiveIntervalIndex = 0;
    this._nilmIntervalFailedAction = "";
    this._nilmIntervalFailedIndex = -1;
    this._nilmIntervalRefreshSuccessMessage = "";
    this._render();

    const routeUrl = new URL(routeKey, window.location.origin);
    const params = routeUrl.searchParams;
    if (params.get("appliance_insights") === "1" && params.get("needs_attention") === "1") {
      this._loading = false;
      await this._loadApplianceInsights(requestId, routeKey);
      return;
    }
    if (this._preferencePage()) {
      await this._loadPreferences(requestId, routeKey);
      return;
    }
    const query = params.toString();
    const apiPath = `${EVIDENCE_CALL_API_PATH}${query ? `?${query}` : ""}`;
    const fetchPath = `${EVIDENCE_API_PATH}${query ? `?${query}` : ""}`;

    try {
      const payload = await this._requestJson(apiPath, fetchPath);
      if (!this._isCurrentRequest(requestId, routeKey)) {
        return;
      }
      this._payload = payload;
      this._loading = false;
      this._render();
      if (this._routeRequestsApplianceDetail(routeKey)) {
        await this._loadApplianceDetail(requestId, routeKey);
        if (this._applianceDetail?.status === "choose_meter") return;
      }
      if (payload.status === "choose_meter") return;
      if (this._routeRequestsApplianceInsights(routeKey)) {
        await this._loadApplianceInsights(requestId, routeKey);
      }
      if (this._routeRequestsSetupHealth(routeKey)) {
        await this._loadSetupHealth(requestId, routeKey);
      }
      const historySource = this._evidenceHistorySource();
      if (historySource) {
        await this._loadHistory(historySource, requestId, routeKey);
      }
      if (this._routeRequestsNilmWorkspace(routeKey)) {
        await this._loadNilmWorkspace(requestId, routeKey);
      }
    } catch (error) {
      if (!this._isCurrentRequest(requestId, routeKey)) {
        return;
      }
      this._payload = null;
      this._error = this._panelTextFormat("errors.load_alert_evidence", { path: fetchPath, message: error.message });
      this._loading = false;
      this._render();
    }
  }

  _preferencePage() {
    const params = new URL(this._routeKey(), window.location.origin).searchParams;
    if (params.get("analyzer_settings") === "1") return "settings";
    if (params.get("automations") === "1") return "automations";
    return params.get("saved_feedback") === "1" ? "feedback" : "";
  }

  _preferencePath(page, meter) {
    const params = new URLSearchParams({ [page]: "1" });
    const current = new URL(this._routeKey(), window.location.origin);
    const entry = meter || current.searchParams.get("entry_id") || this._payload?.entry_id || this._payload?.actions?.acknowledge?.data?.entry_id;
    if (entry) params.set("entry_id", entry);
    if (["analyzer_settings", "automations"].includes(page) && !meter && current.searchParams.get("circuit_id")) {
      params.set("circuit_id", current.searchParams.get("circuit_id"));
    }
    return `${current.pathname}?${params}`;
  }

  _preferencesApi(entry) {
    const params = new URLSearchParams({ view: this._preferencePage() });
    if (entry) params.set("entry_id", entry);
    return `circuitsetup_energy_analyzer/preferences?${params}`;
  }

  async _loadPreferences(requestId, routeKey) {
    const entry = new URL(routeKey, window.location.origin).searchParams.get("entry_id");
    const path = this._preferencesApi(entry);
    try {
      const data = await this._requestJson(path, `/api/${path}`);
      if (!this._isCurrentRequest(requestId, routeKey)) return;
      this._payload = data;
      if (this._preferencePage() === "automations") {
        this._automation = null;
        const circuit = new URL(routeKey, window.location.origin).searchParams.get("circuit_id");
        const choice = data.circuits?.find(item => item.circuit_id === circuit) || data.circuits?.[0];
        if (choice) await this._selectAutomation(choice, choice.kind);
      }
    } catch (error) {
      if (this._isCurrentRequest(requestId, routeKey)) this._error = error.message;
    } finally {
      if (this._isCurrentRequest(requestId, routeKey)) {
        this._loading = false;
        this._render();
      }
    }
  }

  async _savePreference(entry, data, button) {
    if (this._busyAction) return;
    const context = this._actionContext();
    const path = this._preferencesApi(entry);
    this._busyAction = "preferences";
    button.disabled = true;
    try {
      const result = await this._postJson(path, `/api/${path}`, data);
      if (!context.isCurrent()) return;
      if (result.status !== "ok") throw new Error(result.status);
      this._busyAction = "";
      await this._loadEvidence({ routeKey: context.routeKey });
    } catch {
      if (!context.isCurrent()) return;
      this._busyAction = "";
      this._error = this._panelText("feedback.save_failed");
      this._render();
    }
  }

  _renderSettings() {
    const data = this._payload;
    if (!data) return "";
    const e = value => this._escape(String(value ?? ""));
    const t = key => e(this._panelText(`settings.${key}`));
    const hint = (key, value) => e(this._panelTextFormat(`settings.${key}_hint`, {value}));
    if (!data.meters?.length) return `<p class="panel">${t("empty")}</p>`;
    const current = new URL(this._routeKey(), window.location.origin);
    const circuit = data.circuits.find(row => row.circuit_id === current.searchParams.get("circuit_id")) || data.circuits[0];
    const picker = (name, rows, key, selected) => `<label>${t(name)}
      <select data-setting-picker="${key}">${rows.map(row => `<option value="${e(row[key])}" ${row[key] === selected ? "selected" : ""}>${e(row.name)}${rows.some(other => other !== row && other.name === row.name) ? ` · ${e(row[key])}` : ""}</option>`).join("")}</select>
    </label>`;
    const select = (key, value, options) => `<label>${t(key)}<select name="${key}">${options.map(option =>
      `<option value="${option}" ${option === value ? "selected" : ""}>${t(option)}</option>`).join("")}</select></label>`;
    const check = (key, checked) => `<label class="setting-check"><input type="checkbox" name="${e(key)}" ${checked ? "checked" : ""}>${t(key)}</label>`;
    const form = (action, fields) => `<form data-setting="${action}">
      <fieldset><legend>${t(action)}</legend>${fields}
        <div class="actions">
          <button type="submit">${t("save")}</button>
          <button type="reset" class="secondary">${t("cancel")}</button>
        </div>
      </fieldset>
      <p role="status"></p>
      <button type="button" data-reload-settings hidden>${t("reload")}</button>
    </form>`;
    const configure = `<a href="/config/integrations/integration/circuitsetup_energy_analyzer">${t("configure")}</a>`;
    const group = (key, body) => `<section class="panel" data-settings-group><h2>${t(key)}</h2>${body}</section>`;
    const notification = circuit?.notifications;
    const digest = data.digest;
    const running = data.running_version;
    const installed = data.installed_version;
    const versions = `<div data-analyzer-versions>
      <p>${t("running_version")} <strong>${running ? e(running) : t("version_unavailable")}</strong></p>
      <p>${t("installed_version")} <strong>${installed ? e(installed) : t("version_unavailable")}</strong></p>
      ${running && installed && running !== installed ? `<p role="status">${t("restart_needed")}</p>` : ""}
    </div>`;
    return `<div class="settings-page">
      <section class="panel setting-pickers">
        ${picker("meter", data.meters, "entry_id", data.entry_id)}
        ${circuit ? picker("circuit", data.circuits, "circuit_id", circuit.circuit_id) : `<p>${t("no_circuit")}</p>`}
        <label>${t("search")}<input type="search" data-settings-search></label>
      </section>
      <p data-no-matches role="status" hidden>${t("no_matches")}</p>
      ${group("sources", `<p>${t("sources_hint")}</p>${configure}`)}
      ${group("alerts", `${circuit ? form("sensitivity", `<p>${hint("sensitivity", this._panelText(`settings.${circuit.default_sensitivity}`))}</p>
        ${select("sensitivity", circuit.sensitivity, ["quiet","balanced","sensitive"])}`) +
        form("notifications", `${select("delivery_mode", notification.delivery_mode, ["immediate","daily_summary","weekly_digest","disabled"])}
          <div class="setting-checks">${Object.entries(notification).filter(([,v]) => typeof v === "boolean").map(([key,v]) => check(key,v)).join("")}</div>`) : ""}
        ${form("digest", `${check("enabled", digest.enabled)}
          ${select("delivery_mode", digest.delivery, ["panel_only","persistent_notification","mobile_notification"])}
          <label>${t("notify_service")}<input type="text" name="notify_service" value="${e(digest.notify_service)}" placeholder="notify.mobile_app_phone"></label>`)}
        <a href="${e(this._preferencePath("saved_feedback"))}">${e(this._panelText("feedback.title"))}</a>`)}
      ${group("energy", `<p>${t("goal_hint")}</p>${circuit ? form("goal", `<label>${t("goal")}<input name="goal" type="number" min="0" max="100000" step="any" required value="${e(circuit.daily_goal_kwh)}"></label>`) : ""}${configure}`)}
      ${group("learning", `<p>${hint("learning", data.retention)}</p>${configure}`)}
      ${group("dashboard", `<p>${hint("dashboard", data.layout)}</p>${configure}`)}
      ${group("loads", `<p>${t("loads_hint")}</p><a href="${e(this._preferencePath("nilm_workspace"))}">${t("review")}</a>`)}
      ${group("advanced", `${versions}<p>${t("health_hint")}</p><a href="${e(this._preferencePath("setup_health"))}">${t("health")}</a>`)}
    </div>`;
  }

  _bindSettings() {
    const root = this.shadowRoot.querySelector(".settings-page");
    if (!root) return;
    const pickers = root.querySelectorAll("[data-setting-picker]");
    const search = root.querySelector("[data-settings-search]");
    const forms = root.querySelectorAll("form");
    for (const picker of pickers) {
      picker.addEventListener("change", () => {
        const meter = picker.dataset.settingPicker === "entry_id";
        const path = this._preferencePath("analyzer_settings", meter ? picker.value : this._payload.entry_id);
        const url = new URL(path, window.location.origin);
        if (!meter) url.searchParams.set("circuit_id", picker.value);
        this._navigate(url.pathname + url.search);
      });
    }
    search.addEventListener("input", () => {
      const query = search.value.trim().toLocaleLowerCase();
      let count = 0;
      for (const group of root.querySelectorAll("[data-settings-group]")) {
        group.hidden = !group.textContent.toLocaleLowerCase().includes(query);
        if (!group.hidden) count++;
      }
      root.querySelector("[data-no-matches]").hidden = count > 0;
    });
    const lock = active => {
      for (const field of [...pickers, search]) field.disabled = Boolean(active);
      for (const form of forms) form.querySelector("fieldset").disabled = Boolean(active && form !== active);
    };
    for (const form of forms) {
      const message = form.querySelector('[role="status"]');
      const reload = form.querySelector("[data-reload-settings]");
      reload.addEventListener("click", () => this._loadEvidence());
      form.addEventListener("input", () => {
        lock(form);
        message.textContent = this._panelText("settings.editing");
      });
      form.addEventListener("reset", () => {
        message.textContent = "";
        lock(null);
      });
      form.addEventListener("submit", async event => {
        event.preventDefault();
        if (this._busyAction) return;
        const snapshot = this._payload;
        const action = form.dataset.setting;
        const fields = form.elements;
        const value = action === "goal" ? fields.goal.valueAsNumber
          : action === "sensitivity" ? fields.sensitivity.value
          : action === "digest" ? {enabled: fields.enabled.checked, delivery: fields.delivery_mode.value, notify_service: fields.notify_service.value}
          : Object.fromEntries([...form.querySelectorAll("input,select")].map(field => [field.name, field.type === "checkbox" ? field.checked : field.value]));
        const circuit_id = root.querySelector('[data-setting-picker="circuit_id"]')?.value;
        const context = this._actionContext();
        const path = this._preferencesApi(snapshot.entry_id);
        this._busyAction = "preferences";
        lock(form);
        form.querySelector("fieldset").disabled = true;
        try {
          const result = await this._postJson(path, `/api/${path}`, {revision:snapshot.revision, action, value, circuit_id});
          if (!context.isCurrent()) return;
          if (result.status !== "ok") throw new Error(result.status);
          this._busyAction = "";
          this._lastActionMessage = this._panelText("settings.saved");
          await this._loadEvidence({routeKey:context.routeKey});
          if (!root.isConnected && context.routeKey === this._routeKey()) {
            const next = this.shadowRoot.querySelector("[data-settings-search]");
            if (next) {
              next.value = search.value;
              next.dispatchEvent(new Event("input"));
              this.shadowRoot.querySelector(`[data-setting="${action}"] button`)?.focus();
            }
          }
        } catch (error) {
          if (!context.isCurrent()) return;
          this._busyAction = "";
          const stale = error?.status_code === 409 || /409|stale/.test(error?.message || "");
          message.textContent = this._panelText(stale ? "settings.stale" : "settings.failed");
          reload.hidden = false;
          form.querySelector("fieldset").disabled = stale;
          if (stale) reload.focus();
        }
      });
    }
  }

  _renderSavedFeedback() {
    if (!this._payload) return "";
    const rows = this._payload.items || [];
    return `<section class="panel">
      ${rows.length ? rows.map((row, i) => `<div class="section-surface">
        <h2>${this._escape(row.name)} · ${this._escape(this._friendlyFeature(row.feature || ""))}</h2>
        <p>${this._escape(row.entry_id)} · ${this._escape(this._panelText(`feedback.${row.status}`) || row.status)} · ${this._escape(this._formatDateTime(row.decided_at))}</p>
        ${row.expires_at ? `<p>${this._escape(this._panelTextFormat("feedback.expires", {date: this._formatDateTime(row.expires_at)}))}</p>` : ""}
        ${row.clearable ? `<button data-clear-feedback="${i}">${this._escape(this._panelText("feedback.clear"))}</button>` : ""}
      </div>`).join("") : this._escape(this._panelText("feedback.empty"))}
    </section>`;
  }

  async _requestJson(apiPath, fetchPath) {
    if (this._hass && this._hass.callApi) {
      return this._hass.callApi("GET", apiPath);
    }
    throw new Error(`Home Assistant API is not ready for ${fetchPath}`);
  }

  async _postJson(apiPath, fetchPath, body) {
    if (this._hass && this._hass.callApi) {
      return this._hass.callApi("POST", apiPath, body);
    }
    throw new Error(`Home Assistant API is not ready for ${fetchPath}`);
  }

  _openOptionsFlow(action) {
    if (action && action.path) {
      this._navigate(action.path);
    }
    return Promise.resolve();
  }

  _openOptionsPath(path) {
    const url = new URL(path, window.location.origin);
    const params = new URLSearchParams(url.hash.replace(/^#/, ""));
    const entryId = params.get("config_entry");
    const optionsStep = params.get("options_step");
    if (entryId && optionsStep) {
      return this._openOptionsFlow({
        entry_id: entryId,
        circuit_id: params.get("circuit_id") || "",
        options_step: optionsStep,
        path,
      });
    }
    this._navigate(path);
    return Promise.resolve();
  }

  _requestActionConfirmation(actionKey) {
    this._pendingConfirmationAction = actionKey;
    this._render();
  }

  _requestNilmWorkspaceActionConfirmation(collectionKey, index, actionKey) {
    const data = this._nilmWorkspace?.[collectionKey]?.[index]?.actions?.[actionKey]?.data;
    if (!data?.entry_id || !data.circuit_id || !data.assignment_id) return;
    this._pendingNilmWorkspaceAction = {
      collectionKey, actionKey, routeKey: this._routeKey(),
      entryId: data.entry_id, circuitId: data.circuit_id, assignmentId: data.assignment_id,
    };
    this._requestActionConfirmation("nilm_delete_permanently");
  }

  _cancelActionConfirmation() {
    this._pendingConfirmationAction = "";
    this._pendingNilmWorkspaceAction = null;
    this._render();
  }

  _confirmPendingAction() {
    const actionKey = this._pendingConfirmationAction;
    const nilmWorkspaceAction = this._pendingNilmWorkspaceAction;
    this._pendingConfirmationAction = "";
    this._pendingNilmWorkspaceAction = null;
    this._render();
    if (nilmWorkspaceAction) {
      const {
        collectionKey, actionKey, routeKey, entryId, circuitId, assignmentId,
      } = nilmWorkspaceAction;
      if (routeKey !== this._routeKey()) return;
      const index = this._nilmWorkspace?.[collectionKey]?.findIndex((item) => {
        const data = item.actions?.[actionKey]?.data;
        return data?.assignment_id === assignmentId && data.circuit_id === circuitId && data.entry_id === entryId;
      });
      if (index >= 0) return this._callNilmWorkspaceItemAction(collectionKey, index, actionKey, { confirmed: true });
      return;
    }
    if (actionKey) {
      return this._callAction(actionKey);
    }
    return Promise.resolve();
  }

  _renderActionConfirmation() {
    const confirmationKeys = {
      relearn_baseline: ["confirmations.relearn_title", "confirmations.relearn_message", "confirmations.confirm_relearn"],
      mark_circuit_mixed: ["confirmations.mixed_title", "confirmations.mixed_message", "confirmations.confirm_mixed"],
      nilm_delete_permanently: ["confirmations.nilm_delete_assignment_title", "confirmations.nilm_delete_assignment_message", "confirmations.nilm_confirm_delete_assignment"],
    };
    const keys = confirmationKeys[this._pendingConfirmationAction];
    if (!keys) {
      return "";
    }
    const primaryButtonAttributes = this._pendingConfirmationAction === "nilm_delete_permanently"
      ? 'variant="danger" appearance="filled"'
      : 'variant="brand" appearance="filled"';
    return `
      <ha-dialog id="action_confirmation_dialog" open heading="${this._escape(this._panelText(keys[0]))}">
        <p>${this._escape(this._panelText(keys[1]))}</p>
        <ha-dialog-footer>
          <ha-button slot="secondaryAction" id="cancel_action_confirmation" appearance="plain">
            ${this._escape(this._panelText("confirmations.cancel"))}
          </ha-button>
          <ha-button slot="primaryAction" id="confirm_action" ${primaryButtonAttributes}>
            ${this._escape(this._panelText(keys[2]))}
          </ha-button>
        </ha-dialog-footer>
      </ha-dialog>
    `;
  }

  async _callAction(actionKey, options = {}) {
    const payloadActions = this._payload && this._payload.actions;
    const fallbackAlert = this._payload && this._payload.alert;
    const action = (payloadActions && payloadActions[actionKey]) || {
      service: ACTION_SERVICE_NAMES[actionKey],
      data: { alert_id: fallbackAlert && fallbackAlert.alert_id },
    };
    if (!this._guardActionCall(action, actionKey, options.feedbackScope)) {
      return;
    }
    if (action.entry_id && action.options_step) {
      await this._openOptionsFlow(action);
      return;
    }
    if (action.path) {
      this._navigate(action.path);
      return;
    }
    const actionContext = this._actionContext();
    this._busyAction = actionKey;
    if (options.feedbackScope && this._inlineFeedback.scope === options.feedbackScope) {
      this._inlineFeedback = { scope: "", kind: "", message: "" };
    }
    this._render();
    try {
      if (action.domain) {
        await this._hass.callService(action.domain, action.service, action.data || {});
      } else {
        await this._hass.callService("circuitsetup_energy_analyzer", action.service, action.data || {});
      }
      this._notifyAttentionChanged();
      if (!actionContext.isCurrent()) {
        return;
      }
      const message = this._alertActionMessage(actionKey);
      this._busyAction = "";
      const routeKey = this._actionRefreshRouteKey(actionKey);
      const routeChanged = routeKey !== this._routeKey();
      if (routeChanged) {
        // Prevent the route dispatcher from starting a duplicate refresh.
        this._loadedRouteKey = routeKey;
        history.replaceState(history.state, "", routeKey);
      }
      const refresh = this._loadEvidence({ routeKey, routeChanged });
      const refreshRequestId = this._evidenceRequestId;
      await refresh;
      if (!this._isCurrentRequest(refreshRequestId, routeKey)) {
        return;
      }
      if (options.feedbackScope) {
        this._alertDecision = "";
        this._setInlineFeedback(options.feedbackScope, "success", message);
      } else {
        this._lastActionMessage = message;
        this._render();
        this._scrollToTop();
      }
    } catch (error) {
      if (!actionContext.isCurrent()) {
        return;
      }
      const message = this._panelTextFormat("errors.run_service", { service: action.service, message: error.message });
      this._busyAction = "";
      if (options.feedbackScope) {
        this._setInlineFeedback(options.feedbackScope, "error", message);
      } else {
        this._error = message;
        this._renderAndScrollToTop();
      }
    }
  }

  _notifyAttentionChanged() {
    window.dispatchEvent(new CustomEvent("circuitsetup-attention-changed", {
      detail: { connection: this._hass?.connection || this._hass?.callApi },
    }));
  }

  _setInlineFeedback(scope, kind, message) {
    this._inlineFeedback = { scope, kind, message };
    this._render();
    requestAnimationFrame(() => {
      const target = this.shadowRoot.querySelector(`[data-inline-feedback="${scope}"]`);
      if (target && typeof target.focus === "function") {
        target.focus({ preventScroll: true });
      }
    });
  }

  _renderInlineFeedback(scope) {
    const feedback = this._inlineFeedback;
    if (!feedback || feedback.scope !== scope || !feedback.message) {
      return "";
    }
    return `<p class="inline-feedback ${this._escape(feedback.kind)}" data-inline-feedback="${this._escape(scope)}" tabindex="-1" role="status" aria-live="polite">${this._escape(feedback.message)}</p>`;
  }

  _navigate(path) {
    if (!path) {
      return;
    }
    if (String(path).startsWith("/config/")) {
      window.location.assign(path);
      return;
    }
    history.pushState(null, "", path);
    window.dispatchEvent(
      new CustomEvent("location-changed", {
        detail: { replace: false },
        bubbles: true,
        composed: true,
      })
    );
    this._scrollToTop();
  }

  _guardActionCall(action, label, feedbackScope = "") {
    const reject = (message) => {
      if (feedbackScope) {
        this._setInlineFeedback(feedbackScope, "error", message);
      } else {
        this._error = message;
        this._renderAndScrollToTop();
      }
      return false;
    };
    if (!action) {
      return reject(this._panelTextFormat("errors.action_unavailable", { label }));
    }
    if (action.enabled === false) {
      return reject(action.unavailable_label || this._panelTextFormat("errors.action_unavailable_reason", { reason: action.unavailable_reason || label }));
    }
    if (action.path) {
      return true;
    }
    if (!action.service) {
      return reject(this._panelTextFormat("errors.action_service_missing", { label }));
    }
    if (!this._hass || !this._hass.callService) {
      return reject(this._panelText("errors.service_calls_unavailable"));
    }
    return true;
  }

  _renderAndScrollToTop() {
    this._render();
    this._scrollToTop();
  }

  _storeActionMessageForReload(message) {
    try {
      sessionStorage.setItem(LAST_ACTION_MESSAGE_STORAGE_KEY, message);
    } catch (_error) {
      // Storage can be unavailable in hardened browser sessions.
    }
  }

  _restoreStoredActionMessage() {
    try {
      const message = sessionStorage.getItem(LAST_ACTION_MESSAGE_STORAGE_KEY);
      if (message) {
        this._lastActionMessage = message;
        sessionStorage.removeItem(LAST_ACTION_MESSAGE_STORAGE_KEY);
      }
    } catch (_error) {
      // Storage can be unavailable in hardened browser sessions.
    }
  }

  _scrollToTop() {
    requestAnimationFrame(() => {
      this.scrollIntoView({ block: "start" });
      if (typeof window.scrollTo === "function") {
        window.scrollTo({ top: 0, behavior: "smooth" });
      }
    });
  }

  _routeKey() {
    return `${window.location.pathname}${window.location.search}`;
  }

  _routeRequestsSuggestedSettings(routeKey = this._routeKey()) {
    const routeUrl = new URL(routeKey, window.location.origin);
    return routeUrl.searchParams.get(REVIEW_SUGGESTED_SETTINGS_QUERY_PARAM) === "1";
  }

  _actionRefreshRouteKey(actionKey) {
    const routeUrl = new URL(this._routeKey(), window.location.origin);
    const alert = this._payload && this._payload.alert;
    const circuit = this._payload && this._payload.circuit;
    const circuitId = (alert && alert.circuit_id)
      || (circuit && circuit.circuit_id)
      || routeUrl.searchParams.get("circuit_id");
    const feature = (alert && alert.feature)
      || (this._payload && this._payload.requested_feature)
      || routeUrl.searchParams.get("feature");
    routeUrl.searchParams.delete("alert_id");
    const entryId = this._payload?.actions?.[actionKey]?.data?.entry_id;
    if (entryId && !routeUrl.searchParams.has("entry_id")) {
      routeUrl.searchParams.set("entry_id", entryId);
    }
    if (circuitId) {
      routeUrl.searchParams.set("circuit_id", circuitId);
    }
    if (feature) {
      routeUrl.searchParams.set("feature", feature);
    }
    return `${routeUrl.pathname}${routeUrl.search}`;
  }

  _isCurrentRequest(requestId, routeKey) {
    return requestId === this._evidenceRequestId && routeKey === this._routeKey();
  }

  _actionContext() {
    const requestId = this._evidenceRequestId;
    const routeKey = this._routeKey();
    return {
      requestId,
      routeKey,
      isCurrent: () => this._isCurrentRequest(requestId, routeKey),
    };
  }

  _descendingNullableSortNumber(left, right) {
    const leftNumber = Number(left);
    const rightNumber = Number(right);
    const leftValid = left !== null && left !== undefined && Number.isFinite(leftNumber);
    const rightValid = right !== null && right !== undefined && Number.isFinite(rightNumber);
    if (!leftValid) return rightValid ? 1 : 0;
    if (!rightValid) return -1;
    return rightNumber - leftNumber;
  }

  _renderSuggestedSettingsBody() {
    return this._renderRecommendations() || `<section class="panel"><p class="muted">${this._escape(this._panelText("recommendations.no_suggested_settings"))}</p></section>`;
  }

  _evidenceText(path) {
    return this._panelText(`evidence.${path}`);
  }

  _panelText(path) {
    const localized = this._localizedPanelText(path);
    if (localized !== null) {
      return localized;
    }
    return this._panelTextFallback(path);
  }

  _panelTextFallback(path) {
    const parts = path.split(".");
    let value = this._panelTextObject();
    for (const part of parts) {
      if (!value || typeof value !== "object") {
        return "";
      }
      value = value[part];
    }
    return typeof value === "string" ? value : "";
  }

  _panelTextFormat(path, values = {}) {
    const localized = this._localizedPanelText(path, values);
    if (localized !== null) {
      return localized;
    }
    return this._formatPanelText(this._panelTextFallback(path), values);
  }

  _localizedPanelText(path, values) {
    const localize = this._panelTranslationLocalize;
    if (typeof localize !== "function") {
      return null;
    }
    const key = `component.${PANEL_TRANSLATION_DOMAIN}.config_panel.panel.${path}`;
    try {
      const result = values === undefined
        ? localize(key)
        : localize(key, this._panelTextValues(values));
      if (
        typeof result !== "string"
        || !result.trim()
        || result === key
        || result === path
        || result === `panel.${path}`
        || result.includes("[object Object]")
        || /^Translation(?: error| )/i.test(result)
      ) {
        return null;
      }
      return result;
    } catch (_error) {
      return null;
    }
  }

  _panelTextValues(values) {
    const safeValues = {};
    if (!values || typeof values !== "object") {
      return safeValues;
    }
    for (const [key, value] of Object.entries(values)) {
      safeValues[key] = value === null || value === undefined || typeof value === "object" || typeof value === "function"
        ? ""
        : String(value);
    }
    return safeValues;
  }

  _formatPanelText(text, values) {
    const safeValues = this._panelTextValues(values);
    return String(text || "").replace(/\{([^}]+)\}/g, (_match, key) => (
      safeValues[key] === undefined ? "" : String(safeValues[key])
    ));
  }

  _panelTextObject() {
    const sources = this._panelEnglishText !== null
      ? [this._panelEnglishText]
      : [
        this._payload && this._payload.text,
        this._panel && this._panel.config && this._panel.config.text,
        this._dashboardConfig && this._dashboardConfig.text,
      ];
    for (const text of sources) {
      if (!text || typeof text !== "object") {
        continue;
      }
      if (text.evidence || text.common || text.headers) {
        return text;
      }
      if (text.fallbacks || text.actions) {
        return { evidence: text };
      }
    }
    return {};
  }

  _renderSimpleList(items, emptyText) {
    const safeItems = Array.isArray(items) ? items.filter(Boolean) : [];
    if (!safeItems.length) {
      return emptyText ? `<p class="muted">${this._escape(emptyText)}</p>` : "";
    }
    return `<ul>${safeItems.map((item) => `<li>${this._escape(item)}</li>`).join("")}</ul>`;
  }

  _renderSettingImpactPreview(recommendation) {
    const preview = recommendation && recommendation.impact_preview;
    if (!preview || preview.available === false || Number(preview.observations_evaluated || 0) <= 0) {
      return "";
    }
    const stateChanges = preview.current_state_change_count !== null && preview.current_state_change_count !== undefined;
    const currentCount = stateChanges ? preview.current_state_change_count : preview.current_alert_count;
    const candidateCount = stateChanges ? preview.candidate_state_change_count : preview.candidate_alert_count;
    const countLabel = stateChanges
      ? this._panelText("recommendations.preview_state_changes")
      : this._panelText("recommendations.preview_alerts");
    const window = Number(preview.observations_evaluated || 0) > 0
      ? `<p>${this._escape(this._panelTextFormat("recommendations.preview_window", {
        count: preview.observations_evaluated,
        start: this._formatDateTime(new Date(preview.history_start)),
        end: this._formatDateTime(new Date(preview.history_end)),
      }))}</p>`
      : "";
    const examples = [
      preview.examples_removed && preview.examples_removed.length
        ? `<p>${this._escape(this._panelTextFormat("recommendations.preview_removed", { examples: preview.examples_removed.join(", ") }))}</p>`
        : "",
      preview.examples_added && preview.examples_added.length
        ? `<p>${this._escape(this._panelTextFormat("recommendations.preview_added", { examples: preview.examples_added.join(", ") }))}</p>`
        : "",
    ].join("");
    const limitations = Array.isArray(preview.limitations) && preview.limitations.length
      ? `<div class="recommendation-support-row" data-recommendation-support="limitations">
          <strong>${this._escape(this._panelText("recommendations.preview_limitations"))}:</strong>
          <span class="recommendation-support-copy">${this._escape(preview.limitations.join(" "))}</span>
        </div>`
      : "";
    return `<div class="setting-impact-preview">
        <div class="recommendation-support-row" data-recommendation-support="historical-impact">
          <strong>${this._escape(this._panelText("recommendations.preview_history"))}</strong>
          <div class="recommendation-support-copy">
            ${window}
            <p>${this._escape(this._panelTextFormat("recommendations.preview_count", { label: this._panelText("common.current"), count: currentCount, metric: countLabel }))}</p>
            <p>${this._escape(this._panelTextFormat("recommendations.preview_count", { label: this._panelText("common.suggested"), count: candidateCount, metric: countLabel }))}</p>
            ${examples}
          </div>
        </div>
        ${limitations}
    </div>`;
  }

  _overlayEntitySummary(item) {
    const count = (item.entity_ids || []).filter((entityId) => String(entityId || "").trim()).length;
    return count === 1
      ? this._panelTextFormat("nilm_workspace.sensor_count", { count, noun: this._panelText("common.sensor") })
      : this._panelTextFormat("nilm_workspace.sensor_count", { count, noun: this._panelText("common.sensors") });
  }

  _formatAxisTime(value, includeDate = false) {
    const date = new Date(value);
    if (Number.isNaN(date.getTime())) {
      return String(value);
    }
    try {
      return new Intl.DateTimeFormat(undefined, {
        timeZone: this._timeZone(),
        ...(includeDate ? { month: "short", day: "numeric" } : {}),
        hour: "numeric",
        minute: "2-digit",
      }).format(date);
    } catch (_error) {
      return this._formatDateTime(value);
    }
  }

  _listen(selector, handler) {
    const element = this.shadowRoot.querySelector(selector);
    if (element) {
      element.addEventListener("click", handler);
    }
  }

  _statusText(status) {
    if (status === "matched_alert") {
      return this._panelText("status.matched_alert");
    }
    if (status === "latest_for_circuit") {
      return this._panelText("status.latest_for_circuit");
    }
    if (status === "circuit_found_no_evidence") {
      return this._panelText("status.circuit_found_no_evidence");
    }
    return this._panelText("status.not_found");
  }

  _metric(label, value, icon = "") {
    const heading = icon
      ? `<span class="metric-heading"><ha-icon icon="${this._escape(icon)}"></ha-icon>${this._escape(label)}</span>`
      : `<span>${this._escape(label)}</span>`;
    return `<div class="metric">${heading}<strong>${this._escape(this._formatMetricValue(value))}</strong></div>`;
  }

  _finiteMetricValue(value) {
    if (value === null || value === undefined || value === "") {
      return null;
    }
    const number = Number(value);
    return Number.isFinite(number) ? number : null;
  }

  _renderActionGroup(title, description, buttons) {
    const renderedButtons = buttons.filter(Boolean);
    if (!renderedButtons.length) {
      return "";
    }
    return `
      <div class="action-group">
        <h3>${this._escape(title)}</h3>
        <p class="muted">${this._escape(description)}</p>
        <div class="actions">${renderedButtons.join("")}</div>
      </div>
    `;
  }

  _actionButton(actionKey, label, secondary = false, helperText = "") {
    const actions = this._payload && this._payload.actions;
    const action = actions && actions[actionKey];
    if (!action) {
      return "";
    }
    const reason = action.unavailable_label || action.unavailable_reason || "";
    const hintText = reason || helperText;
    const title = reason ? ` title="${this._escape(reason)}"` : "";
    const hint = hintText ? `<span class="action-reason">${this._escape(hintText)}</span>` : "";
    const icon = action.icon ? `<ha-icon icon="${this._escape(action.icon)}"></ha-icon>` : "";
    return `<span class="action-item"><button id="${actionKey}" class="${secondary ? "secondary" : ""}"${title} ${this._actionDisabled(actionKey, action)}>${icon}${this._escape(action.label || label)}</button>${hint}</span>`;
  }

  _changeSummary(alert) {
    if (alert.percent_change !== null && alert.percent_change !== undefined) {
      return this._panelTextFormat("chart.changed_by", { feature: alert.feature_name || this._friendlyFeature(alert.feature), percent: alert.percent_change });
    }
    const metrics = alert.contributing_metrics || {};
    const keys = Object.keys(metrics);
    if (keys.length) {
      return this._panelTextFormat("chart.changed_metrics", { metrics: keys.join(", ") });
    }
    return alert.what_happened || alert.message || this._panelText("chart.change_fallback");
  }

  _disabled(actionKey) {
    return this._busyAction === actionKey ? "disabled" : "";
  }

  _actionDisabled(actionKey, action) {
    return this._busyAction === actionKey || (action && action.enabled === false) ? "disabled" : "";
  }

  _formatPower(value) {
    return value === null || value === undefined ? this._panelText("common.unknown") : `${this._formatNumber(value)} W`;
  }

  _formatKwh(value) {
    return value === null || value === undefined ? this._panelText("common.unknown") : `${this._formatNumber(value)} kWh`;
  }

  _formatCost(value) {
    if (value === null || value === undefined) {
      return this._panelText("common.cost_unavailable") || "Cost unavailable";
    }
    const cost = Number(value);
    if (!Number.isFinite(cost)) {
      return this._panelText("common.unknown");
    }
    return new Intl.NumberFormat(undefined, {
      style: "currency",
      currency: this._currencyCode(),
      minimumFractionDigits: 2,
      maximumFractionDigits: 2,
    }).format(cost);
  }

  _currencyCode() {
    return this._hass && this._hass.config && this._hass.config.currency
      ? String(this._hass.config.currency)
      : "USD";
  }

  _currencySymbol() {
    const part = new Intl.NumberFormat(undefined, {
      style: "currency",
      currency: this._currencyCode(),
      currencyDisplay: "narrowSymbol",
    }).formatToParts(0).find((item) => item.type === "currency");
    return part ? part.value : this._currencyCode();
  }

  _formatDuration(value) {
    if (value === null || value === undefined) {
      return this._panelText("common.unknown");
    }
    const seconds = Number(value);
    if (!Number.isFinite(seconds)) {
      return this._panelText("common.unknown");
    }
    const wholeSeconds = Math.max(0, Math.round(seconds));
    const hours = Math.floor(wholeSeconds / 3600);
    const minutes = Math.floor((wholeSeconds % 3600) / 60);
    const remainingSeconds = wholeSeconds % 60;
    return [
      hours ? `${hours}h` : "",
      minutes ? `${minutes}m` : "",
      remainingSeconds || (!hours && !minutes) ? `${remainingSeconds}s` : "",
    ].filter(Boolean).join(" ");
  }

  _formatConfidence(value) {
    const confidence = Number(value);
    if (!Number.isFinite(confidence)) {
      return this._panelText("common.unknown");
    }
    const normalized = confidence <= 1 ? confidence * 100 : confidence;
    return `${Math.round(normalized)}%`;
  }

  _formatChangePercent(value) {
    const number = Number(value);
    if (value === null || value === undefined || !Number.isFinite(number)) {
      return this._panelText("common.unknown");
    }
    const prefix = number > 0 ? "+" : "";
    return `${prefix}${this._formatNumber(number)}%`;
  }

  _formatComparisonValue(comparison, value) {
    if (value === null || value === undefined) {
      return this._panelText("common.unknown");
    }
    const unit = comparison && comparison.unit ? String(comparison.unit) : "";
    if (unit === "currency") {
      return this._formatCost(value);
    }
    if (unit === "%") {
      return `${this._formatNumber(value)}%`;
    }
    if (unit === "s") {
      return this._formatDuration(value);
    }
    return `${this._formatNumber(value)}${unit ? ` ${unit}` : ""}`;
  }

  _sourceLabel(sourceType) {
    const labels = {
      direct_meter: this._panelText("source_labels.direct_meter"),
      nilm_estimate: this._panelText("source_labels.nilm_estimate"),
      mixed: this._panelText("source_labels.mixed"),
      mains: this._panelText("source_labels.mains"),
      unknown: this._panelText("source_labels.unknown"),
    };
    return labels[sourceType] || this._panelText("common.unknown");
  }

  _formatNumber(value) {
    return Number(value).toLocaleString(undefined, { maximumFractionDigits: 2 });
  }

  _formatMetricValue(value) {
    if (value === null || value === undefined || value === "") {
      return this._panelText("common.unknown");
    }
    if (typeof value === "string" && /^\d{4}-\d{2}-\d{2}T/.test(value)) {
      return this._formatDateTime(value);
    }
    return value;
  }

  _datetimeLocalToMillis(value, preferredMillis = Number.NaN) {
    return datetimeLocalToMillis(value, this._timeZone(), preferredMillis);
  }
  _datetimeLocalToIso(value, preferredMillis = Number.NaN) {
    const millis = this._datetimeLocalToMillis(value, preferredMillis);
    return Number.isFinite(millis) ? new Date(millis).toISOString() : "";
  }

  _datetimeLocalFromMillis(value) {
    return datetimeLocalFromMillis(value, this._timeZone());
  }

  _formatDateTime(value) {
    if (value === null || value === undefined || value === "") {
      return this._panelText("common.unknown");
    }
    const date = value instanceof Date ? value : new Date(value);
    if (Number.isNaN(date.getTime())) {
      return String(value);
    }
    try {
      const parts = Object.fromEntries(
        new Intl.DateTimeFormat(undefined, {
          timeZone: this._timeZone(),
          year: "numeric",
          month: "2-digit",
          day: "2-digit",
          hour: "numeric",
          minute: "2-digit",
          hour12: true,
        }).formatToParts(date).map((part) => [part.type, part.value]),
      );
      return `${parts.year}-${parts.month}-${parts.day} ${parts.hour}:${parts.minute}${String(parts.dayPeriod || "").toUpperCase()}`;
    } catch (_error) {
      const year = String(date.getFullYear());
      const month = String(date.getMonth() + 1).padStart(2, "0");
      const day = String(date.getDate()).padStart(2, "0");
      const minute = String(date.getMinutes()).padStart(2, "0");
      return this._formatDateParts(year, month, day, date.getHours(), minute);
    }
  }

  _timeZone() {
    return (
      (this._hass && this._hass.config && this._hass.config.time_zone)
      || Intl.DateTimeFormat().resolvedOptions().timeZone
      || this._panelText("common.local_time")
    );
  }

  _formatDateParts(year, month, day, hour, minute) {
    const suffix = hour >= 12 ? "PM" : "AM";
    const hour12 = hour % 12 || 12;
    return `${year}-${month}-${day} ${hour12}:${minute}${suffix}`;
  }

  _friendlyFeature(value) {
    const raw = String(value || "").trim();
    if (!raw) {
      return this._panelText("feature_labels.alert");
    }
    const labels = {
      hvac: this._panelText("feature_labels.hvac"),
      kwh: this._panelText("feature_labels.kwh"),
      nilm: this._panelText("feature_labels.nilm"),
      pf: this._panelText("feature_labels.pf"),
      s: this._panelText("feature_labels.s"),
      va: this._panelText("feature_labels.va"),
      var: this._panelText("feature_labels.var"),
    };
    return raw.split(/[_-]+/)
      .filter((token) => token)
      .map((token) => labels[token.toLowerCase()] || token.charAt(0).toUpperCase() + token.slice(1).toLowerCase())
      .join(" ") || this._panelText("feature_labels.alert");
  }

  _escape(value) {
    return String(value)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#039;");
  }
}

export function registerEnergyAnalyzerPanel(registerDashboardGraphs, methodGroups = []) {
  for (const MethodGroup of methodGroups) {
    for (const name of Object.getOwnPropertyNames(MethodGroup.prototype)) {
      if (name !== "constructor") {
        Object.defineProperty(
          CircuitSetupEnergyAnalyzerPanel.prototype,
          name,
          Object.getOwnPropertyDescriptor(MethodGroup.prototype, name),
        );
      }
    }
  }
  if (!customElements.get("circuitsetup-energy-analyzer-panel")) {
    customElements.define("circuitsetup-energy-analyzer-panel", CircuitSetupEnergyAnalyzerPanel);
  }
  const DashboardGraphs = registerDashboardGraphs(CircuitSetupEnergyAnalyzerPanel);
  return {
    CircuitSetupEnergyAnalyzerPanel,
    CircuitSetupEnergyAnalyzerDashboardGraphs: DashboardGraphs,
  };
}
