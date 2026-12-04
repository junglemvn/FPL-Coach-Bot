"""Publish a verified forecast bundle to private Supabase Storage."""

import argparse
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
import re
from zipfile import ZIP_DEFLATED, ZipFile

import requests

from src.cloud_refresh import CaptureStorage, UPLOAD_LIMIT, required_env
from src.pipeline import verify_run


def publish(run_dir):
    manifest, result, _, _ = verify_run(run_dir)
    capture_id = manifest["configuration"].get("capture_id")
    if not isinstance(capture_id, str) or not re.fullmatch(r"[0-9]{8}T[0-9]{12}Z(?:_[a-z0-9]+)?", capture_id):
        raise ValueError("Forecast must identify a committed capture.")
    run_id = run_dir.name
    if not re.fullmatch(r"[0-9]{8}T[0-9]{12}Z_[0-9a-f]{8}", run_id):
        raise ValueError("Invalid forecast run ID.")
    bucket = required_env("FPL_FORECAST_BUCKET")
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,62}", bucket):
        raise ValueError("Invalid forecast bucket.")
    object_key = f"{bucket}/{run_id}.zip"
    buffer = BytesIO()
    with ZipFile(buffer, "w", ZIP_DEFLATED) as archive:
        for path in sorted(run_dir.rglob("*")):
            if path.is_symlink():
                raise ValueError("Forecast run contains a symbolic link.")
            if path.is_file():
                archive.write(path, path.relative_to(run_dir.parent))
    bundle = buffer.getvalue()
    if len(bundle) > UPLOAD_LIMIT:
        raise ValueError("Forecast bundle exceeds the standard upload size limit.")
    digest = sha256(bundle).hexdigest()

    with requests.Session() as session:
        storage = CaptureStorage(session)
        with storage.request("Upload forecast", "POST", f"/storage/v1/object/{object_key}",
                             files={"file": (f"{run_id}.zip", bundle, "application/zip")},
                             headers={"x-upsert": "false"}):
            pass
        with storage.request("Verify uploaded forecast", "GET",
                             f"/storage/v1/object/authenticated/{object_key}") as response:
            if sha256(response.content).hexdigest() != digest:
                raise ValueError("Stored forecast failed checksum verification.")

        kind = int(result["recommendation_type"] == "final_pre_deadline")
        release = f"{capture_id}--{kind}--{run_id}.json"
        receipt = json.dumps({"run_id": run_id, "sha256": digest, "gameweek": result["target_GW"]})
        with storage.request(
            "Publish release", "POST", f"/storage/v1/object/{bucket}/releases/{release}",
            files={"file": (release, receipt, "application/json")}, headers={"x-upsert": "false"},
        ):
            pass

    print(f"Published GW{result['target_GW']} {object_key}")
    print(f"Bundle SHA-256: {digest}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run_dir", type=Path)
    args = parser.parse_args()
    try:
        publish(args.run_dir)
    except (ValueError, OSError, KeyError, requests.RequestException):
        raise SystemExit("Forecast publication failed. Check the private bucket, policies, and archive size.") from None


if __name__ == "__main__":
    main()
