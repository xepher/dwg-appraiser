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
            with path.open("rb") as stream:
                self.client.put_object(
                    Bucket=self.bucket, Key=key, Body=stream, ContentLength=size,
                    ContentType=mimetypes.guess_type(path.name)[0] or "application/octet-stream",
                    Metadata={"sha256": digest},
                )
        else:
            metadata = {name.casefold(): value for name, value in existing["Metadata"].items()}
            if existing["ContentLength"] != size or metadata.get("sha256") != digest:
                raise ValueError(f"Content-addressed object verification failed: {key}")
        return {"key": key, "sha256": digest, "bytes": size}


def store_sample(conn, sample, model, drawing, measurements, features, metrics, assets, slices):
    with conn.transaction():
        unit = conn.execute("""
            INSERT INTO cad_units
                (customer, unit_no, unit_kind, revision, step_sha256, step_object_key, source_ref,
                 measurements, feature_version, features, missing_features, size_bucket)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s::vector, %s, %s)
            ON CONFLICT (customer, unit_no, revision, step_sha256, feature_version)
            DO UPDATE SET unit_kind = excluded.unit_kind, source_ref = excluded.source_ref,
                measurements = excluded.measurements, features = excluded.features,
                missing_features = excluded.missing_features, size_bucket = excluded.size_bucket
            RETURNING id
            """, (sample["customer"], sample["unit_no"], sample["unit_kind"], sample["revision"],
                   model["sha256"], model["key"], sample["step_source"], Jsonb(measurements),
                   features["version"], str(features["values"]), Jsonb(features["missing"]), features["size_bucket"])).fetchone()
        if unit is None:
            raise ValueError("Unit write returned no id")
        record = conn.execute("""
            INSERT INTO dwg_drawings
                (unit_id, drawing_no, revision, dwg_sha256, source_ref, pipeline_version,
                 review_status, approval_ref, metrics, assets)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (unit_id, drawing_no, revision, dwg_sha256, pipeline_version)
            DO UPDATE SET source_ref = excluded.source_ref, metrics = excluded.metrics, assets = excluded.assets
            RETURNING id, review_status
            """, (unit["id"], sample["drawing_no"], sample["drawing_revision"], drawing["sha256"],
                   sample["dwg_source"], PIPELINE_VERSION, sample["review_status"], sample.get("approval_ref"),
                   Jsonb(metrics), Jsonb(assets))).fetchone()
        if record is None:
            raise ValueError("Drawing write returned no id")
        status, approval_ref = sample["review_status"], sample.get("approval_ref")
        existing_decision = record["review_status"] in ("approved", "rejected")
        explicit_decision = status in ("approved", "rejected") and bool(approval_ref and approval_ref.strip())
        if not existing_decision or explicit_decision:
            conn.execute("UPDATE dwg_drawings SET review_status = %s, approval_ref = %s WHERE id = %s",
                         (status, approval_ref, record["id"]))
        else:
            status = record["review_status"]
        conn.execute("DELETE FROM dwg_slices WHERE drawing_id = %s", (record["id"],))
        with conn.cursor() as cursor:
            cursor.executemany("""
                INSERT INTO dwg_slices (drawing_id, layout, filename, level, object_key, width, height, mapping)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                """, [(record["id"], s["layout"], s["file"], s["level"], s["asset"]["key"], s["width"],
                         s["height"], Jsonb(s)) for s in slices])
        return unit["id"], record["id"], status
