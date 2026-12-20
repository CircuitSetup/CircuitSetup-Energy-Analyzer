# CircuitSetup Energy Analyzer

See which appliances are running, what they cost and why your electricity use changed. CircuitSetup Energy Analyzer learns each circuit's usual pattern **locally in Home Assistant**. Start with one power sensor in watts or kilowatts.

[Install](#installation) · [Setup](#setup) · [Dashboard](#dashboard) · [Features](#features) · [Alerts](#alerts-and-feedback) · [Automations](#controls-and-automations) · [Troubleshooting](#troubleshooting)

![Home energy summary showing 24 kWh used, three appliances running, and a heat pump flagged for review. The EV charger leads at 7.8 kWh.](docs/images/readme/home-energy.png)

**Why is the heat pump flagged when the EV charger used more?** The bars rank energy use. **Issues** shows which appliances need attention. In this sample home, the heat pump has used 6 kWh, 20% above its usual 5 kWh by this time of day. [See where the extra kilowatt-hour went](#why-energy-changed).

## What you can use it for

| Question | Where to look |
| --- | --- |
| Which circuits explain today's increase? | Check [today's measured summary](#dashboard) for the largest changes in kWh. |
| Is the fridge running longer or drawing more power? | Compare watts and hours for the same [operating stage](#operating-patterns-and-watch) across days. |
| Is cooling taking longer in similar weather? | Compare response times for each zone in [HVAC & Thermostats](#hvac-rain-and-water). |
| Was water still flowing when the well pump ran long? | Line up watts, starts, flow and leak contacts on the [pump timeline](#pump-incident-timelines). |
| Will I stay within my electricity budget? | Check the [billing forecast](#energy-goals-and-cost) and compare measured kWh with utility data. |
| How much solar power am I sending to the grid? | [Solar flow](#electrical-mains-and-solar) splits generation into home use and export. |
| What causes that short spike on the garage circuit? | [Sensor association](#automatic-sensor-association) matches device activity to power changes. [Load Separation](#experimental-load-separation-nilm) estimates individual loads. |
| Can I get a message when the washer finishes? | [Use the washer automation](#controls-and-automations) or build your own from the Analyzer's entities. |

The Analyzer works alongside Home Assistant's Energy Dashboard. Keep your long-term energy totals there and open the Analyzer to investigate an individual run or a change in consumption. The examples use sample data. Available checks depend on your sensors and history.

## Dashboard

Open **Home** to check live power, current, running appliances and issues. Search for an appliance, rank circuits by energy or cost, or line up the run timeline with a spike in mains power. A 240 V appliance with both legs assigned appears as one series.

![A day of mains watts and amps alongside individual appliance power, with the largest peaks in the evening](docs/images/readme/demo-dashboard.png)

Open **Today's measured summary** in **Insights** (or **Home** in the Simple layout) to compare usage since midnight with a typical day up to the same time. In the sample home, usage is 4 kWh above normal. The EV charger added 3.2 kWh and the heat pump added 1 kWh, while the dryer used 0.6 kWh less.

<details>
<summary>See the three largest changes and the whole-home total</summary>

![Today's measured summary showing 24 kWh against a normal 20 kWh, with links to the EV charger, heat pump and dryer](docs/images/readme/measured-summary.png)

The list shows up to three changes ranked by absolute kWh. Other loads can move the total too. Without a single usable mains measurement, the summary covers monitored circuits only. It excludes estimated loads. While the baseline is learning, you can still see the measured total.

</details>

Use the date picker to compare two consecutive periods of equal length or download a CSV. Select a legend item to isolate a series, then select it again to restore the others. **Expand chart** adds zoom, pan and reset controls. The arrow opens the displayed time range in Home Assistant History.

<details>
<summary>Choose a layout or update an existing dashboard</summary>

Under **Configure > Create Or Update Dashboard**, choose a layout. The cards ship with the integration, use the current entity registry and have no third-party Lovelace dependencies.

| Layout | What you get |
| --- | --- |
| **Simple** | Home and Energy & Costs, including available weather, water, thermostat and published load estimates. |
| **Standard** | Adds Insights with today's measured summary, billing, load review and available mains and HVAC readings. |
| **Expert** | Adds an alphabetical appliance directory to Insights. |

Choose **Match Entity Detail Level To Layout** if the layout needs more entities. After an upgrade, copy your custom edits before updating the generated dashboard. An administrator can also confirm **Setup Health → Update dashboard**. **Remove Existing Dashboard** removes the generated dashboard.

For a custom dashboard, see the [example YAML](docs/dashboard-example.yaml).

</details>

## Appliance detail

Select an appliance tile or open **Appliance Insights**. To investigate a warning, select **Issues** on Home. It lists the reason and next step for each affected appliance, even with notifications off. Choose **All meters** to review the household together. When browsing an earlier period, **Current issues** still refers to now.

### Why Energy Changed

**The heat pump ran for three hours, half an hour longer than usual.** It averaged 2 kW while running and started the usual number of times. At 2 kW, that additional half hour accounts for the full 1 kWh increase. Check the [weather and thermostat schedule](#hvac-rain-and-water) first.

![Appliance Detail showing 6 kWh, 20% above normal. The expanded What changed panel attributes all 20 percentage points to runtime.](docs/images/readme/what-changed.png)

The blue band marks the normal range at this time of day. The vertical line marks today's usage. Expand **What changed?** to see how much of the difference comes from runtime, running power and cycle count. If the readings can't separate those effects, the Analyzer leaves the difference unexplained.

<details>
<summary>Explore Appliance Insights, History and Today vs Normal</summary>

Filter **Appliance Insights** by running state, attention, learning, NILM or data problems. Direct measurements and **Estimated by NILM** values are labeled separately. A low-confidence estimate calls for checking the match. Links preserve the selected meter. If an older link matches multiple meters, choose the right one before reviewing evidence.

![Appliance Insights with activity, energy comparisons, source quality and learning status](docs/images/readme/appliance-insights.png)

In **History**, switch between 24 hours, 7 days and 30 days to see when a load started or stopped.

![Refrigerator watts and amps over 24 hours, including regular cycles and a longer high-power interval](docs/images/readme/appliance-detail.png)

Under **Energy and comparisons**, **Today vs Normal** compares energy, runtime, starts, cost and demand. Read the same-time range separately from the completed-day range and the end-of-day projection.

![Today vs Normal with current readings, typical ranges and projected daily values](docs/images/readme/appliance-comparison.png)

</details>

### Operating patterns and Watch

A refrigerator can use more electricity even when it runs for exactly the same length of time. In this example, one stage still runs six hours a day, but its typical draw rose from **118 W to 136 W**. That adds **0.108 kWh per day**. All three recent days were above the usual range of 115–121 W.

![Watch comparing six hours at 118 W with six hours at 136 W and attributing the extra energy to power](docs/images/readme/operating-patterns.png)

Open **Appliance Detail → Operating patterns** on a supported directly metered appliance. Reactive power (VAR), apparent power (VA) and power factor help distinguish up to five recurring stages, even when two stages draw similar watts.

**Watch** flags repeated changes or gradual drift. For **Possible issue**, the Analyzer also needs an independent change in timing or performance on at least two of the same three days. During field evaluation, these findings appear only in the panel. They don't trigger new notifications or identify a failed part.

<details>
<summary>How Watch learns and what to check if it stays in Learning</summary>

- Open **Setup Health → Appliance measurements** to check the configured sensors, aligned readings and update interval. Watch needs six distinct, stable watt reports per block. A fresh report of the same value counts. Reading a cached value again adds no coverage.
- Electrical readings must be within two seconds of the watt reading. The Analyzer can derive power factor from W/VA. Ten-second reporting can capture sustained operation but miss brief starts.
- Each stage needs 14 reference days and three later comparable days. Maintenance, less than 80% coverage or too much unclassified time can disqualify a day. Mixed circuits and NILM estimates are excluded.
- Linked electrical quantities count as one source of evidence. Pump results cover the circuit and need pressure or energy-per-litre evidence for the stronger label.
- When a new stage replaces a familiar one for three comparable days, check for an operating mode change. Returning to the original stage clears the notice. Choose **Relearn** to accept a permanent change.

</details>

## Features

Use **Configure > Advanced Circuit Settings** to tune the checks available for each circuit. Choose **Quiet**, **Balanced** or **Sensitive** for alert sensitivity.

### Energy, goals, and cost

Set a daily kWh goal for an appliance or a budget for its billing cycle. The Analyzer tracks progress, forecasts the cycle total and checks for repeated spikes against learned usage. Set a daily goal to `0` to clear it.

Set shared base and **Time-of-Use** rates, peak periods and weekdays on the **CircuitSetup Energy Analyzer** device. Peak hours apply every day by default. Turn off all seven weekday switches to use the base rate all week.

Set each appliance's budget and billing start day in its advanced settings. Use **Configure > Utility / Opower Comparison** to compare measured mains kWh with utility data for the same period.

<details>
<summary>See daily energy and cost history and how estimates work</summary>

![Daily appliance energy and cost charts with today's readings and daily averages](docs/images/readme/daily-cost-energy.png)

- The Analyzer can derive kWh from consecutive power readings. On a dual-phase circuit, it uses both energy counters when available. With only one counter it uses the combined watts. The Energy Dashboard readiness check still requires a native cumulative kWh source.
- **Electricity Rate** prefers the current valid Opower rate, then the last valid rate, then the configured base rate. Use a Recorder Statistic ID only when you have no matching utility entity.
- Complete recorded costs take priority. If gaps make a Time-of-Use estimate ambiguous, cost stays unavailable. Estimates use Home Assistant's currency and omit taxes, fixed fees and other billing rules. Utility data may arrive late.

</details>

### Appliance behavior and health

Follow starts, runtime, duty cycle and low-power **Always On** consumption. A short-cycling check uses completed runs. Predictive health looks for sustained changes in cycle length, starts per running hour and energy per hour or cycle.

The daily health comparison needs fourteen comparable reference days plus three recent days. Maintenance-affected evidence is excluded. Directly metered refrigerators and freezers with watts, amps and power factor can also learn a recurring compressor pattern.

### HVAC, rain, and water

**How quickly does each zone heat or cool?** Link the thermostats served by each appliance. In **Energy & Costs → HVAC & Thermostats**, compare recent runtime with the time the system usually needs under similar conditions.

![Heating and cooling gauges for a downstairs heat pump and an upstairs mini-split. Downstairs cooling took 50 minutes against a 40-minute baseline.](docs/images/readme/thermostat-response.png)

Downstairs cooling took **50 minutes** against a baseline of **40 minutes**. The response score is **80%** (40 ÷ 50 × 100). A score of 100% means the timing matches the baseline. Lower scores indicate slower response. This score describes how quickly the zone responds, independent of the equipment's rated efficiency.

<details>
<summary>Weather history, thermostat learning and shared furnace circuits</summary>

- Weather-adjusted runtime needs at least three distinct prior local dates. For mini-splits, check whether low-power operation falls below the default running threshold.
- Heating and cooling learn separately. Standard and Diagnostic retention require 50 comparable reference days plus five recent days for thermostat response notifications. Lightweight uses 12 plus five. Coverage, weather and equipment must also be comparable.
- Link each zone explicitly. For a gas furnace sharing a current transformer (CT) with a condensate pump, choose **HVAC Blower** and **A primary appliance plus other loads**. Link the thermostat and enable **Blower Represents Gas Heat**.
- During a heating call, three fresh readings spanning at least a minute must reach the blower threshold (80 W by default). A gap over 90 seconds restarts confirmation. Brief pump pulses alone don't count. A sustained accessory load can still resemble the blower. The CT measures combined energy. Cooling belongs to the compressor or combined system.

</details>

#### Pump incident timelines

**Did the water stop before the pump circuit went idle?** Open **Appliance Detail → Specialist diagnostics**. Here the flow meter fell from 12 L/min to zero at 6:36 PM. The circuit was still drawing 825 W three minutes later, when the Analyzer opened the incident. The basement leak contact stayed dry.

![A well pump typically runs for six minutes. Its circuit drew 825 W for nine minutes, including three minutes without measured flow.](docs/images/readme/pump-timeline.png)

Check for other loads on the circuit and verify the flow sensor before drawing conclusions about the pump. **Circuit active** means another load may still be drawing power after the pump stops. Once the stop is confirmed, `is_running` becomes false and pump runtime stops increasing. Circuit energy still includes the remaining draw.

<details>
<summary>Run timing, short cycling and recovery notifications</summary>

For each directly monitored water, well, sump or pool pump, the Analyzer learns typical timing from prior days. It checks for unusually long draw after 12 eligible completed runs. With 11 learned start intervals it can also flag four consecutive short runs starting at half the usual lower-end interval or faster. Stable power history can reveal unusually low draw.

Link flow sensors and leak contacts in the pump's advanced water settings. Water and well pumps can use household flow. Sump and pool pumps need explicit links. Appliance Detail retains the latest six incident timelines.

**Unusual Runtime** sends one opening and one recovery summary per incident when enabled. Recovery needs five measured idle minutes and, for short cycling, a quiet period based on the pump's start intervals. Missing power interrupts timing. Unavailable readings are shown separately.

</details>

<details>
<summary>How pressure and flow help distinguish the pump from background loads</summary>

With watts plus power factor or reactive power, the Analyzer can learn which load remains after the pump stops. Link one flow meter or a **Delivered pressure sensor** on the discharge line, or use both. Household flow alone can help explain incidents without training a specific pump.

The Analyzer compares three distinct water reports during a run with readings near the electrical stop. It looks for flow stopping or pressure rising above all three readings. It ignores stale readings and pressure changes while linked flow continues.

**Fallback pressure recovery** starts at 14 kPa (about 2 psi). After five consistent recoveries on the same sensors, the threshold becomes half the typical rise, limited to one quarter through four times the fallback. Changing the mapping starts fresh water observations.

After two similar supported runs, `pump_evidence` can show `water_pattern`. Other values are `matched`, `background` and `power_only`. Live detection still uses electrical readings, so the Analyzer can flag a run without flow. Loads with similar electrical patterns can be hard to distinguish.

</details>

<details>
<summary>Compare sump pump runs with rain, or appliance power with water flow</summary>

**Pump Drivers Over Time** lines up sump pump cycles with rainfall, compressor activity and humidity. Correlation needs ten dry, compressor-free context samples. Rain alone does not create a missing-pump alert.

Water-flow correlation needs ten retained context samples. It can flag unexplained flow or activity without expected flow. Another linked appliance may explain a shared reading. A water heater may start after a draw. Without a flow sensor, the check shows **Unconfigured**.

![HVAC power alongside outdoor temperature and water-using appliances alongside measured flow](docs/images/readme/hvac-water-context.png)

</details>

### Electrical, mains, and solar

**Where is the solar power going?** Connect solar generation and signed net mains power. If the inverter produces **4.8 kW** and the mains read **−1.6 kW**, the house is using **3.2 kW** and exporting **1.6 kW**.

![Solar flow diagram showing two thirds of 4.8 kW consumed at home and one third exported to the grid](docs/images/readme/solar-power-flow.svg)

**Solar flow** tracks grid import, export, self-consumption and surplus. It can indicate when enough surplus is available for a flexible load. You decide whether to act through your own automations.

| Check | What to look for |
| --- | --- |
| Mains balance | Subtract monitored loads from mains. A positive remainder often means unmonitored loads. For a large negative result, check solar, double counting, current transformer (CT) direction and pairing. |
| Dual-phase leg balance | Compare the two legs while a 240 V appliance is drawing meaningful power. |
| Demand | Compare rolling average watts and today's peak with your chosen window and limit. |
| Capacity | Compare current, or watts and voltage, with the circuit rating you entered. |
| Power quality | Look for inconsistent watts, amps, volts, VA, VAR or power factor. Check mapping, calibration and stale readings first. |

Capacity diagnostics are operational evidence only. They do not verify breaker, wire, plug, appliance, or code suitability.

<details>
<summary>See demand and capacity settings</summary>

![Electrical settings for demand window, watt limit, breaker rating and capacity warnings](docs/images/readme/electrical-settings.png)

</details>

## Automatic sensor association

A garage door starts moving. Two seconds later, the circuit jumps from 68 W to 488 W. In this example, the Analyzer matched **12 of 13** door movements to a **420 W** change. It can now suggest the garage door as a possible match in Load Separation.

![Discovered associations showing the garage door signal as a dashed line two seconds before a 420 W step, with 12 of 13 transitions matched](docs/images/readme/sensor-associations.png)

1. Under **Configure > Automatic Sensor Association**, enable discovery for the meter and exclude any entities you want it to skip. Discovery is off by default. Mixed circuits and mains also need Load Separation enabled.
2. Open **Discovered associations** in Appliance Detail or Load Separation. Choose **View evidence** to compare the dashed sensor marker with the measured power change.
3. **Confirm** saves the association. Review the proposed name separately. Link an eligible sensor as a reference or operating status only if it reports actual operation. **Ignore** hides a match until you restore it or relearn the circuit.

An association alone never publishes an appliance, changes energy totals or sends notifications. A shared schedule could explain a match.

<details>
<summary>Discovery settings, supported entities and matching thresholds</summary>

![Automatic Sensor Association settings with the discovery switch and entity exclusion list](docs/images/readme/discovery.png)

The Analyzer learns locally from new changes in switches, lights, covers, fans, binary sensors, thermostat actions and recognized equipment states. It checks the entity list when the meter starts. Reload the meter after adding devices or if a status sensor was unavailable at startup. It skips very busy inputs and can't match events the power meter misses.

Suggestions need at least five matches and a score of 70%. A unique candidate with at least ten matches, corresponding stops and a score of 90% can help identify and name a load. The score describes the strength of the pattern. The meter uses up to 30 days of transition evidence and monitors up to 1,024 entities.

</details>

## Experimental load separation (NILM)

**Non-intrusive load monitoring (NILM)** estimates individual loads from one shared power measurement. In the garage example, the meter sees 488 W for 32 seconds. If the other loads keep drawing 68 W, the motor accounts for the remaining 420 W.

![The garage circuit rises from 68 W to 488 W two seconds after the door signal. A 420 W motor over a steady 68 W background would explain the reading.](docs/images/readme/shared-circuit.svg)

The graph shows **measured source watts**. Separated power and energy are estimates. Overlapping loads can be ambiguous, active sessions are provisional and unexplained energy stays unassigned. NILM estimates are not safety or control evidence.

Enable **NILM Detection** for the sources you want to review under **Configure > Appliance Circuit Assignments**. Choose whole-home mains, **Several loads with no primary** or **A primary appliance plus other loads**.

1. Open **Load Separation** or **Insights → Review NILM Assignments**. In **Needs Review**, select a detection to focus the graph on a completed run.
2. Compare watts, duration and last occurrence. Choose **Show another occurrence** to compare runs, **Identify appliance** to label the load or **I'm not sure** to skip it without changing learning.
3. Check completed sessions against what actually ran. Under **Advanced**, link **Reference sensors** and review confidence, missed runs, false positives and energy errors when available.
4. **Publish only trustworthy assignments** to create estimated Home Assistant appliances. **Remove HA Device** stops publication. You can restore a removed assignment for review.

![Load Separation suggests the garage door for a 420 W load seen 12 times, with a typical duration of 32 seconds](docs/images/readme/nilm-review.png)

The two scores answer different questions. The **97% association score** describes how closely door movements and power changes line up. The **60% evidence strength** describes the recurring electrical pattern. Compare another run before you accept the suggested name.

<details>
<summary>Compare detection settings and check mains calibration</summary>

As a Home Assistant administrator, open **Load Separation** on a mains source and choose **Compare identification with circuit meters**. The Analyzer uses 48 hours of Recorder history from the same meter and up to 16 separately measured circuits. The first day supplies initial training. During the second day each test uses only earlier events for learning.

Compare **Quiet** (150 W), **Balanced** (100 W), **Sensitive** (50 W) and **Adaptive** (25 W) under **Advanced: detection sensitivity**. Meter noise can raise each minimum. A comparison leaves the setting unchanged. Check another period before using **Apply minimum**.

- **Identified correctly** counts correct circuit matches across all isolated, stable increases of at least 25 W. A circuit can contain several appliances, and one appliance run can produce several increases.
- **Precision** considers only named predictions with a matching reference. Check unidentified starts and unverified predictions as well.
- The replay tests mains detection before subtracting known loads. It estimates how well the system can separate patterns. It does not certify appliance identities or energy totals.

The replay estimates the mains scale from the training period alone. A new calibration period during evaluation suppresses the recommendation. If repeated large changes suggest a calibration issue, check the meter and CT settings. When the ratio returns to normal and the Analyzer can verify the old two-leg events, it offers a preview for rebuilding unreviewed fingerprints. Check the exclusion count and confirm the old gain affected both legs, with harmonic watts already at the correct scale. Applying a preview leaves Recorder readings and meter calibration unchanged. Reviewed or assigned data blocks replacement.

</details>

<details>
<summary>Label a time interval or validate it against another sensor</summary>

Drag across the measured graph and choose **Label appliance interval**. **Save** or **Save Changes** commits the edit. **Cancel** discards it. On a shared circuit with a primary appliance, **Confirm primary appliance** preserves its identity. **Expected** keeps the load in the model without publishing it.

![Measured garage circuit before, during and after a short motor run, with the Label appliance interval button](docs/images/readme/experimental-nilm.png)

A linked `switch`, `binary_sensor` or `input_boolean` can supply on/off state while available. A real-power reference validates the estimate without replacing NILM energy. **Link and Import History** and **Refresh Reference History** use Recorder intervals without duplicating them.

Set reference thresholds in watts. The importer converts the recorded units. If a reference drops out, the interval ends at the outage, the actual stop time stays unknown and uncovered predictions remain unevaluated.

</details>

<details>
<summary>How the Analyzer handles small or overlapping loads</summary>

- The default pairing logic requires at least 30 seconds between a start and stop. A sensor association can still flag a briefer change that the meter captures.
- On a low-noise circuit, **Balanced** and **Sensitive** can learn steps as small as 40 W after two similar confirmed cycles lasting at least 30 seconds each. A gap or restart resets this small-step learning. **Quiet** keeps its usual threshold.
- VA, VAR and power factor help distinguish similar watt changes. The Analyzer can separate starts one reading apart after two matching stops when different legs or recurring patterns support the split.
- Optional RMS current, phase angle and harmonic active power readings help rank plausible matches. For split-phase mains, select the available L1 and L2 sensors in **Mains Source Entities**. Each channel learns independently from at least three measured changes. Missing, stale or inconsistent patterns carry no weight. Harmonic watts never add to the real-power total.
- Duration and reactive power changes help distinguish completed runs. Timing alone cannot identify a running appliance. Reviewed multi-stage runs teach which stages mark the start and stop. Your labels take precedence.
- Known-load masking and overlays apply only to mains. Helper circuits provide supporting evidence without subtracting their power. After a restart the Analyzer waits for fresh source readings.

</details>

## Alerts and feedback

Choose **Open evidence** in a notification or **Review evidence** on the dashboard. **Alert Evidence** shows what the Analyzer expected and what to check first. In this example, the pressure pump circuit drew power without matching flow for 40.2 minutes. Its baseline is five minutes.

![A pressure pump warning comparing 40.2 minutes of mismatched activity with a five-minute baseline, alongside watts and amps](docs/images/readme/alert-evidence.png)

**Possible issue** means repeated evidence crossed a threshold. Check the source readings, units, CT direction, phase pairing and appliance assignment before investigating the equipment. **Open sensor** takes you to the affected entity. Use **Open Setup Health** for missing or conflicting inputs and **Verify appliance match** for an estimated appliance.

| Response | What happens |
| --- | --- |
| Dismiss | Acknowledges this episode. A later recurrence can alert again. |
| Expected | Mutes matching notifications for 90 days. For thermostat response, this also starts a new baseline. |
| Confirmed issue | Saves your assessment and excludes affected HVAC response episodes from learning. |
| Not helpful | Requires more repeated evidence for about 45 days. |

Select **Apply**. You have eight seconds to choose **Undo**. Leaving the panel during that time cancels the response. Direct Home Assistant actions take effect immediately. Administrators can clear notification rules under **Saved alert feedback** without losing past assessments.

**Weekly Appliance Digest** is optional. Enable it in Setup Health to see the largest energy users, changes from normal, outstanding alerts and earlier observations. Week-over-week rankings need two complete eligible weeks. Keep the digest in the panel or send it as a persistent or mobile notification.

<details>
<summary>Choose which alerts reach your phone</summary>

Set delivery and categories per appliance in **Analyzer settings**. Learning and recovery updates are off by default. Native persistent notifications clear when the supporting evidence is no longer current. In Companion App notifications, use the alert's `evidence_path` for `data.url` and Android `data.clickAction` to open the same evidence.

</details>

### Suggested settings

Open **Configure > Review Suggested Settings** to compare the current, default and proposed values. Check the reason, units and historical impact where available. The Analyzer waits for your approval before changing a setting.

<details>
<summary>Preview, apply or dismiss a suggestion</summary>

![Suggested settings showing the proposed value, evidence and available review actions](docs/images/readme/suggested-settings.png)

**Apply Suggestion** and **Dismiss For Now** suppress that suggestion for 30 days. **Deny Suggestion** suppresses it for 90 days. Applied settings have undo/reset controls. The optional `sensor.<circuit>_settings_suggestions` shows up to five pending suggestions.

</details>

## Controls and automations

### Automation library

As a Home Assistant administrator, open **Automation library** from the Analyzer panel or an appliance page. The library installs its blueprints locally and uses the Home Assistant automation editor API. No YAML editing, separate counting helpers or GitHub connection is required.

![Sump pump automation with two phones selected, a three-start limit in ten minutes, a two-minute run alert, and rain and moisture sensors](docs/images/readme/automation-library.png)

1. Choose a meter and circuit. The library suggests a rule and fills in unambiguous sensor mappings. Check the measurement, units and any water or weather sensors. For a split circuit, choose a suitable measurement for the whole appliance.
2. Set the limits and open **Detection and advanced settings** to adjust thresholds, debounce times, reading age and cooldown. With **Use Analyzer running detection**, choose the circuit’s Activity Summary or a related running sensor. Fixed detection uses the measured current or power. On a shared pump circuit, tune the power factor bands to your own equipment.
3. Choose one or more Companion App phones, notification entities or groups. Direct phone notifications can open the appliance and show pump-specific buttons. Groups receive plain text. Avoid choosing a phone both directly and through a group. **Save as meter defaults** applies to new automations only.
4. **Send test notification** checks the selected destinations without running additional actions. Add optional follow-up actions, then **Create automation**. Saving creates a normal Home Assistant automation. Selecting the same meter, circuit and rule again updates that automation. Use **Open in Home Assistant** to see traces, disable it or remove it.

| Rule | What it watches |
| --- | --- |
| [Pressure or well pump](blueprints/automation/circuitsetup_energy_analyzer/pressure_pump.yaml) | Six confirmed starts in five minutes or ten continuous minutes running with no measured flow. Set the no-flow time to zero if there is no flow sensor. Valve buttons open the entity for inspection. |
| [Sump pump](blueprints/automation/circuitsetup_energy_analyzer/sump_pump.yaml) | Three starts in ten minutes or two minutes of continuous operation. Optional rain, moisture and inactivity checks. |
| [Appliance finished](blueprints/automation/circuitsetup_energy_analyzer/finished.yaml) and [EV charging](blueprints/automation/circuitsetup_energy_analyzer/ev_charging.yaml) | Minimum run and pause before completion, optional laundry reminder, slow charging or a stop before a charge-complete sensor turns on. |
| [Refrigeration](blueprints/automation/circuitsetup_energy_analyzer/refrigeration.yaml), [HVAC](blueprints/automation/circuitsetup_energy_analyzer/hvac.yaml), [water heater](blueprints/automation/circuitsetup_energy_analyzer/water_heater.yaml) and [left on](blueprints/automation/circuitsetup_energy_analyzer/left_on.yaml) | Long runs, compressor inactivity, rapid starts or activity at specified hours. |
| [Power quality](blueprints/automation/circuitsetup_energy_analyzer/power_quality.yaml), [energy budget](blueprints/automation/circuitsetup_energy_analyzer/energy_budget.yaml) and [standby](blueprints/automation/circuitsetup_energy_analyzer/standby.yaml) | Voltage limits, leg imbalance, daily energy, billing cycle forecast or excess standby watts. |
| [Recovery](blueprints/automation/circuitsetup_energy_analyzer/recovery.yaml) | A previously confirmed health warning clears. |

The running sensor list includes compatible operating status sensors you mapped or confirmed for this circuit. It also finds helpers such as `binary_sensor.sump_pump_running` when the name before `_running` matches just one circuit name or ID across your meters. Existing automations keep their saved selection.

The pump rules count confirmed off-to-on transitions. Repeated readings and interrupted stop delays do not add starts. Both pumps default to fixed detection. When you opt into Analyzer detection for a pressure pump, power alone can raise a sustained load warning without counting a pump start.

Missing or stale electrical readings interrupt timing. A flow meter must keep reporting zero within the maximum reading age. A binary flow indicator must remain available and off throughout the interval. If you select both, both conditions must hold. Analyzer activity summaries and binary running indicators can stay unchanged between transitions. A reload, restart or disable resets the rule's timers and recent starts.

These rules require the Analyzer integration and run independently of its native alert delivery settings. Check existing automations and notification categories for overlap. No rule operates equipment unless you add an action that does so.

### Other automation options

Use the [Activity Summary](#summary-entities) attribute `is_running` to trigger an automation when a cycle ends. This example waits three minutes to allow for pauses. Replace the washer entity and phone notification action with your own.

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

For custom warnings, import the [alert automation blueprint](blueprints/automation/circuitsetup_energy_analyzer/energy_alert_notification.yaml). It checks summary evidence, waits until learning finishes and stays quiet during maintenance. Its extra persistent notification is off by default. Your blueprint actions run independently of native notification preferences.

<details>
<summary>Control sensitivity, daily goals, maintenance and relearning</summary>

| Control | Example entity pattern |
| --- | --- |
| Relearn baseline | `button.<circuit>_relearn_baseline` |
| Alert sensitivity | `select.<circuit>_alert_sensitivity` |
| Daily kWh goal | `number.<circuit>_daily_energy_goal` |
| Pause alerts / maintenance | `switch.<circuit>_maintenance` |

![Home Assistant device controls for alert sensitivity, energy goal, maintenance and baseline learning](docs/images/readme/appliance-controls.png)

**Maintenance** keeps readings and totals visible while pausing appliance notifications and excluding affected evidence from learning. Use **Relearn** after replacing equipment or remapping a CT. It starts a new baseline and retains history.

</details>

<details>
<summary>Call actions, target a specific meter or export history</summary>

In **Developer Tools > Actions**, search for `circuitsetup_energy_analyzer`. The [action definitions](custom_components/circuitsetup_energy_analyzer/services.yaml) cover feedback, settings, NILM review, mapping checks, diagnostics, retained-history CSV export and more.

Use an Analyzer entity target where supported, especially when meters share a `circuit_id`. A circuit ID alone can match multiple meters. Targets must belong to one meter and agree with any supplied `entry_id`.

Successful actions emit `circuitsetup_energy_analyzer_<action>`. Two actions use shorter completion events.

- `generate_nilm_sensor_label_intervals` emits `circuitsetup_energy_analyzer_generate_nilm_label_intervals`.
- `convert_nilm_appliance_to_direct_meter` emits `circuitsetup_energy_analyzer_convert_nilm_to_direct_meter`.

</details>

## Installation

You'll need **Home Assistant 2025.1.0+** and a meter that already reports real power in W or kW to Home Assistant. The Analyzer was built for the [CircuitSetup Expandable 6 Channel ESP32 Energy Meter](https://circuitsetup.us/index.php/product/expandable-6-channel-esp32-energy-meter/) with [ESPHome ATM90E32 sensors](https://esphome.io/components/sensor/atm90e32/). Other meters work with compatible entities.

[![Open CircuitSetup Energy Analyzer in Marketplace or HACS](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=CircuitSetup&repository=CircuitSetup-Energy-Analyzer&category=integration)

| Home Assistant version | How to install |
| --- | --- |
| **2026.11+** | Go to **Settings > Marketplace** and search for **CircuitSetup Energy Analyzer**. If needed, use [Add from link](https://www.home-assistant.io/integrations/marketplace/#custom-repositories) with the URL below. Install and follow any restart prompt. |
| **2025.1–2026.10** | Open **HACS**. If needed, add the URL below as a custom repository of type **Integration**. Download the integration and restart Home Assistant. |

`https://github.com/CircuitSetup/CircuitSetup-Energy-Analyzer`

If setup doesn't open automatically, go to **Settings > Devices & services > Add integration > CircuitSetup Energy Analyzer**.

<details>
<summary>Manual installation and upgrades from HACS</summary>

For manual installation, copy the `custom_components/circuitsetup_energy_analyzer` folder into `config/custom_components/` so the manifest is at `config/custom_components/circuitsetup_energy_analyzer/manifest.json`. Restart Home Assistant and add the integration.

Home Assistant migrates existing HACS installations automatically when you upgrade to 2026.11. See the [Marketplace migration guide](https://www.home-assistant.io/integrations/marketplace/#coming-from-hacs).

</details>

## Setup

**Start with one appliance you can recognize**, such as a refrigerator on its own circuit. Setup and tuning use the Home Assistant interface. No YAML is required.

1. Choose **Energy meter devices** or **Manual sensor selection**. Include the real-power sensor. Add cumulative kWh, current, voltage, power factor, VA and VAR when available.
2. Check each circuit's name, appliance type, live readings and [circuit composition](#assign-circuits-correctly). Group both measured legs of the same 240 V appliance together.
3. On **Verify your setup**, review unavailable sources, negative readings and incomplete assignments. Leave **Create the recommended dashboard after setup** selected.
4. Open **Setup Health**. Check that watts change when the appliance runs. You can follow live activity on the [dashboard](#dashboard) while the Analyzer [learns normal use](#learning-and-retained-data).

<details>
<summary>See the first setup screen and where to find Configure</summary>

![Choose your energy meter dialog with device selection, manual sensor selection and the advanced setup checkbox](docs/images/readme/guided-setup.png)

After setup, open the integration under **Settings > Devices & services**. Select **Configure** for the meter you want to change. Home Assistant's layout varies by version.

![Home Assistant integration page with the Home meter Configure button and links to devices and entities](docs/images/readme/integration-overview.png)

![Configure menu with source selection, mains, assignments, dashboard, automatic sensor association and advanced settings](docs/images/readme/options-menu.png)

</details>

<details>
<summary>Set up mains, utility comparison or environmental sensors</summary>

Select **Use Advanced setup** for whole-home measurements, environmental sources, utility comparison or retention options.

- Choose the meter under **Source Devices**. Add individual sensors outside that selection under **Extra Source Entities**.
- Reserve **Mains Source Entities** for whole-panel readings. These support mains balance, solar flow, utility comparison and optional whole-home load separation.
- Add [optional context sources](#optional-context-sources). Review **Appliance Circuit Assignments** and confirm each group of sensors before saving.

![Advanced source selection for a meter, extra entities and optional environmental inputs](docs/images/readme/source-selection.png)

After adding or renaming meter sensors, choose **Configure > Refresh Source Sensors**. It preserves other settings and asks you to review assignments affected by missing sources.

</details>

### Assign circuits correctly

Each sensor can belong to one appliance. **Remove From Analysis** returns that appliance's sources to the picker. Leave uncertain sensors unassigned until you can verify them.

| What the meter measures | How to assign it |
| --- | --- |
| One appliance on one leg | Choose **One appliance**. The Analyzer uses **Single Phase**. |
| Both legs of one 240 V appliance | Put both legs in one **Dual Phase** assignment. |
| Several loads on one circuit | Choose **A primary appliance plus other loads** or **Several loads with no primary**. Mixed dual-phase circuits aren't supported. |
| The entire panel | Use **Mains Source Entities**. **Mains NILM** detection is optional. |

Mixed circuits report whole-circuit energy. Use [Load Separation](#experimental-load-separation-nilm) to review individual estimates. Direct appliance baselines, alerts and recommendations don't apply to the mixed total.

<details>
<summary>See the assignment editor, supported appliances and power-flow modes</summary>

![Kitchen refrigerator assignment with four sensor inputs, appliance type and three circuit composition choices](docs/images/readme/assignment-editor.png)

The Analyzer suggests a profile from entity IDs and friendly names. Confirm the suggested type before saving.

| Category | Profiles |
| --- | --- |
| Kitchen and laundry | Refrigerator, freezer, oven, microwave, dishwasher, washer, dryer |
| Heating and cooling | HVAC, HVAC compressor, heat pump, mini-split, HVAC blower, electric heat, water heater |
| Pumps | Pool, water, well and sump pump |
| Other loads and sources | EV charger, 3D printer, motor load, resistive load, solar inverter, mixed and mains NILM |

Use separate compressor and blower profiles when separately metered. Use heat pump for equipment that heats and cools with refrigerant, or generic HVAC for combined systems. Explicit `gas_dryer` names default to single phase and `electric_dryer` names to dual phase.

**Power-flow mode** follows the assignment. **Load** covers consumption, **Generation / Solar Export** covers solar and **Mains / Net** uses signed whole-home readings. Persistent negative load watts warrant checking CT direction and mapping.

Use real power for watts. Apparent power (VA), reactive power (VAR) and harmonic active power serve different purposes. Automatic assignment leaves harmonic and `total` sensors for review.

</details>

### Optional context sources

| Add this source | What the Analyzer can compare |
| --- | --- |
| Outdoor temperature or weather entity | HVAC runtime in similar conditions. Humidity can help explain sump pump activity from condensate. |
| Thermostat climate entities | Heating and cooling response by zone. An indoor temperature sensor can override the thermostat reading. |
| Binary rain sensor or weather entity | Rainfall and pump activity. A precipitation-rate sensor adds intensity. |
| Binary water-flow or numeric flow-rate sensors | Water use during washer, dishwasher, water heater or pump activity. A positive rate indicates flow. |
| Utility or Opower energy and cost entities | Utility totals against measured mains energy and an optional derived electricity rate. |

Global flow sources are shared across compatible appliances. Explicitly linked sources stay scoped to their appliance. Missing context leaves a check unconfigured.

<details>
<summary>Teach the Analyzer when an appliance is actually running</summary>

Under **Advanced Circuit Settings → Supporting Sensors**, link **Appliance operating status** for a pump, dryer, EV charger, HVAC system, dishwasher or washer. Use an independent signal that reports operation. An enable switch or a helper derived from the same watts can mislead learning.

- A sensor, binary sensor, switch, toggle helper or dropdown can report status. Leave **Running states** and **Idle states** blank for common values such as `on`, `charging` and `idle`. Custom raw values such as `02` replace that group's defaults. Unknown, restored or conflicting states supply no label.
- Binary sensors, helpers, switches and enum sensors can stay unchanged throughout a long cycle. Measurements expire after ten minutes.
- After two agreeing days, an electrical pattern can help resolve readings between the start and stop thresholds. Normal delays still apply. You can disable this learning per circuit.
- EV chargers can use charging power in W or kW. HVAC can use thermostat action or an equipment contact. A shared gas furnace can use a dedicated burner signal. A fan-only pattern doesn't count as heating.
- A washer or dishwasher can use water flow to bridge a low-power step up to the configured merge gap. Flow alone never starts a run. One flowing line confirms use. All linked lines must report no flow to confirm it stopped.
- Other profiles can use cabinet temperature, door state, pump pressure, delivered volume, humidity or cycle completion. Single-phase loads can also use peak current, phase angle and harmonic active power. Changing mappings starts a new reference.

</details>

### Analyzer settings

Administrators can open **Analyzer settings** in the panel, select a meter and circuit, then search for a setting. Change sensitivity, notification categories and delivery, daily goals or the meter's weekly digest. Save or cancel one edit at a time. If another change was saved first, reload before trying again.

The page links to **Configure** for sources, costs, retention, layout and advanced options.

<details>
<summary>See Advanced Circuit Settings</summary>

![Advanced settings for a selected appliance](docs/images/readme/advanced-settings.png)

</details>

### Summary entities

Start with **Setup Health / Next Step** (`sensor.circuitsetup_energy_analyzer_setup_health`) for the next setup or data-quality action. For each appliance, look for sensors with the endings below. For example, a washer's Activity Summary might be `sensor.washer_activity_summary`. Check your actual entity IDs in Home Assistant.

| Sensor and ID ending | What it tells you |
| --- | --- |
| **Health Summary** `_health_summary` | Ready, learning, missing data, maintenance or a possible issue |
| **Activity Summary** `_activity_summary` | Running, idle, standby, off or circuit active. Includes `is_running`. |
| **Energy Summary** `_energy_summary` | Usage, goals, billing, cost and high-usage evidence |
| **Energy Usage Today** `_daily_energy_usage` | Today's measured or power-derived kWh |
| **Cost Today** `_cost_today` | Recorded or estimated daily cost when available |
| **Average kWh per Day** `_average_kwh_per_day` | Average over up to seven completed days |
| **Average Cost per Day** `_average_cost_per_day` | Average cost across completed days |

<details>
<summary>Choose how many entities Home Assistant creates</summary>

Under **Entity Detail Level**, Simple exposes summaries and everyday controls. Standard adds configured features. Expert adds the diagnostics you choose under **Expert Entity Groups**. The Analyzer respects manual registry choices. See the [entity model](docs/entity-model.md).

![Entity detail settings with Simple, Standard and individual Expert groups](docs/images/readme/entity-detail-level.png)

</details>

## Learning and retained data

Power and activity are available as readings arrive. Most behavior checks need at least seven days or enough completed cycles. Appliance health and thermostat response need more comparable history. Maintenance, missing readings and different weather can extend learning.

The Analyzer stores compact evidence locally, separate from Home Assistant Recorder. Choose the window that fits your installation.

| Retention mode | Evidence window |
| --- | ---: |
| Lightweight | 18 days |
| Standard | 45 days |
| Diagnostic | 180 days |

Recorder determines how far history graphs and reference imports can go back. Retention limits also apply to alerts, feedback, suggestions, context samples and NILM records. Keep your Home Assistant backups.

<details>
<summary>What is stored and how often readings update</summary>

Watch saves compact stage summaries about once an hour and at shutdown. It adds no Recorder entities or continuous raw trace.

Circuit sensors keep frequently changing timestamps, sample diagnostics, projections and large evidence previews out of recorded attributes. Live attributes are still available. Detail-only changes and billing forecasts publish at most once a minute as updates arrive. Measured energy, cost, power, availability and status changes publish immediately.

Older assignments that treated VA or VAR as watts keep their recorded energy totals. Once the measurement is corrected, power-derived comparisons rebuild from complete days.

</details>

<details>
<summary>Replay sample readings in a development environment</summary>

Run `python -m scripts.benchmark_appliance_watch --seconds 1200 --repeats 2` to compare 1, 5, 10 and 30 second reporting intervals on a simulated pump circuit. The [Watch benchmark](scripts/benchmark_appliance_watch.py) checks stable and drifting patterns and measures processing time and storage for 14, 24 and 48 channels.

Use `python -m scripts.benchmark_sensor_association` for the [sensor association benchmark](scripts/benchmark_sensor_association.py). On a running meter, diagnostics show monitored and skipped entities, queue depth, dropped events and processing times.

</details>

## Troubleshooting

Start with **Setup Health** and Home Assistant **Repairs**. Check the affected entity's `status_explanation`, source IDs, sample counts and timestamps before changing thresholds. For automations, use `raw_status` when available so translations don't affect the trigger.

| Symptom or status | What to check |
| --- | --- |
| **Needs data** | Look for a missing, stale, unavailable or incorrectly assigned sensor. |
| **Learning** | Check [eligible days and completed cycles](#learning-and-retained-data). Turning on more diagnostic entities won't shorten learning. |
| `waiting_for_delta` | Wait for the first increase in cumulative kWh or consecutive watt readings. A zero total can mean the Analyzer is still waiting. |
| `missing_metrics` | Check which optional readings the feature needs. |
| `not_dual_phase` or `missing_mains` | Check the circuit type and mains selection. |
| Negative load watts or `inconsistent_export` | Review CT direction, phase mapping, power-flow mode and solar generation. |
| `no_match` | Check whether utility data has arrived and covers the same period as the meter. |
| `projected_over_budget` | Review the billing forecast against the configured budget. |
| `active_solar_supported` | Available surplus can support the configured flexible load. |
| Update appears missing | Search for **version** in Analyzer settings. Under **Advanced diagnostics**, compare the installed and running versions. Restart Home Assistant if they differ. |
| Unsupported storage schema | The Analyzer leaves stored data intact. Install the version that last wrote it or restore a compatible backup. |

<details>
<summary>See the Setup Health checklist</summary>

![Setup Health checklist showing the next action for configured circuits](docs/images/readme/setup-health.png)

</details>

If you still need help, [open a GitHub issue](https://github.com/CircuitSetup/CircuitSetup-Energy-Analyzer/issues) with your Home Assistant and Analyzer versions, the affected circuit and relevant diagnostics. Check exports for private information before sharing.
