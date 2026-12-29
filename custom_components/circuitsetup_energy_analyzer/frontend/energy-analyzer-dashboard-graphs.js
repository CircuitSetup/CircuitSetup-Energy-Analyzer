export function registerDashboardGraphs(CircuitSetupEnergyAnalyzerPanel) {
  const RANGE_EVENT = "circuitsetup-dashboard-range-changed";
  const DATA_EVENT = "circuitsetup-dashboard-data-changed";
  const HVAC_ASSOCIATION_EVENT = "circuitsetup_energy_analyzer_hvac_association_updated";
  const RANGE_KEY = "circuitsetup-energy-analyzer-dashboard-range";
  const RANGE_PRESET_KEY = "circuitsetup-energy-analyzer-dashboard-range-preset";
  const STOCK_RANGE_KEYS = [
    "today",
    "yesterday",
    "this_week",
    "this_month",
    "this_quarter",
    "this_year",
    "now-7d",
    "now-30d",
    "now-365d",
    "now-12m",
  ];
  const attentionConnections = new WeakMap();
  const pendingInsights = new WeakMap();

  // A visible scope owns one refresh timer, including when several cards use it.
  function attentionScope(connection, path) {
    let scopes = attentionConnections.get(connection);
    if (!scopes) {
      scopes = new Map();
      attentionConnections.set(connection, scopes);
    }
    if (scopes.has(path)) return scopes.get(path);
    const cards = new Set();
    let timer;
    let active = false;
    let invalidated = false;
    const publish = () => cards.forEach(card => card._renderAfterUpdate());
    const scope = { cards, path, connection, payload: null, failed: false, refresh, remove };
    scopes.set(path, scope);
    async function refresh() {
      if (document.hidden || active || !cards.size) return;
      active = true;
      if (scope.failed) {
        scope.failed = false;
        publish();
      }
      try {
        let offset = 0;
        do {
          const card = cards.values().next().value;
          const page = await card._requestJson(offset ? path + "&offset=" + offset : path, path);
          if (!cards.size) break;
          if (page.status !== "ok" || !Array.isArray(page.items)) throw new Error("Invalid attention page");
          scope.payload = offset ? { ...page, items: [...scope.payload.items, ...page.items] } : page;
          publish();
          if (page.next_offset == null || !Number.isInteger(page.next_offset) || page.next_offset <= offset) break;
          offset = page.next_offset;
        } while (!document.hidden && [...cards].some(card => card instanceof CircuitSetupEnergyAnalyzerApplianceGrid));
      } catch {
        scope.failed = true;
        scope.payload = null;
        publish();
      } finally {
        active = false;
        if (invalidated) {
          invalidated = false;
          refresh();
        }
      }
    }
    function invalidate(event) {
      const owner = event.detail?.connection;
      if (owner && owner !== connection) return;
      if (active) invalidated = true;
      else refresh();
    }
    function visibility() {
      clearInterval(timer);
      if (!document.hidden) {
        refresh();
        timer = setInterval(refresh, 30000);
      }
    }
    function remove(card) {
      cards.delete(card);
      if (cards.size) return;
      clearInterval(timer);
      scopes.delete(path);
      document.removeEventListener("visibilitychange", visibility);
      window.removeEventListener("circuitsetup-attention-changed", invalidate);
    }
    document.addEventListener("visibilitychange", visibility);
    window.addEventListener("circuitsetup-attention-changed", invalidate);
    visibility();
    return scope;
  }

  const dashboardSeries = new Map();

  const defaultRange = () => {
    const end = new Date();
    end.setHours(23, 59, 59, 999);
    const start = new Date(end);
    start.setHours(0, 0, 0, 0);
    return {
      start: start.toISOString(),
      end: end.toISOString(),
      compare: false,
    };
  };

  const validRange = (value) => {
    const timestamp = (candidate) => candidate instanceof Date
      ? candidate.getTime()
      : Date.parse(candidate);
    const start = timestamp(value && value.start);
    const end = timestamp(value && value.end);
    return Number.isFinite(start) && Number.isFinite(end) && end >= start
      ? { start: new Date(start).toISOString(), end: new Date(end).toISOString(), compare: Boolean(value.compare) }
      : defaultRange();
  };

  const storedRange = () => {
    try {
      return validRange(JSON.parse(localStorage.getItem(RANGE_KEY) || "null"));
    } catch (_error) {
      return defaultRange();
    }
  };

  const setDashboardRange = (value) => {
    const range = validRange(value);
    localStorage.setItem(RANGE_KEY, JSON.stringify(range));
    window.dispatchEvent(new CustomEvent(RANGE_EVENT, { detail: range }));
  };

  class DashboardCardBase extends CircuitSetupEnergyAnalyzerPanel {
    constructor() {
      super();
      this._dashboardConfig = {};
      this._hideChartResetControl = true;
      this._hass = null;
      this._deferredHassRender = false;
      this._deferredRenderControl = null;
      this._dashboardRange = storedRange();
      this._handleDashboardRange = (event) => {
        this._dashboardRange = validRange(event.detail);
        this._historyKey = "";
        this._history = null;
        this._comparisonHistory = null;
        this._historyRefreshDue = false;
        this._timelineKey = "";
        this._contributionLoadKey = "";
        this._rangeSummary = {};
        this._rollingContributionByCircuit = {};
        this._applianceRangeTotals = {};
        this._applianceRangeKey = "";
        this._historicalAmpsKey = "";
        this._historicalAmpsSeries = null;
        this._chartZoomWindows && this._chartZoomWindows.clear();
        this._render();
      };
    }

    connectedCallback() {
      super.connectedCallback();
      this._dashboardRange = storedRange();
      window.addEventListener(RANGE_EVENT, this._handleDashboardRange);
    }

    disconnectedCallback() {
      this._attention?.remove(this);
      this._attention = null;
      super.disconnectedCallback();
      window.removeEventListener(RANGE_EVENT, this._handleDashboardRange);
      localStorage.removeItem(RANGE_KEY);
      localStorage.removeItem(RANGE_PRESET_KEY);
      if (dashboardSeries.delete(this)) {
        window.dispatchEvent(new Event(DATA_EVENT));
      }
    }

    setConfig(config) {
      this._dashboardConfig = config || {};
      if (this._dashboardConfig.mode === "mains") {
        this._attention?.remove(this);
        this._attention = null;
      }
      if (config && config.text) {
        this.panel = { config: { text: config.text } };
      }
      this._render();
    }

    set hass(value) {
      const initial = !this._hass;
      this._hass = value;
      if (!value?.callApi) {
        this._attention?.remove(this);
        this._attention = null;
      }
      this._requestPanelTranslations(value);
      if (!localStorage.getItem(RANGE_KEY)) {
        const todayKey = this._chartDateKey(Date.now());
        this._dashboardRange = this._rangeFromDateKeys(todayKey, todayKey);
        setDashboardRange(this._dashboardRange);
      }
      const liveRange = this._rangeIncludesToday();
      const liveDataChanged = typeof this._refreshLiveData === "function"
        && Boolean(this._refreshLiveData());
      if (!initial) {
        const shouldRender = typeof this._shouldRenderForHassUpdate === "function"
          ? this._shouldRenderForHassUpdate({ liveRange, liveDataChanged })
          : liveRange || liveDataChanged;
        if (!shouldRender) return;
      }
      this._renderAfterUpdate();
    }

    _renderAfterUpdate() {
      const active = this.shadowRoot && this.shadowRoot.activeElement;
      if (active && active.matches("input, select, textarea")) {
        this._deferredHassRender = true;
        this._resumeAfterControlBlur(active);
        return;
      }
      this._deferredHassRender = false;
      const focusedIssue = active?.matches("[data-issues-link], [data-retry-issues]");
      this._render();
      if (focusedIssue) this.shadowRoot.querySelector("[data-issues-link], [data-retry-issues]")?.focus({ preventScroll: true });
    }

    get hass() {
      return this._hass;
    }

    getCardSize() {
      return 6;
    }

    _resumeAfterControlBlur(control) {
      if (this._deferredRenderControl === control) return;
      this._deferredRenderControl = control;
      control.addEventListener("blur", () => {
        if (this._deferredRenderControl === control) {
          this._deferredRenderControl = null;
        }
        queueMicrotask(() => {
          if (!this._deferredHassRender) return;
          const active = this.shadowRoot && this.shadowRoot.activeElement;
          if (active && active.matches("input, select, textarea")) {
            this._resumeAfterControlBlur(active);
            return;
          }
          this._deferredHassRender = false;
          this._render();
        });
      }, { once: true });
    }

    _label(key, fallback) {
      return String((this._dashboardConfig.labels || {})[key] || fallback || "");
    }

    _labelFormat(key, fallback, values) {
      return this._label(key, fallback).replace(/\{(\w+)\}/g, (_match, name) => String(values[name] ?? ""));
    }

    _state(entityId) {
      return entityId && this._hass && this._hass.states
        ? this._hass.states[entityId]
        : null;
    }

    _number(entityId) {
      const state = this._state(entityId);
      if (!state || ["unknown", "unavailable", ""].includes(String(state.state).toLowerCase())) {
        return null;
      }
      const value = Number(state.state);
      return Number.isFinite(value) ? value : null;
    }

    _unit(entityId, fallback = "") {
      const state = this._state(entityId);
      return String((state && state.attributes && state.attributes.unit_of_measurement) || fallback || "");
    }

    _amps(entityId) {
      const value = this._number(entityId);
      const factor = { A: 1, mA: 0.001, kA: 1000 }[this._unit(entityId)] ?? 1;
      return Number.isFinite(value) ? value * factor : null;
    }

    _watts(entityId) {
      const value = this._number(entityId);
      const factor = { W: 1, kW: 1000, MW: 1000000, mW: 0.001 }[this._unit(entityId)] ?? 1;
      return Number.isFinite(value) ? value * factor : null;
    }

    _volts(entityId) {
      const value = this._number(entityId);
      const factor = { V: 1, kV: 1000, mV: 0.001 }[this._unit(entityId)] ?? 1;
      return Number.isFinite(value) ? value * factor : null;
    }

    _powerFactor(entityId) {
      const value = this._number(entityId);
      if (!Number.isFinite(value)) return null;
      const unit = this._unit(entityId).toLowerCase();
      const normalized = unit.includes("%") || value > 1 && value <= 100
        ? value / 100
        : value;
      return Math.abs(normalized) <= 1 ? normalized : null;
    }

    _completeEntityValues(entityIds, converter) {
      const ids = Array.isArray(entityIds) ? entityIds : [];
      if (!ids.length) return null;
      const values = ids.map((entityId) => converter(entityId));
      return values.every(Number.isFinite) ? values : null;
    }

    _completeEntitySum(entityIds, converter) {
      const values = this._completeEntityValues(entityIds, converter);
      return values ? values.reduce((total, value) => total + value, 0) : null;
    }

    _sourceEntries(circuit, role) {
      const entityKey = `${role}_entities`;
      const legKey = `${role}_legs`;
      const entities = Array.isArray(circuit[entityKey]) ? circuit[entityKey] : [];
      const legs = Array.isArray(circuit[legKey]) ? circuit[legKey] : [];
      const entries = entities.map((entity, index) => ({
        entity,
        leg: legs[index] || null,
      }));
      if (role !== "power" || !Array.isArray(circuit.chart_power_entities)) return entries;
      const byEntity = new Map(entries.map((entry) => [entry.entity, entry]));
      return circuit.chart_power_entities.map((entity) => (
        byEntity.get(entity) || { entity, leg: null }
      ));
    }

    _sourceValues(circuit, role, converter) {
      const values = this._sourceEntries(circuit, role).map((source) => ({
        ...source,
        value: converter(source.entity),
      }));
      return values.length && values.every((source) => Number.isFinite(source.value))
        ? values
        : null;
    }

    _pairedSourceValue(source, index, values, count, legAware) {
      if (values.length === 1) {
        return !values[0].leg || values[0].leg === source.leg ? values[0] : null;
      }
      if (values.length !== count) return null;
      if (!legAware) return values[index];
      return values.find((value) => value.leg && value.leg === source.leg) || null;
    }

    _derivedPower(circuit) {
      const currents = this._sourceValues(circuit, "current", (entityId) => this._amps(entityId));
      const volts = this._sourceValues(circuit, "voltage", (entityId) => this._volts(entityId));
      const factors = this._sourceValues(circuit, "power_factor", (entityId) => this._powerFactor(entityId));
      if (!currents || !volts || !factors) return null;
      const legAware = [currents, volts, factors].some((values) => values.some((value) => value.leg));
      let total = 0;
      for (let index = 0; index < currents.length; index += 1) {
        const voltage = this._pairedSourceValue(currents[index], index, volts, currents.length, legAware);
        const factor = this._pairedSourceValue(currents[index], index, factors, currents.length, legAware);
        if (!voltage || !factor || !Number.isFinite(voltage.value) || !Number.isFinite(factor.value)) return null;
        total += currents[index].value * voltage.value * factor.value;
      }
      return total;
    }

    _derivedAmps(circuit) {
      const power = this._sourceValues(circuit, "power", (entityId) => this._watts(entityId));
      const volts = this._sourceValues(circuit, "voltage", (entityId) => this._volts(entityId));
      const factors = this._sourceValues(circuit, "power_factor", (entityId) => this._powerFactor(entityId));
      if (!power || !volts || !factors) return null;
      const legAware = [power, volts, factors].some((values) => values.some((value) => value.leg));
      let total = 0;
      for (let index = 0; index < power.length; index += 1) {
        const voltage = this._pairedSourceValue(power[index], index, volts, power.length, legAware);
        const factor = this._pairedSourceValue(power[index], index, factors, power.length, legAware);
        if (!voltage || !factor || !Number.isFinite(voltage.value) || !Number.isFinite(factor.value) || voltage.value <= 0 || factor.value === 0) return null;
        total += power[index].value / (voltage.value * factor.value);
      }
      return total;
    }

    _powerEntityIds(circuit) {
      return Array.isArray(circuit.chart_power_entities)
        ? circuit.chart_power_entities
        : (circuit.power_entities || []);
    }

    _circuitPower(circuit) {
      return this._completeEntitySum(this._powerEntityIds(circuit), (entityId) => this._watts(entityId))
        ?? this._derivedPower(circuit);
    }

    _circuitAmps(circuit) {
      return this._completeEntitySum(circuit.current_entities, (entityId) => this._amps(entityId))
        ?? this._derivedAmps(circuit);
    }

    _completeCircuitTotal(circuits, value) {
      if (!circuits.length) return null;
      const values = circuits.map((circuit) => value(circuit));
      return values.every(Number.isFinite)
        ? values.reduce((total, current) => total + current, 0)
        : null;
    }

    _formatValue(value, unit = "") {
      if (!Number.isFinite(value)) {
        return this._label("unavailable", "Unavailable");
      }
      if (unit === "currency") {
        return this._formatCost(value);
      }
      const digits = Math.abs(value) >= 100 ? 0 : Math.abs(value) >= 10 ? 1 : 2;
      const number = new Intl.NumberFormat(undefined, { maximumFractionDigits: digits }).format(value);
      return unit ? `${number} ${unit}` : number;
    }

    _applianceState(appliance, rangeTotals = null) {
      const healthState = this._state(appliance.health_entity) || {};
      const electrical = String((healthState.attributes || {}).electrical_summary || "");
      const electricalIssue = Boolean(
        electrical && !["Normal", "Needs Metrics"].includes(electrical),
      );
      const health = electricalIssue
        ? electrical
        : String(healthState.state || "");
      const { learning_days_complete: learningDaysComplete, learning_days_required: learningDaysRequired } = healthState.attributes || {};
      const running = String((this._state(appliance.activity_entity) || {}).state || "").toLowerCase() === "running";
      return {
        ...appliance,
        power: this._circuitPower(appliance),
        energy: rangeTotals
          ? rangeTotals.energy ?? null
          : this._number(appliance.energy_today_entity),
        cost: rangeTotals
          ? rangeTotals.cost ?? null
          : this._number(appliance.cost_today_entity),
        health,
        learningDaysComplete: Number.isFinite(learningDaysComplete) ? learningDaysComplete : null,
        learningDaysRequired: Number.isFinite(learningDaysRequired) ? learningDaysRequired : null,
        running,
      };
    }

    _observeAttention() {
      if (!this.isConnected || !this._hass?.callApi) return;
      const config = this._dashboardConfig;
      const params = new URLSearchParams({ view: "attention" });
      if (config.entry_id) params.set("entry_id", config.entry_id);
      const path = (config.api_path || "circuitsetup_energy_analyzer/appliance_insights") + "?" + params;
      const connection = this._hass.connection || this._hass.callApi;
      if (this._attention?.path === path && this._attention.connection === connection) return;
      this._attention?.remove(this);
      const scope = attentionScope(connection, path);
      this._attention = scope;
      scope.cards.add(this);
      scope.refresh();
    }

    _issuesFailureHtml() {
      return `<span role="status">${this._escape(this._label("issues_unavailable", "Issues unavailable"))}</span>
        <button type="button" data-retry-issues>${this._escape(this._label("retry", this._panelText("common.retry")))}</button>`;
    }

    _issuesMetric(current) {
      const scope = this._attention;
      const payload = scope?.payload;
      if (scope?.failed) return `<div class="metric">${this._issuesFailureHtml()}</div>`;
      const params = new URLSearchParams({ appliance_insights: "1", needs_attention: "1" });
      if (this._dashboardConfig.entry_id) params.set("entry_id", this._dashboardConfig.entry_id);
      const label = current ? this._label("issues", "Issues") : this._label("current_issues", "Current issues");
      const entry = this._dashboardConfig.entry_id;
      const meter = entry ? payload?.meters?.find(item => item.entry_id === entry)?.label || entry
        : this._label("all_meters", "All meters");
      const preview = (payload?.items || []).slice(0, 3).map(item => {
        const identity = [item.display_name, item.area, entry ? "" : item.meter_label].filter(Boolean);
        return `<span>${this._escape(identity.join(" · "))}</span>`;
      }).join("");
      return `<div class="metric"><a data-issues-link href="/circuitsetup-energy-analyzer-evidence?${this._escape(String(params))}">${this._escape(label)} <strong>${payload ? this._escape(payload.total_affected) : "..."}</strong></a>
        <span>${this._escape(meter)}</span>${preview}</div>`;
    }

    _navigate(path) {
      if (!path) return;
      history.pushState(null, "", path);
      window.dispatchEvent(new Event("location-changed"));
    }

    _styles() {
      return `
        :host { display: block; font-family: inherit; }
        * { box-sizing: border-box; letter-spacing: 0; }
        ha-card { background: var(--ha-card-background, var(--card-background-color)); border: var(--ha-card-border-width, 1px) solid var(--ha-card-border-color, var(--divider-color)); border-radius: var(--ha-card-border-radius, 12px); box-shadow: var(--ha-card-box-shadow); overflow: hidden; }
        .dashboard-card { color: var(--primary-text-color, #111827); display: grid; font-family: inherit; font-size: 14px; gap: 16px; line-height: 20px; padding: 16px; }
        h2, h3, p { margin: 0; }
        h2 { font-size: 24px; font-weight: 400; line-height: 32px; }
        h3 { font-size: 20px; font-weight: 400; line-height: 28px; }
        .muted { color: var(--secondary-text-color, #5b6470); }
        .kpis { display: grid; gap: 8px; grid-template-columns: repeat(auto-fit, minmax(120px, 1fr)); }
        .metric { background: var(--secondary-background-color, #f4f6f8); border: 1px solid var(--divider-color, #d8dee6); border-radius: 6px; padding: 10px; }
        .metric span { color: var(--secondary-text-color, #5b6470); display: block; font-size: 12px; margin-bottom: 4px; }
        .metric strong { font-size: 16px; overflow-wrap: anywhere; }
        .metric small { display: block; margin-top: 4px; }
        .banner { align-items: center; border: 1px solid var(--warning-color, #b7791f); border-radius: 6px; display: flex; justify-content: space-between; padding: 10px; }
        .banner.ready { border-color: var(--success-color, #2e7d32); }
        .appliance-heading { align-items: center; display: inline-flex; gap: 6px; }
        .appliance-list, .appliance-grid { display: grid; gap: 0; grid-template-columns: 1fr; }
        .appliance-grid[data-columns="2"] { column-gap: 16px; grid-template-columns: repeat(2, minmax(0, 1fr)); }
        .appliance-grid[data-columns="2"] button.appliance-tile { align-items: start; grid-template-columns: 1fr; }
        .appliance-grid[data-columns="2"] .appliance-meta { text-align: left; }
        button.appliance-tile { align-items: center; background: transparent; border: 0; border-bottom: 1px solid var(--divider-color, #d8dee6); border-radius: 0; color: var(--primary-text-color, #111827); cursor: pointer; display: grid; gap: 12px; grid-template-columns: minmax(150px, 1fr) minmax(180px, 2fr); min-height: 64px; padding: 10px 4px; text-align: left; }
        button.appliance-tile[hidden] { display: none; }
        .appliance-heading ha-icon { --mdc-icon-size: 24px; }
        button.appliance-tile:focus-visible, button.control:focus-visible, select:focus-visible, input:focus-visible { outline: 2px solid var(--primary-color, #0b6bcb); outline-offset: 2px; }
        .appliance-meta { color: var(--secondary-text-color, #5b6470); display: grid; font-size: 13px; gap: 3px; text-align: right; }
        .issue { color: var(--warning-color, #a15c00); font-weight: 600; }
        .contribution { display: grid; gap: 8px; margin-top: 12px; position: relative; }
        .controls { align-items: center; display: flex; flex-wrap: wrap; gap: 8px; }
        button.control, select, input { background: var(--card-background-color, #fff); border: 1px solid var(--divider-color, #aeb7c2); border-radius: 4px; color: var(--primary-text-color, #111827); font: inherit; min-height: 36px; padding: 6px 10px; }
        button.control { cursor: pointer; }
        button.control[aria-selected="true"], button.control[aria-pressed="true"] { background: var(--primary-color, #0b6bcb); color: var(--text-primary-color, #fff); }
        input { min-width: min(240px, 100%); }
        .bars { display: grid; gap: 8px; }
        .bar-row { display: grid; gap: 8px; grid-template-columns: minmax(90px, 1fr) minmax(100px, 3fr) auto; }
        .bar-track { background: var(--secondary-background-color, #e5e7eb); border-radius: 3px; overflow: hidden; }
        .bar-fill { background: var(--primary-color, #0b6bcb); height: 100%; min-height: 14px; }
        .timeline { display: grid; gap: 8px; position: relative; }
        .timeline-lane { display: grid; gap: 4px; grid-template-columns: minmax(90px, 1fr) minmax(160px, 4fr); }
        .timeline-track { background: var(--secondary-background-color, #e5e7eb); border-radius: 3px; height: 24px; overflow: hidden; position: relative; }
        .running-band { background: var(--success-color, #2e7d32); height: 100%; position: absolute; }
        .timeline-scale { display: grid; gap: 4px; grid-template-columns: minmax(90px, 1fr) minmax(160px, 4fr); }
        .timeline-axis { color: var(--secondary-text-color, #5b6470); display: grid; font-size: 11px; grid-template-columns: repeat(5, 1fr); }
        .timeline-axis span { text-align: center; }
        .timeline-axis span:first-child { text-align: left; }
        .timeline-axis span:last-child { text-align: right; }
        .chart-frame { font-family: inherit; overflow: visible; position: relative; }
        .chart { display: block; height: auto; max-width: 100%; min-height: 200px; width: 100%; }
        .chart [data-chart-point] { cursor: crosshair; opacity: 0.55; }
        .chart [data-chart-point][data-selected="true"] { opacity: 1; stroke: var(--card-background-color, #fff); stroke-width: 2; }
        .chart-crosshair { display: none; stroke: var(--info-color, var(--primary-color, #03a9f4)); }
        .chart-crosshair[data-visible="true"] { display: block; }
        .chart-tooltip { background: var(--card-background-color, #fff); border: 1px solid var(--divider-color, #d8dee6); border-radius: 4px; color: var(--primary-text-color, #111827); font-size: 12px; padding: 8px; pointer-events: none; position: absolute; z-index: 2; }
        .chart-tooltip[aria-hidden="true"] { display: none; }
        .chart-tooltip-row { align-items: center; display: grid; gap: 6px; grid-template-columns: 10px minmax(0, 1fr) auto; margin-top: 4px; }
        .chart-tooltip-marker, .swatch { border-radius: 50%; display: inline-block; height: 10px; width: 10px; }
        .axis, .grid { stroke: var(--divider-color, #d8dee6); }
        .axis-label, .chart text { fill: var(--primary-text-color, #111827); font-size: 12px; }
        .legend { display: flex; flex-wrap: wrap; font-size: 12px; gap: 8px; justify-content: center; margin-top: 8px; }
        .legend-item { align-items: center; display: inline-flex; gap: 6px; }
        .legend-marker { --mdc-icon-size: 16px; }
        .summary-list { display: grid; gap: 8px; }
        .summary-list.compact-links { gap: 0; }
        .compact-links .summary-link { min-height: 0; padding: 0; }
        .summary-row, .summary-link { align-items: center; background: transparent; border: 0; color: var(--primary-text-color, #111827); display: flex; justify-content: space-between; min-height: 40px; padding: 4px 0; text-align: left; text-decoration: none; width: 100%; }
        button.summary-row { cursor: pointer; }
        .summary-row span:last-child { color: var(--secondary-text-color, #5b6470); margin-left: 12px; }
        .sr-only { clip: rect(0, 0, 0, 0); clip-path: inset(50%); height: 1px; overflow: hidden; position: absolute; white-space: nowrap; width: 1px; }
        @media (max-width: 520px) {
          .dashboard-card { padding: 12px; }
          .bar-row { grid-template-columns: minmax(80px, 1fr) minmax(70px, 2fr); }
          .bar-row strong { grid-column: 1 / -1; }
          .timeline-lane { grid-template-columns: 1fr; }
          .timeline-scale { grid-template-columns: 1fr; }
          .timeline-scale > span:first-child { display: none; }
          .appliance-grid[data-columns="2"] { grid-template-columns: 1fr; }
          button.appliance-tile { grid-template-columns: 1fr; }
          .appliance-meta { text-align: left; }
        }
      `;
    }

    _publishDashboardSeries(series) {
      dashboardSeries.set(this, Array.isArray(series) ? series : []);
      window.dispatchEvent(new Event(DATA_EVENT));
    }

    _rangeLabel(range = this._dashboardRange) {
      const start = new Date(range.start);
      const end = new Date(range.end);
      const timeZone = this._timeZone();
      const parts = (date) => Object.fromEntries(new Intl.DateTimeFormat("en", {
        timeZone,
        month: "short",
        day: "numeric",
        year: "numeric",
      }).formatToParts(date).map((part) => [part.type, part.value]));
      const startParts = parts(start);
      const endParts = parts(end);
      if (startParts.year === endParts.year && startParts.month === endParts.month) {
        return startParts.day === endParts.day
          ? `${startParts.month} ${startParts.day}`
          : `${startParts.month} ${startParts.day}-${endParts.day}`;
      }
      return `${startParts.month} ${startParts.day}-${endParts.month} ${endParts.day}`;
    }

    _shiftDateKey(value, days) {
      const match = /^(\d{4})-(\d{2})-(\d{2})$/.exec(String(value || ""));
      if (!match) return "";
      const date = new Date(Date.UTC(
        Number(match[1]),
        Number(match[2]) - 1,
        Number(match[3]) + days,
      ));
      return date.toISOString().slice(0, 10);
    }

    _zonedTimestamp(value, hour = 0, minute = 0, second = 0, millisecond = 0) {
      const match = /^(\d{4})-(\d{2})-(\d{2})$/.exec(String(value || ""));
      if (!match) return Number.NaN;
      const target = Date.UTC(
        Number(match[1]),
        Number(match[2]) - 1,
        Number(match[3]),
        hour,
        minute,
        second,
      );
      let guess = target;
      try {
        const formatter = new Intl.DateTimeFormat("en-US", {
          timeZone: this._timeZone(),
          year: "numeric",
          month: "2-digit",
          day: "2-digit",
          hour: "2-digit",
          minute: "2-digit",
          second: "2-digit",
          hourCycle: "h23",
        });
        for (let attempt = 0; attempt < 4; attempt += 1) {
          const parts = Object.fromEntries(formatter.formatToParts(new Date(guess))
            .map((part) => [part.type, part.value]));
          const rendered = Date.UTC(
            Number(parts.year),
            Number(parts.month) - 1,
            Number(parts.day),
            Number(parts.hour),
            Number(parts.minute),
            Number(parts.second),
          );
          const adjustment = target - rendered;
          if (!adjustment) break;
          guess += adjustment;
        }
      } catch (_error) {
        return target + millisecond;
      }
      return guess + millisecond;
    }

    _calendarRange(range = this._dashboardRange) {
      const startKey = this._chartDateKey(Date.parse(range.start));
      const endKey = this._chartDateKey(Date.parse(range.end));
      const days = Math.max(1, Math.round(
        (Date.parse(`${endKey}T00:00:00Z`) - Date.parse(`${startKey}T00:00:00Z`))
        / 86_400_000,
      ) + 1);
      return { startKey, endKey, days };
    }

    _rangeFromDateKeys(startKey, endKey, compare = false) {
      return {
        start: new Date(this._zonedTimestamp(startKey)).toISOString(),
        end: new Date(this._zonedTimestamp(endKey, 23, 59, 59, 999)).toISOString(),
        compare,
      };
    }

    _rangeIncludesToday(range = this._dashboardRange) {
      const { startKey, endKey } = this._calendarRange(range);
      const todayKey = this._chartDateKey(Date.now());
      return startKey <= todayKey && endKey >= todayKey;
    }

    _isTodayRange(range = this._dashboardRange) {
      const { startKey, endKey } = this._calendarRange(range);
      const todayKey = this._chartDateKey(Date.now());
      return startKey === todayKey && endKey === todayKey;
    }

    _liveRangeTotals(energyEntity, costEntity) {
      return this._rangeIncludesToday()
        ? {
          energy: energyEntity ? this._number(energyEntity) : null,
          cost: costEntity ? this._number(costEntity) : null,
        }
        : {};
    }

    _applianceLiveTotals(appliances = []) {
      if (!this._rangeIncludesToday()) return {};
      const total = (key) => {
        const values = appliances.map((item) => this._number(item[key]));
        return values.length && values.every(Number.isFinite)
          ? values.reduce((sum, value) => sum + value, 0)
          : null;
      };
      return {
        energy: total("energy_today_entity"),
        cost: total("cost_today_entity"),
      };
    }

    _loadRetainedInsights() {
      const { api_path: apiPath, entry_id: entryId } = this._dashboardConfig;
      const path = entryId
        ? apiPath + (apiPath.includes("?") ? "&" : "?") + "entry_id=" + encodeURIComponent(entryId)
        : apiPath;
      const owner = this._hass.connection || this._hass;
      let requests = pendingInsights.get(owner);
      if (!requests) {
        requests = new Map();
        pendingInsights.set(owner, requests);
      }
      if (!requests.has(path)) {
        const request = Promise.resolve(this._hass.callApi("GET", path))
          .finally(() => requests.delete(path));
        requests.set(path, request);
      }
      return requests.get(path);
    }

    _retainedRangeTotals(item, startKey, endKey, todayKey) {
      const rows = (item && item.daily_totals || []).filter((row) => (
        String(row.date) >= startKey
        && String(row.date) <= endKey
        && String(row.date) < todayKey
      ));
      if (!rows.length) return startKey < todayKey ? { energy: null, cost: null } : {};
      // Count calendar dates independently of 23/25-hour local days and live today.
      const last = endKey < todayKey ? endKey : this._shiftDateKey(todayKey, -1);
      const expected = (Date.parse(last) - Date.parse(startKey)) / 86_400_000 + 1;
      if (rows.length !== expected || new Set(rows.map(row => row.date)).size !== expected) {
        return { energy: null, cost: null };
      }
      const energy = rows.map((row) => row.energy_kwh == null ? Number.NaN : Number(row.energy_kwh));
      const cost = rows.map((row) => (
        row.cost === null || row.cost === undefined ? Number.NaN : Number(row.cost)
      ));
      const sum = (values) => values.every(Number.isFinite)
        ? values.reduce((total, value) => total + value, 0)
        : null;
      return { energy: sum(energy), cost: sum(cost) };
    }

    _mergeRangeTotals(retained = {}, live = {}) {
      const combined = (stored, current) => {
        if (stored === null || current === null) return null;
        const values = [stored, current].filter(Number.isFinite);
        return values.length ? values.reduce((total, value) => total + value, 0) : null;
      };
      return {
        energy: combined(retained.energy, live && live.energy),
        cost: combined(retained.cost, live && live.cost),
      };
    }

    _previousRange(range = this._dashboardRange) {
      const { startKey, days } = this._calendarRange(range);
      return this._rangeFromDateKeys(
        this._shiftDateKey(startKey, -days),
        this._shiftDateKey(startKey, -1),
        range.compare,
      );
    }

    _dashboardHistorySeries(payload, configuredEntities, rangeStart = Number.NEGATIVE_INFINITY) {
      const configs = new Map((configuredEntities || []).map((item) => [item.entity, item]));
      const parsed = [];
      for (const group of Array.isArray(payload) ? payload : []) {
        const rows = Array.isArray(group) ? group : [group];
        let entityId = "";
        const points = [];
        for (const row of rows.filter(Boolean)) {
          entityId = row.entity_id || entityId;
          const normalized = String(row.state || "").toLowerCase();
          const value = normalized === "on" ? 1 : normalized === "off" ? 0 : Number.parseFloat(row.state);
          const time = Date.parse(row.last_changed || row.last_updated || "");
          if (Number.isFinite(time)) {
            points.push({
              time: Math.max(rangeStart, time),
              value: Number.isFinite(value) ? value : null,
            });
          }
        }
        const config = configs.get(entityId);
        if (entityId && points.length) {
          parsed.push({
            entity_id: entityId,
            series_id: config && config.series_id || entityId,
            name: config && config.name || this._friendlyEntityName(entityId),
            unit: this._unit(entityId),
            axis: config && config.axis || "left",
            hidden: Boolean(config && config.hidden),
            leg: config && config.leg,
            points: this._boundedChartPoints(points),
          });
        }
      }
      return parsed;
    }

    _groupDashboardHistorySeries(series, configuredEntities = []) {
      const groups = new Map();
      for (const item of series) {
        const key = item.series_id || item.entity_id || item.name;
        if (!groups.has(key)) groups.set(key, []);
        groups.get(key).push(item);
      }
      return [...groups.entries()].map(([seriesId, items]) => {
        const expectedCount = seriesId === "mains:current"
          ? configuredEntities.filter((item) => item.series_id === seriesId).length
          : 0;
        if (items.length === 1 && expectedCount <= 1) {
          return {
            ...items[0],
            series_id: seriesId,
            points: items[0].points.filter((point) => Number.isFinite(point.value)),
          };
        }
        const timestamps = [...new Set(items.flatMap((item) => (
          item.points.map((point) => point.time)
        )))].sort((left, right) => left - right);
        const pointIndexes = new Map(items.map((item) => [item, 0]));
        const latest = new Map();
        const points = [];
        for (const time of timestamps) {
          for (const item of items) {
            let index = pointIndexes.get(item);
            while (index < item.points.length && item.points[index].time <= time) {
              latest.set(item, item.points[index].value);
              index += 1;
            }
            pointIndexes.set(item, index);
          }
          const values = [...latest.values()].filter(Number.isFinite);
          if (values.length && (!expectedCount || values.length === expectedCount)) {
            points.push({
              time,
              value: values.reduce((total, value) => total + value, 0),
            });
          }
        }
        return {
          ...items[0],
          entity_id: seriesId,
          history_entity_ids: items.map((item) => item.entity_id),
          series_id: seriesId,
          points: this._boundedChartPoints(points),
        };
      }).filter((item) => item.points.length);
    }

    _contributionHtml(appliances) {
      const key = this._contributionMode === "cost" ? "cost" : "energy";
      const values = appliances.filter((item) => Number.isFinite(item[key]))
        .sort((left, right) => right[key] - left[key]);
      const top = values.slice(0, 5);
      if (values.length > 5) {
        top.push({
          name: this._label("other", "Other"),
          [key]: values.slice(5).reduce((total, item) => total + item[key], 0),
        });
      }
      const max = Math.max(...top.map((item) => item[key]), 1);
      const unit = key === "energy" ? "kWh" : "currency";
      const range = validRange(this._dashboardRange);
      const historyEntities = appliances.map((item) => (
        key === "energy" ? item.energy_today_entity : item.cost_today_entity
      ));
      return `<section class="contribution">
        ${this._historyLink(historyEntities, range.start, range.end, true)}
        <h3>${this._escape(this._label("appliance_energy_cost", "Appliance Energy/Cost"))}</h3>
        <div class="controls">
          ${["energy", "cost"].map((mode) => `<button type="button" class="control" data-contribution-mode="${mode}" aria-pressed="${mode === this._contributionMode}">${this._escape(this._label(mode, mode))}</button>`).join("")}
        </div>
        <div class="bars">${top.map((item) => `<div class="bar-row"><span>${this._escape(item.name)}</span><span class="bar-track"><span class="bar-fill" style="display:block;width:${Math.max(item[key] / max * 100, 2)}%"></span></span><strong>${this._escape(this._formatValue(item[key], unit))}</strong></div>`).join("")}</div>
      </section>`;
    }

    _historyRequest(start, end, entityIds, rangeDays = null) {
      const spanDays = rangeDays ?? this._calendarRange({ start, end }).days;
      if (spanDays <= 1 || typeof this._hass.callWS !== "function") {
        return this._rawHistoryRequest(start, end, entityIds);
      }
      const period = spanDays <= 90
        ? "hour"
        : spanDays <= 730
          ? "day"
          : spanDays <= 5_110 ? "week" : "month";
      return this._hass.callWS({
        type: "recorder/statistics_during_period",
        start_time: start,
        end_time: end,
        statistic_ids: entityIds,
        period,
        types: ["mean"],
      }).then(async (result) => {
        const statistics = Object.entries(result || {}).map(([entityId, rows]) => (
          (rows || []).flatMap((row) => {
            const time = typeof row.start === "number" ? row.start : Date.parse(row.start);
            return row.mean !== null
              && row.mean !== undefined
              && Number.isFinite(Number(row.mean))
              && Number.isFinite(time) ? [{
              entity_id: entityId,
              state: row.mean,
              last_changed: new Date(time).toISOString(),
              statistics_period: period,
            }] : [];
          })
        ));
        const missing = entityIds.filter((entityId) => (
          !Object.prototype.hasOwnProperty.call(result || {}, entityId)
        ));
        if (!missing.length) return statistics;
        try {
          const fallback = await this._rawHistoryRequest(start, end, missing);
          return [...statistics, ...(Array.isArray(fallback) ? fallback : [])];
        } catch (_error) {
          return statistics;
        }
      });
    }

    _rawHistoryRequest(start, end, entityIds) {
      const ids = encodeURIComponent(entityIds.join(","));
      const path = `history/period/${start}?filter_entity_id=${ids}&end_time=${encodeURIComponent(end)}&minimal_response=1&no_attributes=1`;
      return this._hass.callApi("GET", path);
    }
  }

  class CircuitSetupEnergyAnalyzerDateRange extends DashboardCardBase {
    constructor() {
      super();
      this._datePickerLoading = false;
      this._datePickerOpen = false;
      this._datePickerRenderDue = false;
      this._historyBoundsLoaded = false;
      this._historyBoundsLoading = false;
      this._historyBoundsReloadTimer = 0;
      this._historyStartKey = "";
      this._narrow = false;
      this._collapseButtons = false;
      this._resizeObserver = null;
      this._rangeLoading = false;
      this._rangeLoadingTimer = 0;
      this._rangeLoadingStopTimer = 0;
      this._rangeCanComplete = false;
      this._rangePresetKey = localStorage.getItem(RANGE_PRESET_KEY) || "";
      this._handleDashboardData = () => {
        if (this._rangeCanComplete) this._finishRangeLoading();
        this._render();
      };
    }

    connectedCallback() {
      super.connectedCallback();
      window.addEventListener(DATA_EVENT, this._handleDashboardData);
      if (this._hass) this._render();
      this._attachResizeObserver();
    }

    disconnectedCallback() {
      window.removeEventListener(DATA_EVENT, this._handleDashboardData);
      if (this._resizeObserver) {
        this._resizeObserver.disconnect();
        this._resizeObserver = null;
      }
      clearTimeout(this._rangeLoadingTimer);
      clearTimeout(this._rangeLoadingStopTimer);
      clearTimeout(this._historyBoundsReloadTimer);
      super.disconnectedCallback();
    }

    _render() {
      if (!this.shadowRoot || !this._dashboardConfig || !this._hass) return;
      if (this._datePickerOpen) {
        this._datePickerRenderDue = true;
        return;
      }
      this._datePickerRenderDue = false;
      this._ensureNativeDatePicker();
      this._loadHistoryBounds();
      const range = this._boundedRange(validRange(this._dashboardRange));
      if (
        range.start !== this._dashboardRange.start
        || range.end !== this._dashboardRange.end
      ) {
        setDashboardRange(range);
        return;
      }
      const { startKey, endKey } = this._calendarRange(range);
      const todayKey = this._chartDateKey(Date.now());
      const hasData = [...dashboardSeries.values()].some((series) => series.length);
      const display = this._stockRangeDisplay(range);
      const actions = [
        {
          action: "previous",
          icon: document.dir === "rtl" ? "mdi:chevron-right" : "mdi:chevron-left",
          label: this._stockLabel("previous", "Previous"),
          disabled: Boolean(this._historyStartKey && startKey <= this._historyStartKey),
        },
        {
          action: "next",
          icon: document.dir === "rtl" ? "mdi:chevron-left" : "mdi:chevron-right",
          label: this._stockLabel("next", "Next"),
          disabled: endKey >= todayKey,
        },
        {
          action: "now",
          icon: "mdi:home-clock",
          label: this._stockLabel("now", "Now"),
          alwaysCollapse: true,
          hidden: !this._narrow,
        },
        {
          action: "compare",
          icon: range.compare ? "mdi:checkbox-marked-outline" : "mdi:checkbox-blank-outline",
          label: this._stockLabel("compare", "Compare"),
          alwaysCollapse: true,
        },
        {
          action: "download",
          icon: "mdi:download",
          label: this._stockLabel("download_data", "Download data"),
          alwaysCollapse: true,
          disabled: !hasData,
        },
      ];
      const inlineActions = actions.filter((item) => (
        !this._collapseButtons && !item.alwaysCollapse
      ));
      const menuActions = actions.filter((item) => (
        (this._collapseButtons || item.alwaysCollapse) && !item.hidden
      ));
      this.shadowRoot.innerHTML = `
        <ha-card>
          <style>
            :host { display: block; }
            ha-card { display: flex; flex-direction: column; height: 100%; justify-content: center; }
            .row { container-type: inline-size; justify-content: space-between; }
            .content { align-items: center; box-sizing: border-box; display: flex; flex-direction: row; }
            .date-picker-icon { display: flex; flex: none; flex-direction: row; height: 100%; min-width: var(--ha-space-2, 8px); }
            .date-range { cursor: pointer; display: flex; flex: 1; flex-direction: column; justify-content: center; min-height: var(--ha-space-10, 40px); min-width: 0; overflow: hidden; padding: 2px var(--ha-space-2, 8px) 2px 0; position: relative; text-overflow: ellipsis; white-space: nowrap; }
            .header-title { color: var(--primary-text-color, #111827); font-size: var(--ha-font-size-xl, 20px); font-weight: var(--ha-font-weight-medium, 500); line-height: var(--ha-line-height-condensed, 1.2); }
            .header-subtitle { color: var(--secondary-text-color, #5b6470); font-size: var(--ha-font-size-m, 14px); line-height: var(--ha-line-height-condensed, 1.2); }
            :host([narrow]) .header-title { font-size: var(--ha-font-size-m, 14px); }
            :host([narrow]) .header-subtitle { font-size: var(--ha-font-size-s, 12px); }
            .date-actions { align-items: center; display: flex; flex: none; flex-direction: row; height: 100%; min-width: var(--ha-space-2, 8px); }
            .date-actions .overflow { align-items: center; display: flex; }
            .loading-indicator { align-items: center; display: flex; opacity: 0; position: absolute; right: var(--ha-space-2, 8px); transition: opacity var(--ha-animation-duration-normal, 180ms) ease-in-out; }
            .loading-indicator.is-loading { opacity: 1; }
            ha-button { flex-shrink: 0; margin-inline-end: initial; margin-inline-start: var(--ha-space-2, 8px); --ha-button-theme-color: currentColor; }
            ha-ripple { border-radius: var(--ha-card-border-radius, var(--ha-border-radius-lg, 12px)); }
            :host([narrow]) ha-date-range-picker { --ha-icon-button-size: 24px; --mdc-icon-size: 16px; }
            .backdrop { backdrop-filter: var(--ha-dialog-scrim-backdrop-filter, var(--dialog-backdrop-filter)); bottom: 0; left: 0; opacity: 0; pointer-events: none; position: fixed; right: 0; top: 0; transition: opacity var(--ha-animation-duration-slow, 250ms) ease-in-out; z-index: var(--dialog-z-index, 8); }
            .datepicker-open .backdrop { opacity: 1; pointer-events: auto; }
            ha-icon-button { align-items: center; cursor: pointer; display: inline-flex; height: 40px; justify-content: center; width: 40px; }
            ha-dropdown-item[disabled] { opacity: 0.5; pointer-events: none; }
            [aria-pressed="true"] { color: var(--primary-color, #0b6bcb); }
            .date-range:focus-visible { outline: 2px solid var(--primary-color, #0b6bcb); outline-offset: 2px; }
            @media (prefers-reduced-motion: reduce) {
              .backdrop, .loading-indicator { transition: none; }
            }
          </style>
          <div class="row${this._datePickerOpen ? " datepicker-open" : ""}">
            <div class="backdrop"></div>
            <div class="content">
              <section class="date-picker-icon" data-range-picker-host></section>
              <section class="date-range" data-range-open role="button" tabindex="0">
                <ha-ripple></ha-ripple>
                <div class="header-title" data-range-label>${this._escape(display.title)}</div>
                ${display.subtitle ? `<div class="header-subtitle" data-range-subtitle>${this._escape(display.subtitle)}</div>` : ""}
                <ha-spinner class="loading-indicator${this._rangeLoading ? " is-loading" : ""}" size="small"></ha-spinner>
              </section>
              <section class="date-actions">
                <div class="overflow">
                  ${!this._narrow ? `<ha-button data-range-now data-range-action="now" appearance="filled" size="s">${this._escape(this._stockLabel("now", "Now"))}</ha-button>` : ""}
                  ${inlineActions.map((item) => this._rangeAction(item)).join("")}
                  <ha-dropdown data-range-menu>
                    <ha-icon-button slot="trigger" aria-label="${this._escape(this._commonLabel("overflow_menu", "More"))}" title="${this._escape(this._commonLabel("overflow_menu", "More"))}">
                      <ha-icon icon="mdi:dots-vertical"></ha-icon>
                    </ha-icon-button>
                    ${menuActions.map((item) => this._rangeMenuItem(item)).join("")}
                  </ha-dropdown>
                </div>
              </section>
            </div>
          </div>
        </ha-card>
      `;
      const picker = document.createElement("ha-date-range-picker");
      picker.dataset.rangePicker = "";
      picker.hass = this._hass;
      picker.startDate = new Date(range.start);
      picker.endDate = new Date(range.end);
      picker.ranges = this._stockRanges();
      picker.minimal = true;
      picker.extendedPresets = false;
      picker.backdrop = true;
      picker.popoverPlacement = "top-start";
      let trackedWrapper = null;
      let trackedCalendar = null;
      let pendingSingleDate = null;
      const trackSingleDate = async () => {
        await picker.updateComplete;
        const inner = picker.shadowRoot && picker.shadowRoot.querySelector("date-range-picker");
        if (!inner) {
          const wrapper = picker.shadowRoot
            && picker.shadowRoot.querySelector("wa-popover, ha-bottom-sheet");
          if (wrapper && wrapper !== trackedWrapper) {
            trackedWrapper = wrapper;
            wrapper.addEventListener("wa-after-show", () => void trackSingleDate(), {
              once: true,
            });
          }
          return;
        }
        await inner.updateComplete;
        const calendar = inner.shadowRoot && inner.shadowRoot.querySelector("calendar-range");
        if (!calendar || calendar === trackedCalendar) return;
        trackedCalendar = calendar;
        calendar.addEventListener("rangestart", (event) => {
          pendingSingleDate = event.detail;
        });
        calendar.addEventListener("rangeend", () => {
          pendingSingleDate = null;
        });
      };
      picker.addEventListener("click", () => {
        this._datePickerOpen = true;
        void trackSingleDate();
      });
      picker.addEventListener("picker-closed", () => {
        this._datePickerOpen = false;
        pendingSingleDate = null;
        if (this._datePickerRenderDue) this._render();
      });
      let pendingRange = null;
      picker.addEventListener("value-changed", (event) => {
        const value = event.detail && event.detail.value || {};
        pendingRange = {
          start: value.startDate,
          end: value.endDate,
          compare: range.compare,
        };
        const singleDate = pendingSingleDate;
        pendingSingleDate = null;
        queueMicrotask(() => {
          if (!pendingRange) return;
          const dateKey = singleDate instanceof Date && !Number.isNaN(singleDate.getTime())
            ? singleDate.toISOString().slice(0, 10)
            : "";
          const selectedRange = dateKey
            ? this._boundedPresetRange(dateKey, dateKey, range.compare)
            : pendingRange;
          pendingRange = null;
          this._selectRange(selectedRange, "");
        });
      });
      picker.addEventListener("preset-selected", (event) => {
        if (!pendingRange) return;
        pendingSingleDate = null;
        const selectedRange = pendingRange;
        pendingRange = null;
        const presetKey = STOCK_RANGE_KEYS[event.detail && event.detail.index] || "";
        this._selectRange(selectedRange, presetKey);
      });
      this.shadowRoot.querySelector("[data-range-picker-host]").append(picker);
      const openPicker = () => {
        this._datePickerOpen = true;
        picker.open();
        void trackSingleDate();
      };
      const rangeOpen = this.shadowRoot.querySelector("[data-range-open]");
      rangeOpen.addEventListener("click", openPicker);
      rangeOpen.addEventListener("keydown", (event) => {
        if (event.key === "Enter" || event.key === " ") {
          event.preventDefault();
          openPicker();
        }
      });
      for (const element of this.shadowRoot.querySelectorAll("[data-range-action]")) {
        element.addEventListener("click", (event) => {
          event.stopPropagation();
          if (element.hasAttribute("disabled")) return;
          const action = element.dataset.rangeAction;
          if (action === "compare") {
            this._selectRange({ ...range, compare: !range.compare });
          } else if (action === "download") {
            if (hasData) this._downloadCsv(range);
          } else {
            this._shiftRange(action);
          }
        });
      }
    }

    _rangeAction({ action, icon, label, disabled = false }) {
      return `<ha-icon-button data-range-${action} data-range-action="${action}" aria-label="${this._escape(label)}" title="${this._escape(label)}"${disabled ? " disabled" : ""}><ha-icon icon="${icon}"></ha-icon></ha-icon-button>`;
    }

    _rangeMenuItem({ action, icon, label, disabled = false }) {
      return `<ha-dropdown-item data-range-${action} data-range-action="${action}"${disabled ? " disabled" : ""}>
        <ha-icon slot="icon" icon="${icon}"></ha-icon>
        ${this._escape(label)}
      </ha-dropdown-item>`;
    }

    _selectRange(range, presetKey = this._rangePresetKey) {
      this._rangePresetKey = presetKey;
      if (presetKey) {
        localStorage.setItem(RANGE_PRESET_KEY, presetKey);
      } else {
        localStorage.removeItem(RANGE_PRESET_KEY);
      }
      this._scheduleLoadingIndicator();
      setDashboardRange(this._boundedRange(validRange(range)));
    }

    _scheduleLoadingIndicator() {
      this._finishRangeLoading();
      this._rangeLoadingTimer = setTimeout(() => {
        this._rangeLoadingTimer = 0;
        this._rangeLoading = true;
        this._render();
      }, 200);
      this._rangeLoadingStopTimer = setTimeout(() => {
        this._finishRangeLoading();
        this._render();
      }, 5_000);
      queueMicrotask(() => {
        this._rangeCanComplete = true;
      });
    }

    _finishRangeLoading() {
      clearTimeout(this._rangeLoadingTimer);
      clearTimeout(this._rangeLoadingStopTimer);
      this._rangeLoadingTimer = 0;
      this._rangeLoadingStopTimer = 0;
      this._rangeLoading = false;
      this._rangeCanComplete = false;
    }

    _shiftRange(action) {
      const range = validRange(this._dashboardRange);
      const { startKey, endKey, days } = this._calendarRange(range);
      const type = this._selectedRangeType(range);
      if (action === "previous") {
        this._selectRange(type.wholeMonths
          ? this._shiftWholeMonthRange(range, -type.months)
          : type.name === "week"
            ? this._shiftWeekRange(range, -1)
          : this._previousRange(range));
        return;
      }
      if (action === "next") {
        this._selectRange(type.wholeMonths
          ? this._shiftWholeMonthRange(range, type.months)
          : type.name === "week"
            ? this._shiftWeekRange(range, 1)
          : this._rangeFromDateKeys(
            this._shiftDateKey(endKey, 1),
            this._shiftDateKey(endKey, days),
            range.compare,
          ));
        return;
      }
      const todayKey = this._chartDateKey(Date.now());
      this._selectRange(
        this._boundedPresetRange(todayKey, todayKey, range.compare),
        "today",
      );
    }

    _shiftWholeMonthRange(range, months) {
      const { startKey } = this._calendarRange(range);
      const shiftedStart = this._shiftMonthKey(startKey, months);
      return this._boundedPresetRange(
        shiftedStart,
        this._shiftMonthKey(shiftedStart, Math.abs(months) - 1, true),
        range.compare,
      );
    }

    _shiftWeekRange(range, weeks) {
      const { startKey } = this._calendarRange(range);
      const shiftedStart = this._shiftDateKey(startKey, weeks * 7);
      return this._boundedPresetRange(
        shiftedStart,
        this._shiftDateKey(shiftedStart, 6),
        range.compare,
      );
    }

    _selectedRangeType(range) {
      const presetTypes = {
        this_week: { name: "week", wholeMonths: false, months: 0 },
        this_month: { name: "month", wholeMonths: true, months: 1 },
        this_quarter: { name: "quarter", wholeMonths: true, months: 3 },
        this_year: { name: "year", wholeMonths: true, months: 12 },
        "now-12m": { name: "12month", wholeMonths: true, months: 12 },
      };
      return presetTypes[this._rangePresetKey] || this._stockRangeType(range);
    }

    _stockRangeType(range) {
      const { startKey, endKey, days } = this._calendarRange(range);
      const start = this._dateKeyParts(startKey);
      const end = this._dateKeyParts(endKey);
      const wholeMonths = start.day === 1
        && end.day === this._daysInMonth(end.year, end.month);
      if (wholeMonths) {
        const months = (end.year - start.year) * 12 + end.month - start.month + 1;
        if (months === 1) return { name: "month", wholeMonths: true, months };
        if (months === 3 && (start.month - 1) % 3 === 0) {
          return { name: "quarter", wholeMonths: true, months };
        }
        if (months === 12 && start.month === 1 && start.year === end.year) {
          return { name: "year", wholeMonths: true, months };
        }
        return { name: months === 12 ? "12month" : "months", wholeMonths: true, months };
      }
      const weekday = new Date(`${startKey}T00:00:00Z`).getUTCDay();
      return {
        name: days === 7 && weekday === this._firstWeekdayIndex() ? "week" : days === 1 ? "day" : "other",
        wholeMonths: false,
        months: 0,
      };
    }

    _stockRangeDisplay(range) {
      const { startKey, endKey } = this._calendarRange(range);
      const type = this._stockRangeType(range);
      const locale = this._locale();
      const format = (key, options) => new Intl.DateTimeFormat(locale, {
        timeZone: this._timeZone(),
        ...options,
      }).format(new Date(this._zonedTimestamp(key, 12)));
      let title;
      if (type.name === "year") {
        title = format(startKey, { year: "numeric" });
      } else if (type.name === "month") {
        title = format(startKey, { month: "long" });
      } else if (type.wholeMonths) {
        title = `${format(startKey, { month: "short" })}–${format(endKey, { month: "short" })}`;
      } else if (startKey === endKey) {
        title = format(startKey, { month: "short", day: "numeric" });
      } else {
        title = `${format(startKey, { month: "short", day: "numeric" })}–${format(endKey, { month: "short", day: "numeric" })}`;
      }
      const startYear = this._dateKeyParts(startKey).year;
      const endYear = this._dateKeyParts(endKey).year;
      const currentYear = this._dateKeyParts(this._chartDateKey(Date.now())).year;
      const subtitle = type.name !== "year" && (startYear !== currentYear || endYear !== startYear)
        ? startYear === endYear ? String(startYear) : `${startYear}–${endYear}`
        : "";
      return { title, subtitle };
    }

    _stockRanges() {
      const todayKey = this._chartDateKey(Date.now());
      const today = this._dateKeyParts(todayKey);
      const weekday = new Date(`${todayKey}T00:00:00Z`).getUTCDay();
      const weekStart = this._shiftDateKey(
        todayKey,
        -((weekday - this._firstWeekdayIndex() + 7) % 7),
      );
      const quarterMonth = Math.floor((today.month - 1) / 3) * 3 + 1;
      const quarterStart = `${today.year}-${String(quarterMonth).padStart(2, "0")}-01`;
      const presets = [
        ["today", "Today", todayKey, todayKey],
        ["yesterday", "Yesterday", this._shiftDateKey(todayKey, -1), this._shiftDateKey(todayKey, -1)],
        ["this_week", "This week", weekStart, this._shiftDateKey(weekStart, 6)],
        ["this_month", "This month", this._monthStartKey(todayKey), this._monthEndKey(todayKey)],
        ["this_quarter", "This quarter", quarterStart, this._shiftMonthKey(quarterStart, 2, true)],
        ["this_year", "This year", `${today.year}-01-01`, `${today.year}-12-31`],
        ["now-7d", "Last 7 days", this._shiftDateKey(todayKey, -7), todayKey],
        ["now-30d", "Last 30 days", this._shiftDateKey(todayKey, -30), todayKey],
        ["now-365d", "Last 365 days", this._shiftDateKey(todayKey, -365), todayKey],
        ["now-12m", "Last 12 months", this._shiftMonthKey(this._monthStartKey(todayKey), -11), this._monthEndKey(todayKey)],
      ];
      return Object.fromEntries(presets.map(([key, fallback, startKey, endKey]) => {
        const bounded = this._boundedPresetRange(startKey, endKey);
        return [
          this._presetLabel(key, fallback),
          [new Date(bounded.start), new Date(bounded.end)],
        ];
      }));
    }

    _boundedPresetRange(startKey, endKey, compare = false) {
      const todayKey = this._chartDateKey(Date.now());
      let start = this._historyStartKey && startKey < this._historyStartKey
        ? this._historyStartKey
        : startKey;
      const end = endKey > todayKey ? todayKey : endKey;
      if (start > end) start = end;
      return this._rangeFromDateKeys(start, end, compare);
    }

    _dateKeyParts(value) {
      const [year, month, day] = String(value).split("-").map(Number);
      return { year, month, day };
    }

    _daysInMonth(year, month) {
      return new Date(Date.UTC(year, month, 0)).getUTCDate();
    }

    _monthStartKey(value) {
      const { year, month } = this._dateKeyParts(value);
      return `${year}-${String(month).padStart(2, "0")}-01`;
    }

    _monthEndKey(value) {
      const { year, month } = this._dateKeyParts(value);
      return `${year}-${String(month).padStart(2, "0")}-${String(this._daysInMonth(year, month)).padStart(2, "0")}`;
    }

    _shiftMonthKey(value, months, end = false) {
      const { year, month } = this._dateKeyParts(value);
      const date = new Date(Date.UTC(year, month - 1 + months, 1));
      const shiftedYear = date.getUTCFullYear();
      const shiftedMonth = date.getUTCMonth() + 1;
      const day = end ? this._daysInMonth(shiftedYear, shiftedMonth) : 1;
      return `${shiftedYear}-${String(shiftedMonth).padStart(2, "0")}-${String(day).padStart(2, "0")}`;
    }

    _firstWeekdayIndex() {
      const configured = this._hass && this._hass.locale && this._hass.locale.first_weekday;
      const weekdays = ["sunday", "monday", "tuesday", "wednesday", "thursday", "friday", "saturday"];
      if (weekdays.includes(configured)) return weekdays.indexOf(configured);
      if (configured === "language" && typeof Intl.Locale === "function") {
        try {
          return new Intl.Locale(this._locale()).weekInfo.firstDay % 7;
        } catch (_error) {
          return 1;
        }
      }
      return 1;
    }

    _locale() {
      return this._hass && this._hass.locale && this._hass.locale.language
        || navigator.language
        || "en";
    }

    _stockLabel(key, fallback) {
      const path = `ui.panel.lovelace.components.energy_period_selector.${key}`;
      return String(this._hass && this._hass.localize && this._hass.localize(path)
        || this._label(key, fallback));
    }

    _commonLabel(key, fallback) {
      const path = `ui.common.${key}`;
      return String(this._hass && this._hass.localize && this._hass.localize(path)
        || fallback);
    }

    _presetLabel(key, fallback) {
      const path = `ui.components.date-range-picker.ranges.${key}`;
      return String(this._hass && this._hass.localize && this._hass.localize(path)
        || fallback);
    }

    _attachResizeObserver() {
      if (this._resizeObserver || typeof ResizeObserver !== "function") return;
      this._resizeObserver = new ResizeObserver(() => this._measure());
      this._resizeObserver.observe(this);
      queueMicrotask(() => this._measure());
    }

    _measure() {
      const width = this.offsetWidth || document.documentElement.clientWidth;
      const narrow = width < 425;
      const collapseButtons = width < 275;
      this.toggleAttribute("narrow", narrow);
      if (narrow === this._narrow && collapseButtons === this._collapseButtons) return;
      this._narrow = narrow;
      this._collapseButtons = collapseButtons;
      this._render();
    }

    _boundedRange(range) {
      const { startKey: requestedStart, endKey: requestedEnd, days } = this._calendarRange(range);
      const todayKey = this._chartDateKey(Date.now());
      const firstKey = this._historyStartKey && this._historyStartKey < todayKey
        ? this._historyStartKey
        : todayKey;
      let startKey = requestedStart;
      let endKey = requestedEnd;
      if (endKey > todayKey) {
        endKey = todayKey;
        if (!["this_week", "this_month", "this_quarter", "this_year", "now-12m"]
          .includes(this._rangePresetKey)) {
          startKey = this._shiftDateKey(todayKey, 1 - days);
        }
      }
      if (this._historyStartKey && startKey < firstKey) {
        startKey = firstKey;
        endKey = this._shiftDateKey(firstKey, days - 1);
      }
      if (endKey > todayKey) endKey = todayKey;
      return this._rangeFromDateKeys(startKey, endKey, range.compare);
    }

    async _loadHistoryBounds() {
      if (
        this._historyBoundsLoaded
        || this._historyBoundsLoading
        || !this._dashboardConfig.api_path
      ) return;
      clearTimeout(this._historyBoundsReloadTimer);
      this._historyBoundsReloadTimer = 0;
      this._historyBoundsLoading = true;
      try {
        const payload = await this._loadRetainedInsights();
        const sources = [...(payload.items || []), ...(payload.whole_house || [])]
          .filter((item) => (
            !this._dashboardConfig.entry_id
            || item.entry_id === this._dashboardConfig.entry_id
          ));
        const dates = sources.flatMap((item) => (
          (item.daily_totals || []).map((row) => String(row.date || ""))
        )).filter((date) => /^\d{4}-\d{2}-\d{2}$/.test(date));
        this._historyStartKey = dates.length
          ? dates.reduce((earliest, date) => date < earliest ? date : earliest)
          : this._chartDateKey(Date.now());
        this._historyBoundsLoaded = true;
        this._render();
      } catch (_error) {
        this._historyBoundsReloadTimer = setTimeout(() => {
          this._historyBoundsReloadTimer = 0;
          if (this.isConnected && !this._historyBoundsLoaded) this._render();
        }, 5_000);
        return;
      } finally {
        this._historyBoundsLoading = false;
      }
    }

    _downloadCsv(range) {
      const items = [];
      const labelCounts = new Map();
      const keyCounts = new Map();
      for (const series of dashboardSeries.values()) {
        for (const item of series) {
          if (item && item.name && Array.isArray(item.points) && item.points.length) {
            const labelCount = (labelCounts.get(item.name) || 0) + 1;
            const baseKey = item.series_id || item.entity_id || `series:${items.length}`;
            const keyCount = (keyCounts.get(baseKey) || 0) + 1;
            labelCounts.set(item.name, labelCount);
            keyCounts.set(baseKey, keyCount);
            items.push({
              item,
              key: `${baseKey}:${keyCount}`,
              label: labelCount === 1 ? item.name : `${item.name} (${labelCount})`,
            });
          }
        }
      }
      const exportTime = (point) => point.source_time ?? point.time;
      const times = [...new Set(items.flatMap(({ item }) => (
        item.points.map(exportTime)
      )))].sort((left, right) => left - right);
      const values = new Map(items.map(({ key, item }) => [
        key,
        new Map(item.points.map((point) => [exportTime(point), point.value])),
      ]));
      const csvValue = (value) => `"${String(value ?? "").replaceAll('"', '""')}"`;
      const rows = [
        ["Timestamp", ...items.map(({ label }) => label)].map(csvValue).join(","),
        ...times.map((time) => [
          new Date(time).toISOString(),
          ...items.map(({ key }) => values.get(key).get(time) ?? ""),
        ].map(csvValue).join(",")),
      ];
      const url = URL.createObjectURL(new Blob([`${rows.join("\r\n")}\r\n`], {
        type: "text/csv;charset=utf-8",
      }));
      const link = document.createElement("a");
      link.href = url;
      link.download = `circuitsetup-energy-${range.start.slice(0, 10)}-${range.end.slice(0, 10)}.csv`;
      link.click();
      setTimeout(() => URL.revokeObjectURL(url), 0);
    }

    async _ensureNativeDatePicker() {
      const required = [
        "ha-date-range-picker",
        "ha-dropdown",
        "ha-dropdown-item",
        "ha-ripple",
        "ha-spinner",
      ];
      if (
        required.every((tag) => customElements.get(tag))
        || this._datePickerLoading
        || !window.loadCardHelpers
      ) return;
      this._datePickerLoading = true;
      try {
        const helpers = await window.loadCardHelpers();
        helpers.createCardElement({ type: "energy-date-selection" });
        await Promise.all(required.map((tag) => customElements.whenDefined(tag)));
        this._render();
      } catch (_error) {
        this._datePickerLoading = false;
      }
    }
  }

  class CircuitSetupEnergyAnalyzerContextGraph extends DashboardCardBase {
    constructor() {
      super();
      this._history = null;
      this._comparisonHistory = null;
      this._historyKey = "";
      this._historyError = "";
      this._historyLoadedAt = 0;
      this._historyRefreshDue = false;
      this._historyRefreshInFlight = false;
    }

    _render() {
      if (!this.shadowRoot || !this._dashboardConfig || !this._hass) return;
      const config = this._dashboardConfig;
      const entities = this._resolvedEntities(config);
      this._resolvedEntityKey = entities.map((item) => item.entity).join(",");
      if ((config.water_contexts || []).length && !entities.some((item) => item.axis === "right")) {
        this.style.display = "none";
        this.shadowRoot.innerHTML = "";
        this._publishDashboardSeries([]);
        return;
      }
      this.style.display = "";
      this._ensureHistory(entities);
      const range = validRange(this._dashboardRange);
      const currentSeries = this._mainsAwareSeries(
        this._history,
        entities,
        Date.parse(range.start),
        config.y_axis_label,
      );
      const previousRange = this._previousRange(range);
      const currentStart = Date.parse(range.start);
      const currentDuration = Date.parse(range.end) - currentStart;
      const previousStart = Date.parse(previousRange.start);
      const previousDuration = Date.parse(previousRange.end) - previousStart;
      const comparisonSeries = range.compare
        ? this._mainsAwareSeries(
          this._comparisonHistory,
          entities,
          Date.parse(previousRange.start),
          config.y_axis_label,
        ).map((item) => ({
          ...item,
          name: `${item.name} (${this._label("previous", "previous")})`,
          line_style: "dashed",
          points: item.points.map((point) => ({
            ...point,
            source_time: point.time,
            time: currentStart + (
              (point.time - previousStart) / Math.max(previousDuration, 1)
            ) * currentDuration,
          })),
        }))
        : [];
      const series = [...currentSeries, ...comparisonSeries];
      const leftSeries = series.find((item) => item.axis !== "right");
      const rightSeries = series.find((item) => item.axis === "right");
      const chart = series.length
        ? this._chartSvg(series, {
          graph_window_start: range.start,
          graph_window_end: range.end,
          y_axis_label: config.y_axis_label || (leftSeries && leftSeries.unit) || "W",
          ...(rightSeries ? { right_y_axis_label: rightSeries.unit || this._label("temperature", "Temperature") } : {}),
        })
        : `<p class="muted">${this._escape(this._historyError || this._label("no_history", "No history is available for this period."))}</p>`;
      this.shadowRoot.innerHTML = `
        <ha-card>
          <style>${this._styles()}</style>
          <div class="dashboard-card">
            <h2>${this._escape(config.title || "")}</h2>
            ${chart}
          </div>
        </ha-card>
      `;
      this._publishDashboardSeries(series);
      this._attachChartInspectors();
    }

    _mainsAwareSeries(payload, entities, rangeStart, targetUnit) {
      const raw = this._dashboardHistorySeries(payload, entities, rangeStart);
      const normalizedSources = this._normalizedPowerFactorSeries(
        this._normalizedVoltageSeries(this._normalizedCurrentSeries(raw)),
      );
      const powerNormalizedSources = this._normalizedPowerSeries(normalizedSources, targetUnit);
      const grouped = this._groupDashboardHistorySeries(powerNormalizedSources, entities);
      const directPower = grouped.filter((item) => item.series_id === "mains:power");
      const calculated = this._calculatedMainsPowerSeries(powerNormalizedSources, entities);
      const powerSeries = directPower.length
        ? directPower
        : calculated
          ? [{
            ...calculated,
            series_id: "mains:power",
          }]
          : [];
      return this._normalizedPowerSeries([
        ...grouped.filter((item) => item.series_id !== "mains:power" && !item.hidden),
        ...powerSeries,
      ], targetUnit);
    }

    _normalizedPowerSeries(series, targetUnit = "") {
      const wattsPerUnit = { W: 1, kW: 1000, MW: 1000000, mW: 0.001 };
      const target = series.find((item) => item.axis !== "right" && wattsPerUnit[item.unit]);
      const normalizedUnit = wattsPerUnit[targetUnit] ? targetUnit : target && target.unit;
      if (!normalizedUnit) return series;
      return series.map((item) => {
        const scale = item.axis !== "right" && wattsPerUnit[item.unit];
        const factor = scale ? scale / wattsPerUnit[normalizedUnit] : 1;
        return factor === 1 ? item : {
          ...item,
          unit: normalizedUnit,
          points: item.points.map((point) => ({
            ...point,
            value: Number.isFinite(point.value) ? point.value * factor : point.value,
          })),
        };
      });
    }

    _normalizedCurrentSeries(series) {
      const ampsPerUnit = { A: 1, mA: 0.001, kA: 1000 };
      return series.map((item) => {
        const factor = item.series_id === "mains:current" && ampsPerUnit[item.unit];
        if (!factor) return item;
        return {
          ...item,
          unit: "A",
          points: item.points.map((point) => ({
            ...point,
            value: Number.isFinite(point.value) ? point.value * factor : point.value,
          })),
        };
      });
    }

    _normalizedVoltageSeries(series) {
      const voltsPerUnit = { V: 1, mV: 0.001, kV: 1000 };
      return series.map((item) => {
        const factor = item.series_id === "mains:voltage" && voltsPerUnit[item.unit];
        if (!factor) return item;
        return {
          ...item,
          unit: "V",
          points: item.points.map((point) => ({
            ...point,
            value: Number.isFinite(point.value) ? point.value * factor : point.value,
          })),
        };
      });
    }

    _normalizedPowerFactorSeries(series) {
      return series.map((item) => {
        if (item.series_id !== "mains:power_factor") return item;
        const percent = String(item.unit || "").includes("%");
        return {
          ...item,
          unit: "",
          points: item.points.map((point) => {
            const normalized = Number.isFinite(point.value) && (percent || point.value > 1 && point.value <= 100)
              ? point.value / 100
              : point.value;
            return {
              ...point,
              value: Number.isFinite(normalized) && Math.abs(normalized) <= 1 ? normalized : null,
            };
          }),
        };
      });
    }

    _calculatedMainsPowerSeries(series, configuredEntities = []) {
      const currents = series.filter((item) => item.series_id === "mains:current");
      const volts = series.filter((item) => item.series_id === "mains:voltage");
      const factors = series.filter((item) => item.series_id === "mains:power_factor");
      for (const seriesId of ["mains:current", "mains:voltage", "mains:power_factor"]) {
        const expected = configuredEntities.filter((item) => item.series_id === seriesId).length;
        const available = series.filter((item) => item.series_id === seriesId).length;
        if (expected && available !== expected) return null;
      }
      if (!currents.length || !volts.length || !factors.length) return null;
      const timestamps = [...new Set(series.flatMap((item) => item.points.map((point) => point.time)))]
        .sort((left, right) => left - right);
      const indexes = new Map(series.map((item) => [item, 0]));
      const latest = new Map();
      const points = [];
      for (const time of timestamps) {
        for (const item of [...currents, ...volts, ...factors]) {
          let index = indexes.get(item);
          while (index < item.points.length && item.points[index].time <= time) {
            latest.set(item, item.points[index].value);
            index += 1;
          }
          indexes.set(item, index);
        }
        let power = 0;
        const legAware = [currents, volts, factors].some((values) => values.some((value) => value.leg));
        for (let index = 0; index < currents.length; index += 1) {
          const current = latest.get(currents[index]);
          const voltageItem = this._pairedSourceValue(currents[index], index, volts, currents.length, legAware);
          const factorItem = this._pairedSourceValue(currents[index], index, factors, currents.length, legAware);
          const voltage = voltageItem && latest.get(voltageItem);
          const factor = factorItem && latest.get(factorItem);
          if (!Number.isFinite(current) || !Number.isFinite(voltage) || !Number.isFinite(factor)) {
            power = Number.NaN;
            break;
          }
          power += current * voltage * factor;
        }
        points.push({ time, value: Number.isFinite(power) ? power : null });
      }
      return points.length
        ? {
          entity_id: "mains:calculated_power",
          series_id: "mains:calculated_power",
          name: "Mains total power (calculated)",
          unit: "W",
          axis: "left",
          points: this._boundedChartPoints(points),
        }
        : null;
    }

    _resolvedEntities(config) {
      const entities = (config.entities || []).filter((item) => item && item.entity);
      const powerEntities = [];
      const flowEntities = [];
      for (const context of config.water_contexts || []) {
        const state = this._state(context.correlation_entity);
        const raw = state && state.attributes && state.attributes.flow_sensor_entities;
        const flows = (Array.isArray(raw) ? raw : typeof raw === "string" ? [raw] : [])
          .filter((entityId) => typeof entityId === "string" && entityId);
        if (!flows.length) continue;
        powerEntities.push(...(context.power_entities || []).map((entity) => ({
          entity,
          name: `${context.name} power`,
          series_id: context.series_id || `water:${context.name}`,
          axis: "left",
        })));
        flowEntities.push(...flows.map((entity) => ({
          entity,
          name: this._friendlyEntityName(entity),
          axis: "right",
        })));
      }
      return [...new Map([...entities, ...powerEntities, ...flowEntities]
        .map((item) => [item.entity, item])).values()];
    }

    _ensureHistory(entities) {
      const range = validRange(this._dashboardRange);
      const key = `${range.start}:${range.end}:${range.compare}:${entities.map((item) => item.entity).join(",")}`;
      if (!entities.length) return;
      if (key === this._historyKey) {
        this._refreshHistoryTail(range, entities, key);
        return;
      }
      this._historyKey = key;
      this._historyRefreshDue = false;
      this._historyLoadedAt = Date.now();
      const entityIds = entities.map((item) => item.entity);
      const previousRange = this._previousRange(range);
      const requests = [
        this._historyRequest(range.start, range.end, entityIds),
        range.compare
          ? this._historyRequest(
            previousRange.start,
            previousRange.end,
            entityIds,
          )
          : Promise.resolve([]),
      ];
      Promise.allSettled(requests).then(([history, comparison]) => {
        if (this._historyKey !== key) return;
        this._history = history.status === "fulfilled" ? history.value : [];
        this._comparisonHistory = comparison.status === "fulfilled" ? comparison.value : [];
        this._historyError = history.status === "fulfilled"
          ? ""
          : this._label("no_history", "No history is available for this period.");
        this._historyLoadedAt = Date.now();
        this._render();
      });
    }

    _refreshHistoryTail(range, entities, key) {
      if (!this._historyRefreshDue || this._historyRefreshInFlight) return;
      this._historyRefreshDue = false;
      this._historyRefreshInFlight = true;
      const statisticsLatest = this._latestHistoryTime(this._history, true);
      const latest = Number.isFinite(statisticsLatest)
        ? statisticsLatest
        : this._latestHistoryTime(this._history);
      const start = new Date(Math.max(
        Date.parse(range.start),
        Number.isFinite(latest) ? latest - 1_000 : Date.parse(range.start),
      )).toISOString();
      this._historyRequest(
        start,
        range.end,
        entities.map((item) => item.entity),
        this._calendarRange(range).days,
      )
        .then((tail) => {
          if (this._historyKey !== key) return;
          this._history = this._mergeHistory(this._history, tail);
          this._historyError = "";
          this._historyRefreshDue = false;
          this._historyLoadedAt = Date.now();
          this._render();
        })
        .catch(() => {
          if (this._historyKey === key) this._historyRefreshDue = true;
        })
        .finally(() => {
          this._historyRefreshInFlight = false;
        });
    }

    _latestHistoryTime(payload, statisticsOnly = false) {
      return Math.max(...(payload || []).flatMap((group) => (
        (Array.isArray(group) ? group : [group])
          .filter((row) => !statisticsOnly || row && row.statistics_period)
          .map((row) => Date.parse(row && (row.last_changed || row.last_updated) || ""))
      )).filter(Number.isFinite), Number.NEGATIVE_INFINITY);
    }

    _mergeHistory(current, tail) {
      const byEntity = new Map();
      for (const payload of [current, tail]) {
        for (const group of payload || []) {
          let entityId = "";
          for (const row of (Array.isArray(group) ? group : [group]).filter(Boolean)) {
            entityId = row.entity_id || entityId;
            const time = Date.parse(row.last_changed || row.last_updated || "");
            if (!entityId || !Number.isFinite(time)) continue;
            if (!byEntity.has(entityId)) byEntity.set(entityId, new Map());
            byEntity.get(entityId).set(time, { ...row, entity_id: entityId });
          }
        }
      }
      return [...byEntity.values()].map((rows) => (
        [...rows.entries()]
          .sort(([left], [right]) => left - right)
          .map(([, row]) => row)
      ));
    }

    _refreshLiveData() {
      const { startKey, endKey } = this._calendarRange();
      const todayKey = this._chartDateKey(Date.now());
      if (
        startKey <= todayKey
        && endKey >= todayKey
        && Date.now() - this._historyLoadedAt >= 60_000
      ) {
        this._historyRefreshDue = true;
      }
      return this._historyRefreshDue;
    }

    _shouldRenderForHassUpdate({ liveRange, liveDataChanged }) {
      const entityKey = this._resolvedEntities(this._dashboardConfig)
        .map((item) => item.entity)
        .join(",");
      return entityKey !== this._resolvedEntityKey
        || liveRange
          && liveDataChanged
          && !this.shadowRoot.querySelector('[data-chart-tooltip][aria-hidden="false"]');
    }

  }

  class CircuitSetupEnergyAnalyzerSummary extends DashboardCardBase {
    disconnectedCallback() {
      clearTimeout(this._todayTimer);
      this._todayRequest = null;
      super.disconnectedCallback();
    }

    async _loadTodaySummary() {
      if (!this.isConnected || !this._hass?.callApi) return;
      const params = new URLSearchParams({ view: "summary" });
      if (this._dashboardConfig.entry_id) params.set("entry_id", this._dashboardConfig.entry_id);
      const path = (this._dashboardConfig.api_path || "circuitsetup_energy_analyzer/appliance_insights") + "?" + params;
      const today = this._chartDateKey(Date.now());
      if (this._todayPath !== path || this._todayDate !== today) {
        this._todayRequest = null;
        this._todayPayload = null;
        this._todayLoaded = 0;
        this._todayFailed = false;
      }
      this._todayDate = today;
      if (this._todayRequest || this._todayPath === path && Date.now() - this._todayLoaded < 30000) return;
      const request = {};
      this._todayRequest = request;
      this._todayPath = path;
      try {
        const payload = await this._hass.callApi("GET", path);
        if (this._todayRequest !== request) return;
        if (payload?.status !== "ok" || !Array.isArray(payload.meters)) throw new Error("Invalid summary");
        this._todayPayload = payload;
        this._todayFailed = false;
      } catch (_) {
        if (this._todayRequest !== request) return;
        this._todayPayload = null;
        this._todayFailed = true;
      } finally {
        if (this._todayRequest === request) {
          this._todayRequest = null;
          this._todayLoaded = Date.now();
          clearTimeout(this._todayTimer);
          this._todayTimer = setTimeout(() => {
            if (this.isConnected) this._render();
          }, 30000);
          this._render();
        }
      }
    }

    _renderTodaySummary() {
      this._loadTodaySummary();
      const meters = this._todayPayload?.meters || [];
      const body = this._todayFailed
        ? `<p role="status">${this._escape(this._label("summary_unavailable", "Today's summary is unavailable."))}</p><button type="button" data-retry-summary>${this._escape(this._label("retry", "Try again"))}</button>`
        : !meters.length
          ? `<p role="status">${this._escape(this._label("summary_learning", "Learning normal use. A comparable same-time baseline is not yet available."))}</p>`
          : meters.map(meter => `<section data-today-meter="${this._escape(meter.entry_id)}">
              <h3>${this._escape(this._label(meter.scope === "whole_home_measured" ? "whole_home_measured" : "monitored_circuits", meter.scope === "whole_home_measured" ? "Whole-home measured energy" : "Monitored circuits only"))}</h3>
              <strong>${this._escape(this._formatValue(meter.energy_kwh, "kWh"))}</strong>
              ${Number.isFinite(meter.change_percent) ? `<span> · ${this._escape(this._formatValue(meter.change_percent, "%"))} ${this._escape(this._label("versus_normal_now", "versus normal by now"))}</span>` : ""}
              ${meter.status === "partial" ? `<p class="muted">${this._escape(this._label("summary_partial", "Partial measured coverage. Some sources are unavailable."))}</p>` : ""}
              <p>${Number.isFinite(meter.normal_energy_kwh) && Number.isFinite(meter.change_percent)
                ? this._escape(this._labelFormat("normal_energy_now", "Normal by now — {energy}", {energy:this._formatValue(meter.normal_energy_kwh, "kWh")}))
                : this._escape(meter.explanation || this._label("summary_learning", "Learning normal use. A comparable same-time baseline is not yet available."))}</p>
              ${(meter.contributors || []).length ? `<h3>${this._escape(this._label("largest_measured_changes", "Largest measured circuit changes"))}</h3><p class="muted">${this._escape(this._label("summary_changes_scope", "Circuit changes can offset each other and do not add up to the home total."))}</p>` : ""}
              ${(meter.contributors || []).slice(0, 3).map(item => `<div class="summary-contributor"><a href="${this._escape(item.detail_path)}"><strong>${this._escape(item.display_name)}</strong></a> · ${item.change_kwh > 0 ? "+" : ""}${this._escape(this._formatValue(item.change_kwh, "kWh"))}<p class="muted">${this._escape(item.explanation || "")}</p></div>`).join("")}
            </section>`).join("");
      this.shadowRoot.innerHTML = `<ha-card><style>${this._styles()} .summary-contributor { margin-top: 12px; } .summary-contributor p { margin-top: 4px; }</style><div class="dashboard-card" data-today-summary><h2>${this._escape(this._label("today_measured_summary", "Today's measured summary"))}</h2><p class="muted">${this._escape(this._label("summary_today_only", "Since midnight, excluding estimated loads."))}</p>${body}</div></ha-card>`;
      this.shadowRoot.querySelector("[data-retry-summary]")?.addEventListener("click", () => {
        this._todayLoaded = 0;
        this._render();
      });
    }

    _shouldRenderForHassUpdate() {
      return true;
    }

    _render() {
      if (!this.shadowRoot || !this._dashboardConfig || !this._hass) return;
      if (this._dashboardConfig.today_summary === true) {
        this._renderTodaySummary();
        return;
      }
      const config = this._dashboardConfig;
      const compactLinks = (config.links || []).length && !(config.entities || []).length;
      this.shadowRoot.innerHTML = `
        <ha-card>
          <style>${this._styles()}</style>
          <div class="dashboard-card">
            <h2>${this._escape(config.title || "")}</h2>
            ${config.description ? `<p class="muted">${this._escape(config.description)}</p>` : ""}
            <div class="summary-list${compactLinks ? " compact-links" : ""}">
              ${(config.entities || []).map((item) => {
                const state = this._state(item.entity);
                const unit = this._unit(item.entity);
                const monetary = state && state.attributes && state.attributes.device_class === "monetary"
                  || unit === this._currencyCode();
                const numeric = this._number(item.entity);
                const value = Number.isFinite(numeric)
                  ? this._formatValue(numeric, monetary ? "currency" : unit)
                  : state ? String(state.state) : this._label("unavailable", "Unavailable");
                return `<button type="button" class="summary-row" data-summary-entity="${this._escape(item.entity)}"><strong>${this._escape(item.name || this._friendlyEntityName(item.entity))}</strong><span>${this._escape(value)}</span></button>`;
              }).join("")}
              ${(config.links || []).map((item) => `<a class="summary-link" href="${this._escape(item.path)}"><strong>${this._escape(item.name)}</strong><ha-icon icon="mdi:chevron-right"></ha-icon></a>`).join("")}
            </div>
          </div>
        </ha-card>
      `;
      for (const row of this.shadowRoot.querySelectorAll("[data-summary-entity]")) {
        row.addEventListener("click", () => this.dispatchEvent(new CustomEvent("hass-more-info", {
          bubbles: true,
          composed: true,
          detail: { entityId: row.dataset.summaryEntity },
        })));
      }
    }
  }

  class CircuitSetupEnergyAnalyzerHouseFlow extends DashboardCardBase {
    constructor() {
      super();
      this._contributionMode = "energy";
      this._rollingContributionByCircuit = {};
      this._rangeSummary = {};
      this._contributionLoadKey = "";
      this._rangeTotalsDateKey = "";
      this._rangeTotalsRolloverReloadKey = "";
      this._rangeTotalsReloadTimer = 0;
      this._historicalAmpsKey = "";
      this._historicalAmpsSeries = null;
      this._historicalAmpsLoading = false;
      this._historicalAmpsRefreshTimer = 0;
      this._handleDashboardData = () => this._render();
    }

    connectedCallback() {
      super.connectedCallback();
      window.addEventListener(DATA_EVENT, this._handleDashboardData);
    }

    disconnectedCallback() {
      clearTimeout(this._rangeTotalsReloadTimer);
      clearTimeout(this._historicalAmpsRefreshTimer);
      window.removeEventListener(DATA_EVENT, this._handleDashboardData);
      super.disconnectedCallback();
    }

    _shouldRenderForHassUpdate() {
      return true;
    }

    _render() {
      if (!this.shadowRoot || !this._dashboardConfig || !this._hass) return;
      const config = this._dashboardConfig;
      if (
        config.mode !== "mains"
        && config.api_path
        && !this._contributionLoadKey
      ) {
        this._loadRangeTotals();
      }
      const mains = config.primary_mains || {};
      const appliances = (config.appliances || []).map((item) => this._applianceState(item));
      const contributionAppliances = this._contributionAppliances(appliances);
      const circuitPower = this._completeCircuitTotal(appliances, (item) => item.power);
      const knownPower = this._number(mains.monitored_power_entity)
        ?? circuitPower;
      const housePower = this._circuitPower(mains) ?? knownPower;
      const unassignedPower = this._number(mains.balance_power_entity);
      const coverage = this._number(mains.monitored_coverage_entity);
      const runningCount = appliances.filter((item) => item.running).length;
      if (config.mode !== "mains") this._observeAttention();
      const applianceLiveTotals = this._applianceLiveTotals(config.appliances);
      const mainsLiveTotals = this._liveRangeTotals(
        mains.daily_energy_usage_entity,
        mains.cost_today_entity,
      );
      const rangeSummary = this._mergeRangeTotals(this._rangeSummary, {
        energy: mainsLiveTotals.energy ?? applianceLiveTotals.energy,
        cost: mainsLiveTotals.cost ?? applianceLiveTotals.cost,
      });
      const energyToday = rangeSummary.energy ?? null;
      const costToday = rangeSummary.cost ?? null;
      const averageEnergy = config.primary_mains && mains.average_kwh_per_day_entity
        ? this._number(mains.average_kwh_per_day_entity)
        : null;
      const averageCost = config.primary_mains && mains.average_cost_per_day_entity
        ? this._number(mains.average_cost_per_day_entity)
        : null;
      const { days } = this._calendarRange();
      const averageScale = days > 1 ? days : 1;
      const includesToday = this._rangeIncludesToday();
      const ampsSeries = this._dashboardSeries("mains:current") || this._historicalAmpsSeries;
      if (!includesToday && !ampsSeries) this._ensureHistoricalAmps();
      const circuitAmps = this._completeCircuitTotal(appliances, (item) => this._circuitAmps(item));
      const liveAmps = this._circuitAmps(mains) ?? circuitAmps;
      const ampsValue = includesToday ? liveAmps : this._seriesAverage(ampsSeries);
      const ampsLabel = includesToday
        ? this._label("amps_now", "Amps Now")
        : `${this._label("average_amps", "Average Amps")} (${this._rangeLabel()})`;
      const hasAmpSource = Boolean(
        (mains.current_entities || []).length
        || this._powerEntityIds(mains).length
          && (mains.voltage_entities || []).length
          && (mains.power_factor_entities || []).length
        || appliances.some((item) => (
          (item.current_entities || []).length
          || this._powerEntityIds(item).length
            && (item.voltage_entities || []).length
            && (item.power_factor_entities || []).length
        )),
      );
      const hasPowerSource = Boolean(
        mains.monitored_power_entity
        || this._powerEntityIds(mains).length
          || (mains.current_entities || []).length
          && (mains.voltage_entities || []).length
          && (mains.power_factor_entities || []).length
        || appliances.some((item) => (
          this._powerEntityIds(item).length
          || (item.current_entities || []).length
            && (item.voltage_entities || []).length
            && (item.power_factor_entities || []).length
        )),
      );
      const healthState = this._state(config.setup_health_entity);
      const attrs = healthState?.attributes || {};
      const codes = [attrs.primary_issue, ...(attrs.issues || []).map(issue => issue.issue)].filter(Boolean);
      const learning = codes.includes("learning") && codes.every(code => code === "learning");
      const setupReady = attrs.ready ?? (String(healthState?.state).toLowerCase() === "ready");
      const title = learning ? this._label("learning_normal_use", "Learning normal use")
        : this._label(setupReady ? "setup_ready" : "setup_attention", setupReady ? "Setup ready" : "Setup needs attention");
      const setup = healthState ? `
        <${learning ? "div" : 'button type="button" data-setup-health'} class="banner ${setupReady || learning ? "ready" : ""}">
          <strong>${this._escape(title)}</strong>
          <span>${this._escape(String(learning ? attrs.reason || healthState.state : healthState.state))}</span>
        </${learning ? "div" : "button"}>
      ` : "";
      const rangeLabel = this._rangeLabel();
      const homeContent = config.mode === "mains" ? "" : `
        <div class="kpis">
          ${hasPowerSource ? this._metricHtml(this._label("power_now", "Power Now"), housePower, "W") : ""}
          ${hasAmpSource ? this._metricHtml(ampsLabel, ampsValue, "A") : ""}
          ${this._metricHtml(`${this._label("energy", "Energy")} (${rangeLabel})`, energyToday, "kWh", Number.isFinite(averageEnergy) ? averageEnergy * averageScale : null, days)}
          ${this._metricHtml(`${this._label("cost", "Cost")} (${rangeLabel})`, costToday, "currency", Number.isFinite(averageCost) ? averageCost * averageScale : null, days)}
          ${this._metricHtml(this._label("running", "Running"), runningCount, "")}
          ${this._issuesMetric(this._isTodayRange())}
        </div>
        ${this._contributionHtml(contributionAppliances)}
      `;
      const nilm = config.mode === "mains" ? `
        <div class="kpis">
          ${mains.monitored_coverage_entity ? this._metricHtml(this._label("known_load_coverage", "Known load coverage"), coverage, "%") : ""}
          ${mains.monitored_power_entity ? this._metricHtml(this._label("known_monitored_load", "Known monitored load"), knownPower, this._unit(mains.monitored_power_entity, "W")) : ""}
          ${mains.balance_power_entity ? this._metricHtml(this._label("unassigned_load", "Unassigned load"), unassignedPower, this._unit(mains.balance_power_entity, "W")) : ""}
          ${mains.nilm_unknown_loads_entity ? this._metricHtml(this._label("unknown_loads", "Unidentified loads"), this._number(mains.nilm_unknown_loads_entity), "") : ""}
          ${mains.nilm_signature_count_entity ? this._metricHtml(this._label("signatures", "Detected signatures"), this._number(mains.nilm_signature_count_entity), "") : ""}
          ${mains.solar_surplus_power_entity ? this._metricHtml(this._label("solar_surplus", "Solar surplus"), this._number(mains.solar_surplus_power_entity), this._unit(mains.solar_surplus_power_entity, "W")) : ""}
          ${mains.solar_flow_status_entity ? this._statusMetric(this._label("solar_flow", "Solar flow"), mains.solar_flow_status_entity) : ""}
          ${mains.utility_comparison_status_entity ? this._statusMetric(this._label("utility_comparison", "Utility comparison"), mains.utility_comparison_status_entity) : ""}
        </div>
        ${(config.secondary_mains || []).length ? `<section>
          <h3>${this._escape(this._label("additional_mains", "Additional mains channels"))}</h3>
          <div class="kpis">
            ${(config.secondary_mains || []).map((item) => this._metricHtml(item.name, this._circuitPower(item), "W")).join("")}
          </div>
        </section>` : ""}
      ` : "";
      this.shadowRoot.innerHTML = `
        <ha-card>
          <style>${this._styles()}
            .home-summary .kpis { border: 1px solid var(--divider-color, #d8dee6); border-radius: 8px; gap: 0; grid-template-columns: repeat(auto-fit, minmax(128px, 1fr)); overflow: hidden; }
            .home-summary .metric { background: transparent; border: 0; border-left: 1px solid var(--divider-color, #d8dee6); border-radius: 0; padding: 14px; }
            .home-summary [data-issues-link] { color: inherit; text-decoration: underline; }
            .home-summary .metric:first-child { border-left: 0; }
            @media (max-width: 700px) { .home-summary .kpis { grid-template-columns: repeat(2, minmax(0, 1fr)); } .home-summary .metric { border-bottom: 1px solid var(--divider-color, #d8dee6); } }
          </style>
          <div class="dashboard-card home-summary">
            <h2>${this._escape(config.title || "Energy")}</h2>
            ${setup}
            ${config.mode === "mains" ? nilm : ""}
            ${homeContent}
          </div>
        </ha-card>
      `;
      this.shadowRoot.querySelector("[data-retry-issues]")?.addEventListener("click", () => this._attention?.refresh());
      const setupButton = this.shadowRoot.querySelector("[data-setup-health]");
      if (setupButton) setupButton.addEventListener("click", () => this._navigate(config.setup_health_path));
      for (const tile of this.shadowRoot.querySelectorAll("[data-appliance-id]")) {
        tile.addEventListener("click", () => {
          const item = appliances.find((candidate) => candidate.circuit_id === tile.dataset.applianceId);
          this._navigate(item && item.detail_path);
        });
      }
      for (const button of this.shadowRoot.querySelectorAll("[data-contribution-mode]")) {
        button.addEventListener("click", () => {
          this._contributionMode = button.dataset.contributionMode;
          this._render();
        });
      }
      this._attachChartInspectors();
    }

    _historicalAmpCircuits() {
      const mains = this._dashboardConfig.primary_mains;
      const hasMainsSources = mains && (
        (mains.current_entities || []).length
        || this._powerEntityIds(mains).length
          && (mains.voltage_entities || []).length
          && (mains.power_factor_entities || []).length
      );
      return hasMainsSources
        ? [mains, ...(this._dashboardConfig.appliances || [])]
        : (this._dashboardConfig.appliances || []);
    }

    _historicalAmpConfigs(circuit) {
      return [
        ["power", "mains:power"],
        ["current", "mains:current"],
        ["voltage", "mains:voltage"],
        ["power_factor", "mains:power_factor"],
      ].flatMap(([role, series_id]) => this._sourceEntries(circuit, role).map((source) => ({
        entity: source.entity,
        role,
        series_id,
        leg: source.leg,
      })));
    }

    _historySourceValue(config, state) {
      const value = Number.parseFloat(String(state ?? ""));
      if (!Number.isFinite(value)) return null;
      const unit = this._unit(config.entity);
      const factors = {
        power: { W: 1, kW: 1000, MW: 1000000, mW: 0.001 },
        current: { A: 1, mA: 0.001, kA: 1000 },
        voltage: { V: 1, mV: 0.001, kV: 1000 },
      }[config.role];
      if (factors) return value * (factors[unit] ?? 1);
      const normalized = unit.toLowerCase().includes("%") || value > 1 && value <= 100
        ? value / 100
        : value;
      return Math.abs(normalized) <= 1 ? normalized : null;
    }

    _historySourceSeries(payload, configs, rangeStart) {
      const configByEntity = new Map(configs.map((config) => [config.entity, config]));
      const parsed = [];
      for (const group of Array.isArray(payload) ? payload : []) {
        const rows = Array.isArray(group) ? group : [group];
        const entityId = rows.find((row) => row && row.entity_id)?.entity_id;
        const config = configByEntity.get(entityId);
        if (!config) continue;
        const points = rows.flatMap((row) => {
          const time = Date.parse(row.last_changed || row.last_updated || "");
          const value = this._historySourceValue(config, row.state);
          return Number.isFinite(time)
            ? [{ time: Math.max(rangeStart, time), value: Number.isFinite(value) ? value : null }]
            : [];
        });
        if (points.length) parsed.push({ ...config, points: this._boundedChartPoints(points) });
      }
      return parsed;
    }

    _sumHistoricalSeries(series) {
      if (!series.length) return null;
      const timestamps = [...new Set(series.flatMap((item) => item.points.map((point) => point.time)))]
        .sort((left, right) => left - right);
      const indexes = new Map(series.map((item) => [item, 0]));
      const latest = new Map();
      const points = [];
      for (const time of timestamps) {
        for (const item of series) {
          let index = indexes.get(item);
          while (index < item.points.length && item.points[index].time <= time) {
            latest.set(item, item.points[index].value);
            index += 1;
          }
          indexes.set(item, index);
        }
        const values = series.map((item) => latest.get(item));
        points.push({
          time,
          value: values.every(Number.isFinite)
            ? values.reduce((total, value) => total + value, 0)
            : null,
        });
      }
      return points.length
        ? {
          entity_id: "mains:current",
          series_id: "mains:current",
          name: "Mains total amps",
          unit: "A",
          points: this._boundedChartPoints(points),
        }
        : null;
    }

    _hasUsableHistoricalSeries(series) {
      return Boolean(series?.points?.some((point) => Number.isFinite(point.value)));
    }

    _derivedHistoricalAmpsSeries(series, configs) {
      const powers = series.filter((item) => item.series_id === "mains:power");
      const volts = series.filter((item) => item.series_id === "mains:voltage");
      const factors = series.filter((item) => item.series_id === "mains:power_factor");
      for (const [seriesId, role] of [
        ["mains:power", "power"],
        ["mains:voltage", "voltage"],
        ["mains:power_factor", "power_factor"],
      ]) {
        const expected = configs.filter((item) => item.role === role).length;
        const available = series.filter((item) => item.series_id === seriesId).length;
        if (expected && available !== expected) return null;
      }
      if (!powers.length || !volts.length || !factors.length) return null;
      const timestamps = [...new Set(series.flatMap((item) => item.points.map((point) => point.time)))]
        .sort((left, right) => left - right);
      const indexes = new Map(series.map((item) => [item, 0]));
      const latest = new Map();
      const points = [];
      const legAware = [powers, volts, factors].some((values) => values.some((value) => value.leg));
      for (const time of timestamps) {
        for (const item of [...powers, ...volts, ...factors]) {
          let index = indexes.get(item);
          while (index < item.points.length && item.points[index].time <= time) {
            latest.set(item, item.points[index].value);
            index += 1;
          }
          indexes.set(item, index);
        }
        let amps = 0;
        for (let index = 0; index < powers.length; index += 1) {
          const power = latest.get(powers[index]);
          const voltageSource = this._pairedSourceValue(powers[index], index, volts, powers.length, legAware);
          const factorSource = this._pairedSourceValue(powers[index], index, factors, powers.length, legAware);
          const voltage = voltageSource && latest.get(voltageSource);
          const factor = factorSource && latest.get(factorSource);
          if (!Number.isFinite(power) || !Number.isFinite(voltage) || !Number.isFinite(factor) || voltage <= 0 || factor === 0) {
            amps = Number.NaN;
            break;
          }
          amps += power / (voltage * factor);
        }
        points.push({ time, value: Number.isFinite(amps) ? amps : null });
      }
      return points.length
        ? {
          entity_id: "mains:current",
          series_id: "mains:current",
          name: "Mains total amps (calculated)",
          unit: "A",
          points: this._boundedChartPoints(points),
        }
        : null;
    }

    _historicalCircuitAmpsSeries(payload, circuit, rangeStart) {
      const configs = this._historicalAmpConfigs(circuit);
      const series = this._historySourceSeries(payload, configs, rangeStart);
      const currentSeries = series.filter((item) => item.series_id === "mains:current");
      const expectedCurrent = configs.filter((item) => item.role === "current").length;
      const direct = expectedCurrent && currentSeries.length === expectedCurrent
        ? this._sumHistoricalSeries(currentSeries)
        : null;
      return this._hasUsableHistoricalSeries(direct)
        ? direct
        : this._derivedHistoricalAmpsSeries(series, configs);
    }

    _ensureHistoricalAmps() {
      if (this._historicalAmpsLoading || typeof this._hass.callApi !== "function") return;
      const range = validRange(this._dashboardRange);
      const circuits = this._historicalAmpCircuits();
      const configs = circuits.flatMap((circuit) => this._historicalAmpConfigs(circuit));
      const entityIds = [...new Set(configs.map((config) => config.entity))];
      const key = `${range.start}|${range.end}|${entityIds.join(",")}`;
      if (key === this._historicalAmpsKey) return;
      clearTimeout(this._historicalAmpsRefreshTimer);
      this._historicalAmpsRefreshTimer = 0;
      this._historicalAmpsKey = key;
      this._historicalAmpsSeries = null;
      if (!entityIds.length) return;
      this._historicalAmpsLoading = true;
      this._historyRequest(range.start, range.end, entityIds).then((payload) => {
        if (this._historicalAmpsKey !== key) return;
        const circuitSeries = circuits
          .map((circuit) => this._historicalCircuitAmpsSeries(payload, circuit, Date.parse(range.start)));
        const hasMainsSources = circuits[0] === this._dashboardConfig.primary_mains;
        const mainsSeries = hasMainsSources ? circuitSeries[0] : null;
        const fallbackCircuits = hasMainsSources ? circuits.slice(1) : circuits;
        const fallbackSeries = hasMainsSources ? circuitSeries.slice(1) : circuitSeries;
        const fallback = fallbackSeries.length === fallbackCircuits.length
          && fallbackSeries.every((series) => this._hasUsableHistoricalSeries(series))
          ? this._sumHistoricalSeries(fallbackSeries)
          : null;
        this._historicalAmpsSeries = this._hasUsableHistoricalSeries(mainsSeries)
          ? mainsSeries
          : fallback;
      }).catch(() => {
        if (this._historicalAmpsKey === key) {
          this._historicalAmpsSeries = null;
          this._historicalAmpsRefreshTimer = setTimeout(() => {
            this._historicalAmpsRefreshTimer = 0;
            if (this._historicalAmpsKey === key) {
              this._historicalAmpsKey = "";
              if (this.isConnected) this._render();
            }
          }, 5_000);
        }
      }).finally(() => {
        this._historicalAmpsLoading = false;
        if (this.isConnected) this._render();
      });
    }

    _metricHtml(label, value, unit, average = null, averageDays = 1) {
      const period = averageDays > 1
        ? ` (${averageDays} ${this._label("days", "days")})`
        : "";
      return `<div class="metric"><span>${this._escape(label)}</span><strong>${this._escape(this._formatValue(value, unit))}</strong>${Number.isFinite(average) ? `<small>${this._escape(this._label("average", "Average"))}: ${this._escape(this._formatValue(average, unit))}${this._escape(period)}</small>` : ""}</div>`;
    }

    _dashboardSeries(seriesId) {
      for (const series of dashboardSeries.values()) {
        const match = series.find((item) => item.series_id === seriesId);
        if (match) return match;
      }
      return null;
    }

    _seriesAverage(series) {
      const points = series && series.points || [];
      if (!points.length) return null;
      const range = validRange(this._dashboardRange);
      const rangeStart = Date.parse(range.start);
      const rangeEnd = this._rangeIncludesToday(range)
        ? Math.min(Date.parse(range.end), Date.now())
        : Date.parse(range.end);
      let weightedTotal = 0;
      let duration = 0;
      for (let index = 0; index < points.length; index += 1) {
        const start = Math.max(rangeStart, points[index].time);
        const end = Math.min(rangeEnd, points[index + 1]?.time ?? rangeEnd);
        if (end <= start || !Number.isFinite(points[index].value)) continue;
        weightedTotal += points[index].value * (end - start);
        duration += end - start;
      }
      return duration ? weightedTotal / duration : null;
    }

    _statusMetric(label, entityId) {
      const state = this._state(entityId);
      const value = state && !["unknown", "unavailable", ""].includes(String(state.state).toLowerCase())
        ? String(state.state)
        : this._label("unavailable", "Unavailable");
      return `<div class="metric"><span>${this._escape(label)}</span><strong>${this._escape(value)}</strong></div>`;
    }

    _contributionAppliances(appliances) {
      return appliances.map((appliance) => {
        const rolling = this._mergeRangeTotals(
          this._rollingContributionByCircuit[appliance.circuit_id],
          this._liveRangeTotals(
            appliance.energy_today_entity,
            appliance.cost_today_entity,
          ),
        );
        return {
          ...appliance,
          energy: rolling.energy ?? null,
          cost: rolling.cost ?? null,
        };
      });
    }

    async _loadRangeTotals() {
      clearTimeout(this._rangeTotalsReloadTimer);
      this._rangeTotalsReloadTimer = 0;
      const appliances = this._dashboardConfig.appliances || [];
      const mains = this._dashboardConfig.primary_mains || {};
      const range = validRange(this._dashboardRange);
      const { startKey, endKey } = this._calendarRange(range);
      const todayKey = this._chartDateKey(Date.now());
      const key = `${range.start}:${range.end}:${todayKey}`;
      const rolloverReload = this._rangeTotalsRolloverReloadKey === key;
      this._contributionLoadKey = key;
      this._rangeTotalsDateKey = todayKey;
      let insights;
      try {
        insights = await this._loadRetainedInsights() || {};
      } catch (_error) {
        if (this._contributionLoadKey === key) {
          this._contributionLoadKey = "";
          this._rangeTotalsReloadTimer = setTimeout(() => {
            this._rangeTotalsReloadTimer = 0;
            if (this.isConnected && !this._contributionLoadKey) this._render();
          }, 5_000);
        }
        return;
      }
      if (this._contributionLoadKey !== key) return;
      const retainedItems = (insights.items || []).filter((item) => (
        !this._dashboardConfig.entry_id || item.entry_id === this._dashboardConfig.entry_id
      ));
      this._rollingContributionByCircuit = Object.fromEntries(appliances.map((appliance) => {
        const retained = retainedItems.find((item) => (
          item.circuit_id === appliance.circuit_id || item.appliance_key === appliance.circuit_id
        ));
        return [
          appliance.circuit_id,
          this._retainedRangeTotals(retained, startKey, endKey, todayKey),
        ];
      }));
      const retainedMains = (insights.whole_house || []).find((item) => (
        (!this._dashboardConfig.entry_id || item.entry_id === this._dashboardConfig.entry_id)
        && (!mains.circuit_id || item.circuit_id === mains.circuit_id)
      ));
      const retainedMainsTotals = this._retainedRangeTotals(
        retainedMains,
        startKey,
        endKey,
        todayKey,
      );
      const retainedApplianceTotal = (key) => startKey < todayKey
        ? this._completeCircuitTotal(
          appliances,
          (appliance) => this._rollingContributionByCircuit[appliance.circuit_id]?.[key],
        )
        : undefined;
      this._rangeSummary = {
        energy: retainedMainsTotals.energy ?? retainedApplianceTotal("energy"),
        cost: retainedMainsTotals.cost ?? retainedApplianceTotal("cost"),
      };
      const completedDayKey = this._shiftDateKey(todayKey, -1);
      const retainedAppliances = appliances.map((appliance) => retainedItems.find((item) => (
        item.circuit_id === appliance.circuit_id || item.appliance_key === appliance.circuit_id
      )));
      const retainedSources = [
        ...(retainedMains ? [retainedMains] : []),
        ...(Number.isFinite(retainedMainsTotals.energy) && Number.isFinite(retainedMainsTotals.cost)
          ? retainedAppliances.filter(Boolean)
          : retainedAppliances),
      ];
      const completedDayReady = retainedSources.length > 0 && retainedSources.every((item) => (
        item && (item.daily_totals || []).some((row) => String(row.date) === completedDayKey)
      ));
      const rolloverWindowOpen = Date.now() <= this._zonedTimestamp(todayKey) + 15 * 60_000;
      if (
        startKey <= completedDayKey
        && endKey >= completedDayKey
        && !completedDayReady
        && (!rolloverReload || rolloverWindowOpen)
      ) {
        this._rangeTotalsRolloverReloadKey = key;
        this._rangeTotalsReloadTimer = setTimeout(() => {
          this._rangeTotalsReloadTimer = 0;
          if (!this.isConnected) return;
          this._contributionLoadKey = "";
          this._render();
        }, 30_000);
      } else {
        this._rangeTotalsRolloverReloadKey = "";
      }
      this._render();
    }

    _refreshLiveData() {
      const todayKey = this._chartDateKey(Date.now());
      const changed = this._rangeTotalsDateKey && this._rangeTotalsDateKey !== todayKey;
      if (changed) {
        this._contributionLoadKey = "";
        this._rollingContributionByCircuit = {};
        this._rangeSummary = {};
      }
      return changed;
    }

  }

  class CircuitSetupEnergyAnalyzerHvacAssociations extends DashboardCardBase {
    constructor() {
      super();
      this._associationPayload = null;
      this._associationLoadKey = "";
      this._associationRequest = null;
      this._associationError = false;
      this._associationStateKey = "";
      this._associationEntityIds = [];
      this._associationRevisionEntityIds = [];
      this._associationEventUnsubscribe = null;
      this._handleAssociationEvent = (event) => {
        if (!this.isConnected) return;
        const entryId = String(this._dashboardConfig.entry_id || "");
        if (entryId && String(event.data?.entry_id || "") !== entryId) return;
        this._associationPayload = null;
        this._associationLoadKey = "";
        this._associationRequest = null;
        this._associationError = false;
        this._render();
      };
    }

    connectedCallback() {
      super.connectedCallback();
      this._subscribeAssociationUpdates();
    }

    disconnectedCallback() {
      this._unsubscribeAssociationUpdates();
      super.disconnectedCallback();
    }

    _unsubscribeAssociationUpdates() {
      const subscription = this._associationEventUnsubscribe;
      this._associationEventUnsubscribe = null;
      if (subscription) {
        Promise.resolve(subscription)
          .then((unsubscribe) => unsubscribe())
          .catch(() => {});
      }
    }

    set hass(value) {
      super.hass = value;
      this._subscribeAssociationUpdates();
    }

    get hass() {
      return super.hass;
    }

    _subscribeAssociationUpdates() {
      const connection = this._hass?.connection;
      if (
        this._associationRevisionEntityIds.length
        || this._associationEventUnsubscribe
        || !this.isConnected
        || typeof connection?.subscribeEvents !== "function"
      ) return;
      this._associationEventUnsubscribe = connection.subscribeEvents(
        this._handleAssociationEvent,
        HVAC_ASSOCIATION_EVENT,
      );
    }

    _associationKey(config = this._dashboardConfig) {
      const path = String(config.api_path || "");
      const entryId = String(config.entry_id || "");
      return entryId ? `${path}${path.includes("?") ? "&" : "?"}entry_id=${encodeURIComponent(entryId)}` : path;
    }

    setConfig(config) {
      this._associationPayload = null;
      this._associationLoadKey = "";
      this._associationRequest = null;
      this._associationError = false;
      this._associationStateKey = "";
      this._associationRevisionEntityIds = Array.isArray(config.revision_entities)
        ? config.revision_entities.filter(Boolean)
        : [];
      if (this._associationRevisionEntityIds.length) {
        this._unsubscribeAssociationUpdates();
      }
      this._associationEntityIds = [...this._associationRevisionEntityIds];
      super.setConfig(config);
      this._subscribeAssociationUpdates();
    }

    _referencedStateKey() {
      const hasNumber = (value) => value !== null
        && value !== undefined
        && value !== ""
        && Number.isFinite(Number(value));
      return this._associationEntityIds.map((entityId) => {
        const state = this._state(entityId);
        const attributes = state?.attributes || {};
        const rawState = String(state?.state || "").trim().toLowerCase();
        const value = this._associationRevisionEntityIds.includes(entityId)
          ? attributes.hvac_association_revision
          : {
            available: Boolean(rawState) && !["unknown", "unavailable"].includes(rawState),
            capabilities: [
              "current_temperature",
              "temperature",
              "target_temp_low",
              "target_temp_high",
            ].filter((name) => hasNumber(attributes[name])),
            state_number: hasNumber(state?.state),
            hvac_action: String(attributes.hvac_action || "").trim().toLowerCase(),
            temperature_unit: String(attributes.temperature_unit || ""),
          };
        return `${entityId}:${JSON.stringify(value ?? null)}`;
      }).join("|");
    }

    _shouldRenderForHassUpdate() {
      const key = this._referencedStateKey();
      const changed = key !== this._associationStateKey;
      this._associationStateKey = key;
      if (changed) {
        this._associationPayload = null;
        this._associationLoadKey = "";
        this._associationRequest = null;
        this._associationError = false;
      }
      return changed;
    }

    async _loadAssociations() {
      const apiPathWithEntryId = this._associationKey();
      if (!apiPathWithEntryId || this._associationRequest || this._associationLoadKey === apiPathWithEntryId) return;
      this._associationLoadKey = apiPathWithEntryId;
      const request = this._hass.callApi("GET", apiPathWithEntryId);
      this._associationRequest = request;
      try {
        const payload = await request;
        if (this._associationRequest !== request) return;
        this._associationPayload = payload && Array.isArray(payload.items) ? payload : { items: [] };
        this._associationEntityIds = [...new Set([
          ...this._associationRevisionEntityIds,
          ...this._associationPayload.items.flatMap((item) => [
            item.thermostat_entity_id,
            item.temperature_entity_id,
          ]),
        ].filter(Boolean))];
        this._associationError = false;
        this._associationStateKey = this._referencedStateKey();
      } catch (_error) {
        if (this._associationRequest !== request) return;
        this._associationError = true;
      } finally {
        if (this._associationRequest === request) this._associationRequest = null;
      }
      this._render();
    }

    _responseText(value) {
      if (value === null || value === undefined || value === "") return this._label("not_available", "—");
      const displayed = Number(value);
      if (!Number.isFinite(displayed)) return this._label("not_available", "—");
      return `${new Intl.NumberFormat(undefined, { maximumFractionDigits: 1 }).format(displayed)} min`;
    }

    _modeTile(item, modeName, mode) {
      const score = Number(mode.score);
      const ready = mode.status === "ready" && Number.isFinite(score);
      const clampedScore = Math.max(0, Math.min(200, score));
      const status = String(mode.status || "learning");
      const statusText = this._label(status, {
        provisional: "Building weather baseline",
        no_weather_data: "Waiting for outdoor temperature",
        no_data: "Waiting for HVAC runtime",
        tracking: "Tracking thermostat response",
      }[status] || "Learning");
      const scoreText = ready ? `${new Intl.NumberFormat(undefined, { maximumFractionDigits: 1 }).format(score)}%` : statusText;
      const recent = this._responseText(mode.recent_runtime_minutes);
      const baseline = this._responseText(mode.baseline_runtime_minutes);
      const modeLabel = this._label(modeName, modeName[0].toUpperCase() + modeName.slice(1));
      const ariaLabel = `${item.appliance_name}, ${item.thermostat_name || item.thermostat_entity_id}, ${modeLabel}, ${scoreText}, ${recent}`;
      const trend = String(mode.trend || "");
      const trendText = trend ? this._label(trend, trend) : this._label(ready ? "stable" : status, ready ? "Stable" : statusText);
      const attribution = mode.attribution === "gas_furnace_proxy"
        ? "Gas heat: supporting blower attribution."
        : mode.supporting_blower_ids?.length || item.appliance_profile === "hvac_blower" && modeName === "cooling"
          ? this._label("supporting_blower", "Cooling blower supports air handling; the compressor drives temperature change.")
          : "";
      return `<section class="mode-card ${ready ? "ready" : "learning"}" data-mode="${this._escape(modeName)}">
        <h3>${this._escape(modeLabel)}</h3>
        <div class="gauge-wrap">
          <svg viewBox="0 0 120 70" role="img" aria-label="${this._escape(ariaLabel)}">
            <path class="gauge-track" pathLength="100" d="M10 60 A50 50 0 0 1 110 60"></path>
            ${ready ? `<path class="gauge-value ${this._escape(modeName)}" pathLength="100" stroke-dasharray="${clampedScore / 2} 100" d="M10 60 A50 50 0 0 1 110 60"></path>` : ""}
            <path class="gauge-baseline" d="M60 8 L60 16"></path>
          </svg>
          <strong>${this._escape(scoreText)}</strong>
        </div>
        <dl><div><dt>${this._escape(this._label("recent_response", "Recent response"))}</dt><dd>${this._escape(recent)}</dd></div><div><dt>${this._escape(this._label("learned_baseline", "Learned baseline"))}</dt><dd>${this._escape(baseline)}</dd></div></dl>
        <p class="trend">${this._escape(trendText)}</p>
        ${attribution ? `<p class="attribution">${this._escape(attribution)}</p>` : ""}
      </section>`;
    }

    _associationTile(item) {
      const thermostat = item.thermostat_name || item.thermostat_entity_id;
      const modes = Object.entries(item.modes || {}).filter(([, mode]) => mode?.applicable !== false);
      return `<a class="association" data-hvac-association data-thermostat="${this._escape(item.thermostat_entity_id)}" href="${this._escape(item.detail_path || "#")}">
        <header><span><ha-icon icon="mdi:hvac"></ha-icon>${this._escape(item.appliance_name)}</span><span class="association-arrow" aria-hidden="true">→</span><span><ha-icon icon="mdi:thermostat"></ha-icon>${this._escape(thermostat)}</span></header>
        ${item.temperature_name ? `<p class="sensor">${this._escape(this._labelFormat("mapped_temperature", "Indoor temperature: {name}", { name: item.temperature_name }))}</p>` : ""}
        <p class="status ${this._escape(item.status || "learning")}">${this._escape(item.status === "needs_attention" ? this._label("needs_attention", "Needs attention") : item.status === "ready" ? this._label("ready", "Ready") : this._label("learning", "Learning"))}</p>
        <div class="mode-grid">${modes.map(([name, mode]) => this._modeTile(item, name, mode)).join("")}</div>
      </a>`;
    }

    _render() {
      if (!this.shadowRoot || !this._dashboardConfig || !this._hass) return;
      const payload = this._associationPayload;
      const loading = !payload && !this._associationError;
      const body = loading
        ? `<p class="muted" data-hvac-associations-loading>${this._escape(this._label("loading", "Loading…"))}</p>`
        : this._associationError
          ? `<div class="load-error"><p>${this._escape(this._label("load_error", "HVAC association data is temporarily unavailable."))}</p><button type="button" data-retry-hvac-associations>${this._escape(this._label("retry"))}</button></div>`
          : (() => {
              const items = (payload.items || []).filter((item) => !this._dashboardConfig.entry_id || item.entry_id === this._dashboardConfig.entry_id);
              return items.length
                ? `<div class="association-grid">${items.map((item) => this._associationTile(item)).join("")}</div>`
                : `<p class="muted" data-hvac-associations-empty>${this._escape(this._label("no_hvac_associations", "Link a thermostat in the appliance Advanced Settings, then update the generated dashboard."))}</p>`;
            })();
      this.shadowRoot.innerHTML = `<ha-card><style>${this._styles()}
        .association-grid { display: grid; gap: 16px; grid-template-columns: repeat(auto-fit, minmax(min(100%, 300px), 1fr)); }
        .association { background: var(--card-background-color, #fff); border: 1px solid var(--divider-color, #d8dee6); border-radius: 8px; color: inherit; display: grid; gap: 10px; min-width: 0; padding: 14px; text-decoration: none; }
        .association:hover { border-color: var(--primary-color, #0b6bcb); } .association:focus-visible, button:focus-visible { outline: 2px solid var(--primary-color, #0b6bcb); outline-offset: 3px; }
        .association header { align-items: center; display: flex; flex-wrap: wrap; gap: 8px; font-weight: 600; overflow-wrap: anywhere; } .association header span { align-items: center; display: inline-flex; gap: 4px; } .association-arrow { color: var(--secondary-text-color, #5b6470); }
        .sensor, .status, .trend, .attribution { margin: 0; overflow-wrap: anywhere; } .sensor, .trend, .attribution { color: var(--secondary-text-color, #5b6470); font-size: 13px; } .status { font-weight: 600; } .status.needs_attention { color: var(--warning-color, #a15c00); }
        .mode-grid { display: grid; gap: 12px; grid-template-columns: repeat(auto-fit, minmax(130px, 1fr)); } .mode-card { background: var(--secondary-background-color, #f4f6f8); border-radius: 6px; min-width: 0; padding: 10px; } .mode-card h3 { font-size: 14px; line-height: 20px; }
        .gauge-wrap { position: relative; } .gauge-wrap svg { display: block; margin: 4px auto -19px; max-width: 100%; } .gauge-track, .gauge-value { fill: none; stroke-width: 9; stroke-linecap: round; } .gauge-track { stroke: var(--divider-color, #d8dee6); } .gauge-value.heating { stroke: var(--warning-color, #b7791f); } .gauge-value.cooling { stroke: var(--primary-color, #0b6bcb); } .gauge-baseline { stroke: var(--secondary-text-color, #5b6470); stroke-width: 2; } .gauge-wrap strong { display: block; text-align: center; }
        dl { display: grid; gap: 4px; margin: 10px 0 0; } dl div { display: grid; gap: 1px; } dt { color: var(--secondary-text-color, #5b6470); font-size: 12px; } dd { margin: 0; overflow-wrap: anywhere; } .load-error { display: flex; align-items: center; flex-wrap: wrap; gap: 12px; } .load-error p { margin: 0; } .load-error button { background: var(--primary-color, #0b6bcb); border: 0; border-radius: 4px; color: var(--text-primary-color, #fff); cursor: pointer; font: inherit; padding: 8px 12px; }
      </style><div class="dashboard-card"><h2>${this._escape(this._dashboardConfig.title || this._label("hvac_associations_title", "HVAC & Thermostats"))}</h2>${body}</div></ha-card>`;
      const retry = this.shadowRoot.querySelector("[data-retry-hvac-associations]");
      if (retry) retry.addEventListener("click", () => { this._associationLoadKey = ""; this._associationError = false; this._loadAssociations(); this._render(); });
      if (loading) queueMicrotask(() => this._loadAssociations());
    }
  }

  class CircuitSetupEnergyAnalyzerApplianceGrid extends DashboardCardBase {
    constructor() {
      super();
      this._filter = "all";
      this._search = "";
      this._timelineSelection = "running";
      this._timelineKey = "";
      this._timelineRows = [];
      this._applianceRangeTotals = {};
      this._applianceRangeKey = "";
      this._applianceRangeRolloverReloadKey = "";
      this._applianceRangeReloadTimer = 0;
      this._liveApplianceTotalsKey = "";
      this._applianceTodayKey = "";
      this._applianceDateRolledOver = false;
    }

    connectedCallback() {
      super.connectedCallback();
      if (this._hass) this._render();
    }

    disconnectedCallback() {
      clearTimeout(this._applianceRangeReloadTimer);
      super.disconnectedCallback();
    }

    _refreshLiveData() {
      const todayKey = this._chartDateKey(Date.now());
      this._applianceDateRolledOver = Boolean(
        this._applianceTodayKey && this._applianceTodayKey !== todayKey,
      );
      this._applianceTodayKey = todayKey;
      const key = (this._dashboardConfig.appliances || []).flatMap((item) => [
        item.activity_entity,
        item.energy_today_entity,
        item.cost_today_entity,
      ]).filter(Boolean).map((entityId) => {
        const state = this._state(entityId);
        return `${entityId}:${state && state.state}:${state && state.last_changed}:${state && state.attributes && state.attributes.unit_of_measurement || ""}`;
      }).join("|");
      const changed = Boolean(this._liveApplianceTotalsKey && key !== this._liveApplianceTotalsKey);
      this._liveApplianceTotalsKey = key;
      return changed;
    }

    _shouldRenderForHassUpdate({ liveDataChanged }) {
      const dateRolledOver = this._applianceDateRolledOver;
      this._applianceDateRolledOver = false;
      return this._isTodayRange()
        || dateRolledOver
        || this._rangeIncludesToday() && liveDataChanged;
    }

    _filteredGridStatus(appliances, visible) {
      if (this._filter !== "attention") return "";
      if (this._attention?.failed) return this._issuesFailureHtml();
      const payload = this._attention?.payload;
      let message;
      if (!payload || payload.next_offset != null) {
        message = this._label("checking_issues", "Checking issues");
      } else if (appliances.some(item => item.unknown)) {
        message = this._label("unclassified_issues", "Some appliances could not be matched to a meter.");
      } else if (!visible.length) {
        message = this._label("no_grid_issues", "No current issues on these appliances.");
      }
      return message ? `<span role="status">${this._escape(message)}</span>` : "";
    }

    _render() {
      if (!this.shadowRoot || !this._dashboardConfig || !this._hass) return;
      const historical = !this._isTodayRange();
      if (historical) {
        if (this._filter !== "all") this._filter = "all";
        if (this._timelineSelection === "running") this._timelineSelection = "all";
        this._loadApplianceRangeTotals();
      } else if (this._timelineSelection === "all") {
        this._timelineSelection = "running";
      }
      const appliances = (this._dashboardConfig.appliances || []).map((item) => (
        this._applianceState(
          item,
          historical
            ? this._mergeRangeTotals(
              this._applianceRangeTotals[item.circuit_id] || { energy: null, cost: null },
              this._liveRangeTotals(
                item.energy_today_entity,
                item.cost_today_entity,
              ),
            )
            : null,
        )
      ));
      this._observeAttention();
      const payload = this._attention?.payload;
      for (const appliance of appliances) {
        const entry = appliance.entry_id
          || (appliance.detail_path && new URL(appliance.detail_path, window.location.origin).searchParams.get("entry_id"))
          || this._dashboardConfig.entry_id
          || (payload?.meters?.length === 1 && payload.meters[0].entry_id);
        appliance.issue = payload?.items.some(row => row.entry_id === entry
          && row.circuit_id === appliance.circuit_id && ["direct_meter", "mixed"].includes(row.source_type)) || false;
        appliance.unknown = !appliance.issue && (!entry || !payload || payload.next_offset != null);
      }
      const visible = appliances.filter((item) => (
        this._filter === "all"
          || this._filter === "running" && item.running
          || this._filter === "attention" && item.issue
      )).sort((left, right) => (
        Number(right.issue) - Number(left.issue)
          || Number(right.running) - Number(left.running)
          || (right.power || 0) - (left.power || 0)
          || String(left.name).localeCompare(String(right.name))
      ));
      const gridStatus = this._filteredGridStatus(appliances, visible);
      const filters = historical ? [] : [
        ["all", this._label("all", "All")],
        ["running", this._label("running", "Running")],
        ["attention", this._label("needs_attention", "Needs attention")],
      ];
      const areas = [...new Set(appliances.map((item) => item.area).filter(Boolean))].sort();
      const timelineRange = this._timelineRange();
      const singleDay = this._calendarRange().days === 1;
      const timelineEntities = this._selectedTimelineAppliances(appliances)
        .map((item) => item.activity_entity);
      this.shadowRoot.innerHTML = `
        <ha-card>
          <style>${this._styles()} .grid-status { grid-column: 1 / -1; }</style>
          <div class="dashboard-card">
            <h2>${this._escape(this._dashboardConfig.title || "Appliances")}</h2>
            <div class="controls"${historical ? "" : ` role="tablist" aria-label="${this._escape(this._dashboardConfig.title || "Appliances")}"`}>
              ${filters.map(([key, label]) => `<button type="button" class="control" role="tab" data-filter="${key}" aria-selected="${key === this._filter}">${this._escape(label)}</button>`).join("")}
              <input type="search" data-appliance-search value="${this._escape(this._search)}" aria-label="${this._escape(this._label("search", "Search appliances"))}" placeholder="${this._escape(this._label("search", "Search appliances"))}">
            </div>
            <div class="appliance-grid" data-columns="${Number(this._dashboardConfig.columns) === 2 ? 2 : 1}">
              ${gridStatus ? `<div class="grid-status">${gridStatus}</div>` : ""}
              ${visible.map((item) => this._tile(item, !this._matchesSearch(item), historical, singleDay)).join("")}
            </div>
            <section class="timeline">
              ${this._historyLink(timelineEntities, timelineRange.start, timelineRange.end, true)}
              <h3>${this._escape(this._label("run_timeline", "Run timeline"))}</h3>
              <div class="controls">
                <label>${this._escape(this._label("timeline_selection", "Timeline selection"))}
                  <select data-timeline-selection>
                    ${historical
                      ? `<option value="all">${this._escape(this._label("all", "All"))}</option>`
                      : `<option value="running">${this._escape(this._label("currently_running", "Currently running"))}</option>`}
                    ${areas.map((area) => `<option value="area:${this._escape(area)}">${this._escape(area)}</option>`).join("")}
                    ${appliances.map((item) => `<option value="${this._escape(item.circuit_id)}">${this._escape(item.name)}</option>`).join("")}
                  </select>
                </label>
              </div>
              ${this._timelineHtml(appliances)}
            </section>
          </div>
        </ha-card>
      `;
      this.shadowRoot.querySelector("[data-retry-issues]")?.addEventListener("click", () => this._attention.refresh());
      const select = this.shadowRoot.querySelector("[data-timeline-selection]");
      select.value = this._timelineSelection;
      select.addEventListener("change", () => {
        this._timelineSelection = select.value;
        this._timelineKey = "";
        this._ensureTimeline(appliances);
      });
      for (const button of this.shadowRoot.querySelectorAll("[data-filter]")) {
        button.addEventListener("click", () => {
          this._filter = button.dataset.filter;
          this._render();
        });
      }
      this.shadowRoot.querySelector("[data-appliance-search]").addEventListener("input", (event) => {
        this._search = event.target.value;
        for (const tile of this.shadowRoot.querySelectorAll("[data-appliance-id]")) {
          const item = appliances.find((candidate) => candidate.circuit_id === tile.dataset.applianceId);
          tile.hidden = !item || !this._matchesSearch(item);
        }
      });
      for (const tile of this.shadowRoot.querySelectorAll("[data-appliance-id]")) {
        tile.addEventListener("click", () => {
          const item = appliances.find((candidate) => candidate.circuit_id === tile.dataset.applianceId);
          this._navigate(item && item.detail_path);
        });
      }
      this._attachChartInspectors();
      this._ensureTimeline(appliances);
    }

    _matchesSearch(item) {
      const search = this._search.toLowerCase();
      return !search || `${item.name} ${item.area || ""}`.toLowerCase().includes(search);
    }

    _tile(item, hidden = false, historical = false, singleDay = false) {
      const powerUnit = this._unit((item.power_entities || [])[0], "W");
      const energyLabel = historical
        ? `${this._label("energy", "Energy")} ${this._rangeLabel()}`
        : this._label("energy_today", "Energy today");
      let status = item.running ? this._label("running", "Running") : this._label("idle", "Idle");
      if (item.issue) status = this._label("needs_attention", "Needs attention");
      if (item.unknown) status = this._attention?.failed
        ? this._label("issues_unavailable", "Issues unavailable")
        : this._label("checking_issues", "Checking issues");
      const learning = singleDay
        && String(item.health).toLowerCase() === "learning"
        && Number.isFinite(item.learningDaysComplete)
        && item.learningDaysComplete >= 0
        && Number.isFinite(item.learningDaysRequired)
        && item.learningDaysRequired > 0
        ? ` · ${this._labelFormat("learning_days_left", "{remaining} of {required} days left", {
          remaining: Math.max(0, Math.min(item.learningDaysRequired, item.learningDaysRequired - item.learningDaysComplete)),
          required: item.learningDaysRequired,
        })}`
        : "";
      return `<button type="button" class="appliance-tile" data-appliance-id="${this._escape(item.circuit_id)}"${hidden ? " hidden" : ""}>
        <span class="appliance-heading"><ha-icon icon="${this._escape(item.icon || "mdi:power-plug-outline")}"></ha-icon><strong>${this._escape(item.name)}</strong></span>
        <div class="appliance-meta">
          ${item.area ? `<span>${this._escape(item.area)}</span>` : ""}
          ${historical ? "" : `<span class="${item.issue ? "issue" : ""}">${this._escape(status)} · ${this._escape(this._formatValue(item.power, powerUnit))}</span>`}
          <span>${this._escape(energyLabel)}: ${this._escape(this._formatValue(item.energy, "kWh"))} · ${this._escape(this._formatValue(item.cost, "currency"))}</span>
          ${singleDay ? `<span>${this._escape(this._label("health", "Health"))}: ${this._escape(item.health || this._label("unavailable", "Unavailable"))}${this._escape(learning)}</span>` : ""}
        </div>
      </button>`;
    }

    _selectedTimelineAppliances(appliances) {
      if (this._timelineSelection === "all") return appliances.slice(0, 5);
      if (this._timelineSelection === "running") return appliances.filter((item) => item.running).slice(0, 5);
      if (this._timelineSelection.startsWith("area:")) {
        const area = this._timelineSelection.slice(5);
        return appliances.filter((item) => item.area === area).slice(0, 5);
      }
      return appliances.filter((item) => item.circuit_id === this._timelineSelection).slice(0, 1);
    }

    async _loadApplianceRangeTotals() {
      if (!this._dashboardConfig.api_path) return;
      const range = validRange(this._dashboardRange);
      const { startKey, endKey } = this._calendarRange(range);
      const todayKey = this._chartDateKey(Date.now());
      const key = `${range.start}:${range.end}:${todayKey}`;
      if (this._applianceRangeKey === key) return;
      const rolloverReload = this._applianceRangeRolloverReloadKey === key;
      clearTimeout(this._applianceRangeReloadTimer);
      this._applianceRangeReloadTimer = 0;
      this._applianceRangeKey = key;
      this._applianceRangeTotals = {};
      let insights;
      try {
        insights = await this._loadRetainedInsights() || {};
      } catch (_error) {
        if (this._applianceRangeKey === key) {
          this._applianceRangeKey = "";
          this._applianceRangeReloadTimer = setTimeout(() => {
            this._applianceRangeReloadTimer = 0;
            if (this.isConnected && !this._applianceRangeKey) this._render();
          }, 5_000);
        }
        return;
      }
      if (this._applianceRangeKey !== key) return;
      const retainedItems = (insights.items || []).filter((item) => (
        !this._dashboardConfig.entry_id || item.entry_id === this._dashboardConfig.entry_id
      ));
      const retainedFor = (appliance) => retainedItems.find((item) => (
        item.circuit_id === appliance.circuit_id
        || item.appliance_key === appliance.circuit_id
      ));
      this._applianceRangeTotals = Object.fromEntries(
        (this._dashboardConfig.appliances || []).map((appliance) => {
          const retained = retainedFor(appliance);
          return [
            appliance.circuit_id,
            this._retainedRangeTotals(retained, startKey, endKey, todayKey),
          ];
        }),
      );
      const completedDayKey = this._shiftDateKey(todayKey, -1);
      const completedDayReady = (this._dashboardConfig.appliances || []).length > 0
        && (this._dashboardConfig.appliances || []).every((appliance) => (
          (retainedFor(appliance)?.daily_totals || [])
            .some((row) => String(row.date) === completedDayKey)
        ));
      const rolloverWindowOpen = Date.now() <= this._zonedTimestamp(todayKey) + 15 * 60_000;
      if (
        startKey <= completedDayKey
        && endKey >= completedDayKey
        && !completedDayReady
        && (!rolloverReload || rolloverWindowOpen)
      ) {
        this._applianceRangeRolloverReloadKey = key;
        this._applianceRangeReloadTimer = setTimeout(() => {
          this._applianceRangeReloadTimer = 0;
          if (!this.isConnected) return;
          this._applianceRangeKey = "";
          this._render();
        }, 30_000);
      } else {
        this._applianceRangeRolloverReloadKey = "";
      }
      this._render();
    }

    async _ensureTimeline(appliances) {
      const selected = this._selectedTimelineAppliances(appliances).filter((item) => item.activity_entity);
      const ids = selected.map((item) => item.activity_entity);
      const range = this._timelineRange();
      const key = `${range.start}:${range.end}:${selected.map((item) => (
        `${item.activity_entity}@${(this._state(item.activity_entity) || {}).last_changed || ""}`
      )).join(",")}`;
      if (!ids.length || key === this._timelineKey) return;
      this._timelineKey = key;
      const path = `history/period/${range.start}?filter_entity_id=${encodeURIComponent(ids.join(","))}&end_time=${encodeURIComponent(range.end)}&minimal_response=1&no_attributes=1`;
      try {
        const rows = await this._hass.callApi("GET", path);
        if (this._timelineKey !== key) return;
        this._timelineRows = this._normalizeTimelineRows(rows);
      } catch (_error) {
        if (this._timelineKey !== key) return;
        this._timelineRows = [];
      }
      this._render();
    }

    _normalizeTimelineRows(payload) {
      if (!Array.isArray(payload)) return [];
      return payload.flatMap((group) => {
        const rows = Array.isArray(group) ? group : [group];
        let entityId = "";
        return rows.filter(Boolean).map((row) => {
          entityId = row.entity_id || entityId;
          return { ...row, entity_id: row.entity_id || entityId };
        });
      });
    }

    _timelineHtml(appliances) {
      const selected = this._selectedTimelineAppliances(appliances).filter((item) => item.activity_entity);
      const range = this._timelineRange();
      const start = Date.parse(range.start);
      const end = Date.parse(range.end);
      const observedEnd = Math.max(start, Math.min(end, Date.now()));
      const lanes = selected.map((item) => {
        const points = this._timelineRows.filter((row) => row.entity_id === item.activity_entity)
          .map((row) => ({
            time: Date.parse(row.last_changed || row.last_updated || ""),
            state: row.state,
          }))
          .filter((row) => Number.isFinite(row.time))
          .sort((left, right) => left.time - right.time);
        if (!points.length) return "";
        const stateAtStart = points.filter((point) => point.time <= start).at(-1);
        const windowPoints = [
          ...(stateAtStart ? [{ ...stateAtStart, time: start }] : []),
          ...points.filter((point) => point.time > start && point.time <= observedEnd),
        ];
        const bands = windowPoints.map((point, index) => ({
          ...point,
          end: windowPoints[index + 1] ? windowPoints[index + 1].time : observedEnd,
        })).filter((point) => String(point.state).toLowerCase() === "running" && point.end > point.time);
        return `<div class="timeline-lane"><span>${this._escape(item.name)}</span><span class="timeline-track">${bands.map((band) => `<span class="running-band" data-running-band style="left:${(band.time - start) / (end - start) * 100}%;width:${(band.end - band.time) / (end - start) * 100}%"></span>`).join("")}</span></div>`;
      }).filter(Boolean);
      const scale = `<div class="timeline-scale"><span></span><div class="timeline-axis" aria-label="${this._escape(this._rangeLabel(range))}">
        ${this._timelineTicks(start, end).map((label) => `<span data-timeline-tick>${this._escape(label)}</span>`).join("")}
      </div></div>`;
      return lanes.length ? `${lanes.join("")}${scale}` : `<p class="muted">${this._escape(this._label("no_history", "No running history is available for this period."))}</p>`;
    }

    _timelineRange() {
      const range = validRange(this._dashboardRange);
      const { endKey, days } = this._calendarRange(range);
      return days <= 31
        ? range
        : this._rangeFromDateKeys(this._shiftDateKey(endKey, -30), endKey);
    }

    _timelineTicks(start, end) {
      const format = new Intl.DateTimeFormat("en", {
        timeZone: this._timeZone(),
        month: "short",
        day: "numeric",
      });
      return [0, 0.25, 0.5, 0.75, 1].map((ratio) => (
        format.format(new Date(start + (end - start) * ratio))
      ));
    }
  }

  class CircuitSetupEnergyAnalyzerEnergyCost extends DashboardCardBase {
    constructor() {
      super();
      this._selection = "whole";
      this._insights = null;
      this._wholeHouse = [];
      this._loadRequested = false;
      this._insightsDateKey = "";
      this._insightsReloadTimer = 0;
    }

    disconnectedCallback() {
      clearTimeout(this._insightsReloadTimer);
      super.disconnectedCallback();
    }

    _render() {
      if (!this.shadowRoot || !this._dashboardConfig || !this._hass) return;
      if (this._calendarRange().days <= 1) {
        this.style.display = "none";
        this.shadowRoot.innerHTML = "";
        this._publishDashboardSeries([]);
        return;
      }
      this.style.display = "";
      this._insightsDateKey = this._chartDateKey(Date.now());
      if (!this._loadRequested) {
        this._loadRequested = true;
        this._loadInsights();
      }
      const items = (this._insights || []).filter((item) => (
        !this._dashboardConfig.entry_id || item.entry_id === this._dashboardConfig.entry_id
      ));
      const range = validRange(this._dashboardRange);
      const { startKey, endKey, days } = this._calendarRange(range);
      const currentRow = this._currentHistoryRow();
      const historyRows = [
        ...this._historyRows(items).filter((row) => row.date !== currentRow?.date),
        ...(currentRow ? [currentRow] : []),
      ];
      const rows = historyRows.filter((row) => (
        String(row.date) >= startKey && String(row.date) <= endKey
      ));
      const energyPoints = rows.map((row) => ({
        time: this._dailyTimestamp(row.date),
        value: row.energy_kwh === null || row.energy_kwh === undefined
          ? Number.NaN
          : Number(row.energy_kwh),
      })).filter((point) => Number.isFinite(point.time) && Number.isFinite(point.value));
      const costPoints = rows.map((row) => ({
        time: this._dailyTimestamp(row.date),
        value: row.cost === null || row.cost === undefined ? Number.NaN : Number(row.cost),
        cost_source: row.cost_source,
      })).filter((point) => Number.isFinite(point.time) && Number.isFinite(point.value));
      const currency = this._currencySymbol();
      const previousStartKey = this._shiftDateKey(startKey, -days);
      const previousEndKey = this._shiftDateKey(startKey, -1);
      const previousRows = range.compare ? historyRows.filter((row) => (
        String(row.date) >= previousStartKey && String(row.date) <= previousEndKey
      )) : [];
      const shiftedPoint = (row, value) => ({
        source_time: this._dailyTimestamp(row.date),
        time: this._dailyTimestamp(this._shiftDateKey(
          startKey,
          Math.round((
            Date.parse(`${row.date}T00:00:00Z`)
            - Date.parse(`${previousStartKey}T00:00:00Z`)
          ) / 86_400_000),
        )),
        value,
      });
      const validPoint = (point) => (
        Number.isFinite(point.time) && Number.isFinite(point.value)
      );
      const previousEnergy = previousRows.map((row) => (
        shiftedPoint(
          row,
          row.energy_kwh === null || row.energy_kwh === undefined
            ? Number.NaN
            : Number(row.energy_kwh),
        )
      )).filter(validPoint);
      const previousCost = previousRows.map((row) => shiftedPoint(
        row,
        row.cost === null || row.cost === undefined ? Number.NaN : Number(row.cost),
      )).filter(validPoint);
      const hasEnergy = energyPoints.length || previousEnergy.length;
      const hasCost = costPoints.length || previousCost.length;
      const series = [
        energyPoints.length && { name: this._label("energy", "Energy"), unit: "kWh", kind: "bar", points: energyPoints },
        costPoints.length && { name: this._label("cost", "Cost"), unit: "currency", axis: hasEnergy ? "right" : "left", points: costPoints },
        previousEnergy.length && { name: `${this._label("energy", "Energy")} (${this._label("previous", "previous")})`, unit: "kWh", line_style: "dashed", points: previousEnergy },
        previousCost.length && { name: `${this._label("cost", "Cost")} (${this._label("previous", "previous")})`, unit: "currency", axis: hasEnergy ? "right" : "left", line_style: "dashed", points: previousCost },
      ].filter(Boolean);
      const chart = series.length ? this._chartSvg(series, {
        graph_window_start: range.start,
        graph_window_end: range.end,
        y_axis_label: hasEnergy ? "kWh" : currency,
        ...(hasEnergy && hasCost ? { right_y_axis_label: currency } : {}),
      }) : `<p class="muted">${this._escape(this._label("no_energy_history", "No energy or cost data is available for this period."))}</p>`;
      const unavailable = rows.some((row) => row.cost === null || row.cost === undefined);
      const selectedOptions = [
        ...(this._dashboardConfig.primary_mains
          ? [`<option value="whole">${this._escape(this._label("whole_house", "Whole house"))}</option>`]
          : []),
        ...items.map((item) => `<option value="${this._escape(item.circuit_id || item.appliance_key)}">${this._escape(item.display_name)}</option>`),
      ].join("");
      this.shadowRoot.innerHTML = `
        <ha-card>
          <style>${this._styles()}</style>
          <div class="dashboard-card">
            <h2>${this._escape(this._dashboardConfig.title || "Energy and costs")}</h2>
            <section>
              <div class="controls">
                <h3>${this._escape(this._label("energy_cost_history", "Energy and cost history"))}</h3>
                <select data-energy-selection aria-label="${this._escape(this._label("energy_cost_history", "Energy and cost history"))}">${selectedOptions}</select>
              </div>
              ${chart}
              ${unavailable ? `<p class="muted">${this._escape(this._label("unavailable", "Unavailable"))}</p>` : ""}
            </section>
          </div>
        </ha-card>
      `;
      const select = this.shadowRoot.querySelector("[data-energy-selection]");
      select.value = this._selection;
      select.addEventListener("change", () => {
        this._selection = select.value;
        this._render();
      });
      this._publishDashboardSeries(series);
      this._attachChartInspectors();
    }

    _refreshLiveData() {
      const changed = this._insightsDateKey
        && this._insightsDateKey !== this._chartDateKey(Date.now());
      if (changed) this._loadRequested = false;
      return changed;
    }

    async _loadInsights() {
      clearTimeout(this._insightsReloadTimer);
      this._insightsReloadTimer = 0;
      try {
        const payload = await this._loadRetainedInsights();
        this._insights = Array.isArray(payload && payload.items) ? payload.items : [];
        this._wholeHouse = Array.isArray(payload && payload.whole_house) ? payload.whole_house : [];
      } catch (_error) {
        this._insights = [];
        this._wholeHouse = [];
      }
      const items = this._insights.filter((item) => (
        !this._dashboardConfig.entry_id || item.entry_id === this._dashboardConfig.entry_id
      ));
      if (
        !this._dashboardConfig.primary_mains
        && this._selection === "whole"
        && items.length
      ) {
        this._selection = items[0].circuit_id || items[0].appliance_key;
      }
      const range = validRange(this._dashboardRange);
      const { startKey, endKey } = this._calendarRange(range);
      const todayKey = this._chartDateKey(Date.now());
      const completedDayKey = this._shiftDateKey(todayKey, -1);
      const mains = this._wholeHouse.find((item) => (
        !this._dashboardConfig.entry_id || item.entry_id === this._dashboardConfig.entry_id
      ));
      const retainedSources = [
        ...(this._dashboardConfig.primary_mains ? [mains] : []),
        ...items,
      ];
      const completedDayReady = retainedSources.length > 0 && retainedSources.every((item) => (
        (item?.daily_totals || []).some((row) => String(row.date) === completedDayKey)
      ));
      if (
        startKey <= completedDayKey
        && endKey >= completedDayKey
        && !completedDayReady
        && Date.now() <= this._zonedTimestamp(todayKey) + 15 * 60_000
      ) {
        this._insightsReloadTimer = setTimeout(() => {
          this._insightsReloadTimer = 0;
          if (!this.isConnected) return;
          this._loadRequested = false;
          this._render();
        }, 30_000);
      }
      this._render();
    }

    _currentHistoryRow() {
      const primaryMains = this._dashboardConfig.primary_mains || {};
      let totals;
      if (this._selection === "whole") {
        if (!this._dashboardConfig.primary_mains) return null;
        const applianceTotals = this._applianceLiveTotals(
          this._dashboardConfig.appliances,
        );
        totals = {
          energy: this._number(primaryMains.daily_energy_usage_entity)
            ?? applianceTotals.energy,
          cost: this._number(primaryMains.cost_today_entity)
            ?? applianceTotals.cost,
        };
      } else {
        const appliance = (this._dashboardConfig.appliances || []).find((item) => (
          item.circuit_id === this._selection
        )) || {};
        totals = {
          energy: this._number(appliance.energy_today_entity),
          cost: this._number(appliance.cost_today_entity),
        };
      }
      if (!Number.isFinite(totals.energy) && !Number.isFinite(totals.cost)) return null;
      return {
        date: this._chartDateKey(Date.now()),
        energy_kwh: totals.energy,
        cost: totals.cost,
        cost_source: "current",
      };
    }

    _historyRows(items) {
      if (this._selection !== "whole") {
        const selected = items.find((item) => (item.circuit_id || item.appliance_key) === this._selection);
        return Array.isArray(selected && selected.daily_totals) ? selected.daily_totals : [];
      }
      const mains = this._wholeHouse.find((item) => (
        !this._dashboardConfig.entry_id || item.entry_id === this._dashboardConfig.entry_id
      ));
      if (this._dashboardConfig.primary_mains) {
        return mains && Array.isArray(mains.daily_totals) ? mains.daily_totals : [];
      }
      const byDate = new Map();
      for (const item of items) {
        for (const row of item.daily_totals || []) {
          const current = byDate.get(row.date) || { date: row.date, energy_kwh: 0, cost: 0, cost_source: "recorded", cost_available: false };
          current.energy_kwh += Number(row.energy_kwh) || 0;
          if (row.cost !== null && row.cost !== undefined && Number.isFinite(Number(row.cost))) {
            current.cost += Number(row.cost);
            current.cost_available = true;
          }
          if (row.cost_source === "estimated") current.cost_source = "estimated";
          if (row.cost_source === "unavailable" && !current.cost_available) current.cost_source = "unavailable";
          byDate.set(row.date, current);
        }
      }
      return [...byDate.values()].sort((left, right) => String(left.date).localeCompare(String(right.date)))
        .map((row) => ({ ...row, cost: row.cost_available ? row.cost : null }));
    }

    _dailyTimestamp(value) {
      return this._zonedTimestamp(value, 12);
    }

  }

  class CircuitSetupEnergyAnalyzerDashboardGraphs extends CircuitSetupEnergyAnalyzerPanel {
   constructor() {
     super();
     this._dashboardConfig = {};
     this._hideChartResetControl = true;
  }

  setConfig(config) {
    this._dashboardConfig = config || {};
    if (config && config.text) {
      this.panel = { config: { text: config.text } };
    }
    this._loadedRouteKey = "";
  }

  getCardSize() {
    return 7;
  }

  _routeKey() {
    const configuredPath = this._dashboardConfig.detail_path
      || "/circuitsetup-energy-analyzer-evidence?nilm_workspace=1&circuit_id=mains";
    const url = new URL(configuredPath, window.location.origin);
    if (!url.searchParams.get("circuit_id")) {
      url.searchParams.set("circuit_id", this._dashboardConfig.circuit_id || "mains");
    }
    return `${url.pathname}${url.search}`;
  }

  _routeRequestsNilmWorkspace() {
    return true;
  }

  _render() {
    const loaded = !this._loading && !this._nilmWorkspaceLoading;
    if (loaded && !this._hasDashboardAppliance()) {
      this.shadowRoot.innerHTML = "";
      return;
    }

    const alert = this._payload && this._payload.alert;
    const workspace = this._nilmWorkspace && this._nilmWorkspace.status === "ok"
      ? this._nilmWorkspace
      : null;
    const title = this._dashboardConfig.title || this._panelText("dashboard_graphs.title");
    const body = this._loading
      ? `<p class="muted">${this._escape(this._panelText("dashboard_graphs.loading"))}</p>`
      : `
        ${this._renderDashboardNotificationGraph(alert)}
        ${workspace ? this._renderNilmWorkspaceSummary(workspace) : ""}
        ${this._renderDashboardNilmMainsGraph(workspace)}
      `;

    this.shadowRoot.innerHTML = `
      <ha-card>
        <style>
          ha-card {
            background: var(--ha-card-background, var(--card-background-color));
            border: var(--ha-card-border-width, 1px) solid
              var(--ha-card-border-color, var(--divider-color));
            border-radius: var(--ha-card-border-radius, 12px);
            box-shadow: var(--ha-card-box-shadow);
          }
          .dashboard-graphs {
            color: var(--primary-text-color, #111827);
            display: grid;
            font-family: inherit;
            font-size: 14px;
            gap: 16px;
            line-height: 20px;
            padding: 16px;
          }
          h2, h3 {
            margin: 0;
          }
          h2 {
            font-size: 24px;
            font-weight: 400;
            line-height: 32px;
          }
          h3 {
            font-size: 20px;
            font-weight: 400;
            line-height: 28px;
          }
          p {
            margin: 8px 0 0;
          }
          .muted {
            color: var(--secondary-text-color, #6b7280);
          }
          .summary {
            display: grid;
            gap: 10px;
            grid-template-columns: repeat(auto-fit, minmax(140px, 1fr));
          }
          .metric {
            background: var(--secondary-background-color, #f4f6f8);
            border: 1px solid var(--divider-color, #d8dee6);
            border-radius: 6px;
            padding: 10px;
          }
          .metric span {
            color: var(--secondary-text-color, #6b7280);
            display: block;
            font-size: 12px;
            margin-bottom: 4px;
          }
          .metric strong {
            font-size: 16px;
          }
          .action-group {
            display: grid;
            gap: 8px;
          }
          .workspace-summary {
            align-items: end;
            display: grid;
            gap: 8px 16px;
            grid-template-columns: minmax(0, 1fr) auto minmax(160px, 0.8fr);
          }
          .workspace-summary-item,
          .workspace-progress {
            display: grid;
            gap: 3px;
            min-width: 0;
          }
          .workspace-summary-item span,
          .workspace-progress span {
            color: var(--secondary-text-color, #6b7280);
            font-size: 12px;
          }
          .workspace-progress {
            grid-template-columns: minmax(0, 1fr) auto;
          }
          .workspace-progress span {
            grid-column: 1 / -1;
          }
          .workspace-progress progress {
            accent-color: var(--primary-color, #03a9f4);
            height: 8px;
            width: 100%;
          }
          .workspace-progress strong {
            font-size: 13px;
            white-space: nowrap;
          }
          .detail-link {
            color: var(--primary-color, #0b6bcb);
            display: inline-block;
            font-weight: 600;
            margin-top: 8px;
          }
          .chart-frame {
            font-family: inherit;
            overflow: visible;
            position: relative;
          }
          .chart {
            display: block;
            height: auto;
            max-width: 100%;
            min-height: 200px;
            width: 100%;
          }
          .chart [data-chart-point] {
            cursor: crosshair;
            opacity: 0.35;
            transition: opacity 120ms ease, r 120ms ease;
          }
          .chart [data-chart-point][data-selected="true"] {
            opacity: 1;
            r: 5px;
            stroke: var(--card-background-color, #fff);
            stroke-width: 2;
          }
          .chart-crosshair {
            display: none;
            pointer-events: none;
            stroke: var(--info-color, var(--primary-color, #03a9f4));
            stroke-width: 1;
          }
          .chart-crosshair[data-visible="true"] {
            display: block;
          }
          .chart-tooltip {
            background: var(--card-background-color, #fff);
            border: 1px solid var(--divider-color, #d8dee6);
            border-radius: var(--ha-border-radius-sm, 4px);
            box-shadow: var(--ha-card-box-shadow, 0 2px 8px rgba(0, 0, 0, 0.16));
            box-sizing: border-box;
            color: var(--primary-text-color, #111827);
            font-size: 12px;
            max-width: calc(100% - 16px);
            padding: 8px 10px;
            pointer-events: none;
            position: absolute;
            z-index: 2;
          }
          .chart-tooltip[aria-hidden="true"] {
            display: none;
          }
          .chart-tooltip-heading {
            display: block;
            white-space: nowrap;
          }
          .chart-tooltip-row {
            align-items: center;
            display: grid;
            gap: 6px;
            grid-template-columns: 10px minmax(0, 1fr) auto;
            margin-top: 4px;
          }
          .chart-tooltip-row > span:nth-child(2) {
            overflow-wrap: anywhere;
          }
          .chart-tooltip-marker {
            border-radius: 50%;
            height: 10px;
            width: 10px;
          }
          .axis,
          .grid {
            stroke: var(--divider-color, #d8dee6);
          }
          .axis-label,
          .chart text {
            fill: var(--primary-text-color, #111827);
            font-size: 12px;
          }
          .legend {
            align-items: center;
            display: flex;
            flex-wrap: wrap;
            font-size: 12px;
            gap: 8px;
            justify-content: center;
            margin-top: 8px;
          }
          .legend-item {
            align-items: center;
            display: inline-flex;
            gap: 6px;
          }
          .legend-marker {
            --mdc-icon-size: 16px;
          }
          .swatch {
            border-radius: 50%;
            display: inline-block;
            height: 10px;
            width: 10px;
          }
          .nilm-session-band {
            cursor: default;
            fill: var(--primary-color, #03a9f4);
          }
          .nilm-session-band[data-nilm-low-confidence="true"] {
            stroke: var(--warning-color, #f59e0b);
            stroke-dasharray: 4 3;
            stroke-width: 2;
          }
          .nilm-session-label {
            fill: var(--primary-text-color, #111827);
            font-size: 12px;
            pointer-events: none;
          }
          .nilm-edge-marker {
            stroke: var(--warning-color, #f59e0b);
            stroke-dasharray: 4 3;
            stroke-width: 2;
          }
          @media (max-width: 520px) {
            .workspace-summary {
              grid-template-columns: minmax(0, 1fr) auto;
            }
            .workspace-progress {
              grid-column: 1 / -1;
            }
          }
        </style>
        <div class="dashboard-graphs">
          <h2>${this._escape(title)}</h2>
          ${this._error ? `<p class="muted">${this._escape(this._error)}</p>` : ""}
          ${this._nilmWorkspaceError ? `<p class="muted">${this._escape(this._nilmWorkspaceError)}</p>` : ""}
          ${body}
        </div>
      </ha-card>
    `;

    this._attachChartInspectors();
    for (const link of this.shadowRoot.querySelectorAll("[data-dashboard-alert-detail]")) {
      link.addEventListener("click", (event) => {
        event.preventDefault();
        this._navigate(link.getAttribute("href"));
      });
    }
  }

  _hasDashboardAppliance() {
    const workspace = this._nilmWorkspace;
    if (workspace && workspace.status === "ok") {
      return Boolean(
        Number(workspace.assignment_count || 0) > 0
        || Number(workspace.virtual_appliance_count || 0) > 0
        || this._nilmWorkspaceHasLaneItems(workspace)
        || (Array.isArray(workspace.assignments) && workspace.assignments.length)
        || (Array.isArray(workspace.virtual_appliances) && workspace.virtual_appliances.length)
      );
    }
    return (this._dashboardConfig.appliance_power_entities || []).some(
      (entityId) => this._hass && this._hass.states && this._hass.states[entityId],
    );
  }

  _nilmWorkspaceHasLaneItems(workspace) {
    const laneCounts = workspace && workspace.lane_counts && typeof workspace.lane_counts === "object"
      ? workspace.lane_counts
      : {};
    if (Object.values(laneCounts).some((value) => Number(value || 0) > 0)) {
      return true;
    }
    const lanes = workspace && workspace.lanes && typeof workspace.lanes === "object"
      ? workspace.lanes
      : {};
    return Object.values(lanes).some((lane) => {
      if (!lane || typeof lane !== "object") {
        return false;
      }
      return (Array.isArray(lane.assignment_ids) && lane.assignment_ids.length > 0)
        || (Array.isArray(lane.signature_ids) && lane.signature_ids.length > 0);
    });
  }

  _renderDashboardNotificationGraph(alert) {
    if (!alert) {
      return "";
    }
    const detailPath = alert.evidence_path || this._dashboardConfig.detail_path || this._routeKey();
    const description = alert.what_happened || alert.message || this._panelText("dashboard_graphs.latest_notification");
    return `
      <section>
        <h3>${this._escape(this._panelText("dashboard_graphs.latest_notification"))}</h3>
        <p>${this._escape(description)}</p>
        ${this._renderChart(alert)}
        <a class="detail-link" href="${this._escape(detailPath)}" data-dashboard-alert-detail>${this._escape(this._panelText("dashboard_graphs.view_notification_detail"))}</a>
      </section>
    `;
  }

  _renderDashboardNilmMainsGraph(workspace) {
    if (!workspace) {
      return "";
    }
    const graphWindow = this._nilmWorkspaceGraphWindow(workspace);
    const series = this._visibleNilmWorkspaceSeries(workspace, graphWindow);
    const graph = graphWindow && series.length
      ? this._chartSvg(series, {
        graph_window_start: new Date(graphWindow.start).toISOString(),
        graph_window_end: new Date(graphWindow.end).toISOString(),
        nilm_sessions: workspace.sessions,
        y_axis_label: "W",
      })
      : `<p class="muted">${this._escape(this._panelText("nilm_workspace.no_graph_history"))}</p>`;
    return `
      <section>
        <h3>${this._escape(this._panelText("dashboard_graphs.title"))}</h3>
        ${graph}
      </section>
    `;
  }
}
  if (!customElements.get("circuitsetup-energy-analyzer-dashboard-graphs")) {
    customElements.define("circuitsetup-energy-analyzer-dashboard-graphs", CircuitSetupEnergyAnalyzerDashboardGraphs);
  }
  if (!customElements.get("circuitsetup-energy-analyzer-house-flow")) {
    customElements.define("circuitsetup-energy-analyzer-house-flow", CircuitSetupEnergyAnalyzerHouseFlow);
  }
  if (!customElements.get("circuitsetup-energy-analyzer-appliance-grid")) {
    customElements.define("circuitsetup-energy-analyzer-appliance-grid", CircuitSetupEnergyAnalyzerApplianceGrid);
  }
  if (!customElements.get("circuitsetup-energy-analyzer-energy-cost")) {
    customElements.define("circuitsetup-energy-analyzer-energy-cost", CircuitSetupEnergyAnalyzerEnergyCost);
  }
  if (!customElements.get("circuitsetup-energy-analyzer-context-graph")) {
    customElements.define("circuitsetup-energy-analyzer-context-graph", CircuitSetupEnergyAnalyzerContextGraph);
  }
  if (!customElements.get("circuitsetup-energy-analyzer-date-range")) {
    customElements.define("circuitsetup-energy-analyzer-date-range", CircuitSetupEnergyAnalyzerDateRange);
  }
  if (!customElements.get("circuitsetup-energy-analyzer-summary")) {
    customElements.define("circuitsetup-energy-analyzer-summary", CircuitSetupEnergyAnalyzerSummary);
  }
  if (!customElements.get("circuitsetup-energy-analyzer-hvac-associations")) {
    customElements.define("circuitsetup-energy-analyzer-hvac-associations", CircuitSetupEnergyAnalyzerHvacAssociations);
  }
  return CircuitSetupEnergyAnalyzerDashboardGraphs;
}
