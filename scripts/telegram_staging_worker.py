"""Fetch and verify a pinned private replay before starting Telegram polling."""

from hashlib import sha256
from pathlib import Path, PurePosixPath
import os
import re
import subprocess
import sys
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit
from zipfile import BadZipFile, ZipFile

import requests


def restore_bundle(archive, directory, run_id):
    with ZipFile(archive) as bundle:
        entries = bundle.infolist()
        names = set()
        for entry in entries:
            path = PurePosixPath(entry.filename)
            if (entry.is_dir() or len(path.parts) < 2 or path.parts[0] != run_id
                    or ".." in path.parts or "\\" in entry.filename or entry.filename in names):
                raise ValueError("Unexpected path in replay archive.")
            names.add(entry.filename)
        if len(entries) > 1000 or sum(entry.file_size for entry in entries) > 128 * 1024 * 1024:
            raise ValueError("Replay archive exceeds the extraction limit.")
        bundle.extractall(directory)


def download_bundle(url, archive):
    if urlsplit(url).scheme != "https":
        raise ValueError("FPL_BOT_BUNDLE_URL must be a signed HTTPS download URL.")
    digest = sha256()
    size = 0
    with requests.get(url, stream=True, allow_redirects=False, timeout=(10, 60)) as response:
        if response.status_code != 200:
            raise ValueError(f"Replay download failed (HTTP {response.status_code}).")
        with archive.open("wb") as output:
            for chunk in response.iter_content(64 * 1024):
                size += len(chunk)
                if size > 32 * 1024 * 1024:
                    raise ValueError("Replay archive exceeds the download limit.")
                digest.update(chunk)
                output.write(chunk)
    return digest.hexdigest()


def main():
    run_id = os.environ.get("FPL_BOT_BUNDLE_RUN_ID", "")
    digest = os.environ.get("FPL_BOT_BUNDLE_SHA256", "")
    if not re.fullmatch(r"[0-9]{8}T[0-9]{12}Z_[0-9a-f]{8}", run_id):
        raise SystemExit("Set FPL_BOT_BUNDLE_RUN_ID to the original replay run ID.")
    if not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise SystemExit("Set FPL_BOT_BUNDLE_SHA256 to the pinned archive checksum.")
    try:
        with TemporaryDirectory(prefix="fpl-replay-") as folder:
            directory = Path(folder)
            archive = directory / "replay.zip"
            url = os.environ.pop("FPL_BOT_BUNDLE_URL", "")
            if download_bundle(url, archive) != digest:
                raise ValueError("Replay archive checksum does not match.")
            restore_bundle(archive, directory, run_id)
            archive.unlink()
            run_dir = directory / run_id
            subprocess.run([sys.executable, "main.py", "verify", "--run-dir", str(run_dir)], check=True)
            os.environ["FPL_BOT_RUN_DIR"] = str(run_dir)
            from telegram_bot import main as start_bot
            start_bot()
    except requests.RequestException:
        raise SystemExit("Could not download the private replay bundle.") from None
    except (ValueError, OSError, BadZipFile, subprocess.CalledProcessError) as error:
        raise SystemExit(str(error)) from None


if __name__ == "__main__":
    main()
