"""Package persisted Phase 3 feedback with the verified PNG for each layout."""

import io
import json
import sys
from hashlib import file_digest
from pathlib import Path
from tempfile import NamedTemporaryFile
from zipfile import ZipFile, ZipInfo

from botocore.exceptions import BotoCoreError, ClientError
from PIL import Image
from psycopg import Error as DatabaseError

from phase1.storage import Objects, connect, environment
from phase2.acceptance import AcceptanceParser, load_document
from phase3.assets import IMAGE_LIMIT, copy_verified
from phase3.feedback import (
    canonical,
    check_isolation,
    check_lineage,
    fingerprint,
    group_split,
    layout_refs,
    load_revision,
    reference_overlap,
)


def check_persisted_revision(row, revision):
    if fingerprint(row["report"]) != revision["report_sha256"]:
        raise ValueError("A source report has changed since collection")
    current = {item["layout"]: item for item in layout_refs(row)}
    recorded = revision.get("layouts", [dict(revision, layout="Model")])
    if current.keys() != {item["layout"] for item in recorded}:
        raise ValueError("The layouts have changed since collection")
    for item in recorded:
        candidate = current[item["layout"]]
        if (item["geometry_sha256"] != candidate["geometry_sha256"]
                or any(candidate["whole_slice"].get(key) != value for key, value in item["whole_slice"].items())):
            raise ValueError("A geometry or image asset has changed since collection")


def snapshot(conn, customer, policy_hash):
    with conn.transaction():
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        rows = conn.execute("""SELECT record FROM phase3_records WHERE customer=%s AND policy_sha256=%s
                              ORDER BY edge""", (customer, policy_hash)).fetchall()
        records = [row["record"] for row in rows]
        if not records:
            raise ValueError("No verified revision feedback for this customer and policy")
        check_isolation(records)
        samples, images = [], {}
        for record in records:
            group, split = group_split(customer, record["drawing_no"])
            sealed = {key: value for key, value in record.items() if key != "feedback_sha256"}
            if (record["group"], record["split"], record["feedback_sha256"]) != (group, split, fingerprint(sealed)):
                raise ValueError("A stored feedback record does not match its digest and group")
            revisions = [load_revision(conn, customer, record[side]["review_id"], policy_hash) for side in ("before", "after")]
            check_lineage(conn, customer, *revisions)
            if split == "holdout" and reference_overlap(conn, customer, *revisions):
                raise ValueError("A held-out source has entered the current or historical benchmark catalog")
            for row, side in zip(revisions, ("before", "after"), strict=True):
                check_persisted_revision(row, record[side])
            for finding in record["resolved_findings"]:
                refs = []
                for row in revisions:
                    image = row["layouts"][finding["layout"]]["whole_slice"]
                    asset = image["asset"]
                    reference = asset, image["width"], image["height"]
                    if images.setdefault(asset["sha256"], reference) != reference:
                        raise ValueError("An image hash has conflicting metadata")
                    refs.append(f"images/{asset['sha256']}.png")
                samples.append({"group": group, "split": split, "feedback_sha256": record["feedback_sha256"],
                                "before_png": refs[0], "after_png": refs[1], "finding": finding})
    manifest = {"schema_version": 2, "profile": "verified-cad-feedback-archive", "customer": customer,
                "policy_sha256": policy_hash, "records": records, "samples": samples}
    return dict(manifest, dataset_sha256=fingerprint(manifest)), images


def verified_png(objects, customer, asset, width, height):
    with io.BytesIO() as data:
        copy_verified(objects, customer, asset, (".png",), IMAGE_LIMIT, data)
        data.seek(0)
        with Image.open(data, formats=["PNG"]) as decoded:
            if decoded.size != (width, height):
                raise ValueError("PNG dimensions do not match the report")
            decoded.verify()
        return data.getvalue()


def pack(path, manifest, images, objects, customer):
    tmp = None
    try:
        with NamedTemporaryFile(dir=path.parent, delete=False) as handle:
            tmp = Path(handle.name)
        with ZipFile(tmp, "w") as out:
            out.writestr(ZipInfo("manifest.json"), canonical(manifest) + b"\n")
            for digest, (asset, width, height) in sorted(images.items()):
                png = verified_png(objects, customer, asset, width, height)
                out.writestr(ZipInfo(f"images/{digest}.png"), png)
        tmp.replace(path)
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)


def main():
    parser = AcceptanceParser(description=__doc__)
    parser.add_argument("--env-file", type=Path)
    parser.add_argument("--customer", required=True)
    parser.add_argument("--policy", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    try:
        if args.output.suffix.lower() != ".zip" or args.output.resolve() in {
            path.resolve() for path in (args.env_file, args.policy) if path is not None
        }:
            raise ValueError("Choose a separate .zip file for the dataset")
        settings = environment(args.env_file)
        _, policy_hash = load_document(args.policy)
        with connect(settings) as conn:
            manifest, images = snapshot(conn, args.customer, policy_hash)
        pack(args.output, manifest, images, Objects(settings), args.customer)
        with args.output.open("rb") as stream:
            digest = file_digest(stream, "sha256").hexdigest()
    except (ValueError, TypeError, KeyError, DatabaseError, BotoCoreError, ClientError, OSError) as error:
        print(f"Feedback package failed: {error}", file=sys.stderr)
        return 1
    print(json.dumps({"samples": len(manifest["samples"]), "images": len(images), "archive_sha256": digest}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
