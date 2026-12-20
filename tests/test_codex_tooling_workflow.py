import shutil
import subprocess
from pathlib import Path, PurePosixPath

import pytest

ROOT = Path(__file__).parents[1]


@pytest.mark.skipif(shutil.which("powershell") is None, reason="PowerShell unavailable")
def test_setup_stops_when_project_install_fails() -> None:
    helper = ROOT / ".codex/scripts/setup-windows.ps1"
    # Redirect the interpreter lookup so this can never install packages.
    script = r"""
        function git { (Get-Location).Path }
        function Test-Path { $true }
        function Join-Path { 'Invoke-StubPython' }
        function Invoke-StubPython {
            $global:LASTEXITCODE = 0
            if ($args -contains '-e') {
                Write-Output 'project install failed'
                $global:LASTEXITCODE = 17
            }
        }
        function rtk {}
        function rg {}
        function sg {}
        function jq {}
        function yq {}
        function gh {}
    """
    result = subprocess.run(
        [
            "powershell",
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-Command",
            script + f"& '{str(helper).replace("'", "''")}'",
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert "project install failed" in result.stdout, result.stderr
    assert "Setup complete" not in result.stdout
    assert result.returncode != 0


def test_ast_grep_is_wired_into_codex_workflow() -> None:
    agents = (ROOT / "AGENTS.md").read_text(encoding="utf-8")
    setup_script = (ROOT / ".codex" / "scripts" / "setup-windows.ps1").read_text(
        encoding="utf-8"
    )

    assert "## Structural Search" in agents
    assert "ast-grep" in agents
    assert "sg run --lang python" in agents
    assert "rg" in agents

    assert "sg --version" in setup_script
    assert "ast-grep" in setup_script


def test_jq_is_wired_into_json_workflow() -> None:
    agents = (ROOT / "AGENTS.md").read_text(encoding="utf-8")
    setup_script = (ROOT / ".codex" / "scripts" / "setup-windows.ps1").read_text(
        encoding="utf-8"
    )

    assert "## JSON Workflow" in agents
    assert "jq" in agents
    assert "jq -r" in agents
    assert "--arg" in agents
    assert "python -m json.tool" not in agents

    assert "jq --version" in setup_script
    assert "jqlang.jq" in setup_script


def test_yq_is_wired_into_yaml_workflow() -> None:
    agents = (ROOT / "AGENTS.md").read_text(encoding="utf-8")
    setup_script = (ROOT / ".codex" / "scripts" / "setup-windows.ps1").read_text(
        encoding="utf-8"
    )

    assert "## YAML Workflow" in agents
    assert "yq" in agents
    assert "yq e" in agents
    assert "rg" in agents
    assert "ad hoc string parsing" in agents

    assert "yq --version" in setup_script
    assert "MikeFarah.yq" in setup_script


def test_only_home_assistant_integrations_use_manifest_filename() -> None:
    tracked_files = subprocess.check_output(
        ["git", "ls-files"],
        cwd=ROOT,
        text=True,
    ).splitlines()

    non_integration_manifests = [
        path
        for path in tracked_files
        if PurePosixPath(path).name == "manifest.json"
        and not path.startswith("custom_components/")
    ]

    assert non_integration_manifests == []
