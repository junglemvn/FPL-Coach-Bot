"""Restore a private capture archive and required roster metadata ancestors."""

import argparse
from zipfile import BadZipFile

import requests

from .cloud_refresh import CaptureStorage
from .collect_fpl import DEFAULT_SEASON, ROOT, capture_directory
from .postgres_pipeline_inputs import archived_capture


def restore_capture(storage, season, capture_id):
    batch = capture_directory(ROOT, season, capture_id)

    def restore(directory):
        try:
            storage.restore(directory)
        except (ValueError, OSError, KeyError, TypeError, BadZipFile) as error:
            raise ValueError(f"Restore failed for capture {directory.name}: {error}") from None

    restore(batch)
    archived_capture(batch, season, restore_ancestor=restore)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--season", default=DEFAULT_SEASON)
    parser.add_argument("--capture-id", required=True)
    args = parser.parse_args()
    try:
        with requests.Session() as session:
            storage = CaptureStorage(session)
            restore_capture(storage, args.season, args.capture_id)
    except (ValueError, OSError, KeyError, TypeError, BadZipFile, requests.RequestException) as error:
        message = "Supabase request failed." if isinstance(error, requests.RequestException) else str(error)
        raise SystemExit(message) from None


if __name__ == "__main__":
    main()
