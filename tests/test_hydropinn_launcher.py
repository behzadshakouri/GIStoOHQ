import hashlib
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from ohqbuilder.watershed_data.hydropinn_launcher import hydropinn_launch_command, open_in_hydropinn
from ohqbuilder.watershed_data.schemas import WatershedDataError


@pytest.fixture
def export(tmp_path):
    root = tmp_path / "export with spaces"
    root.mkdir()
    (root / "observations").mkdir()
    asset = root / "observations/temporal_1.csv"
    asset.write_text("timestamp_utc,variable,value,native_unit,valid\n")
    (root / "variables.json").write_text('{}')
    manifest = dict(schema_name="HydroPINNExport", schema_version="1.2", profile="water-balance-v1",
                    source_package_id="sha256:" + "a" * 64, site_id="fabricated",
                    study_start="2020-01-01T00:00:00Z", study_end="2020-01-02T00:00:00Z",
                    catchment_area_m2=12345, catchment_area_source="synthetic fixture",
                    source_package_qc_status="pass", source_failed_qc_rule_ids=[],
                    source_qc_policy_digests={}, source_validation_policy_digests={}, qc_gate="require_pass",
                    assets=[dict(asset_id="sha256:" + "b" * 64, path="observations/temporal_1.csv", sha256=hashlib.sha256(asset.read_bytes()).hexdigest())],
                    transformations_not_performed=[])
    (root / "manifest.json").write_text(json.dumps(manifest))
    exe = tmp_path / "HydroPINN fixture"
    exe.write_text("#!/bin/sh\nexit 0\n")
    exe.chmod(0o755)
    return root, exe, manifest


def change(export, **changes):
    root, _, manifest = export
    (root / "manifest.json").write_text(json.dumps(dict(manifest, **changes)))


def test_list_arguments_no_shell_and_no_training(export):
    root, exe, _ = export
    assert hydropinn_launch_command(root, str(exe)) == [str(exe), "--open-package", str(root)]


@pytest.mark.parametrize("status", ["fail", "not_run", "warning"])
def test_qc_is_not_silently_bypassed(export, status):
    change(export, source_package_qc_status=status)
    with pytest.raises(WatershedDataError):
        hydropinn_launch_command(export[0], str(export[1]))


def test_warnings_require_explicit_review(export):
    change(export, source_package_qc_status="warning")
    assert hydropinn_launch_command(export[0], str(export[1]), allow_warnings=True)[-1] == "--allow-package-warnings"


@pytest.mark.parametrize("mutation", ["checksum", "missing", "escape", "empty"])
def test_bad_export_never_launches(export, mutation):
    root, exe, manifest = export
    if mutation == "checksum":
        (root / "observations/temporal_1.csv").write_text("changed")
    elif mutation == "missing":
        (root / "variables.json").unlink()
    elif mutation == "empty":
        change(export, assets=[])
    else:
        manifest["assets"][0]["path"] = "../escape.csv"
        change(export)
    with pytest.raises((WatershedDataError, OSError)):
        hydropinn_launch_command(root, str(exe))


def test_executable_is_required(export):
    with pytest.raises(WatershedDataError):
        hydropinn_launch_command(export[0], "/no/such/HydroPINN")


def test_supported_capability_then_detached_launch(export, monkeypatch):
    events = []
    monkeypatch.setattr("subprocess.run", lambda args, **kw: (events.append(args) or SimpleNamespace(stdout='{"gistoohq_bridge":1,"validate_package":true}')))
    monkeypatch.setattr("subprocess.Popen", lambda args, **kw: (events.append((args, kw)) or "process"))
    assert open_in_hydropinn(export[0], str(export[1])) == "process"
    assert events[0] == [str(export[1]), "--capabilities"]
    assert events[1] == [str(export[1]), "--validate-package", str(export[0])]
    assert events[2][1] == {"start_new_session": True}


@pytest.mark.parametrize("output", ['{}', 'not JSON', '[]', 'null', '{"gistoohq_bridge":true}', '{"gistoohq_bridge":2}'])
def test_incompatible_application_refused(export, monkeypatch, output):
    monkeypatch.setattr("subprocess.run", lambda *a, **kw: SimpleNamespace(stdout=output))
    monkeypatch.setattr("subprocess.Popen", lambda *a, **kw: pytest.fail("must not launch"))
    with pytest.raises(WatershedDataError):
        open_in_hydropinn(export[0], str(export[1]))


def test_unlisted_temporal_payload_refused(export):
    root, exe, _ = export
    (root / "observations/temporal_2.csv").write_text("unlisted")
    with pytest.raises(WatershedDataError):
        hydropinn_launch_command(root, str(exe))
