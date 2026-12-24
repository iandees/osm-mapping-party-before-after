#!/usr/bin/env python3
"""Render one before/after job inside an AWS Batch (Fargate) task.

Flow:
  1. Read JOB_ID from env (set by the EventBridge Pipe from the SQS message).
  2. Tell the Worker we're running; fetch the job parameters.
  3. Resolve the bbox to the smallest Geofabrik region; fetch its internal history
     file from the S3 cache, (re)downloading from Geofabrik on a cache miss or when
     the cache lacks data as recent as the requested after-time.
  4. Run make.sh to produce the animated GIF(s).
  5. Upload the GIF(s) to R2 and report completion (or failure) to the Worker.

All heavy state (Postgres, extracts) lives in this ephemeral task, so tasks are
fully isolated and the compute scales to zero when the queue drains.
"""

from __future__ import annotations  # base image is Python 3.9; keep `X | None` lazy

import glob
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.request
import zipfile
from datetime import datetime, timedelta
from urllib.parse import urlparse

import boto3
import requests

ROOT = os.environ.get("APP_ROOT", "/home/postgres")
sys.path.insert(0, os.path.join(ROOT, "render"))
from region import region_history_url, region_id, region_updates_url, select_region  # noqa: E402
from catchup import bring_bbox_up_to_date  # noqa: E402


def env(name: str, default: str | None = None) -> str:
    val = os.environ.get(name, default)
    if val is None:
        raise RuntimeError(f"missing required env var {name}")
    return val


class Worker:
    """Thin client for the Worker's /internal callback API."""

    def __init__(self, base_url: str, secret: str, job_id: str):
        self.base = base_url.rstrip("/")
        self.headers = {"x-callback-secret": secret, "content-type": "application/json"}
        self.job_id = job_id
        self._last_progress = None

    def get_params(self) -> dict:
        r = requests.get(f"{self.base}/internal/jobs/{self.job_id}", headers=self.headers, timeout=30)
        r.raise_for_status()
        return r.json()

    def post_status(self, **body) -> None:
        r = requests.post(
            f"{self.base}/internal/jobs/{self.job_id}",
            headers=self.headers,
            data=json.dumps(body),
            timeout=30,
        )
        r.raise_for_status()

    def progress(self, message: str) -> None:
        """Post a progress message (deduped). Never raises — progress is best-effort."""
        if message == self._last_progress:
            return
        self._last_progress = message
        print(f"progress: {message}")
        try:
            self.post_status(status="progress", message=message)
        except Exception as e:  # noqa: BLE001
            print(f"progress post failed: {e}")


def fetch_region_index() -> dict:
    url = env("GEOFABRIK_INDEX_URL", "https://download.geofabrik.de/index-v1.json")
    with urllib.request.urlopen(url, timeout=120) as resp:
        return json.load(resp)


class LoginRejected(RuntimeError):
    """OpenStreetMap refused the Geofabrik account's login. Retrying cannot help."""


def geofabrik_cookie(dest: str) -> None:
    """Write a Geofabrik OAuth ``Cookie`` header value via the bundled sendfile_osm_oauth_protector."""
    try:
        subprocess.run(
            [
                "python3",
                os.path.join(ROOT, "sendfile_osm_oauth_protector", "oauth_cookie_client.py"),
                "--user", env("GEOFABRIK_USER"),
                "--password", env("GEOFABRIK_PASSWORD"),
                "--consumer-url", env("GEOFABRIK_COOKIE_URL", "https://osm-internal.download.geofabrik.de/get_cookie"),
                "-f", "http",
                "-o", dest,
            ],
            check=True,
        )
    except subprocess.CalledProcessError as e:
        # CalledProcessError's message embeds the whole command line, password
        # included, and it is shown to the requester. Raise a RuntimeError without
        # it (also lets download_valid_region_file retry transient network errors).
        raise RuntimeError(
            f"could not get a Geofabrik login cookie (exit status {e.returncode})"
        ) from None


def download_from_geofabrik(url: str, dest: str) -> None:
    with tempfile.NamedTemporaryFile(prefix="cookie", suffix=".txt") as cookie:
        geofabrik_cookie(cookie.name)
        with open(cookie.name) as f:
            header = f.read().strip()
    # "name=value; expires=...; Path=/; ...". The client writes whatever the server
    # answered, even an error page, so check the shape (and don't echo it).
    # A refused login doesn't make the client fail: it carries on, ends up back at
    # OSM's login page, and writes that page out as the cookie.
    if 'id="login_form"' in header:
        raise LoginRejected(
            "OpenStreetMap rejected the Geofabrik login; the username or password "
            "for the render service needs updating"
        )
    match = re.match(r"([A-Za-z0-9_.-]+)=([^;\s]+)", header)
    if not match:
        raise RuntimeError("Geofabrik did not return a login cookie")
    with requests.Session() as session:
        # A jar entry (rather than a hand-set Cookie header) lets requests keep sending
        # the login cookie across redirects, which Geofabrik uses between URL styles.
        session.cookies.set(match[1], match[2], domain=".geofabrik.de", secure=True)
        with session.get(url, stream=True, timeout=3600) as r:
            r.raise_for_status()
            with open(dest, "wb") as f:
                for chunk in r.iter_content(chunk_size=1 << 20):
                    f.write(chunk)


def _parse_iso(s: str) -> datetime:
    return datetime.fromisoformat(s.strip().replace("Z", "+00:00"))


def newest_data_timestamp(path: str) -> datetime | None:
    """The newest object timestamp contained in a history file, via osmium."""
    out = subprocess.run(
        ["osmium", "fileinfo", "-e", "-g", "data.timestamp.last", path],
        capture_output=True, text=True, check=True,
    ).stdout.strip()
    return _parse_iso(out) if out else None


def validate_history_file(path: str) -> datetime:
    """Return the newest data timestamp of a downloaded history file, or raise.

    Geofabrik can answer 200 with a body that is not a usable extract — the OSM
    login page when the OAuth cookie is rejected, or a header-only PBF with no
    objects. Neither is caught by ``raise_for_status``, and caching one would poison
    every later job for that region (blank renders, or osmium failures).
    """
    size = os.path.getsize(path)
    try:
        newest = newest_data_timestamp(path)
    except subprocess.CalledProcessError as e:
        raise RuntimeError(
            f"downloaded region file is not a readable OSM history file ({size} bytes)"
        ) from e
    if newest is None:
        raise RuntimeError(f"downloaded region file contains no map data ({size} bytes)")
    return newest


def oldest_data_timestamp(path: str) -> datetime | None:
    """The oldest object timestamp contained in a history file, via osmium.

    This is the earliest point for which the file has data; a requested start
    date before it would render an empty "before" frame, so the job is rejected.
    """
    out = subprocess.run(
        ["osmium", "fileinfo", "-e", "-g", "data.timestamp.first", path],
        capture_output=True, text=True, check=True,
    ).stdout.strip()
    return _parse_iso(out) if out else None


def download_valid_region_file(url: str, dest: str, worker: "Worker") -> None:
    """Download a region history file and validate it, retrying on failure.

    Geofabrik rewrites these files in place, and a download that lands mid-rewrite can
    get a 404, an error page, or a header-only file. Those clear up within minutes, so
    retry (with a fresh cookie each time) before failing the job.
    """
    attempts = int(env("REGION_DOWNLOAD_ATTEMPTS", "3"))
    delay = int(env("REGION_DOWNLOAD_RETRY_SECONDS", "120"))
    for attempt in range(1, attempts + 1):
        try:
            download_from_geofabrik(url, dest)
            validate_history_file(dest)
            return
        except LoginRejected:
            raise
        except (requests.RequestException, RuntimeError) as e:
            if attempt == attempts:
                raise
            print(f"region download attempt {attempt}/{attempts} failed: {e}; retrying in {delay}s")
            worker.progress("Map data is being refreshed upstream; retrying…")
            time.sleep(delay)


def ensure_region_file(feature: dict, time_after: str, worker: "Worker") -> str:
    """Return a local path to the region's history file, using an S3 cache.

    The cache is refreshed from Geofabrik only when it is more than
    ``FRESH_BASE_MAX_AGE_DAYS`` older than ``time_after`` — the diff catch-up step
    (see bring_bbox_up_to_date) fills the remaining tail up to ``time_after``, so a
    slightly-stale base is fine and bounds how many replication diffs we apply. A
    future ``time_after`` therefore does not force a re-download every time.
    """
    history_url = region_history_url(feature)
    # e.g. "europe/germany/bremen-internal.osh.pbf" — unique per region.
    rel_path = urlparse(history_url).path.lstrip("/")
    cache_key = f"regions/{rel_path}"
    local = os.path.join(ROOT, rel_path.replace("/", "_"))
    want = _parse_iso(time_after)
    max_age_days = int(env("FRESH_BASE_MAX_AGE_DAYS", "3"))
    threshold = want - timedelta(days=max_age_days)

    s3 = boto3.client("s3")
    bucket = env("REGION_CACHE_BUCKET")

    cached = False
    try:
        s3.download_file(bucket, cache_key, local)
        cached = True
    except Exception:
        print(f"region cache miss for {cache_key}")

    if cached:
        try:
            newest = newest_data_timestamp(local)
        except subprocess.CalledProcessError:
            print(f"region cache holds an unreadable file, discarding: {cache_key}")
            newest = None
        if newest is not None and newest >= threshold:
            print(f"region cache fresh enough (data through {newest.isoformat()}, "
                  f"threshold {threshold.isoformat()}): {cache_key}")
            return local
        print(f"region cache too old (data through {newest}, need >= {threshold.isoformat()}); "
              f"refreshing from Geofabrik")

    worker.progress("Downloading map history for the region…")
    # Validated before caching so a bad download can't poison the cache for every
    # later job in the region.
    download_valid_region_file(history_url, local, worker)
    s3.upload_file(local, bucket, cache_key)
    return local


EXTERNAL_DATA_YML = os.path.join(ROOT, "openstreetmap-carto", "external-data.yml")
EXTERNAL_DATA_DIR = os.path.join(ROOT, "openstreetmap-carto", "data")
# Our public mirror of osmdata's shapefiles (infra/external-data). R2 egress is free,
# so every render can fetch from here rather than from osmdata.openstreetmap.de.
EXTERNAL_DATA_BASE_URL = "https://osmdata.mapki.com/download"


def external_data_files() -> list[str]:
    """Names of the shapefile zips openstreetmap-carto downloads, from its config."""
    with open(EXTERNAL_DATA_YML) as f:
        urls = re.findall(r"^\s+url:\s*(\S+)", f.read(), re.MULTILINE)
    return [os.path.basename(urlparse(u).path) for u in urls]


def restore_external_data() -> None:
    """Seed openstreetmap-carto's data/ dir from our mirror of the osmdata files.

    osmdata.openstreetmap.de has had outages that failed every render, and the water
    shapefiles change rarely. make.sh imports what is here (get-external-data.py
    --no-update) when every file is present, and otherwise downloads from osmdata as
    before, so a mirror failure is never fatal. A zip is only kept, together with the
    .lastmod file that script requires, if it downloaded completely.
    """
    base = env("EXTERNAL_DATA_BASE_URL", EXTERNAL_DATA_BASE_URL).rstrip("/")
    os.makedirs(EXTERNAL_DATA_DIR, exist_ok=True)
    for name in external_data_files():
        local = os.path.join(EXTERNAL_DATA_DIR, name)
        part = local + ".part"
        try:
            with requests.get(f"{base}/{name}", stream=True, timeout=(10, 60)) as r:
                r.raise_for_status()
                with open(part, "wb") as f:
                    for chunk in r.iter_content(1 << 20):
                        f.write(chunk)
                expected = r.headers.get("Content-Length")
                if expected is not None and os.path.getsize(part) != int(expected):
                    raise RuntimeError("truncated download")
                if not zipfile.is_zipfile(part):
                    raise RuntimeError("not a valid zip")
                lastmod = r.headers.get("Last-Modified", "mirror")
            os.replace(part, local)
            with open(local + ".lastmod", "w") as f:
                f.write(lastmod)
        except Exception as e:  # noqa: BLE001 — fall back to osmdata in make.sh
            print(f"external data mirror miss for {name}: {e}")
            for p in (part, local, local + ".lastmod"):
                if os.path.exists(p):
                    os.remove(p)


# e.g. "  Processed 1234 nodes in 0s - 1234/s" in osm2pgsql's import summary.
OSM2PGSQL_PROCESSED = re.compile(r"Processed (\d+) (?:nodes|ways|relations) in ")


def run_make(history_file: str, params: dict, worker: "Worker") -> None:
    # A single zoom is rendered (min == max), chosen by the frontend from the bbox
    # and requested output size. We stream make.sh output to report progress by
    # parsing its per-frame log lines.
    zoom = str(params["zoom"])
    n = int(params["num_frames"])
    scale_bar = "1" if params.get("scale_bar") else "0"
    style = params.get("style") or "carto"
    proc = subprocess.Popen(
        [
            os.path.join(ROOT, "make.sh"),
            history_file,
            params["time_before"],
            params["time_after"],
            params["bbox"],
            zoom,
            zoom,
            str(n),
            scale_bar,
            style,
        ],
        cwd=ROOT,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
    )
    extracted = 0
    imported = 0
    osm2pgsql_objects = 0  # nodes+ways+relations imported across all frames
    osm2pgsql_runs = 0
    assert proc.stdout is not None
    for line in proc.stdout:
        print(line.rstrip())  # keep full output in CloudWatch
        m = OSM2PGSQL_PROCESSED.search(line)
        if m:
            osm2pgsql_objects += int(m.group(1))
            osm2pgsql_runs += 1
        if line.startswith("Extracting data for"):
            extracted += 1
            worker.progress(f"Extracting frame {extracted}/{n}…")
        elif line.startswith("Importing data for"):
            imported += 1
            worker.progress(f"Importing frame {imported}/{n}…")
        elif line.startswith("Generating zoom"):
            worker.progress("Rendering images…")
        elif "comparison image" in line or line.startswith("Generating comparison"):
            worker.progress("Assembling the animation…")
    rc = proc.wait()
    if rc != 0:
        raise RuntimeError(f"make.sh exited with code {rc}")
    # Every frame imported zero objects: there is nothing to draw, and the GIF would
    # just be blank backgrounds. Fail with a clear message instead.
    if osm2pgsql_runs and osm2pgsql_objects == 0:
        raise RuntimeError("no OpenStreetMap data found in the selected area and time range")


def upload_results(job_id: str) -> dict[str, str]:
    """Upload the produced GIF (and its MP4, if make.sh produced one) to R2 at
    their native resolution; return their R2 object keys under "gif" and,
    when present, "mp4".

    The GIF is delivered exactly as rendered — no post-render scaling, since
    resampling blurs the map labels. The frontend's suggested zoom keeps the
    native render close to the requested output size.

    A job renders a single zoom, so there is exactly one GIF; if make.sh
    somehow produced more, we deliver the first GIF and its matching MP4
    (same basename, .mp4 extension), if any. The MP4 is best-effort — its
    absence (make.sh's ffmpeg step failed or ffmpeg is missing) doesn't fail
    an otherwise-successful render.
    """
    r2 = boto3.client(
        "s3",
        endpoint_url=env("R2_ENDPOINT"),
        aws_access_key_id=env("R2_ACCESS_KEY_ID"),
        aws_secret_access_key=env("R2_SECRET_ACCESS_KEY"),
        region_name="auto",
    )
    bucket = env("R2_BUCKET")
    prefix = f"jobs/{job_id}/"
    gifs = sorted(glob.glob(os.path.join(ROOT, "progress.*.z*.gif")))
    if not gifs:
        raise RuntimeError("make.sh produced no GIFs")
    path = gifs[0]
    key = prefix + os.path.basename(path)
    r2.upload_file(path, bucket, key, ExtraArgs={"ContentType": "image/gif"})
    print(f"uploaded {key}")
    keys = {"gif": key}

    mp4_path = path[: -len(".gif")] + ".mp4"
    if os.path.exists(mp4_path) and os.path.getsize(mp4_path) > 0:
        mp4_key = prefix + os.path.basename(mp4_path)
        r2.upload_file(mp4_path, bucket, mp4_key, ExtraArgs={"ContentType": "video/mp4"})
        print(f"uploaded {mp4_key}")
        keys["mp4"] = mp4_key

    return keys


def redact_secrets(text: str) -> str:
    """Remove configured credentials from text that will be shown to users."""
    for name in ("GEOFABRIK_PASSWORD", "CALLBACK_SECRET"):
        secret = os.environ.get(name)
        if secret:
            text = text.replace(secret, "[REDACTED]")
    return re.sub(r"(--password'?,?\s*)'[^']*'", r"\1'[REDACTED]'", text)


def main() -> int:
    job_id = env("JOB_ID")
    worker = Worker(env("WORKER_BASE_URL"), env("CALLBACK_SECRET"), job_id)
    try:
        worker.post_status(status="running", message="Starting up…")
        params = worker.get_params()

        worker.progress("Finding the right map region…")
        bbox = tuple(float(x) for x in params["bbox"].split(","))
        feature = select_region(fetch_region_index(), bbox)
        print(f"selected region {region_id(feature)} for bbox {bbox}")

        worker.progress("Preparing map data…")
        history_file = ensure_region_file(feature, params["time_after"], worker)
        # Reject a start date earlier than the region file's first data — the
        # "before" frame would otherwise be empty. (Catch-up only adds recent
        # data, so the base extract's first timestamp is authoritative.)
        oldest = oldest_data_timestamp(history_file)
        if oldest is not None and _parse_iso(params["time_before"]) < oldest:
            raise RuntimeError(
                f"start date {params['time_before']} predates available history "
                f"(first data {oldest.isoformat()}); pick a later start date"
            )
        # Bring the data up to the (possibly very recent / just-passed) after-time by
        # applying OSM replication diffs clipped to the bbox — the cached Geofabrik
        # extract lags ~a day, which would drop edits near the after-time. Catch up
        # from the region's tiny Geofabrik daily update stream first, then the global
        # planet stream only for the sub-day tail (see catchup.bring_bbox_up_to_date).
        history_file = bring_bbox_up_to_date(
            history_file,
            params["bbox"],
            params["time_after"],
            ROOT,
            updates_url=region_updates_url(feature),
            progress=worker.progress,
        )
        if (params.get("style") or "carto") == "carto":
            restore_external_data()
        run_make(history_file, params, worker)

        worker.progress("Uploading your map…")
        keys = upload_results(job_id)

        done_kwargs = {"resultKey": keys["gif"]}
        if "mp4" in keys:
            done_kwargs["resultKeyMp4"] = keys["mp4"]
        worker.post_status(status="done", **done_kwargs)
        return 0
    except Exception as e:  # noqa: BLE001 — report any failure back to the Worker
        message = redact_secrets(str(e))
        print(f"render failed: {message}", file=sys.stderr)
        try:
            worker.post_status(status="failed", error=message[:500])
        except Exception as e2:  # noqa: BLE001
            print(f"failed to report failure: {e2}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
