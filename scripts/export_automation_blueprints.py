"""Run python -m scripts.export_automation_blueprints when changing the catalog."""

from pathlib import Path

from custom_components.circuitsetup_energy_analyzer.automation_blueprints import (
    TITLES,
    blueprint_yaml,
)

if __name__ == "__main__":
    root = (
        Path(__file__).resolve().parents[1]
        / "blueprints/automation/circuitsetup_energy_analyzer"
    )
    for kind in TITLES:
        (root / f"{kind}.yaml").write_text(blueprint_yaml(kind), encoding="utf-8")
