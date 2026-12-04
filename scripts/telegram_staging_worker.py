"""Serve verified forecast bundles from private Storage in Telegram."""

from hashlib import sha256
from pathlib import Path, PurePosixPath
import os
import re
import shutil
import signal
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Event
from time import monotonic
from urllib.parse import urlsplit
from zipfile import BadZipFile, ZipFile

import requests

from src.cloud_refresh import CaptureStorage

RUN_ID = r"[0-9]{8}T[0-9]{12}Z_[0-9a-f]{8}"
RELEASE = re.compile(rf"[0-9]{{8}}T[0-9]{{12}}Z(?:_[a-z0-9]+)?--[01]--({RUN_ID})[.]json")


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
    with requests.get(url, stream=True, allow_redirects=False, timeout=(10, 60)) as response:
        if response.status_code != 200:
            raise ValueError(f"Replay download failed (HTTP {response.status_code}).")
        return save_response(response, archive)


def save_response(response, archive):
    digest = sha256()
    size = 0
    with archive.open("wb") as output:
        for chunk in response.iter_content(64 * 1024):
            size += len(chunk)
            if size > 32 * 1024 * 1024:
                raise ValueError("Forecast archive exceeds the download limit.")
            digest.update(chunk)
            output.write(chunk)
    return digest.hexdigest()


def verify_bundle(archive, directory, run_id, expected, received):
    if received != expected:
        raise ValueError("Forecast archive checksum does not match.")
    restore_bundle(archive, directory, run_id)
    archive.unlink()
    run_dir = directory / run_id
    subprocess.run([sys.executable, "main.py", "verify", "--run-dir", str(run_dir)], check=True)
    return run_dir


def pinned_bundle(directory):
    run_id = os.environ.get("FPL_BOT_BUNDLE_RUN_ID", "")
    digest = os.environ.get("FPL_BOT_BUNDLE_SHA256", "")
    if not re.fullmatch(RUN_ID, run_id) or not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise ValueError("Set the pinned bundle run ID and SHA-256.")
    archive = directory / "pinned.zip"
    received = download_bundle(os.environ.get("FPL_BOT_BUNDLE_URL", ""), archive)
    return verify_bundle(archive, directory, run_id, digest, received)


def latest_bundle(directory, storage, current_release):
    bucket = storage.bucket
    with storage.request(
        "List forecast releases", "POST", f"/storage/v1/object/list/{bucket}",
        json={"prefix": "releases", "limit": 1, "sortBy": {"column": "name", "order": "desc"}},
    ) as response:
        releases = response.json()
    if not releases:
        return None
    name = releases[0]["name"]
    match = RELEASE.fullmatch(name)
    if match is None:
        raise ValueError("Invalid forecast release name.")
    if name <= current_release:
        return None
    run_id = match.group(1)
    if (directory / run_id).is_dir():
        return name, directory / run_id
    origin = f"/storage/v1/object/authenticated/{bucket}"
    with storage.request("Read forecast release", "GET", f"{origin}/releases/{name}") as response:
        release = response.json()
    digest = release.get("sha256", "")
    if release.get("run_id") != run_id or not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise ValueError("Invalid forecast release receipt.")
    with TemporaryDirectory(dir=directory) as folder:
        folder = Path(folder)
        archive = folder / "forecast.zip"
        with storage.request("Download forecast", "GET", f"{origin}/{run_id}.zip", stream=True) as response:
            received = save_response(response, archive)
        verified = verify_bundle(archive, folder, run_id, digest, received)
        destination = directory / run_id
        verified.rename(destination)
    return name, destination

def stop_polling(process):
    if process is None or process.poll() is not None:
        return
    process.terminate()
    try:
        process.wait(timeout=20)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()


def start_polling(run_dir):
    # Only the supervisor needs the private Storage credentials.
    env = {key: value for key, value in os.environ.items()
           if key not in {"FPL_STORAGE_PASSWORD", "FPL_STORAGE_EMAIL", "FPL_BOT_BUNDLE_URL"}}
    env["FPL_BOT_RUN_DIR"] = str(run_dir)
    return subprocess.Popen([sys.executable, "-m", "telegram_bot"], env=env)


def follow_releases(directory, bucket):
    stopping = Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stopping.set())
    process = None
    run_dir = None
    current_release = ""
    session = requests.Session()
    storage = None
    refresh_at = 0
    try:
        while not stopping.is_set():
            try:
                if storage is None or monotonic() >= refresh_at:
                    session.headers.pop("Authorization", None)
                    storage = CaptureStorage(session, bucket=bucket)
                    refresh_at = monotonic() + 30 * 60
                updated = latest_bundle(directory, storage, current_release)
            except (requests.RequestException, ValueError, OSError, BadZipFile,
                    subprocess.CalledProcessError, KeyError, TypeError):
                print("Forecast refresh failed. Keeping the current bundle if available.", flush=True)
                updated = None
            if updated is not None:
                current_release, next_dir = updated
                if next_dir != run_dir:
                    stop_polling(process)
                    process = None
                    if run_dir is not None:
                        shutil.rmtree(run_dir)
                    run_dir = next_dir
                    print(f"Serving verified forecast {run_dir.name}", flush=True)
            if run_dir is None:
                try:
                    run_dir = pinned_bundle(directory)
                except (requests.RequestException, ValueError, OSError, BadZipFile,
                        subprocess.CalledProcessError):
                    print("No verified forecast available yet.", flush=True)
            if run_dir is not None and (process is None or process.poll() is not None) and not stopping.is_set():
                process = start_polling(run_dir)
            stopping.wait(60)
    finally:
        session.close()
        stop_polling(process)


def main():
    try:
        with TemporaryDirectory(prefix="fpl-replay-") as folder:
            directory = Path(folder)
            bucket = os.environ.get("FPL_FORECAST_BUCKET")
            if bucket:
                follow_releases(directory, bucket)
            else:
                os.environ["FPL_BOT_RUN_DIR"] = str(pinned_bundle(directory))
                os.environ.pop("FPL_BOT_BUNDLE_URL", None)
                from telegram_bot import main as start_bot

                start_bot()
    except requests.RequestException:
        raise SystemExit("Could not download the private replay bundle.") from None
    except (ValueError, OSError, BadZipFile, subprocess.CalledProcessError) as error:
        raise SystemExit(str(error)) from None


if __name__ == "__main__":
    main()
