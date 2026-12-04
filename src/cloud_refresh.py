"""Restore a staging capture, then publish the next capture before committing it."""

import argparse
from hashlib import sha256
from io import BytesIO
import os
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit
from zipfile import BadZipFile, ZIP_DEFLATED, ZipFile

import psycopg
import requests

from .collect_fpl import DEFAULT_SEASON, ROOT, capture_directory
from .fpl_postgres import connect, latest_capture
from .pipeline_checks import worker_runtime
from .refresh_fpl_incremental import (
    collect,
    import_staged,
    read_base,
    read_manifest,
    verified_incremental_responses,
)

ARCHIVE_MEMBER = re.compile(
    r"(?:manifest|bootstrap-static|fixtures|settled-results|"
    r"element-summary/[1-9][0-9]*|event/[1-9][0-9]*/live)\.json"
)
UPLOAD_LIMIT = 6 * 1024 * 1024
EXTRACT_LIMIT = 128 * 1024 * 1024
TIMEOUT = (10, 90)


def required_env(name):
    value = os.environ.get(name)
    if not value:
        raise ValueError(f"Set {name} before running the cloud collector.")
    return value


class CaptureStorage:
    def __init__(self, session, *, bucket=None):
        self.session = session
        self.url = required_env("FPL_SUPABASE_URL").rstrip("/")
        url = urlsplit(self.url)
        if url.scheme != "https" or not url.hostname or url.netloc != url.hostname or any(
            (url.path, url.query, url.fragment)
        ):
            raise ValueError("FPL_SUPABASE_URL must be an HTTPS project origin.")
        self.bucket = bucket or required_env("FPL_CAPTURE_BUCKET")
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,62}", self.bucket):
            raise ValueError("Invalid capture bucket name.")
        self.session.headers["apikey"] = required_env("FPL_SUPABASE_PUBLISHABLE_KEY")
        with self.request("Authenticate storage user", "POST", "/auth/v1/token?grant_type=password",
                          json={"email": required_env("FPL_STORAGE_EMAIL"),
                                "password": required_env("FPL_STORAGE_PASSWORD")}) as response:
            token = response.json().get("access_token")
        if not isinstance(token, str) or not token:
            raise ValueError("Supabase Auth did not return an access token.")
        self.session.headers["Authorization"] = f"Bearer {token}"

    def request(self, operation, method, path, **kwargs):
        try:
            response = self.session.request(method, self.url + path, timeout=TIMEOUT,
                                            allow_redirects=False, **kwargs)
        except requests.RequestException:
            raise ValueError(f"{operation} failed to connect to Supabase.") from None
        if not 200 <= response.status_code < 300:
            response.close()
            raise ValueError(f"{operation} failed (HTTP {response.status_code}).")
        return response

    def key(self, batch):
        return f"{self.bucket}/{batch.parent.name}/{batch.name}.zip"

    def download(self, batch):
        with self.request("Download capture", "GET", f"/storage/v1/object/authenticated/{self.key(batch)}",
                          stream=True) as response:
            archive = bytearray()
            for chunk in response.iter_content(64 * 1024):
                archive.extend(chunk)
                if len(archive) > UPLOAD_LIMIT:
                    raise ValueError("Stored capture exceeds the archive size limit.")
            return bytes(archive)

    def publish(self, batch):
        archive = pack_capture(batch)
        with self.request("Upload capture", "POST", f"/storage/v1/object/{self.key(batch)}",
                          files={"file": (f"{batch.name}.zip", archive, "application/zip")},
                          headers={"x-upsert": "false"}):
            pass
        if sha256(self.download(batch)).digest() != sha256(archive).digest():
            raise ValueError("Stored capture failed download verification.")
        print(f"Published and verified {batch.parent.name}/{batch.name}.zip", flush=True)

    def restore(self, batch):
        if batch.exists():
            raise ValueError(f"Restore requires a clean capture directory for {batch.name}.")
        archive = self.download(batch)
        batch.parent.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(dir=batch.parent) as workspace:
            staged = Path(workspace) / batch.parent.name / batch.name
            unpack_capture(archive, staged)
            validate_capture(staged)
            staged.rename(batch)
        print(f"Restored baseline {batch.name}", flush=True)


def validate_capture(batch):
    manifest = read_manifest(batch)
    if manifest.get("mode") == "incremental":
        verified_incremental_responses(batch, manifest)
    read_base(batch, batch.parent.name)


def pack_capture(batch):
    validate_capture(batch)
    result = BytesIO()
    with ZipFile(result, "w", ZIP_DEFLATED) as archive:
        for path in sorted(batch.rglob("*")):
            name = path.relative_to(batch).as_posix()
            if path.is_file() and ARCHIVE_MEMBER.fullmatch(name):
                if path.is_symlink() or (path.parent != batch and path.parent.is_symlink()):
                    raise ValueError(f"Unexpected symbolic link in capture: {name}")
                archive.write(path, name)
    if result.tell() > UPLOAD_LIMIT:
        raise ValueError("Capture archive exceeds the standard upload size limit.")
    return result.getvalue()


def unpack_capture(content, directory):
    with ZipFile(BytesIO(content)) as archive:
        members = archive.infolist()
        names = {member.filename for member in members}
        if ("manifest.json" not in names or len(members) != len(names)
                or len(members) > 3000 or sum(member.file_size for member in members) > EXTRACT_LIMIT
                or any(not ARCHIVE_MEMBER.fullmatch(name) for name in names)):
            raise ValueError("Unexpected files, duplicate paths, or size in capture archive.")
        archive.extractall(directory)


def seed_latest(storage, season):
    with connect(unattended=True) as connection, connection.cursor() as cursor:
        latest = latest_capture(cursor, season)
    if latest is None:
        raise ValueError("Import a full baseline into staging PostgreSQL before seeding Storage.")
    storage.publish(capture_directory(ROOT, season, latest[0]))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--season", default=DEFAULT_SEASON)
    parser.add_argument("--seed", action="store_true",
                        help="Upload the latest committed database capture from the local raw archive")
    args = parser.parse_args()
    try:
        required_env("DATABASE_URL")
        worker_runtime(ROOT)
        with requests.Session() as session:
            storage = CaptureStorage(session)
            if args.seed:
                seed_latest(storage, args.season)
            else:
                batch = collect(args.season, restore_base=storage.restore)
                storage.publish(batch)
                import_staged(batch)
    except psycopg.Error as error:
        raise SystemExit(f"Staging PostgreSQL operation failed ({error.sqlstate or type(error).__name__}).") from None
    except (ValueError, OSError, KeyError, BadZipFile, requests.RequestException) as error:
        # Request exceptions may contain URLs or response headers.
        message = "Supabase or FPL request failed." if isinstance(error, requests.RequestException) else str(error)
        raise SystemExit(message) from None


if __name__ == "__main__":
    main()
