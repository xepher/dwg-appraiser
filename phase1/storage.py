"""Local Podman PostgreSQL and S3 connections for Phase 1."""

import hashlib
import mimetypes
import os
from pathlib import Path

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError
from psycopg import Connection
from psycopg.rows import DictRow, dict_row
from psycopg.types.json import Jsonb

PIPELINE_VERSION = 1
FEATURE_VERSION = 1
MACHINE_APPROVAL_PREFIX = "machine-v1:"


def environment(path: Path | None) -> dict[str, str]:
    values = dict(os.environ)
    if path:
        for line in path.read_text(encoding="utf-8-sig").splitlines():
            if line.strip() and not line.lstrip().startswith("#"):
                key, value = line.split("=", 1)
                values[key.strip()] = value.strip()
    for name in ("PHASE1_DB_PASSWORD", "PHASE1_S3_SECRET"):
        if not values.get(name):
            raise ValueError(f"Set {name} in the local environment or --env-file")
    return values


def connect(settings: dict[str, str]) -> Connection[DictRow]:
    return Connection[DictRow].connect(
        host="127.0.0.1", port=int(settings.get("PHASE1_PG_PORT", "54327")),
        dbname="dwg_appraiser", user="appraiser", password=settings["PHASE1_DB_PASSWORD"],
        connect_timeout=5, row_factory=dict_row, autocommit=True,
    )


class Objects:
    def __init__(self, settings: dict[str, str], *, readiness_probe: bool = False):
        self.bucket = settings.get("PHASE1_BUCKET", "dwg-phase1")
        self.client = boto3.client(
            "s3", endpoint_url=f"http://127.0.0.1:{int(settings.get('PHASE1_S3_PORT', '19000'))}",
            aws_access_key_id="appraiser", aws_secret_access_key=settings["PHASE1_S3_SECRET"],
            region_name="us-east-1",
            config=Config(connect_timeout=2 if readiness_probe else 4,
                          read_timeout=3 if readiness_probe else 25,
                          retries={"total_max_attempts": 1 if readiness_probe else 3},
                          s3={"addressing_style": "path"}),
        )

    def ensure_bucket(self):
        if not any(item["Name"] == self.bucket for item in self.client.list_buckets()["Buckets"]):
            try:
                self.client.create_bucket(Bucket=self.bucket)
            except ClientError as exc:
                if exc.response["Error"]["Code"] != "BucketAlreadyOwnedByYou":
                    raise

    def put(self, customer: str, path: Path, suffix: str | None = None):
        with path.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        namespace = hashlib.sha256(customer.encode()).hexdigest()[:32]
        extension = suffix or path.suffix.lower()
        key = f"{namespace}/{digest[:2]}/{digest}{extension}"
        size = path.stat().st_size
        try:
            existing = self.client.head_object(Bucket=self.bucket, Key=key)
        except ClientError as exc:
            if exc.response["ResponseMetadata"]["HTTPStatusCode"] != 404:
                raise
            mime = "application/gzip" if extension == ".json.gz" else mimetypes.guess_type(path.name)[0]
            with path.open("rb") as stream:
                self.client.put_object(
                    Bucket=self.bucket, Key=key, Body=stream, ContentLength=size,
                    ContentType=mime or "application/octet-stream",
                    Metadata={"sha256": digest},
                )
        else:
            metadata = {name.casefold(): value for name, value in existing["Metadata"].items()}
            if existing["ContentLength"] != size or metadata.get("sha256") != digest:
                raise ValueError(f"Content-addressed object verification failed: {key}")
        return {"key": key, "sha256": digest, "bytes": size}


def improves_font_evidence(old, new):
    layouts = {item["layout"]: item for item in new.get("layouts", [])}
    if not any(item.get("verified_fonts") for item in layouts.values()):
        return False
    previous = {item["layout"]: item for item in old.get("layouts", [])}
    if previous.keys() != layouts.keys() or old.get("unrendered_layouts", []) != new.get("unrendered_layouts", []):
        return False
    improved = False
    for name, item in layouts.items():
        before = previous[name]
        missing = set(before.get("unverified_fonts", []))
        remaining = set(item.get("unverified_fonts", []))
        verified = item.get("verified_fonts", {})
        previous_verified = before.get("verified_fonts", {})
        restored = missing - remaining
        previous_flags = set(before.get("flags", [])) - {"font_substitution_possible"}
        current_flags = set(item.get("flags", [])) - {"font_substitution_possible"}
        previous_units = before.get("units")
        if (not remaining.issubset(missing) or not restored.issubset(verified)
                or not previous_verified.keys() <= verified.keys() or previous_flags != current_flags
                or (previous_units is not None and previous_units != item.get("units"))):
            return False
        improved |= bool(restored) or verified != previous_verified
    return improved


def replace_slices(conn, drawing_id, slices):
    conn.execute("DELETE FROM dwg_slices WHERE drawing_id = %s", (drawing_id,))
    with conn.cursor() as cursor:
        cursor.executemany("""
            INSERT INTO dwg_slices (drawing_id, layout, filename, level, object_key, width, height, mapping)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            """, [(drawing_id, s["layout"], s["file"], s["level"], s["asset"]["key"], s["width"],
                     s["height"], Jsonb(s)) for s in slices])


def refresh_fonts(conn, customer, existing, metrics, assets, slices):
    scope, approval = existing["review_status"], existing["approval_ref"]
    if not improves_font_evidence(existing["assets"], assets):
        return scope
    regenerated = {key: assets[key] for key in ("dxf", "conversion", "layouts", "unrendered_layouts")}
    refreshed = existing["assets"] | regenerated
    refreshed.pop("machine_reference", None)
    revoked = scope == "approved" and (approval or "").startswith(MACHINE_APPROVAL_PREFIX)
    status, approval = ("pending", None) if revoked else (scope, approval)
    drawing_id = existing["id"]
    conn.execute("UPDATE dwg_drawings SET metrics=%s, assets=%s, review_status=%s, approval_ref=%s WHERE id=%s",
                 (Jsonb(metrics), Jsonb(refreshed), status, approval, drawing_id))
    replace_slices(conn, drawing_id, slices)
    if scope in ("approved", "pilot"):
        from phase1.catalog import rebuild_baselines

        rebuild_baselines(conn, customer, scope)
    return status


def store_sample(conn, sample, model, drawing, measurements, features, metrics, assets, slices, *, keep_existing=False):
    approval = sample.get("approval_ref")
    if isinstance(approval, str) and approval.startswith(MACHINE_APPROVAL_PREFIX):
        raise ValueError("Machine approval requires a persisted verification result")
    with conn.transaction():
        unit_key = (sample["customer"], sample["unit_no"], sample["revision"], model["sha256"], features["version"])
        unit = conn.execute("""
            INSERT INTO cad_units
                (customer, unit_no, revision, step_sha256, feature_version, unit_kind, step_object_key,
                 source_ref, measurements, features, missing_features, size_bucket)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s::vector, %s, %s)
            ON CONFLICT (customer, unit_no, revision, step_sha256, feature_version)
            DO UPDATE SET unit_kind = excluded.unit_kind, source_ref = excluded.source_ref,
                measurements = excluded.measurements, features = excluded.features,
                missing_features = excluded.missing_features, size_bucket = excluded.size_bucket
            WHERE NOT %s
            RETURNING id, unit_kind
            """, (*unit_key, sample["unit_kind"], model["key"], sample["step_source"], Jsonb(measurements),
                   str(features["values"]), Jsonb(features["missing"]), features["size_bucket"], keep_existing)).fetchone()
        if unit is None and keep_existing:
            unit = conn.execute("""
                SELECT id, unit_kind FROM cad_units
                WHERE customer = %s AND unit_no = %s AND revision = %s AND step_sha256 = %s AND feature_version = %s
                """, params=unit_key).fetchone()
        if unit is None:
            raise ValueError("Unit write returned no id")
        if unit["unit_kind"] != sample["unit_kind"]:
            raise ValueError("Uploaded unit type differs from the matching CAD model in the catalog")

        drawing_key = (unit["id"], sample["drawing_no"], sample["drawing_revision"], drawing["sha256"], PIPELINE_VERSION)
        record = conn.execute("""
            INSERT INTO dwg_drawings
                (unit_id, drawing_no, revision, dwg_sha256, pipeline_version, source_ref,
                 review_status, approval_ref, metrics, assets)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (unit_id, drawing_no, revision, dwg_sha256, pipeline_version)
            DO UPDATE SET source_ref = excluded.source_ref, metrics = excluded.metrics, assets = excluded.assets
            WHERE NOT %s
            RETURNING id, review_status, approval_ref
            """, (*drawing_key, sample["dwg_source"], sample["review_status"], sample.get("approval_ref"),
                   Jsonb(metrics), Jsonb(assets), keep_existing)).fetchone()
        if record is None and keep_existing:
            existing = conn.execute("""
                SELECT id, review_status, approval_ref, assets FROM dwg_drawings
                WHERE unit_id = %s AND drawing_no = %s AND revision = %s AND dwg_sha256 = %s AND pipeline_version = %s
                FOR UPDATE
                """, params=drawing_key).fetchone()
            if existing is not None:
                status = refresh_fonts(conn, sample["customer"], existing, metrics, assets, slices)
                return unit["id"], existing["id"], status
        if record is None:
            raise ValueError("Drawing write returned no id")
        status, approval_ref = sample["review_status"], sample.get("approval_ref")
        existing_decision = record["review_status"] in ("approved", "rejected")
        revoked = record["review_status"] == "approved" and (record["approval_ref"] or "").startswith(MACHINE_APPROVAL_PREFIX)
        explicit_decision = status in ("approved", "rejected") and bool(approval_ref and approval_ref.strip())
        if revoked or not existing_decision or explicit_decision:
            conn.execute("UPDATE dwg_drawings SET review_status = %s, approval_ref = %s WHERE id = %s",
                         (status, approval_ref, record["id"]))
        else:
            status = record["review_status"]
        replace_slices(conn, record["id"], slices)
        if revoked:
            from phase1.catalog import rebuild_baselines

            rebuild_baselines(conn, sample["customer"], "approved")
        return unit["id"], record["id"], status
