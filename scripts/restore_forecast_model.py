"""Restore the registered forecast model pair through authenticated Storage."""

from hashlib import sha256
from pathlib import Path

import requests

from src.cloud_refresh import CaptureStorage

MODEL_FILES = {
    "fpl_frozen_availability_chance_v4.json": "1526532d24f656ecd321c2b3440cde84b204ac798724def708b0e12e51f8fa77",
    "fpl_frozen_availability_chance_v4_manifest.json": "07aa3acdf029f8aae27b0ccfbd590a29ecffd7dba2fd30ca59f489a3a322ce58",
}


def main():
    directory = Path("data/processed/modelling")
    directory.mkdir(parents=True, exist_ok=True)
    try:
        with requests.Session() as session:
            storage = CaptureStorage(session, bucket="fpl-models")
            for name, digest in MODEL_FILES.items():
                with storage.request("Download frozen model", "GET",
                                     f"/storage/v1/object/authenticated/{storage.bucket}/{directory}/{name}") as response:
                    content = response.content
                if sha256(content).hexdigest() != digest:
                    raise ValueError(f"Unexpected checksum for {name}.")
                (directory / name).write_bytes(content)
                print(f"{name}: OK")
    except requests.RequestException:
        raise SystemExit("Frozen model download failed.") from None
    except ValueError as error:
        raise SystemExit(str(error)) from None


if __name__ == "__main__":
    main()
