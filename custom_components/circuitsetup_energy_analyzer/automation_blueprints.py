"""Build the same importable HA blueprints for offline setup and GitHub."""

import hashlib
from functools import cache

import yaml

from .automation_library import DESCRIPTIONS, TITLES, fields_for
from .const import DOMAIN

SOURCE = (
    "https://github.com/CircuitSetup/CircuitSetup-Energy-Analyzer/"
    f"blob/master/blueprints/automation/{DOMAIN}"
)

# Only the administrator's selections become actions. A sensor reading never
# supplies a service name, and a broken destination cannot block the next one.
_DELIVERY = """    recipients:
      name: Companion App notification actions (without notify. prefix)
      default: []
      selector: {text: {multiple: true}}
    targets:
      name: Notification entities or groups (plain message)
      default: []
      selector: {entity: {multiple: true, filter: [{domain: notify}]}}
    follow_up:
      name: Additional actions
      default: []
      selector: {action: {}}
mode: queued
variables:
  targets: !input targets
triggers:
  - trigger: circuitsetup_energy_analyzer
    phones: !input recipients
"""

_ACTIONS = """conditions:
  - condition: template
    value_template: "{{ trigger is defined and trigger.message is defined }}"
actions:
  - repeat:
      for_each: "{{ trigger.phones }}"
      sequence:
        - action: "{{ 'notify.' ~ repeat.item }}"
          continue_on_error: true
          data:
            title: "{{ trigger.title }}"
            message: "{{ trigger.message }}"
            data: "{{ dict(trigger.data, tag=this.entity_id ~ '-' ~ trigger.reason) }}"
  - if:
      - condition: template
        value_template: "{{ targets | length > 0 }}"
    then:
      - action: notify.send_message
        continue_on_error: true
        target:
          entity_id: !input targets
        data:
          title: "{{ trigger.title }}"
          message: "{{ trigger.message }}"
  - choose: []
    default: !input follow_up
"""


@cache
def blueprint_yaml(kind: str) -> str:
    """Generate readable YAML using only static catalog values."""
    fields = fields_for(kind)
    header = {
        "name": f"CircuitSetup • {TITLES[kind]}",
        "description": DESCRIPTIONS[kind] + " Requires CircuitSetup Energy Analyzer. "
        "Choose recipients or additional actions. Timers restart on reload.",
        "domain": "automation",
        "author": "CircuitSetup",
        "source_url": f"{SOURCE}/{kind}.yaml",
        "homeassistant": {"min_version": "2025.1.0"},
    }
    lines = [yaml.safe_dump({"blueprint": header}, sort_keys=False), "  input:\n"]
    for key, field in fields.items():
        details = field.copy()
        if key == "source":
            del details["default"]
        formatted = yaml.safe_dump(
            details, sort_keys=False, default_flow_style=True, width=512
        )
        lines.append(f"    {key}: {formatted}")
    lines.extend([_DELIVERY, f"    kind: {kind}\n    settings:\n"])
    lines.extend(f"      {key}: !input {key}\n" for key in fields)
    return "".join(lines) + _ACTIONS


def bundled_blueprint(kind: str):
    """Use a new file on upgrades without overwriting user-edited blueprints."""
    content = blueprint_yaml(kind)
    digest = hashlib.sha256(content.encode()).hexdigest()[:12]
    return {"path": f"{DOMAIN}/{kind}_{digest}.yaml", "yaml": content}
