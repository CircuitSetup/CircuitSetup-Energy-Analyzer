# CircuitSetup Energy Analyzer CodeGraph

This map describes [commit `00ee9fa7`](https://github.com/CircuitSetup/CircuitSetup-Energy-Analyzer/tree/00ee9fa72aeb48e451d1de6dbe4e62e2ee12ef8a), integration version `0.17.0`. Module names are relative to `custom_components/circuitsetup_energy_analyzer/` unless a repository path is given.

Use this map to find the owner of a change. Run `codegraph status` and `codegraph sync` to check and refresh an existing index. Use `codegraph explore` for current definitions, imports and callers. Rebuild with `codegraph init` after the structural changes listed [below](#maintenance-rule). Keep `.codegraph/` local.

The diagram shows data flow. Home Assistant callbacks, service dispatch and browser method registration can create connections that a static call graph misses. Check the entry points and tests for the affected path.

## System map

```mermaid
flowchart LR
  SRC[ESPHome / compatible meter entities]
  HA[Home Assistant Core]
  BOOT[__init__.py bootstrap]
  CFG[Config flow / discovery / mapping / profiles]
  COORD[EnergyAnalyzerCoordinator]
  FACTORY[Runtime factory]
  MANAGER[Runtime managers]
  NORM[Source samples + normalization + context]
  PROC[Feature processors]
  FEATURES[Domain analytics modules]
  REDUCE[State reducer]
  STATE[AnalyzerState]
  ALERT[Alerting / feedback / settings / notifications]
  STORE[FeatureStoreData / HA .storage]
  WATCH[WatchRuntime and AssociationRuntime]
  CHECKPOINTS[Watch and association checkpoints]
  AUTOMATION[Automation library and blueprints]
  TRIGGER[Home Assistant trigger and Monitor]
  ENT[HA entity platforms]
  PANEL[Panel API / payloads / frontend]
  DASH[Generated Lovelace dashboard]
  REPAIR[Repairs + notifications]
  REC[Recorder / statistics]
  TEST[Unit + Home Assistant lifecycle tests]

  HA --> BOOT
  BOOT --> CFG
  BOOT --> COORD
  COORD --> FACTORY
  FACTORY --> MANAGER
  FACTORY --> PROC
  SRC --> MANAGER
  MANAGER --> NORM
  NORM --> WATCH
  WATCH <--> CHECKPOINTS
  WATCH --> STATE
  NORM --> PROC
  PROC --> FEATURES
  PROC --> ALERT
  PROC --> REDUCE
  REDUCE --> STATE
  MANAGER --> ALERT
  MANAGER <--> STORE
  STATE --> ENT
  STATE --> PANEL
  PANEL --> ALERT
  PANEL --> AUTOMATION
  AUTOMATION --> TRIGGER
  HA --> TRIGGER
  TRIGGER --> HA
  REC --> PANEL
  HA --> ENT
  HA --> PANEL
  HA --> DASH
  MANAGER --> REPAIR
  REC --> FEATURES
  REC --> MANAGER
  CFG --> DASH
  TEST --> BOOT
  TEST --> COORD
  TEST --> PROC
  TEST --> PANEL
```

## Core runtime flow

### Config-entry setup and teardown

1. `async_setup_entry` in `__init__.py` loads the entry's `FeatureStore` and constructs `EnergyAnalyzerCoordinator`. `runtime_factory.initialize_runtime` wires managers and processors. The coordinator also constructs `WatchRuntime` and `AssociationRuntime`.
2. Under the lifecycle lock, the first entry registers shared services and the panel and refreshes the Lovelace resource. `coordinator.async_start` restores Watch and NILM state, expires maintenance and starts source, schedule and association listeners.
3. Setup registers the coordinator by entry ID and forwards eight entity platforms. It consumes the optional first-run dashboard request before creation so reloads preserve edits.
4. On unload, Home Assistant unloads the platforms first. `async_stop` stops listeners and background work and flushes pending data. Shared surfaces remain while another entry or reload needs them.

### Source update

`managers/source_updates.py` batches source changes with a 0.5-second debounce and a five-second batch limit. Two paths use `SourceSampleBuilder` and `normalize.py`.

- **Current readings** go through `async_ingest_source_update` and `refresh_source_values`. They update watts and their expiry, feed Watch and sensor associations, and publish state.
- **Analysis** coalesces changed entity IDs for a five-second interval and processes the latest readings. `async_process_update` expires maintenance before taking the processing lock. `ProcessingContextBuilder` supplies shared context.

`managers/processing_pipeline.py` runs the per-circuit processors in order. `_energy_sample` preserves the cumulative series across measured and power-derived energy. The coordinator then processes enabled NILM sources with the collected events, updates virtual appliances and runs cross-circuit analysis.

`ProcessingPipeline.async_run` sends synchronous work to an executor and waits for it to finish on cancellation. `async_apply_feature_result` and `StateReducer` apply observations, events, alerts and state changes. The coordinator also routes notifications, Repairs, saves and UI updates.

### Load separation and Recorder history

- `managers/nilm_controller.py` serializes review changes and sample processing. It captures inputs, runs analysis on a detached worker snapshot and publishes the selected circuit's results on the Home Assistant event loop. Check both the copied fields and publication logic when changing retained state.
- `processors/nilm_sample.py` coordinates detection, signatures, sessions and inventory. `unknown_loads.py` links sessions to signatures and maintains the inventory. `nilm_virtual.py` derives appliance state from reviewed assignments.
- `panel_nilm.py` builds workspace, collection and item responses from snapshots. It checks live input identity around executor work. Test concurrent replacement, in-place edits and sustained source updates when changing snapshot ownership.
- `nilm_history_ha.py` reads Recorder data in chunks and manages jobs and previews. `nilm_history.py` compares sensitivity settings and rebuilds edges. Reference intervals and matches use `nilm_interval_evidence.py` and `nilm_validation.py`.

### Automation library

`automation_panel.py` supplies circuit choices, recipients and defaults. `frontend/energy-analyzer-automations.js` edits Home Assistant automations using the versioned blueprint from `automation_blueprints.py`. `trigger.py` validates options and feeds state changes and timer ticks into `automation_library.Monitor`. The blueprint handles delivery and follow-up actions.

After changing the catalog, run `python -m scripts.export_automation_blueprints` and inspect the generated YAML under `blueprints/automation/circuitsetup_energy_analyzer/`. The standalone `energy_alert_notification.yaml` has its own tests.

### Feedback loop

```text
Evidence panel or HA control
  -> panel*.py / services.py / button.py / select.py / number.py / switch.py / text.py / time.py
  -> coordinator facade
  -> evidence, NILM, settings, dashboard or entity-profile controller
  -> alert feedback, NILM review, recommendation decision or circuit setting
  -> config entry, feature store or Home Assistant dashboard storage
  -> future processing behavior
  -> refreshed entity/panel state
```

## Architectural layers

| Layer | File | Primary responsibility |
|---|---|---|
| `bootstrap` | `custom_components/circuitsetup_energy_analyzer/__init__.py` | Home Assistant config-entry lifecycle. Constructs coordinator, loads store, registers shared services/panel, starts source listeners, forwards platforms. |
| `bootstrap` | `custom_components/circuitsetup_energy_analyzer/const.py` | Domain, platform list, config keys, defaults, storage key/version, entity-detail and dashboard-layout constants. |
| `bootstrap` | `custom_components/circuitsetup_energy_analyzer/manifest.json` | Integration metadata, dependencies and release version. Home Assistant brand assets live in `brand/icon.png` and `brand/logo.png`. |
| `configuration` | `custom_components/circuitsetup_energy_analyzer/config_flow.py` | Initial and options flows for source discovery, circuit assignments, advanced settings, entity detail, dashboard creation and suggested settings. |
| `configuration` | `custom_components/circuitsetup_energy_analyzer/config_parsing.py` | Converts config-entry data/options and source entities into runtime circuit and mains-context configs. |
| `configuration` | `custom_components/circuitsetup_energy_analyzer/context_sources.py` | Shared missing-versus-explicit-empty-aware parsing for optional mains, weather and water context sources. |
| `configuration` | `custom_components/circuitsetup_energy_analyzer/discovery.py` | Source-device/entity discovery and grouping. |
| `configuration` | `custom_components/circuitsetup_energy_analyzer/profiles.py` | Appliance-profile capabilities, required/recommended roles and feature applicability. |
| `configuration` | `custom_components/circuitsetup_energy_analyzer/appliance_metadata.py` | User-facing appliance labels and metadata. |
| `configuration` | `custom_components/circuitsetup_energy_analyzer/localized_text.py` | Runtime access to bundled translated panel and notification text. |
| `configuration` | `custom_components/circuitsetup_energy_analyzer/ux.py` | User-facing status labels, sensitivity normalization and explanation helpers. |
| `orchestration` | `custom_components/circuitsetup_energy_analyzer/watch_runtime.py` | Watch report listeners, per-circuit trackers, resets and independent checkpoints. |
| `orchestration` | `custom_components/circuitsetup_energy_analyzer/association_runtime.py` | Sensor listeners, queued observations, association review and persistence. |
| `orchestration` | `custom_components/circuitsetup_energy_analyzer/coordinator.py` | Stable Home Assistant-facing facade that delegates source updates, processing, persistence, feedback and settings to runtime managers. |
| `orchestration` | `custom_components/circuitsetup_energy_analyzer/runtime_factory.py` | Composition root for managers, ordered processors, callbacks, retained runtime caches and `AnalyzerState`. |
| `orchestration` | `custom_components/circuitsetup_energy_analyzer/state.py` | `AnalyzerState`, shared learning-state query and final event/alert reduction. |
| `orchestration` | `custom_components/circuitsetup_energy_analyzer/managers/` | Runtime ownership boundaries for source ingestion, processing, state reduction, persistence, controllers and Home Assistant side effects. |
| `domain_model` | `custom_components/circuitsetup_energy_analyzer/models.py` | Core immutable domain types including appliance profiles, circuit modes, sensor roles, configs, samples, events, baselines and alert evidence. |
| `domain_model` | `custom_components/circuitsetup_energy_analyzer/normalize.py` | Converts Home Assistant states into normalized single/dual-phase circuit samples with units, sign conventions and quality issues. |
| `domain_model` | `custom_components/circuitsetup_energy_analyzer/local_time.py` | Home Assistant-local calendar/time conversion helpers used by daily and contextual analysis. |
| `domain_model` | `custom_components/circuitsetup_energy_analyzer/baseline.py` | Robust baseline statistics and deviation scoring. |
| `domain_model` | `custom_components/circuitsetup_energy_analyzer/contextual_baseline.py` | Context fingerprints, context sample histories, fallback selection and contextual baseline building. |
| `domain_model` | `custom_components/circuitsetup_energy_analyzer/operating_detection.py` | Profile-aware thresholds, dwell/hysteresis state machine, operating snapshots and START/STOP/voltage-sag event generation. |
| `domain_model` | `custom_components/circuitsetup_energy_analyzer/events.py` | Event compatibility/helpers around detected circuit activity. |
| `domain_model` | `custom_components/circuitsetup_energy_analyzer/cycles.py` | Run-session construction, short-gap merging, runtime/duty-cycle summaries and cycle feature extraction. |
| `domain_model` | `custom_components/circuitsetup_energy_analyzer/aggregation.py` | Cross-sensor/cross-circuit aggregation helpers. |
| `domain_model` | `custom_components/circuitsetup_energy_analyzer/ids.py` | Stable readable tuple identifiers for persisted and user-action records. |
| `analytics` | `custom_components/circuitsetup_energy_analyzer/appliance_health.py` | Evaluates health from comparable history and completed runs. |
| `analytics` | `custom_components/circuitsetup_energy_analyzer/appliance_watch.py` | Aligns electrical readings and tracks operating stages and daily summaries. |
| `analytics` | `custom_components/circuitsetup_energy_analyzer/watch_baseline.py` | Evaluates changes against comparable learned days. |
| `analytics` | `custom_components/circuitsetup_energy_analyzer/watch_context.py` | Adds context to Watch evidence and status. |
| `analytics` | `custom_components/circuitsetup_energy_analyzer/cold_storage.py` | Accumulates refrigeration windows and selects signature evidence. |
| `analytics` | `custom_components/circuitsetup_energy_analyzer/hvac_efficiency.py` | Relates thermostat calls and metered operation to HVAC performance. |
| `analytics` | `custom_components/circuitsetup_energy_analyzer/mains_power_quality.py` | Evaluates power quality at the mains. |
| `analytics` | `custom_components/circuitsetup_energy_analyzer/pump_incidents.py` | Tracks pump incident timelines and supporting flow and contact readings. |
| `analytics` | `custom_components/circuitsetup_energy_analyzer/sensor_associations.py` | Discovers helper sensors and ranks matches between sensor events and electrical changes. |
| `analytics` | `custom_components/circuitsetup_energy_analyzer/nilm_confidence.py` | Migrates confidence fields and applies feedback evidence. |
| `analytics` | `custom_components/circuitsetup_energy_analyzer/nilm_load_identification.py` | Suggests likely load types and explains the evidence. |
| `analytics` | `custom_components/circuitsetup_energy_analyzer/nilm_history.py` | Evaluates historical detection and compares sensitivity settings. |
| `analytics` | `custom_components/circuitsetup_energy_analyzer/nilm_history_ha.py` | Selects reference circuits and manages Recorder reads and replay previews. |
| `analytics` | `custom_components/circuitsetup_energy_analyzer/nilm_interval_evidence.py` | Extracts reference intervals and computes electrical evidence. |
| `analytics` | `custom_components/circuitsetup_energy_analyzer/nilm_validation.py` | Matches completed sessions to reference intervals within known coverage. |
| `analytics` | `custom_components/circuitsetup_energy_analyzer/activity_alerts.py` | Activity-duration and inactivity evidence logic. |
| `analytics` | `custom_components/circuitsetup_energy_analyzer/activity_timeline.py` | Recent activity timeline assembly. |
| `analytics` | `custom_components/circuitsetup_energy_analyzer/appliance_detail.py` | Direct-meter and NILM appliance detail, comparisons, expectations, readiness, history and cost summaries. |
| `analytics` | `custom_components/circuitsetup_energy_analyzer/appliance_detail_models.py` | Typed appliance-detail, comparison, expectation and timeline payload contracts. |
| `analytics` | `custom_components/circuitsetup_energy_analyzer/appliance_insights.py` | Cross-appliance insights and bounded explanations for energy changes. |
| `analytics` | `custom_components/circuitsetup_energy_analyzer/attention.py` | Prioritized actionable appliance attention items for the panel. |
| `analytics` | `custom_components/circuitsetup_energy_analyzer/balance.py` | Mains versus monitored-load balance calculations. |
| `analytics` | `custom_components/circuitsetup_energy_analyzer/billing.py` | Billing-cycle usage and forecast calculations. |
| `analytics` | `custom_components/circuitsetup_energy_analyzer/capacity.py` | Current/capacity usage and limit evidence. |
| `analytics` | `custom_components/circuitsetup_energy_analyzer/cost.py` | Energy-cost and time-of-use calculations. |
| `analytics` | `custom_components/circuitsetup_energy_analyzer/demand.py` | Rolling and monthly demand calculations and evidence. |
| `analytics` | `custom_components/circuitsetup_energy_analyzer/energy_dashboard.py` | Home Assistant Energy Dashboard readiness checks. |
| `analytics` | `custom_components/circuitsetup_energy_analyzer/expected_schedule.py` | Appliance expected-schedule settings, active-window evaluation and missed/late/extra-use context. |
| `analytics` | `custom_components/circuitsetup_energy_analyzer/goals.py` | Daily energy-goal tracking. |
| `analytics` | `custom_components/circuitsetup_energy_analyzer/load_shift.py` | Flexible-load and solar load-shift analysis. |
| `analytics` | `custom_components/circuitsetup_energy_analyzer/metric_consistency.py` | W/VA/V/A/PF relationship checks. |
| `analytics` | `custom_components/circuitsetup_energy_analyzer/nilm.py` | Experimental mains edge detection, masking, clustering and signature logic. |
| `analytics` | `custom_components/circuitsetup_energy_analyzer/nilm_virtual.py` | Virtual-appliance state derived from reviewed NILM assignments and sessions. |
| `analytics` | `custom_components/circuitsetup_energy_analyzer/phase_balance.py` | Dual-phase leg balance calculations. |
| `analytics` | `custom_components/circuitsetup_energy_analyzer/power_quality.py` | Power-quality feature observation and baseline comparison. |
| `analytics` | `custom_components/circuitsetup_energy_analyzer/safety.py` | Safety-adjacent wording/guardrails. |
| `analytics` | `custom_components/circuitsetup_energy_analyzer/session_timeline.py` | Bounded appliance-session timeline and history helpers. |
| `analytics` | `custom_components/circuitsetup_energy_analyzer/settings_preview.py` | Recommendation-only impact previews computed from retained observations. |
| `analytics` | `custom_components/circuitsetup_energy_analyzer/solar_flow.py` | Solar generation, site load, import/export and surplus calculations. |
| `analytics` | `custom_components/circuitsetup_energy_analyzer/standby.py` | Standby/Always-On estimation and status. |
| `analytics` | `custom_components/circuitsetup_energy_analyzer/tariff.py` | Shared configured electricity-rate selection from global cost settings. |
| `analytics` | `custom_components/circuitsetup_energy_analyzer/unknown_loads.py` | NILM unknown-load inventory, review state and heuristic classification. |
| `analytics` | `custom_components/circuitsetup_energy_analyzer/usage.py` | Cumulative-energy folding and daily usage/spike analysis. |
| `analytics` | `custom_components/circuitsetup_energy_analyzer/utility_comparison.py` | Measured-versus-utility/Opower energy comparison. |
| `analytics` | `custom_components/circuitsetup_energy_analyzer/water_correlations.py` | Rain, pump and water-flow correlation/mismatch evidence. |
| `analytics` | `custom_components/circuitsetup_energy_analyzer/weather_context.py` | Outdoor-temperature-aware HVAC context and expected ranges. |
| `analytics` | `custom_components/circuitsetup_energy_analyzer/weekly_digest.py` | Completed-week appliance digest aggregation and idempotence keys. |
| `processors` | `processors/__init__.py` and `processors/base.py` | Processor exports and the context, result and state update contracts. See [processor adapters](#processor-to-feature-adapters) for individual modules. |
| `persistence_feedback` | `custom_components/circuitsetup_energy_analyzer/storage.py` | Home Assistant Store-backed `FeatureStoreData`, schema migrations, serialization and retention policy. |
| `persistence_feedback` | `custom_components/circuitsetup_energy_analyzer/alert_feedback.py` | Shared alert-feedback status, expiry and timestamp parsing. |
| `persistence_feedback` | `custom_components/circuitsetup_energy_analyzer/alerting.py` | Diagnostic observations, conservative repeated-evidence policy, alert fingerprints and user feedback effects. |
| `persistence_feedback` | `custom_components/circuitsetup_energy_analyzer/appliance_notifications.py` | Per-appliance notification preferences and notification eligibility. |
| `persistence_feedback` | `custom_components/circuitsetup_energy_analyzer/settings_advisor.py` | Evidence-driven advanced-setting recommendation candidates, confidence and ranking. |
| `persistence_feedback` | `custom_components/circuitsetup_energy_analyzer/recommendation_guidance.py` | Human-readable guidance for setting recommendations. |
| `persistence_feedback` | `custom_components/circuitsetup_energy_analyzer/notifications.py` | Persistent alert and settings-recommendation notification construction. |
| `persistence_feedback` | `custom_components/circuitsetup_energy_analyzer/repairs.py` | Home Assistant Repairs issue synchronization for setup/data-quality problems. |
| `persistence_feedback` | `custom_components/circuitsetup_energy_analyzer/alert_links.py` | Builds evidence-panel navigation paths. |
| `ha_surface` | `custom_components/circuitsetup_energy_analyzer/automation_library.py` | Defines catalog fields, validates settings and evaluates automation conditions. |
| `ha_surface` | `custom_components/circuitsetup_energy_analyzer/automation_blueprints.py` | Generates blueprint YAML and content-based paths. |
| `ha_surface` | `custom_components/circuitsetup_energy_analyzer/automation_panel.py` | Builds the automation catalog and circuit choices and saves defaults. |
| `ha_surface` | `custom_components/circuitsetup_energy_analyzer/trigger.py` | Attaches automation listeners and timers. The trigger description lives in `triggers.yaml`. |
| `ha_surface` | `custom_components/circuitsetup_energy_analyzer/panel_settings.py` | Builds settings payloads and routes edits to the selected meter. |
| `ha_surface` | `custom_components/circuitsetup_energy_analyzer/entity.py` | Shared entity base, entity tiers, device metadata and entity-profile behavior. |
| `ha_surface` | `custom_components/circuitsetup_energy_analyzer/sensor.py` | Sensor platform and summary/diagnostic entity assembly. |
| `ha_surface` | `custom_components/circuitsetup_energy_analyzer/binary_sensor.py` | Binary-sensor platform, including appliance Running and diagnostic binary states. |
| `ha_surface` | `custom_components/circuitsetup_energy_analyzer/button.py` | Per-circuit and integration-level action buttons. |
| `ha_surface` | `custom_components/circuitsetup_energy_analyzer/select.py` | Sensitivity, entity-detail and dashboard-layout select controls. |
| `ha_surface` | `custom_components/circuitsetup_energy_analyzer/number.py` | Numeric controls such as daily energy goals. |
| `ha_surface` | `custom_components/circuitsetup_energy_analyzer/switch.py` | Boolean controls for notification, expected-schedule and time-of-use settings. |
| `ha_surface` | `custom_components/circuitsetup_energy_analyzer/text.py` | Text controls for tariff and appliance-setting values. |
| `ha_surface` | `custom_components/circuitsetup_energy_analyzer/time.py` | Time controls for time-of-use boundaries. |
| `ha_surface` | `custom_components/circuitsetup_energy_analyzer/services.py` | Service registration, target resolution, validation and dispatch to coordinator operations. |
| `ha_surface` | `custom_components/circuitsetup_energy_analyzer/services.yaml` | Service descriptions, selectors and fields shown in Home Assistant. |
| `ha_surface` | `custom_components/circuitsetup_energy_analyzer/panel.py` | Panel registration, top-level payload assembly, actions and recorder-history access. |
| `ha_surface` | `custom_components/circuitsetup_energy_analyzer/panel_contracts.py` | Panel routes, API paths, custom-element names and frontend cache-buster version. |
| `ha_surface` | `custom_components/circuitsetup_energy_analyzer/panel_views.py` | Authenticated evidence, appliance, setup-health and NILM HTTP views. |
| `ha_surface` | `custom_components/circuitsetup_energy_analyzer/panel_nilm.py` | Bounded NILM workspace, assignment, overlay, session and history payloads. |
| `ha_surface` | `custom_components/circuitsetup_energy_analyzer/panel_common.py` | Shared panel payload and parsing helpers. |
| `ha_surface` | `custom_components/circuitsetup_energy_analyzer/dashboard.py` | Creates/updates a starter Lovelace dashboard using actual entity-registry IDs. |
| `ha_surface` | `custom_components/circuitsetup_energy_analyzer/diagnostics.py` | Home Assistant diagnostics payload. |
| `ha_surface` | `custom_components/circuitsetup_energy_analyzer/exporting.py` | Diagnostic/history export helpers. |
| `ha_surface` | `custom_components/circuitsetup_energy_analyzer/entities/__init__.py` | Entity helper package. |
| `ha_surface` | `custom_components/circuitsetup_energy_analyzer/entities/energy.py` | Daily energy, share and goal values. |
| `ha_surface` | `custom_components/circuitsetup_energy_analyzer/entities/nilm.py` | NILM entity values and unknown-load previews. |
| `ha_surface` | `custom_components/circuitsetup_energy_analyzer/entities/settings_suggestions.py` | Setting suggestion values and attributes. |
| `ha_surface` | `custom_components/circuitsetup_energy_analyzer/entities/setup_health.py` | Setup health summaries and source checks. |
| `ha_surface` | `custom_components/circuitsetup_energy_analyzer/entity_catalog.py` | Compact entity exposure rules, group selection and count previews shared by setup and platforms. |
| `ha_surface` | `custom_components/circuitsetup_energy_analyzer/frontend/energy-analyzer-panel.js` | Browser entry module for the modular panel shell, appliance views, evidence views, dashboard graphs and NILM workspace. |
| `ha_surface` | `custom_components/circuitsetup_energy_analyzer/translations/en.json` | English text for setup, entities, services and panel features. |

### Runtime managers

The modules below belong to `managers/`. Its `managers/__init__.py` is a package marker. `runtime_factory.initialize_runtime` connects them to the coordinator.

| Manager | Primary responsibility |
|---|---|
| `alert_policies.py` | Feedback-aware conservative alert policies and per-feature policy selection. |
| `circuit_registry.py` | Circuit lookup and runtime circuit relationships. |
| `config_entry_controller.py` | Config-entry option writes, reloads and entry-derived mutations. |
| `context.py` | `ProcessingContext` construction and context-source values. |
| `dashboard_controller.py` | Dashboard create/remove requests and persisted dashboard status. |
| `entity_profile_controller.py` | Entity-detail/profile changes and compact entity exposure. |
| `environmental_context.py` | Weather, rain, pump and water-flow histories and context refresh. |
| `evidence_actions.py` | Alert acknowledgement/feedback, maintenance and relearn actions. |
| `export_manager.py` | Diagnostics and retained-history export assembly. |
| `nilm_controller.py` | NILM runtime state, review actions, assignments and processor integration. |
| `notification_controller.py` | Learning-gated alert, settings and weekly-digest notification delivery. |
| `processing_pipeline.py` | Ordered per-circuit processor execution and feature-result application. |
| `processor_runtime.py` | Processor settings, learning maturity and cross-feature runtime helpers. |
| `recommendation_episodes.py` | Recommendation evidence episode compaction. |
| `settings_controller.py` | Advanced settings, recommendations, previews and HA setting controls. |
| `setup_health.py` | Setup-health aggregation, mapping checks and Repairs synchronization. |
| `source_samples.py` | Home Assistant source-state collection and normalized sample construction. |
| `source_updates.py` | Source listeners, deduplication, debounce and maximum-batch scheduling. |
| `state_reducer.py` | Applies `FeatureResult` state updates, observations, events and alerts. |
| `store_persistence.py` | Bounded pruning, dirty generations and scheduled `FeatureStoreData` saves. |
| `utility_energy_sources.py` | Recorder/statistics access and energy-source aggregation. |
| `ux_state.py` | Restores runtime state and refreshes readiness, health and evidence. |

## Processor-to-feature adapters

Processors adapt circuit or site inputs and `ProcessingContext` into `FeatureResult`. The table lists the primary domain modules for each processor.

| Processor | Feature module |
|---|---|
| `custom_components/circuitsetup_energy_analyzer/processors/activity.py` | `custom_components/circuitsetup_energy_analyzer/activity_alerts.py` |
| `custom_components/circuitsetup_energy_analyzer/processors/appliance_health.py` | `custom_components/circuitsetup_energy_analyzer/appliance_health.py` |
| `custom_components/circuitsetup_energy_analyzer/processors/billing.py` | `custom_components/circuitsetup_energy_analyzer/billing.py` |
| `custom_components/circuitsetup_energy_analyzer/processors/capacity.py` | `custom_components/circuitsetup_energy_analyzer/capacity.py` |
| `custom_components/circuitsetup_energy_analyzer/processors/cost.py` | `custom_components/circuitsetup_energy_analyzer/cost.py` |
| `custom_components/circuitsetup_energy_analyzer/processors/cycles.py` | `custom_components/circuitsetup_energy_analyzer/cycles.py` |
| `custom_components/circuitsetup_energy_analyzer/processors/demand.py` | `custom_components/circuitsetup_energy_analyzer/demand.py` |
| `custom_components/circuitsetup_energy_analyzer/processors/energy_goal.py` | `custom_components/circuitsetup_energy_analyzer/goals.py` |
| `custom_components/circuitsetup_energy_analyzer/processors/energy_usage.py` | `custom_components/circuitsetup_energy_analyzer/usage.py` |
| `custom_components/circuitsetup_energy_analyzer/processors/events.py` | `custom_components/circuitsetup_energy_analyzer/operating_detection.py` |
| `custom_components/circuitsetup_energy_analyzer/processors/hvac_efficiency.py` | `custom_components/circuitsetup_energy_analyzer/hvac_efficiency.py` |
| `custom_components/circuitsetup_energy_analyzer/processors/leg_imbalance.py` | `custom_components/circuitsetup_energy_analyzer/phase_balance.py` |
| `custom_components/circuitsetup_energy_analyzer/processors/mains_balance.py` | `custom_components/circuitsetup_energy_analyzer/balance.py` |
| `custom_components/circuitsetup_energy_analyzer/processors/mains_power_quality.py` | `custom_components/circuitsetup_energy_analyzer/mains_power_quality.py` |
| `custom_components/circuitsetup_energy_analyzer/processors/metric_consistency.py` | `custom_components/circuitsetup_energy_analyzer/metric_consistency.py` |
| `custom_components/circuitsetup_energy_analyzer/processors/nilm_sample.py` | `custom_components/circuitsetup_energy_analyzer/nilm.py` |
| `custom_components/circuitsetup_energy_analyzer/processors/nilm_topology.py` | `custom_components/circuitsetup_energy_analyzer/nilm.py` |
| `custom_components/circuitsetup_energy_analyzer/processors/power_quality.py` | `custom_components/circuitsetup_energy_analyzer/power_quality.py` |
| `custom_components/circuitsetup_energy_analyzer/processors/solar_flow.py` | `custom_components/circuitsetup_energy_analyzer/solar_flow.py` |
| `custom_components/circuitsetup_energy_analyzer/processors/standby.py` | `custom_components/circuitsetup_energy_analyzer/standby.py` |
| `custom_components/circuitsetup_energy_analyzer/processors/utility_comparison.py` | `custom_components/circuitsetup_energy_analyzer/utility_comparison.py` |
| `custom_components/circuitsetup_energy_analyzer/processors/water_context.py` | `custom_components/circuitsetup_energy_analyzer/water_correlations.py` |

## Critical contracts

### `models.py`

These types define the shared domain vocabulary.

- `ApplianceProfile`
- `CircuitMode`
- `PowerFlowMode`
- `SensorRole`
- `CircuitConfig`
- source sample/event/baseline models
- `AlertEvidence`

Changing these types has wide impact across config flow, normalization, processors, storage, entities and tests.

### `normalize.py`

The source normalization layer enforces the following checks.

- unit normalization
- stale/unavailable/non-finite handling
- load/generation/net sign semantics
- dual-phase completeness
- quality issue capture.

No processor should reinterpret raw Home Assistant states independently.

### `processors/base.py`

Processors share three types.

- `ProcessingContext`
- `FeatureResult`
- `StateUpdate`

All feature processors should return results rather than causing scattered Home Assistant side effects.

### `runtime_factory.py` and `managers/`

`runtime_factory.initialize_runtime` is the composition root. `EnergyAnalyzerCoordinator` remains the public facade, and delegates these tasks to managers.

- source batching and sample construction
- processing context and processor order
- state reduction and derived UX state
- persisted-store pruning and saves
- settings, evidence, NILM, dashboard, export and notification actions.

Add a manager only for a durable ownership boundary. Route shared Home Assistant operations through the coordinator facade instead of importing managers across features.

### `state.py` and `managers/state_reducer.py`

`AnalyzerState` is the entity/panel-facing runtime snapshot. `StateReducer` applies `FeatureResult` to the following data.

- `StateUpdate` assignment and clear semantics
- observation history
- event and alert state
- feature-specific clear operations.

Processors and controllers should not create parallel state-reduction paths.

### `operating_detection.py`

This module owns appliance operating state and event detection.

- profile defaults and overrides
- dwell/hysteresis
- `OperatingStateMachine`
- snapshots
- START/STOP/voltage-sag events.

Running entities and cycle logic should not maintain a second threshold system.

### `alerting.py`

The alert policy distinguishes several kinds of evidence and feedback.

- one diagnostic observation
- repeated evidence
- a user-facing alert
- feedback fingerprints/effects.

Only qualified alert evidence should reach notification policy. Routine notifications and suggested settings also require current per-circuit learning maturity in their owning controllers.

### `storage.py` and `managers/store_persistence.py`

`storage.py` constructs three per-entry Home Assistant stores. `const.py` defines the feature store key and major version.

| Store key | Owner and lifetime |
|---|---|
| `{STORAGE_KEY}.{entry_id}` | `FeatureStore` loads schema 11. Its migration callback accepts 8.1, 9.1 and 10.1. Unsupported migrations fail before Home Assistant can save a replacement payload. `StorePersistenceManager` prunes retained data and schedules saves. |
| `{STORAGE_KEY}.watch.{entry_id}` | `WatchRuntime` restores stage summaries for the matching circuit configuration and checkpoints them independently. |
| `{STORAGE_KEY}.associations.{entry_id}` | `AssociationRuntime` restores and checkpoints learned sensor relationships and review state. |

`UxStateManager` restores general state. `NilmController` restores NILM state during startup. For a format change, check the owning store's version, migration, bounded retention, reset behavior and round-trip tests. Leave unsupported data recoverable.

## Home Assistant surfaces

| Surface | Files |
|---|---|
| Config and options flows | `config_flow.py`, `config_parsing.py`, `context_sources.py`, `discovery.py`, `profiles.py` |
| Sensors | `sensor.py`, `entities/*`, `entity_catalog.py` |
| Binary sensors | `binary_sensor.py` |
| Buttons | `button.py` |
| Selects | `select.py` |
| Numbers | `number.py` |
| Switches | `switch.py` |
| Text controls | `text.py` |
| Time controls | `time.py` |
| Services | `services.py`, `services.yaml` |
| Automation library | `automation_panel.py`, `automation_library.py`, `automation_blueprints.py`, `trigger.py`, `triggers.yaml` |
| Evidence API/panel | `panel.py`, `panel_common.py`, `panel_contracts.py`, `panel_views.py`, `panel_nilm.py`, `panel_settings.py`, `frontend/energy-analyzer-*.js` |
| Starter dashboard | `dashboard.py`, `managers/dashboard_controller.py`, `frontend/energy-analyzer-dashboard-graphs.js` |
| Repairs | `repairs.py` |
| Notifications | `notifications.py`, `appliance_notifications.py`, `alert_links.py`, `managers/notification_controller.py` |
| Diagnostics/exports | `diagnostics.py`, `exporting.py` |

### Frontend registration

`panel.py` registers the HTTP views in `panel_views.py` and builds the module URL. `panel_contracts.py` defines the API paths and `PANEL_MODULE_VERSION` imported by `panel.py`. `frontend/energy-analyzer-panel.js` forwards the URL's version query to each dynamic import.

| Module in `frontend/` | Role |
|---|---|
| `energy-analyzer-panel-main.js` | Registers the panel, composes view methods and coordinates requests and actions. |
| `energy-analyzer-panel-shell.js` | Panel navigation and layout. |
| `energy-analyzer-appliance-views.js` | Appliance detail and operating patterns. |
| `energy-analyzer-evidence-views.js` | Alert evidence and feedback. |
| `energy-analyzer-nilm-workspace.js` | Load separation, review and history controls. |
| `energy-analyzer-automations.js` | Automation editor, recipient tests and Home Assistant saves. |
| `energy-analyzer-dashboard-graphs.js` | Lovelace cards, history graphs and shared date range. |

## Cross-circuit features

These features may depend on multiple circuits or site-level inputs.

- mains versus monitored-load balance
- dual-phase leg balance
- solar import/export/site load/surplus
- flexible-load shift analysis
- utility/Opower comparison
- HVAC thermostat and circuit associations
- sensor-assisted identification
- experimental load separation on mains and shared circuits
- known-load masking and unknown-load inventory
- rain/pump/water-flow context.

Changes to these features should inspect coordinator ordering, source selection and Setup Health ambiguity handling.

## Change-impact guide

### Add or modify a circuit-analysis feature

**Inspect first**

  - `custom_components/circuitsetup_energy_analyzer/models.py`
  - `custom_components/circuitsetup_energy_analyzer/profiles.py`
  - `custom_components/circuitsetup_energy_analyzer/processors/base.py`
  - `custom_components/circuitsetup_energy_analyzer/runtime_factory.py`
  - `custom_components/circuitsetup_energy_analyzer/managers/processing_pipeline.py`

**Usually touched**

  - `custom_components/circuitsetup_energy_analyzer/<feature>.py`
  - `custom_components/circuitsetup_energy_analyzer/processors/<feature>.py`
  - `custom_components/circuitsetup_energy_analyzer/managers/state_reducer.py`
  - `custom_components/circuitsetup_energy_analyzer/sensor.py`
  - `custom_components/circuitsetup_energy_analyzer/translations/en.json`
  - `tests/test_processors.py`

### Change operating/running/cycle behavior

**Inspect first**

  - `custom_components/circuitsetup_energy_analyzer/operating_detection.py`
  - `custom_components/circuitsetup_energy_analyzer/processors/events.py`
  - `custom_components/circuitsetup_energy_analyzer/cycles.py`
  - `custom_components/circuitsetup_energy_analyzer/processors/cycles.py`
  - `custom_components/circuitsetup_energy_analyzer/binary_sensor.py`

**Usually touched**

  - `custom_components/circuitsetup_energy_analyzer/config_flow.py`
  - `custom_components/circuitsetup_energy_analyzer/managers/processor_runtime.py`
  - `custom_components/circuitsetup_energy_analyzer/managers/settings_controller.py`
  - `custom_components/circuitsetup_energy_analyzer/storage.py`
  - `tests/test_operating_detection.py`
  - `tests/test_cycles.py`

### Change alerts or user feedback

**Inspect first**

  - `custom_components/circuitsetup_energy_analyzer/alerting.py`
  - `custom_components/circuitsetup_energy_analyzer/alert_feedback.py`
  - `custom_components/circuitsetup_energy_analyzer/managers/evidence_actions.py`
  - `custom_components/circuitsetup_energy_analyzer/managers/notification_controller.py`
  - `custom_components/circuitsetup_energy_analyzer/storage.py`
  - `custom_components/circuitsetup_energy_analyzer/panel.py`
  - `custom_components/circuitsetup_energy_analyzer/frontend/energy-analyzer-evidence-views.js`

**Usually touched**

  - `custom_components/circuitsetup_energy_analyzer/notifications.py`
  - `custom_components/circuitsetup_energy_analyzer/appliance_notifications.py`
  - `custom_components/circuitsetup_energy_analyzer/services.py`
  - `tests/test_alerting.py`
  - `tests/test_panel.py`
  - `tests/test_services.py`
### Add persisted data or change its meaning

**Inspect first**

  - `custom_components/circuitsetup_energy_analyzer/storage.py`
  - `custom_components/circuitsetup_energy_analyzer/managers/store_persistence.py`
  - `custom_components/circuitsetup_energy_analyzer/const.py`
  - `custom_components/circuitsetup_energy_analyzer/models.py`

**Usually touched**

  - `custom_components/circuitsetup_energy_analyzer/runtime_factory.py`
  - `tests/test_storage.py`
  - `tests/fixtures/`

> Add an explicit migration and an old-version fixture when changing stored semantics.

### Change Home Assistant entities or reduce entity count

**Inspect first**

  - `custom_components/circuitsetup_energy_analyzer/entity.py`
  - `custom_components/circuitsetup_energy_analyzer/entity_catalog.py`
  - `custom_components/circuitsetup_energy_analyzer/sensor.py`
  - `custom_components/circuitsetup_energy_analyzer/binary_sensor.py`
  - `custom_components/circuitsetup_energy_analyzer/button.py`
  - `custom_components/circuitsetup_energy_analyzer/select.py`
  - `custom_components/circuitsetup_energy_analyzer/number.py`
  - `custom_components/circuitsetup_energy_analyzer/switch.py`
  - `custom_components/circuitsetup_energy_analyzer/text.py`
  - `custom_components/circuitsetup_energy_analyzer/time.py`
  - `custom_components/circuitsetup_energy_analyzer/entities/`
  - `custom_components/circuitsetup_energy_analyzer/config_flow.py`

**Usually touched**

  - `custom_components/circuitsetup_energy_analyzer/dashboard.py`
  - `custom_components/circuitsetup_energy_analyzer/translations/en.json`
  - `tests/test_entities.py`
  - `tests/test_profiles.py`

> Preserve unique IDs and migration behavior for existing dashboards/automations.

### Change setup/source mapping

**Inspect first**

  - `custom_components/circuitsetup_energy_analyzer/config_flow.py`
  - `custom_components/circuitsetup_energy_analyzer/config_parsing.py`
  - `custom_components/circuitsetup_energy_analyzer/context_sources.py`
  - `custom_components/circuitsetup_energy_analyzer/discovery.py`
  - `custom_components/circuitsetup_energy_analyzer/profiles.py`
  - `custom_components/circuitsetup_energy_analyzer/normalize.py`

**Usually touched**

  - `custom_components/circuitsetup_energy_analyzer/__init__.py`
  - `custom_components/circuitsetup_energy_analyzer/managers/source_samples.py`
  - `custom_components/circuitsetup_energy_analyzer/managers/source_updates.py`
  - `custom_components/circuitsetup_energy_analyzer/managers/setup_health.py`
  - `custom_components/circuitsetup_energy_analyzer/repairs.py`
  - `custom_components/circuitsetup_energy_analyzer/entities/setup_health.py`
  - `tests/test_config_flow.py`
  - `tests_homeassistant/`

### Change Watch or sensor associations

Trace `refresh_source_values` and `_async_process_update_locked` in `coordinator.py`. Both paths feed the observers. Check report freshness, gaps, checkpoint restoration and resets in `tests/test_watch_runtime.py` and `tests/test_sensor_association_runtime.py`.

### Change NILM learning or history

Check `managers/nilm_controller.py`, `processors/nilm_sample.py` and `panel_nilm.py` together. Review the history and inventory tests, `tests/test_nilm_worker_performance.py` and the replay scenarios under `tests/fixtures/calibration/`. Keep assignment ownership, truncation indicators and review decisions intact.

### Change evidence panel or UI actions

**Inspect first**

  - `custom_components/circuitsetup_energy_analyzer/panel.py`
  - `custom_components/circuitsetup_energy_analyzer/panel_contracts.py`
  - `custom_components/circuitsetup_energy_analyzer/panel_views.py`
  - `custom_components/circuitsetup_energy_analyzer/panel_nilm.py`
  - `custom_components/circuitsetup_energy_analyzer/panel_settings.py`
  - `custom_components/circuitsetup_energy_analyzer/frontend/energy-analyzer-*.js`
  - `custom_components/circuitsetup_energy_analyzer/services.py`

**Usually touched**

  - `custom_components/circuitsetup_energy_analyzer/managers/evidence_actions.py`
  - `custom_components/circuitsetup_energy_analyzer/managers/settings_controller.py`
  - `custom_components/circuitsetup_energy_analyzer/alerting.py`
  - `custom_components/circuitsetup_energy_analyzer/settings_advisor.py`
  - `tests/test_panel.py`

> Bump `PANEL_MODULE_VERSION` in `panel_contracts.py` when shipped JavaScript changes. Check the panel and dashboard resource URLs as well as the imported modules.

## High-risk modules

1. `runtime_factory.py` + `managers/processing_pipeline.py`
   - manager/processor composition and callback wiring
   - feature order and cross-circuit processing
   - state, persistence and side-effect boundaries.

2. `coordinator.py`
   - broad public facade used by platforms, services, panel and tests
   - source-update and configuration lifecycle.

3. `config_flow.py` + `managers/settings_controller.py`
   - setup and options compatibility
   - source expansion
   - advanced-setting round trips
   - recommendation generation, previews and decisions
   - user-facing validation.

4. `storage.py` + `managers/store_persistence.py`
   - backwards compatibility and bounded growth.

5. `sensor.py` + `entity_catalog.py`
   - large Home Assistant entity surface, stable identities and recorder impact.

6. `alerting.py` + `managers/notification_controller.py`
   - user trust, alert qualification, learning gates and feedback matching.

7. `operating_detection.py`
   - Running automations, cycle counts and baseline evidence.

8. `panel.py` + `panel_views.py` + `panel_nilm.py` + frontend JavaScript
   - authenticated actions, bounded history, internal-ID resolution and backend/frontend contracts.

9. `managers/nilm_controller.py` and `processors/nilm_sample.py`
   - concurrent review edits, worker snapshot publication and retained session history.

10. `watch_runtime.py` and `association_runtime.py`
    - independent listener lifetimes, freshness, configuration identity and checkpoint recovery.

## Repository/test map

| Area | Purpose |
|---|---|
| `tests/` | Unit, processor, service, entity, storage, calibration and UX tests |
| `tests/e2e/` | Playwright desktop, mobile and accessibility scenarios. `playwright.config.js` selects the static harness or the Home Assistant smoke test. |
| `tests_homeassistant/` | Home Assistant runtime and lifecycle contracts, dashboard ownership and the disposable browser smoke test. |
| `.github/` | CI workflows |
| `.codex/scripts/` | Codex/automation support |
| `docs/` | User and developer documentation, CodeGraph map and example dashboard |
| `blueprints/` | Generated automation library and standalone alert notification blueprint |
| `scripts/` | Calibration, benchmarks, blueprint export and release checks. |
| `AGENTS.md` | Repository-specific agent instructions |

## Live queries

Use these queries to follow source processing, load separation and notification delivery.

```bash
codegraph explore "SourceUpdateManager async_ingest_source_update async_process_update"
codegraph explore "NilmController _worker_snapshot _apply_worker_snapshot"
codegraph explore "async_notify_alert async_dispatch_due"
```

## Maintenance rule

Rebuild the local CodeGraph index after any of these changes.

- adding, removing or moving a module
- adding a platform
- changing config-entry entrypoints
- changing processor registration
- changing runtime-manager ownership or composition
- moving feature logic between processor and domain module
- changing `FeatureResult` or `AnalyzerState` reduction
- changing entity-catalog exposure rules or platforms
- adding a panel API endpoint
- changing panel contracts or frontend entry modules
- changing storage ownership
- changing the coordinator pipeline.
