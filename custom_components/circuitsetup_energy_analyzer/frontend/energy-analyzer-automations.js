// The HA automation is the source of truth. Keep only the in-progress edit here.
const api = id => `config/automation/config/${id}`;
const primary = {
  sump_pump: "current", energy_budget: "energy", recovery: "health", power_quality: "voltage",
};
const advanced = new Set(["health", "max_age", "start", "stop", "min_pf", "upper_pf",
  "split", "bypass", "on_delay", "off_delay", "flow_age", "mismatch", "label"]);
const failure = err => err?.body?.message || err?.message || err?.error;

export class AutomationMethods {
  _autoText(key) {
    return this._panelText(`automations.${key}`);
  }

  _automationEntity(id) {
    return Object.values(this._hass.states).find(state =>
      state.entity_id.startsWith("automation.") && state.attributes.id === id);
  }

  async _awaitAutomation(id, expected) {
    // The config endpoint returns before Home Assistant reloads its triggers.
    for (let attempt = 0; attempt < 30; attempt++) {
      const state = this._automationEntity(id)?.state;
      if (expected ? state === expected : ["on", "off"].includes(state)) return true;
      await new Promise(resolve => window.setTimeout(resolve, 100));
    }
    return false;
  }

  async _existingAutomation(id) {
    try {
      return await this._hass.callApi("GET", api(id));
    } catch (error) {
      if (error.status_code === 404) return null;
      throw error;
    }
  }

  async _automationBlueprint(path) {
    const list = await this._hass.callWS({type: "blueprint/list", domain: "automation"});
    return Object.entries(list).find(([key]) => key.replaceAll("\\", "/") === path)?.[1];
  }

  async _selectAutomation(circuit, kind) {
    const model = this._payload;
    const recipe = model.catalog[kind];
    const id = circuit.id_prefix + kind;
    const draft = this._automation = { model, circuit, kind, recipe, id, loading: true };
    if (!this._loading) this._render();
    try {
      const current = await this._existingAutomation(id);
      const bp = current?.use_blueprint;
      if (current && !bp?.path?.startsWith(`circuitsetup_energy_analyzer/${kind}_`)) {
        throw new Error(this._autoText("conflict"));
      }
      const options = { recipients: [], targets: [], follow_up: [] };
      if (current) {
        // Validate edits against the installed blueprint, including custom defaults.
        const inputs = (await this._automationBlueprint(bp.path))?.metadata?.input;
        if (!inputs) throw new Error(this._autoText("conflict"));
        for (const [name, field] of Object.entries(inputs)) {
          for (const [key, spec] of Object.entries(field.input ?? { [name]: field })) {
            if ("default" in spec) options[key] = spec.default;
          }
        }
      } else {
        for (const [key, field] of Object.entries(recipe.fields)) {
          const source = key === "source" ? primary[kind] || "watts" : key;
          options[key] = circuit.sources[source] || field.default;
        }
        options.label = circuit.name;
        if ("adaptive" in options && !["pressure_pump", "sump_pump"].includes(kind)) {
          options.adaptive = typeof this._hass.states[options.activity]?.attributes.is_running === "boolean";
        }
      }
      draft.original = current;
      draft.alias = current?.alias || (circuit.name === recipe.title
        ? circuit.name : `${circuit.name} · ${recipe.title}`);
      draft.values = { ...options, ...(current ? bp.input : model.defaults) };
      draft.editedInputs = new Set();
    } catch (err) {
      draft.error = failure(err) || this._autoText("failed");
    } finally {
      draft.loading = false;
      if (this._automation === draft && model === this._payload && !this._loading) this._render();
    }
  }

  _automationField(key, field, values) {
    const e = v => this._escape(v);
    const { selector, name } = field;
    const value = values[key];
    const k = e(key);
    if (selector.boolean) {
      return `<label class="setting-check"><input name="${k}" type="checkbox" ${value ? "checked" : ""}>${e(name)}</label>`;
    }
    if (selector.entity) {
      // Populate long lists only on interaction, especially on large HA instances.
      const state = this._hass.states[value];
      const current = state?.attributes.friendly_name || value;
      return `<label>${e(name)}<select name="${k}" data-source ${key === "source" ? "required" : ""}>
        <option value="">${e(this._autoText("none"))}</option>
        ${value ? `<option selected value="${e(value)}">${e(current)}</option>` : ""}
      </select></label>`;
    }
    const n = selector.number;
    return `<label>${e(name)}${n?.unit_of_measurement ? ` (${e(n.unit_of_measurement)})` : ""}
      <input name="${k}" value="${e(value)}" ${n ? `type="number" min="${n.min}" max="${n.max}" step="${n.step}" required` : 'type="text" maxlength="200"'}>
    </label>`;
  }

  _renderAutomations() {
    const draft = this._automation;
    const data = this._payload;
    const e = v => this._escape(v);
    const t = key => e(this._autoText(key));
    if (this._loading || this._error) return "";
    if (!draft || draft.model !== data) return `<section class="panel">${t("empty")}</section>`;
    const { kind, circuit, recipe, values, id } = draft;
    const opt = (value, name, current) => `<option value="${e(value)}" ${value === current ? "selected" : ""}>${e(name)}</option>`;
    const picks = `<section class="panel setting-pickers">
      <label>${t("meter")}<select data-meter>${data.meters.map(x => opt(x.entry_id, x.name, data.entry_id)).join("")}</select></label>
      <label>${t("circuit")}<select data-circuit>${data.circuits.map(x => opt(x.circuit_id, x.name, circuit.circuit_id)).join("")}</select></label>
      <label>${t("recipe")}<select data-recipe>${Object.entries(data.catalog).map(([k,r]) =>
        opt(k, this._automationEntity(circuit.id_prefix + k) ? r.title + " · " + this._autoText("registered") : r.title, kind)).join("")}</select></label>
    </section>`;
    if (draft.error || draft.loading) {
      return `<div class="settings-page automation-page">${picks}<p role="status">${draft.error ? e(draft.error) : t("loading")}</p></div>`;
    }
    const states = this._hass.states;
    const entity = draft.original && this._automationEntity(id);
    const fields = (extra) => Object.entries(recipe.fields)
      .filter(([key]) => key !== "link" && advanced.has(key) === extra)
      .map(([key, field]) => this._automationField(key, field, values)).join("");
    const checks = (name, choices) => [...new Set([...choices, ...values[name]])].map(value => {
      const label = states[value]?.attributes.friendly_name || value.replace(/^mobile_app_/, "").replaceAll("_", " ").replace(/^./, c => c.toUpperCase());
      return `<label class="setting-check"><input type="checkbox" name="${name}" value="${e(value)}"
        ${values[name].includes(value) ? "checked" : ""}>${e(label)} ${choices.includes(value) ? "" : `(${t("missing")})`}</label>`;
    }).join("");
    const groups = Object.keys(states).filter(key => key.startsWith("notify."));
    const scripts = Object.keys(states).filter(key => key.startsWith("script."));
    const follow = values.follow_up;
    const simpleScript = follow.length === 1 && follow[0].action === "script.turn_on"
      && typeof follow[0].target?.entity_id === "string" && Object.keys(follow[0]).length === 2;
    return `<form class="settings-page automation-page">
      <style>
        .automation-grid { display:grid; gap:16px; grid-template-columns:minmax(0, 3fr) minmax(0, 2fr); align-items:start; }
        .automation-page .auto-fields { display:grid; gap:14px; grid-template-columns:repeat(auto-fit,minmax(min(220px,100%),1fr)); align-items:end; }
        .automation-page summary { cursor:pointer; font-weight:600; padding:12px 0; }
        .automation-page details { border-top:1px solid var(--divider-color); min-width:0; }
        .automation-page .auto-buttons { display:flex; flex-wrap:wrap; gap:8px; }
        .automation-page [data-notice]:empty { display:none; }
        .automation-page [data-notice] { border-left:3px solid var(--primary-color); padding:8px 12px; }
        .automation-page .setting-check { gap:10px; cursor:pointer; }
        .automation-page .setting-check input { flex-shrink:0; }
        .automation-page [data-save-automation] { width:100%; }
        .automation-page .manage { display:flex; gap:12px; align-items:center; flex-wrap:wrap; }
        @media(max-width:840px) { .automation-grid { grid-template-columns:minmax(0,1fr); } }
      </style>
      ${picks}
      <div class="automation-grid">
        <section class="panel">
          <p class="status">${t(draft.original ? "existing" : "new")}</p>
          <h2>${e(recipe.title)}</h2>
          <p class="muted">${e(recipe.description)}</p>
          <label>${t("alias")}<input name="alias" maxlength="200" required value="${e(draft.alias)}"></label>
          <div class="auto-fields">${fields(false)}</div>
          <details data-advanced ${draft.advanced ?? (!values.adaptive && kind === "pressure_pump") ? "open" : ""}><summary>${t("advanced")}</summary>
            ${values.start !== undefined ? `<p class="muted">${t("fixed")}</p>` : ""}
            <div class="auto-fields">${fields(true)}</div>
          </details>
        </section>
        <section class="panel">
          <h2>${t("delivery")}</h2>
          ${data.phones.length ? "" : `<p class="muted">${t("no_phone")}</p>`}
          <div class="setting-checks">${checks("recipients", data.phones)}</div>
          ${groups.length || values.targets.length ? `<details ${values.targets.length ? "open" : ""}><summary>${t("plain")}</summary>
            <p class="muted">${t("group_help")}</p>${checks("targets", groups)}</details>` : ""}
          <label class="setting-check"><input type="checkbox" name="link" ${values.link ? "checked" : ""}>${t("link")}</label>
          <div class="auto-buttons">
            <button type="button" class="secondary" data-test-notice>${t("test")}</button>
            <button type="button" class="secondary" data-save-defaults>${t("defaults")}</button>
          </div>
          <details><summary>${t("follow")}</summary>
            ${!follow.length || simpleScript ? `<label>${t("script")}<select name="script">
              <option value="">${t("none")}</option>${scripts.map(s => opt(s, states[s].attributes.friendly_name || s, follow[0]?.target?.entity_id)).join("")}
            </select></label>` : ""}
            <div data-action-picker></div>
          </details>
          <p class="muted">${t("timing")}</p>
          <button type="submit" data-save-automation>${t(draft.original ? "update" : "create")}</button>
          <p role="status" aria-live="polite" data-notice>${e(draft.notice || "")}</p>
          ${draft.original ? `<div class="manage">
            ${["on","off"].includes(entity?.state) ? `<button type="button" class="secondary" data-toggle-automation="${entity.state}">${t(entity.state === "on" ? "disable" : "enable")}</button>` : ""}
            <a data-edit-automation href="/config/automation/edit/${e(id)}">${t("edit")}</a>
          </div>` : ""}
        </section>
      </div>
    </form>`;
  }

  _bindAutomations() {
    const root = this.shadowRoot.querySelector(".automation-page");
    if (!root) return;
    const draft = this._automation;
    const { model, circuit, recipe, values } = draft;
    root.querySelector("[data-meter]").onchange = event =>
      this._navigate(this._preferencePath("automations", event.target.value));
    root.querySelector("[data-circuit]").onchange = event => {
      const next = model.circuits.find(row => row.circuit_id === event.target.value);
      this._selectAutomation(next, next.kind);
    };
    root.querySelector("[data-recipe]").onchange = event =>
      this._selectAutomation(circuit, event.target.value);
    if (!values) return;
    const inputs = root.elements;
    const states = this._hass.states;
    const loadOptions = select => {
      if (select.dataset.ready) return;
      const domains = recipe.fields[select.name].selector.entity.filter[0].domain;
      // The selected value already has an option, including a saved custom helper.
      const items = select.name === "activity"
        ? (circuit.activity_options ?? [circuit.sources.activity]).filter(key => states[key])
        : Object.keys(states).filter(key => domains.includes(key.split(".")[0]));
      const current = select.value;
      const fragment = document.createDocumentFragment();
      for (const key of items.sort()) {
        if (key === current) continue;
        const name = states[key].attributes.friendly_name;
        fragment.append(new Option(name ? `${name} · ${key}` : key, key));
      }
      select.append(fragment);
      select.dataset.ready = "1";
    };
    for (const select of root.querySelectorAll("[data-source]")) {
      select.addEventListener("focus", () => loadOptions(select));
      select.addEventListener("pointerdown", () => loadOptions(select));
    }
    const setInput = (key, value) => {
      if (JSON.stringify(values[key]) === JSON.stringify(value)) return;
      values[key] = value;
      draft.editedInputs.add(key);
    };
    const sync = ({ target: control }) => {
      const key = control.name;
      const field = recipe.fields[key];
      if (key === "alias") draft.alias = control.value;
      else if (key === "recipients" || key === "targets") {
        setInput(key, new FormData(root).getAll(key));
      } else if (key === "link") {
        setInput(key, control.checked ? circuit.sources.link : "");
      } else if (field?.selector.boolean) setInput(key, control.checked);
      else if (field?.selector.number) setInput(key, control.valueAsNumber);
      else if (field) setInput(key, control.value);
    };
    root.addEventListener("input", sync);
    root.addEventListener("change", sync);
    const picker = root.querySelector("[data-action-picker]");
    if (customElements.get("ha-selector")) {
      const selector = document.createElement("ha-selector");
      selector.hass = this._hass;
      selector.selector = { action: {} };
      selector.value = values.follow_up;
      selector.addEventListener("value-changed", event => {
        event.stopPropagation();
        setInput("follow_up", event.detail.value || []);
      });
      inputs.namedItem("script")?.closest("label").remove();
      picker.append(selector);
    } else if (inputs.namedItem("script")) {
      inputs.namedItem("script").onchange = event => {
        setInput("follow_up", event.target.value
          ? [{action: "script.turn_on", target: {entity_id: event.target.value}}] : []);
      };
    }
    const execute = async operation => {
      if (draft.busy) return;
      draft.advanced = root.querySelector("[data-advanced]").open;
      draft.busy = true;
      const notice = root.querySelector("[data-notice]");
      notice.textContent = "";
      root.inert = true;
      try {
        draft.notice = await operation();
        if (this._automation === draft && this._payload === model) this._render();
      } catch (error) {
        draft.notice = failure(error) || this._autoText("failed");
        notice.textContent = draft.notice;
      } finally {
        root.inert = false;
        draft.busy = false;
      }
    };
    root.querySelector("[data-save-defaults]").onclick = () => execute(async () => {
      const selected = {recipients: values.recipients, targets: values.targets};
      const path = this._preferencesApi(model.entry_id);
      await this._postJson(path, `/api/${path}`, {previous: model.defaults, ...selected});
      model.defaults = selected;
      return this._autoText("default_saved");
    });
    root.querySelector("[data-test-notice]").onclick = () => execute(() => this._testAutomation(values));
    const toggle = root.querySelector("[data-toggle-automation]");
    if (toggle) toggle.onclick = () => execute(async () => {
      const entity = this._automationEntity(draft.id);
      if (entity?.state !== toggle.dataset.toggleAutomation) throw new Error(this._autoText("conflict"));
      const target = entity.state === "on" ? "off" : "on";
      await this._hass.callService("automation", "turn_" + target, {entity_id: entity.entity_id});
      if (!await this._awaitAutomation(draft.id, target)) throw new Error(this._autoText("failed"));
      return this._autoText(target === "on" ? "enabled" : "disabled");
    });
    root.noValidate = Boolean(draft.original);
    root.onsubmit = event => {
      event.preventDefault();
      if (draft.original && (
        !inputs.alias.reportValidity() ||
        [...draft.editedInputs].some(key => inputs.namedItem(key)?.reportValidity?.() === false)
      )) return;
      execute(() => this._saveAutomation(draft));
    };
  }

  async _testAutomation(values) {
    const text = {title: values.label || this._autoText("title"), message: this._autoText("test_body")};
    const data = values.link ? {url: values.link, clickAction: values.link} : {};
    const failed = [];
    const { recipients, targets } = values;
    if (!recipients.length && !targets.length) throw new Error(this._autoText("no_test"));
    for (const target of [...recipients, ...targets]) {
      try {
        if (target.startsWith("notify.")) {
          await this._hass.callService("notify", "send_message", text, {entity_id: target});
        } else if (/^mobile_app_[a-z0-9_]+$/.test(target)) {
          await this._hass.callService("notify", target, {...text, data});
        } else {
          failed.push(target);
        }
      } catch {
        failed.push(target);
      }
    }
    return failed.length ? `${this._autoText("partial")} · ${failed.join(", ")}` : this._autoText("sent");
  }

  async _saveAutomation(draft) {
    const {values, original, kind, id, recipe} = draft;
    const path = original?.use_blueprint.path ?? recipe.blueprint.path;
    // Omitted inputs may have different defaults in a saved blueprint.
    // Validate the groups being edited without rewriting untouched groups.
    const check = (...keys) => !original || keys.some(key => draft.editedInputs.has(key));
    if (check("recipients", "targets", "follow_up") &&
        !values.recipients.length && !values.targets.length && !values.follow_up.length) {
      throw new Error(this._autoText("no_delivery"));
    }
    if (check("runtime", "flow") && kind === "pressure_pump" && values.runtime && !values.flow) {
      throw new Error(this._autoText("flow"));
    }
    if (check("adaptive", "activity") && values.adaptive && !values.activity) {
      throw new Error(this._autoText("activity"));
    }
    if (check("adaptive", "factor", "min_pf", "split", "upper_pf") &&
        !values.adaptive && values.factor && (!values.min_pf || (values.split && !values.upper_pf))) {
      throw new Error(this._autoText("pf"));
    }
    if (check("adaptive", "start", "stop") && "start" in values &&
        !values.adaptive && !(values.stop > 0 && values.start > values.stop)) {
      throw new Error(this._autoText("threshold"));
    }
    if (!original && !await this._automationBlueprint(path)) {
      await this._hass.callWS({
        type: "blueprint/save", domain: "automation", path, yaml: recipe.blueprint.yaml,
      });
    }
    const current = await this._existingAutomation(id);
    if (JSON.stringify(current) !== JSON.stringify(original)) throw new Error(this._autoText("conflict"));
    // Preserve the existing blueprint's defaults for inputs omitted in its config.
    const input = original ? {...original.use_blueprint.input} : values;
    if (original) for (const key of draft.editedInputs) input[key] = values[key];
    const config = {...current, alias: draft.alias.trim(), use_blueprint: {path, input}};
    await this._hass.callApi("POST", api(id), config);
    draft.original = await this._existingAutomation(id);
    if (draft.original?.use_blueprint?.path !== path) throw new Error(this._autoText("conflict"));
    draft.editedInputs.clear();
    // An existing entity can still be running the previous trigger after
    // the config write. Its on/off state cannot confirm the new settings.
    if (original) return this._autoText("updated");
    return this._autoText(await this._awaitAutomation(id) ? "saved" : "pending");
  }
}
