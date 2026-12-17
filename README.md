# CircuitSetup Energy Analyzer

A Home Assistant integration for understanding circuit and appliance behavior: what is running, where energy goes, and what has changed from normal.

Built for the [CircuitSetup Expandable 6 Channel ESP32 Energy Meter](https://circuitsetup.us/index.php/product/expandable-6-channel-esp32-energy-meter/) with [ESPHome ATM90E32 sensors](https://esphome.io/components/sensor/atm90e32/). Other compatible meters work when their Home Assistant entities expose usable electrical measurements.

- Track appliance activity, cycles, energy, cost, and standby consumption.
- Review changes against learned baselines, with weather and water-use context.
- Check circuit loading, phase balance, measurement consistency, and unmonitored mains power.
- Review alerts with graphs and feedback, or explore experimental load separation (NILM).

Use Home Assistant's Energy Dashboard for long-term energy accounting and this integration for appliance behavior and circuit diagnostics. Findings are inspection prompts, not fault diagnoses or electrical safety checks.

![Energy Analyzer dashboard showing a complete day of mains power, amps, and appliance power](docs/images/readme/demo-dashboard.png)

- [Installation](#installation)
- [Setup](#setup)
- [Dashboard](#dashboard)
- [Features](#features)
- [Load separation](#experimental-load-separation-nilm)
- [Alerts](#alerts-and-feedback)
- [Troubleshooting](#troubleshooting)

## What you can use it for

Use this integration when you want answers like:

- Is this appliance running, idle, on standby, or not showing recent activity?
- Is today's energy use unusually high for this circuit?
- Is my refrigerator, washer, dryer, pump, HVAC, water heater, or EV charger behaving differently from its learned baseline?
- Is a 240 V appliance balanced across both legs?
- Are watts, amps, volts, VA, and power factor internally consistent?
- Is a circuit approaching a configured breaker or capacity limit?
- Which monitored circuits explain my mains power, and how much power is still unmonitored?
- Is solar being exported, self-consumed, or available for flexible loads?
- Do my measured kWh totals roughly agree with utility or Opower data?
- Are there recurring unknown whole-home load signatures worth investigating?

## Installation

**Requirements:** Home Assistant **2025.1.0+** and meter entities already available in Home Assistant. Real power in W or kW is enough for activity and derived energy tracking. Native cumulative kWh, current, voltage, power factor, reactive power, and apparent power add evidence for the checks that use them.

[![Open CircuitSetup Energy Analyzer in Marketplace or HACS](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=CircuitSetup&repository=CircuitSetup-Energy-Analyzer&category=integration)

| Home Assistant version | Install through |
|---|---|
| **2026.11+** | **Settings > Marketplace**. Search for CircuitSetup Energy Analyzer, or use **Add from link** with this repository's URL. Install and follow setup; complete any restart repair first. |
| **2025.1–2026.10** | **HACS**. Add this repository as an **Integration** custom repository if needed, install, and restart Home Assistant. |

Repository URL: `https://github.com/CircuitSetup/CircuitSetup-Energy-Analyzer`

If setup does not open automatically, go to **Settings > Devices & services > Add integration > CircuitSetup Energy Analyzer**.

Upgrading to Home Assistant 2026.11 migrates existing HACS installations to Marketplace automatically. You do not need to reinstall the analyzer. See the [Marketplace migration guidance](https://www.home-assistant.io/integrations/marketplace/#coming-from-hacs).

For manual installation, copy `custom_components/circuitsetup_energy_analyzer` into your Home Assistant `config/custom_components/` directory, restart, and add the integration.

If setup reports an **unsupported storage schema** after an upgrade or rollback, the Analyzer leaves the stored data intact. Install the version that last wrote the data or restore a compatible backup.

![CircuitSetup Energy Analyzer in Home Assistant Devices and services](docs/images/readme/integration-overview.png)

## Setup

Normal setup and tuning use the Home Assistant UI; no YAML or JSON editing is required.

For guided setup, choose **Energy meter devices** or **Manual sensor selection**. Review each circuit with its current readings, confirm the name and appliance type, then check the verification screen for unavailable sources, negative readings or incomplete assignments. Leave **Create the recommended dashboard after setup** selected to build it once.

For mains, utility comparison, environmental sensors or retention options, select **Use Advanced setup** and follow these steps.

1. Select your meter under **Source Devices**. Use **Extra Source Entities** for individual sensors outside that device selection.
2. Add **Mains Source Entities** only for whole-panel measurements. Mains enable balance, solar, utility comparison, and optional mains NILM.
3. Add any environmental sources you want to use; the table below explains each one.
4. Review **Appliance Circuit Assignments**: confirm each name, appliance type, and matching source sensors. The analyzer suggests a type from entity IDs and friendly names, then derives circuit mode and power-flow mode.
5. Save, check **Setup Health**, and let the analyzer learn. Configure optional checks later under **Advanced Circuit Settings**.

![Source selection with meter devices, extra entities, and optional context sources](docs/images/readme/source-selection.png)

### Analyzer settings

Administrators can open **Analyzer settings** from the analyzer panel. Choose a meter and circuit, then search for a setting. Save or cancel one edit at a time. You can change sensitivity, notification categories and delivery, a daily energy goal or the meter’s weekly digest. If another edit was saved first, reload to review it before trying again.

Search for **version** in Analyzer settings to see the running and installed versions under **Advanced diagnostics**. If they differ after an update, restart Home Assistant to load the installed version.

The settings page links to Home Assistant’s **Configure** menu for sources, costs, retention, layout and advanced options. **Saved alert feedback** lists prior decisions separately.

### Assign circuits correctly

Group both legs of a 240 V appliance into one assignment. Each source sensor can belong to only one appliance; unassigned sensors remain available for later use. **Remove From Analysis** returns an appliance's sources to the picker.

| Circuit mode | Use for |
|---|---|
| **Single Phase** | One appliance on one measured leg. |
| **Dual Phase** | Both measured legs of one 240 V appliance. |
| **Mixed** | Several loads on one measured circuit. Select **This circuit also powers unrelated loads** when there is a primary appliance. Mixed dual-phase circuits are not supported. |
| **Mains NILM** | Whole-home mains or feed measurements. Detection remains opt-in. |

Mixed circuits report whole-circuit usage and electrical evidence. They suppress direct appliance-specific alerts, baselines, and recommendations; use reviewed NILM assignments for separated appliance estimates.

Power-flow mode is also derived during assignment: **Load** for consumption, **Generation / Solar Export** for solar, and **Mains / Net** for signed whole-home power. Persistent negative watts on a normal load warrant checking CT orientation and mapping.

![Appliance assignment with source sensors, appliance type, and circuit settings](docs/images/readme/assignment-editor.png)

**Available profiles:** refrigerator, freezer, HVAC, HVAC compressor, heat pump, mini-split, HVAC blower, electric heat, water heater, oven, microwave, dishwasher, 3D printer, washer, dryer, pool pump, water pump, well pump, sump pump, EV charger, solar inverter, motor load, resistive load, mixed, and mains NILM.

Use separate compressor and blower profiles when separately metered; use heat pump for equipment that heats and cools with refrigerant. Generic HVAC remains available for combined systems. Explicit `gas_dryer` names default to single phase; `electric_dryer` names default to dual phase.

### Optional context sources

| Source | Enables |
|---|---|
| Outdoor temperature sensor or weather entity | Weather-adjusted HVAC runtime. Humidity, when available, also supports sump-pump condensate context. |
| Thermostat climate entities | Heating/cooling response trends. Link each served zone in the appliance's advanced settings; optional indoor-temperature mappings override the thermostat reading. |
| Binary rain sensor or weather entity | Rain/pump correlation; an optional precipitation-rate sensor adds rain intensity. |
| Binary water-flow or numeric flow-rate sensors | Water-use correlation for washers, dishwashers, water heaters, well pumps, and water pumps. Numeric flow is active above zero. |
| Utility/Opower energy and cost entities | Comparison with measured mains energy and an optional derived electricity rate. |

Unconfigured context is disabled, not treated as evidence that no rain or water use occurred. Global flow sources are shared across compatible appliances; explicitly linked flow sources stay scoped to their appliance.

After adding or renaming meter sensors, use **Configure > Refresh Source Sensors**. It preserves other settings and asks you to review affected assignments when old sources are missing.

![Integration options for sources, assignments, dashboard, and tuning](docs/images/readme/options-menu.png)

## Dashboard

Open **Configure > Create Or Update Dashboard** and choose a layout:

| Layout | Views |
|---|---|
| **Simple** | Home and Energy & Costs. |
| **Standard** | Adds Insights and moves today's measured summary there. |
| **Expert** | Adds an alphabetical appliance directory to Insights. |

Select **Match Entity Detail Level To Layout** if the chosen layout needs additional entities. **Remove Existing Dashboard** removes the generated dashboard. Run the create/update action again after an upgrade to refresh an older layout.

Open **Insights** (**Home** in Simple) to see today’s measured energy. While the analyzer learns, it shows the current total. Once it has enough history, it compares that total with normal use by this time of day and highlights up to three circuit changes ranked by absolute kWh. Without a usable single mains measurement, the total covers monitored circuits only. Estimated loads are excluded.

Existing dashboards stay unchanged until an administrator opens **Setup Health → Update dashboard** and confirms. Copy any custom edits first.

The dashboard uses the current entity registry, so renamed entities are respected. Its cards ship with the integration and require no third-party Lovelace dependencies.

- **Home:** mains watts/amps, combined appliance power, household energy, searchable appliance tiles, energy/cost rankings, and Running history. Both legs of a dual-phase appliance appear as one power series. Without mains, totals are labeled as monitored load.
- **Energy & Costs:** available context graphs, HVAC & Thermostats, and published NILM appliance power.
- **Insights** groups today’s total with billing costs, places load review alongside available mains and HVAC readings, and links to appliance details in Expert. These readings stay current when you browse older graphs on other tabs.

Use the shared date control to move between periods, compare the preceding equal-length range, or download CSV. Select a legend item to isolate a series and select it again to restore the others. **Expand chart** opens zoom, pan, reset and touch controls. The daily energy graph offers a normal range when a completed-day baseline is available. Graphs have tooltips, double-click zoom, and a History arrow that opens the displayed range in Home Assistant History.

For a custom dashboard, see the [example YAML](docs/dashboard-example.yaml).

### Summary entities

Start with these entities; `<circuit>` is your configured circuit ID. Availability depends on sources and settings.

| Friendly name | Entity pattern | Purpose |
|---|---|---|
| Setup Health / Next Step | `sensor.circuitsetup_energy_analyzer_setup_health` | The next setup or data-quality action. |
| Health Summary | `sensor.<circuit>_health_summary` | Ready, learning, missing data, maintenance, or possible issue. |
| Activity Summary | `sensor.<circuit>_activity_summary` | Running, idle, standby, off, or circuit active. Includes `is_running` for automations. |
| Energy Summary | `sensor.<circuit>_energy_summary` | Usage, goals, billing, cost, and high-usage evidence. |
| Energy Usage Today | `sensor.<circuit>_daily_energy_usage` | Today's kWh from native energy or the automatic watt-to-kWh helper. |
| Cost Today | `sensor.<circuit>_cost_today` | Recorded or estimated daily cost, when available. |
| Average kWh per Day | `sensor.<circuit>_average_kwh_per_day` | Average across up to seven completed days. |
| Average Cost per Day | `sensor.<circuit>_average_cost_per_day` | Completed-day cost average, when available. |

**Entity Detail Level** controls the entity set: **Simple** exposes summaries and daily controls; **Standard** adds configured feature entities; **Expert** adds only the diagnostic groups you select under **Expert Entity Groups**. Existing manual entity-registry choices are respected. See the [compact entity model](docs/entity-model.md).

![Entity detail settings for Simple, Standard, and selected Expert groups](docs/images/readme/entity-detail-level.png)

## Appliance detail

On the Home dashboard, **Issues** shows how many appliances need attention on the selected meter and names up to three. Earlier energy periods label this count **Current issues**. Open the count to see each appliance's reason and next action. Choose **All meters** to review the household together.

Open an appliance tile or **Appliance Insights** to inspect a circuit. Investigation links keep the meter selected when you share or reopen them. If an older link matches several meters, choose the meter to see its evidence and feedback controls. Insights lists direct-meter and NILM appliances together, with running, attention, learning, NILM, and data-problem filters. Setup Health and the Needs Attention filter show each affected appliance once per meter, combining current warnings with actionable appliance checks. Warnings remain visible when notifications are off.

![Appliance Insights with activity, energy comparisons, source quality, and readiness](docs/images/readme/appliance-insights.png)

**Appliance Detail** starts with activity, watts, energy, cost, data freshness and the first thing to check. The colored band shows the typical range at this time of day, with a marker for today's usage. Expand **What changed?** for a breakdown in percentage points when evidence is available.

Expand the sections below for:

- Alert evidence and source watts/amps history, with 24-hour, 7-day, and 30-day ranges.
- **Today vs Normal**, comparing energy, runtime, run count, cost, and demand at the same point in the local day. Projections and completed-day normal ranges are labeled separately.
- **Why Energy Changed**, showing supported runtime, running-power, and cycle-count contributions; unsupported differences remain unexplained.
- Applicable health, cycle, standby, HVAC, and water-context evidence.

Direct measurements and **Estimated by NILM** values are labeled separately. Low-confidence NILM asks for review; it does not establish an appliance fault.

### Operating patterns and Watch

Open **Appliance Detail → Operating patterns** on a supported direct meter. Two refrigerator stages can draw nearly identical watts while using very different reactive power (VAR) and apparent power (VA). The Analyzer uses those differences and power factor to separate up to five recurring operating stages. Each comparison shows the usual range, the recent value and how much of the daily energy difference came from runtime or running watts.

**Setup Health → Appliance measurements** shows configured roles, the last aligned measurements and observed update interval. Watch uses six distinct, stable watt readings per block. A fresh report of the same wattage counts, including zero while idle. Rereading a cached state adds no coverage. At ten-second reporting, this can capture sustained operation but can miss brief pump starts and transients. Electrical readings must be within two seconds of watts. Where measured power factor is absent, the Analyzer can calculate it from W/VA. Missing or inconsistent readings can leave a stage in **Learning**.

In **Advanced Settings → Supporting Sensors**, a pump, dryer, EV charger, HVAC system, dishwasher or washer can learn from its own **Appliance operating status**. Choose a sensor, binary sensor, toggle helper, dropdown helper or switch that reports actual operation. A switch that simply enables the appliance or a helper calculated from the same circuit meter can give misleading results. All mappings are optional. Learning is on by default and can be disabled per circuit.

Leave **Running states** and **Idle states** empty for common values such as `on`, `charging` and `idle`. For other devices, select or type the raw states for each group, including numeric codes such as `02`. Custom entries replace that group's defaults and take priority over automatic matching. Unknown, unavailable, restored and conflicting readings provide no label. Binary sensors, helpers, switches and enum sensors can stay unchanged for a long cycle. Measurements still expire after ten minutes. Once two separate days agree, a matching electrical stage can resolve readings between the on and off thresholds. Normal dwell times still apply.

An EV charger can also use charging power from the vehicle or charger in W or kW. HVAC learns from the linked thermostat's current action or a separate equipment contact. When a single linked thermostat lacks an action, a dedicated compressor or heating signal can supply it. For a shared gas furnace, enable the gas heat setting and use a burner or heat-only signal. During a heating call, a learned blower stage above the off threshold can confirm heat below the default start threshold. A start threshold you set remains the minimum on a shared meter. A learned fan-only stage does not count as heating.

With water correlation enabled, a washer or dishwasher can use binary or numeric flow sensors. Any flowing line indicates water use. All selected lines must report no flow to confirm it stopped. The Analyzer never sums overlapping meters. A stage must coincide with flow more often than standby on two separate days. This can keep a run open through a low-power step above standby for up to the configured merge gap. Water use alone never starts a run.

For deterioration checks, each stage needs 14 reference days and three later comparable days. Days with maintenance, under 80% coverage or too much unclassified time are excluded. **Watch** opens quietly for repeated changes or sustained drift. **Possible issue** requires an electrical change and independent timing or performance evidence together on at least two of the three recent days. Linked electrical quantities count as one source of evidence. Pump results refer to the whole circuit and require pressure or energy-per-litre evidence for that stronger label. Mixed circuits and NILM estimates are excluded. These comparisons stay in the panel during field evaluation and send no new notifications.

If a familiar active stage disappears and a different one takes its place for three consecutive comparable days, Watch shows both wattages. A different operating mode may explain the change. Returning to the original stage clears that notice. The Analyzer keeps the original reference so it can recognize a repeat. Choose **Relearn** to accept a permanent change.

Under **Advanced Circuit Settings**, optional mappings vary by appliance. They include cabinet temperature and door state, pump pressure and cumulative delivered volume, humidity and cycle completion. Single-phase loads can also use peak current, phase angle and harmonic active power. Use sensors measuring the same appliance. Changing mappings or choosing **Relearn** starts a new reference.

![Refrigerator detail with 24 hours of measured watts and amps](docs/images/readme/appliance-detail.png)

## Features

Enable and tune features under **Configure > Advanced Circuit Settings**. The form only shows settings that apply to the selected circuit. Sensitivity presets are **Quiet**, **Balanced**, and **Sensitive**.

![Advanced settings for the selected appliance](docs/images/readme/advanced-settings.png)

### Energy, goals, and cost

| Feature | What it does |
|---|---|
| Usage spikes | Compares daily kWh with learned history and requires repeated high-usage evidence. |
| Daily goals | Tracks a per-circuit kWh target; set the goal to `0` to clear it. |
| Billing cycle | Tracks current-cycle usage and forecasts against a configured budget. |
| Cost and Time-of-Use | Records cost using shared rates and peak periods, in Home Assistant's configured currency. |
| Utility / Opower comparison | Compares utility kWh with measured mains kWh over the same period. |

Power-only circuits derive kWh from consecutive real-power samples. Dual-phase circuits use both leg counters when configured. With only one leg counter, the analyzer derives whole-circuit energy from the combined watts. A native cumulative kWh source is still needed for the setup's Energy Dashboard readiness check.

Set shared base and Time-of-Use rates, peak times, weekdays, and label on the **CircuitSetup Energy Analyzer** device. Set appliance budgets and cycle start days in advanced settings. Configure utility sources under **Configure > Utility / Opower Comparison**; use a Recorder Statistic ID only when no matching entity exists.

The **Electricity Rate** sensor prefers the current valid Opower-derived rate, then the last known valid rate, then the configured base rate. Recorded costs are used when complete. With Time-of-Use and insufficient interval coverage, ambiguous whole-day estimates remain unavailable. Estimates omit taxes, fixed fees, and other utility billing rules; delayed utility data can temporarily disagree with meter data.

![Daily appliance energy and cost history with current and average daily values](docs/images/readme/daily-cost-energy.png)

### Appliance behavior and health

Cycle tracking measures starts, runtime, duty cycle, and current activity. Standby analysis estimates the low-power **Always On** load and classifies off/standby/on states.

Predictive health looks for sustained changes in energy per runtime hour or completed cycle, cycle duration, and starts per runtime hour. Its daily comparison needs fourteen comparable reference days plus three recent days. Short-cycle checks also require learned completed sessions. Maintenance-affected evidence is excluded; missing comparable context keeps the result in **Learning**.

Direct-meter refrigerators and freezers with watts, amps, and power factor can also learn a repeating compressor signature and flag persistently changed operation. These findings suggest inspection, not a particular failed part.

![Today vs Normal comparing appliance energy, runtime, cycles, power, cost, and demand](docs/images/readme/appliance-comparison.png)

### HVAC, rain, and water

- **HVAC weather context** compares runtime with similar outdoor conditions, learning from at least three distinct prior local dates. Mini-split operation can remain below default running thresholds; adjust these for your equipment when needed.
- **Thermostat response** learns heating and cooling separately from completed eligible days. Link served thermostats in advanced settings; with several thermostats, map zones explicitly. The response score is `100 × expected runtime / recent runtime`: 100 matches normal, lower is slower. Standard/Diagnostic learning needs 50 reference core days plus five recent core days before notifications; Lightweight uses 12 plus five. Coverage and comparable weather/equipment requirements also apply. This is a field-performance trend, not a COP or efficiency rating. A blower represents gas-furnace heating only when explicitly configured; cooling belongs to the compressor or combined system.
- If a furnace shares its CT with a condensate pump, select **HVAC Blower** and **A primary appliance plus other loads**, link the thermostat, and enable **Blower Represents Gas Heat**. During a reported heating call, three fresh watt readings spanning at least one minute must meet the blower’s on threshold (80 W by default). Gaps over 90 seconds restart confirmation. Fan circulation and brief pump pulses alone do not count toward heating runtime. The CT continues to report combined circuit energy. A sustained accessory load during a heating call can still resemble the blower.
- **Rain and pump correlation** accounts for rainfall and, for sump pumps, compressor/humidity condensate context. It needs ten dry, compressor-free context samples. It does not create a missing-pump alert simply because the pump has not run during rain. **Pump Drivers Over Time** aligns completed sump-pump cycles with rain and HVAC history; timing correlations do not establish causes.
- **Water-flow correlation** looks for unexplained flow or appliance activity without expected flow. It needs ten retained context samples. Shared sources can be explained by another mapped appliance; water heaters can use recent flow because heating may follow a draw. No configured flow source means **Unconfigured**, not a mismatch.

- **Pump incident timelines** learn each directly monitored water, well, sump, or pool pump separately. After 12 eligible completed runs from prior days, the Analyzer can flag circuit draw lasting unusually long for that pump. It also checks for four consecutive short runs starting at half the pump’s usual lower-end interval or faster, once it has learned 11 start intervals. The alert includes the pump’s typical timing, measured watts, flow and leak-contact states. When enough completed runs have stable power measurements, it also reports if the current draw falls below the learned running range. Shared loads can contribute to the measured watts.
- Select flow sensors and leak contacts in the pump’s advanced water settings. Water and well pumps can also use the household flow source. Sump and pool pumps use explicitly linked flow sources. Appliance Detail keeps the latest six incident timelines. Unusual Runtime notifications send one opening and one recovery summary. Recovery requires five measured idle minutes and, for short cycling, a quiet period based on that pump’s start intervals. Missing power interrupts timing. Unavailable flow and contact readings are labeled separately.

![Full-day HVAC power with temperature context and water-using appliance power with flow rate](docs/images/readme/hvac-water-context.png)

### Electrical, mains, and solar

| Check | Inputs and interpretation |
|---|---|
| Demand | Rolling average watts and today's peak; configure a window and optional limit. |
| Capacity | Current, or watts plus voltage, compared with a configured circuit rating. |
| Dual-phase leg balance | Both legs' real power while a 240 V appliance is drawing meaningful power. |
| Metric consistency and power-quality drift | Available W, A, V, VA, VAR, and power factor; helps identify mapping, calibration, stale-source, or behavior changes. |
| Mains balance | Mains minus monitored loads. Positive residual is often unmonitored load; a large negative residual warrants checking direction, pairing, solar, and double counting. |
| Solar flow | Signed mains/net power plus solar generation: import/export, consumption, self-consumption, surplus, and flexible-load hints. Read-only; control loads through your own automations. |

Capacity diagnostics are operational evidence only. They do not verify breaker, wire, plug, appliance, or code suitability.

Voltage and frequency provide shared mains context. Do not treat apparent power (VA), reactive power (VAR), or harmonic active power as ordinary appliance watts. Automatic assignment leaves harmonic and `total` sensors unassigned for review.

![Demand window, watt limit, breaker rating, and capacity-warning settings](docs/images/readme/electrical-settings.png)

## Automatic sensor association

Open the meter's **Configure → Automatic Sensor Association** options to turn
on local learning. Discovery is off by default. Exclude devices you do not
want considered. Load Separation still needs to be enabled on mixed circuits
and mains. Dedicated appliance circuits can learn independently.

The Analyzer compares changes in switches, lights, covers, fans, binary sensors,
thermostat actions and recognized equipment status with measured changes in
watts. It learns from new events. It does not scan Recorder history. A garage
door's movement can explain a brief motor run while a light stays on longer.
Short or small changes need enough meter samples above the observed noise.
If the meter misses the whole run, there is no electrical evidence to match.
Discovery checks the entity list once when the meter starts. Reload the meter
after adding a device or if a status sensor was unavailable during startup.
The Analyzer pauses matching on very busy inputs to limit CPU use and avoid
guessing which event caused a change.

Review **Discovered associations** in **Load Separation** or **Appliance
Detail**. **View evidence** shows the last power step and a dashed marker
for the sensor transition. Suggestions need at least five matches and a
score of 70%. A unique match with at least ten observations, matching stops
and a score of 90% can prioritize an identification and suggest its name.
Scores express the strength of the observed pattern. A scene or schedule
can cause unrelated devices to change together.

**Confirm** saves the association. Review and apply the proposed appliance
name separately. An eligible sensor can also be linked as a reference or as
an appliance operating status. Only do this when it measures actual operation.
**Ignore** hides a match until you restore it or relearn the circuit.
Associations alone never publish an appliance, change energy totals or
trigger notifications.

The meter uses up to 30 days of transition evidence and drops older events
when saving a checkpoint. Runtime
diagnostics include subscribed and skipped entities (up to 1,024 monitored
per meter), queue depth, dropped events and worker timings. To check CPU
and memory use offline, run `python -m scripts.benchmark_sensor_association`
in the test environment.

## Experimental load separation (NILM)

NILM estimates individual loads from aggregate real power. Enable it only for the sources you want to review:

- Whole-home mains.
- A mixed circuit with **Several loads with no primary**.
- **A primary appliance plus other loads**.

Open **Load Separation**, or choose **Review NILM Assignments** on the **Insights** tab.

Start with the recognition question. Compare the watts, duration and last occurrence, then choose **Identify appliance** to prepare a label. **Show another occurrence** changes the graph when another completed example exists. **I'm not sure** skips this item for now without changing learning. Expand **Advanced** for signature details, reference sensors, validation, merging and publication.

1. Review recurring detections in **Needs Review**. Select a card to focus its completed occurrence on the graph.
2. Assign a signature/session, or drag across the graph and choose **Label appliance interval**. For primary-plus-mixed sources, **Confirm primary appliance** preserves the configured appliance identity.
3. Validate completed sessions or link **Reference sensors**. Review confidence, false-positive/false-negative rates, and power/energy errors when available.
4. Publish only trustworthy assignments to create estimated Home Assistant appliances. Use **Remove HA Device** to stop publication; removed assignments can be restored for review.

![Load Separation with measured mains history and the interval-labeling control](docs/images/readme/experimental-nilm.png)

![NILM review lanes with recurring detections and a focused load inspector](docs/images/readme/nilm-review.png)

The graph shows measured source watts; separated power and energy are estimates. Open sessions are provisional, overlapping loads may remain ambiguous, and unexplained energy stays unassigned. Supporting VA, VAR, current, and power factor improve matching without being counted as watts. Known-load masking and overlays apply only to mains; helper circuits are corroborating evidence, not subtraction meters or component owners.

When two loads draw similar watts, the analyzer compares their changes in apparent power (VA) and power factor when available. Missing measurements leave the comparison open. If the VA change is too small to support the watt change, the analyzer leaves the load type unknown. Your labels still take precedence.

With **Balanced** or **Sensitive** detection, a low-noise circuit can learn a smaller step down to 40 W. The analyzer waits for two similar, confirmed on/off cycles lasting at least 30 seconds each before detecting the next run. Learning starts over after a data gap or restart. **Quiet** keeps its usual threshold.

When two loads start one reading apart, the analyzer can separate them after two matching stops if different supply legs or distinct recurring signatures support the split. For a completed run with competing appliance matches, it also considers learned run times and the direction of reactive power changes at startup and shutdown. A regular start time can support a duration match. Timing alone cannot identify a running appliance. Reviewed multi-stage runs teach which stage starts and stops the appliance.

A linked `switch`, `binary_sensor`, or `input_boolean` can provide authoritative on/off state while available. A linked real-power sensor supplies validation evidence without replacing NILM energy. **Link and Import History** and **Refresh Reference History** import recorder-backed intervals without duplicating them.

Reference power thresholds are in watts. The importer converts recorded power readings before applying the thresholds. If the reference goes unavailable for the rest of the selected window, the imported interval stops at the outage and the appliance's actual stop time remains unknown. Predictions during an uncovered outage stay unevaluated.

Interval edits remain unsaved until **Save** or **Save Changes**; **Cancel** discards the draft. **Expected** keeps a reviewed load in the model without publishing it. After restart, component state waits for fresh source evidence. NILM estimates are not safety or control evidence.

## Alerts and feedback

**Review evidence** opens the warning for that appliance. **Open sensor** opens the affected entity in Home Assistant, and **Open Setup Health** helps investigate missing or multiple inputs. **Verify appliance match** opens the estimated appliance assignment. A meter that is only learning normal use shows its learning status without asking for a setup change.

**Activity Summary** describes current operation. An observation records unusual evidence; **Possible issue** means repeated evidence crossed an alert threshold. Learning, source quality, and NILM confidence remain separate.

On a shared water, well, sump, or pool pump circuit, **Circuit active** means the meter still sees a load after the pump's electrical pattern disappears. The Analyzer compares watts with power factor or reactive power during a run and remembers the load left after confirmed stops. Once the stop dwell passes, `is_running` is false and the remaining draw no longer extends pump runtime. The meter still reports total circuit energy.

To help the Analyzer learn which load is the pump, link one flow meter to the circuit or set **Delivered pressure sensor** to a sensor on the pump's discharge line. You can use both. The Analyzer compares three distinct water reports during a run with readings near the electrical stop. It looks for flow changing from active to inactive or pressure recovering above all three readings. It ignores pressure changes while linked flow continues. Missing or stale readings provide no evidence. Household flow can still inform incident alerts without training a specific pump.

**Fallback pressure recovery** defaults to 14 kPa (about 2 psi). After at least five consistent recoveries with the same water sensors, the Analyzer uses half the typical pressure rise, bounded between one quarter and four times the fallback. It prefers stops confirmed by flow and returns to the fallback when recovery varies too much. Changing the pressure or flow mapping prevents previous water observations from identifying loads on the new mapping. This water evidence needs watts plus power factor or reactive power. Ordinary watt-based detection still works on its own.

After two supported runs with similar electrical readings, the `pump_evidence` attribute can show `water_pattern`. The Analyzer also learns recurring loads left behind after these stops. Other values are `matched` for an electrical match, `background` for a likely other load, and `power_only` for a wattage estimate. Live detection still uses electrical readings, so a pump running without flow can trigger a warning. Loads with similar electrical patterns can be difficult to distinguish.

When an alert appears:

1. Select **Open evidence** in the notification. **Alert Evidence** shows the observed/expected comparison, history graph, explanation, and technical details.
2. Check source availability, units, CT direction, phase pairing, and appliance assignment before investigating the appliance.
3. Choose a response and select **Apply**. You have eight seconds to select **Undo**. Leaving the panel during that time also cancels the response. Direct Home Assistant service calls take effect immediately.

Administrators can open **Saved alert feedback** from Setup Health or alert evidence to review decisions and clear active notification rules. Clearing a rule preserves earlier learning and assessments. For thermostat efficiency alerts, marking a pattern expected starts a new baseline.

| Response | Effect |
|---|---|
| Dismiss | Acknowledges the current episode. A later recurrence can alert again. |
| Expected | Mutes matching notifications for 90 days without changing sensitivity or thresholds. |
| Confirmed issue | Retains your assessment; affected HVAC response episodes are excluded from learning. |
| Not helpful | Requires more repeated matching evidence for about 45 days. |

Native persistent notifications clear when their evidence is no longer current. Per-appliance preferences control delivery and categories; lifecycle updates such as learning or recovery are off by default. Companion App notifications can open the same view using the alert's `evidence_path` for `data.url` and Android `data.clickAction`.

![Alert evidence comparing observed and expected values with investigation context](docs/images/readme/alert-evidence.png)

**Weekly Appliance Digest** is opt-in from Setup Health. It separates top energy users, changes from each appliance's normal, unresolved alerts, and historical observations. Week-over-week rankings require two full eligible seven-day weeks. Delivery can stay in the panel or use persistent/mobile notifications.

### Suggested settings

Open **Configure > Review Suggested Settings**. Suggestions show the current/default/proposed values, units, reasons, and evidence; supported thresholds can preview historical impact. Changes are applied only when you approve them.

**Apply Suggestion** and **Dismiss For Now** suppress that setting for 30 days; **Deny Suggestion** suppresses it for 90 days. Applied changes have undo/reset paths. The optional `sensor.<circuit>_settings_suggestions` exposes a bounded preview of up to five pending suggestions.

![Suggested settings with proposed values and review actions](docs/images/readme/suggested-settings.png)

## Controls and automations

Use circuit controls for everyday changes:

| Control | Entity |
|---|---|
| Relearn baseline | `button.<circuit>_relearn_baseline` |
| Alert sensitivity | `select.<circuit>_alert_sensitivity` |
| Daily kWh goal | `number.<circuit>_daily_energy_goal` |
| Pause alerts / maintenance | `switch.<circuit>_maintenance` |

Maintenance keeps telemetry and totals visible while pausing appliance notifications and excluding affected evidence from learning. Relearn after appliance replacement or CT remapping; it starts fresh learning while retaining history.

![Appliance controls for sensitivity, daily energy goal, pausing alerts, and relearning](docs/images/readme/appliance-controls.png)

For a washer-finished automation, use Activity Summary's `is_running` attribute. Replace the example entity and notification target with your own:

```yaml
alias: Washer finished
trigger:
  - platform: state
    entity_id: sensor.washer_activity_summary
    attribute: is_running
    from: true
    to: false
    for: "00:03:00"
action:
  - service: notify.mobile_app_phone
    data:
      message: Washer cycle appears finished.
```

For custom alert notifications or follow-up actions, import the [alert automation blueprint](blueprints/automation/circuitsetup_energy_analyzer/energy_alert_notification.yaml). It uses summary evidence, waits until learning finishes, and stays quiet during maintenance. Its additional persistent notification defaults off to avoid duplicates. User-authored blueprint actions run independently of the integration's native delivery preferences.

Advanced actions are available in **Developer Tools > Actions** under `circuitsetup_energy_analyzer`; see the [action definitions](custom_components/circuitsetup_energy_analyzer/services.yaml) for fields. Use an analyzer entity target where supported, or the configured `circuit_id`. Actions include maintenance, relearning, alert feedback, settings, NILM review, mapping checks, diagnostic export, and retained-history CSV export.

If several meters share a circuit ID, target an Analyzer entity on the intended meter. A `circuit_id` alone can match multiple meters. Entity targets must belong to one meter and agree with any supplied `entry_id`.

Successful actions emit `circuitsetup_energy_analyzer_<action>`, with two shortened completion events:

| Action | Completion event |
|---|---|
| `generate_nilm_sensor_label_intervals` | `circuitsetup_energy_analyzer_generate_nilm_label_intervals` |
| `convert_nilm_appliance_to_direct_meter` | `circuitsetup_energy_analyzer_convert_nilm_to_direct_meter` |

## Learning and retained data

Most behavior checks need at least seven days or enough completed cycles. Health and thermostat-response models need more comparable history; **Learning** can persist when weather, maintenance, or missing sources make days ineligible.

The analyzer retains compact local evidence separately from Home Assistant Recorder:

| Retention mode | Evidence window |
|---|---:|
| Lightweight | 18 days |
| Standard | 45 days |
| Diagnostic | 180 days |

Watch checkpoints compact stage summaries separately about once an hour and at shutdown. It adds no Recorder entities or continuous raw trace. Older assignments that saved VA or VAR as watts are resolved before duplicate removal. Previously recorded energy totals are preserved. Power-derived energy comparisons rebuild from complete days after the measurement change.

To compare sampling intervals offline, run `python -m scripts.benchmark_appliance_watch --seconds 1200 --repeats 2` in the development environment. It replays a synthetic pump trace at 1, 5, 10 and 30 seconds, checks quiet and drifting examples, and measures Watch processing and summary storage for 14, 24 and 48 channels. The replay leaves meter settings unchanged.

Additional caps bound alert history, feedback, suggestions, context samples, and NILM inventories. Recorder history still determines what is available to history graphs and reference imports. Retention does not replace Home Assistant backups or the Energy Dashboard.

To reduce Recorder growth, circuit sensors keep volatile timestamps, sample diagnostics, projections and large evidence previews out of recorded attributes; their live dashboard attributes remain available. Attribute-only detail and billing forecasts publish at most once per minute when source updates arrive. Measured energy, cost and power states, availability and status transitions still publish immediately. A timestamp-only change does not republish an unchanged sensor. Existing Recorder rows are left to your normal retention settings.

## Troubleshooting

Start with **Setup Health** and Home Assistant **Repairs**. Read the relevant entity's `status_explanation`, source IDs, sample counts, and timestamps before changing thresholds.

![Setup Health checklist with the next action for configured circuits](docs/images/readme/setup-health.png)

| State or symptom | What to check |
|---|---|
| **Needs data** | Missing, stale, unavailable, or incorrectly mapped sources. |
| **Learning** | Retained days/cycles and comparable context; do not enable every diagnostic entity to fix this. |
| **Waiting For Energy Change** (`waiting_for_delta`) | The first positive native kWh delta or enough consecutive watts samples. A zero daily total can mean waiting, not true zero usage. |
| **Missing Metrics** (`missing_metrics`) | Optional inputs required for that check. |
| `not_dual_phase` / `missing_mains` | The check does not apply to the current topology or has no mains source. |
| Negative load watts / `inconsistent_export` | CT direction, phase mapping, and derived power-flow mode. |
| `no_match` | Utility data may cover a different period or arrive late. |
| `projected_over_budget` | The current projection exceeds the configured billing budget. |
| `active_solar_supported` | Available solar surplus can support the configured flexible load. |

For status-based automations, prefer `raw_status` where exposed rather than a translated display label.

Report problems through [GitHub issues](https://github.com/CircuitSetup/CircuitSetup-Energy-Analyzer/issues), with the integration/HA versions, affected circuit, and relevant diagnostics. Review exports for private information before sharing.
