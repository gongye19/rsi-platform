"""The reviewed release input contains only a manifest and the native files."""
from pathlib import Path

from rsi_platform.application.releases.versions import read_directory, write_directory
from rsi_platform.protocols.model import digest


def export_harness(destination: Path, upload: dict, report: dict) -> None:
    manifest = upload["manifest"]
    if (report["state"] != "accepted" or manifest["origin"].get("workflow") == "evidence"
            or manifest["candidate"]["candidate_id"] != report["candidate_id"]):
        raise ValueError("Only the accepted candidate can be exported")
    acceptance = {key: report[key] for key in ("state", "benchmark_version", "baseline_mean", "candidate_mean")}
    acceptance["report_digest"] = digest(report)
    header = {**manifest, "origin": {**manifest["origin"], "acceptance": acceptance}}
    acceptance["bundle_digest"] = digest(header)
    write_directory(destination, header, upload["files"])


def read_harness(folder: Path) -> tuple[dict, dict]:
    manifest, files = read_directory(folder)
    origin = manifest["origin"]
    acceptance = origin.get("acceptance", {})
    checksum = acceptance.pop("bundle_digest", None)
    if (digest(manifest) != checksum or acceptance.get("state") != "accepted"
            or origin["stage"] != "experiment" or origin.get("workflow") == "evidence"):
        raise ValueError("Invalid or modified Harness acceptance metadata")
    acceptance["bundle_digest"] = checksum
    return manifest, files
