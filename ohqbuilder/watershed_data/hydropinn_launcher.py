"""Optional desktop handoff; never imports HydroPINN or starts training."""
from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path
import shutil
import subprocess

from .schemas import HydroPINNExportManifest, WatershedDataError


def hydropinn_launch_command(export: str | Path, executable: str = "", *, allow_warnings: bool = False) -> list[str]:
    root = Path(export).expanduser().resolve()
    manifest_path = root / "manifest.json"
    try:
        if manifest_path.stat().st_size > 4 * 1024 * 1024:
            raise WatershedDataError("HydroPINN export manifest is too large")
        document = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest = HydroPINNExportManifest.from_dict(document)
    except (OSError, ValueError, TypeError) as exc:
        raise WatershedDataError("Choose a valid exported HydroPINN package") from exc
    if manifest.source_package_qc_status != "pass" and not (
        allow_warnings and manifest.source_package_qc_status == "warning"
    ):
        raise WatershedDataError("Package QC must pass; warnings require explicit review")
    if not manifest.assets or not (root / "variables.json").is_file():
        raise WatershedDataError("HydroPINN export has no usable assets/variable manifest")
    declared = set()
    for asset in manifest.assets:
        if not re.fullmatch(r"observations/temporal_[1-9][0-9]*\.csv", asset["path"]) or asset["path"] in declared:
            raise WatershedDataError("Invalid or duplicate temporal export path")
        declared.add(asset["path"])
        path = (root / asset["path"]).resolve()
        if not path.is_relative_to(root) or not path.is_file():
            raise WatershedDataError("Unsafe or missing HydroPINN export asset")
        digest = hashlib.sha256()
        with path.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
        if digest.hexdigest() != asset["sha256"]:
            raise WatershedDataError("HydroPINN export checksum mismatch")
    actual = {str(path.relative_to(root)) for path in (root / "observations").glob("temporal_*.csv") if path.is_file()}
    if actual != declared:
        raise WatershedDataError("Export temporal files do not match the manifest")
    chosen = executable.strip() or os.environ.get("HYDROPINN_EXECUTABLE", "").strip() or "HydroPINN"
    found = shutil.which(chosen)
    if not found:
        candidate = Path(chosen).expanduser()
        if not candidate.is_file() or not os.access(candidate, os.X_OK):
            raise WatershedDataError("Install HydroPINN and choose its executable (or set HYDROPINN_EXECUTABLE)")
        found = str(candidate.resolve())
    command = [found, "--open-package", str(root)]
    if allow_warnings:
        command.append("--allow-package-warnings")
    return command


def open_in_hydropinn(export: str | Path, executable: str = "", *, allow_warnings: bool = False) -> subprocess.Popen:
    command = hydropinn_launch_command(export, executable, allow_warnings=allow_warnings)
    try:
        capability = subprocess.run([command[0], "--capabilities"], capture_output=True, text=True, timeout=10, check=True)
        advertised = json.loads(capability.stdout)
        if not isinstance(advertised, dict) or type(advertised.get("gistoohq_bridge")) is not int or advertised["gistoohq_bridge"] != 1 or advertised.get("validate_package") is not True:
            raise ValueError("unsupported bridge")
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        raise WatershedDataError("This HydroPINN build does not advertise the package handoff; install the current standalone application") from exc
    validation = [command[0], "--validate-package", command[2]]
    if allow_warnings:
        validation.append("--allow-package-warnings")
    try:
        subprocess.run(validation, capture_output=True, text=True, timeout=60, check=True)
    except (OSError, subprocess.SubprocessError) as exc:
        detail = getattr(exc, "stderr", "") or str(exc)
        raise WatershedDataError("HydroPINN rejected the native package contract: " + detail) from exc
    return subprocess.Popen(command, start_new_session=True)
