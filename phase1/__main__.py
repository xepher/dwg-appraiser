"""Phase 1 command line. Keep CAD files and credentials outside the source tree."""

import argparse
import json
import math
import subprocess
import sys
from pathlib import Path
from time import monotonic, sleep

from botocore.exceptions import (
    BotoCoreError,
    ClientError,
    ConnectionError,
    ReadTimeoutError,
)
from psycopg import Error as DatabaseError
from psycopg import OperationalError

from phase1.catalog import rebuild_baselines, retrieve
from phase1.font_assets import FontCatalog
from phase1.ingest import ingest_sample, load_samples, write_json
from phase1.schema import init_schema
from phase1.storage import Objects, connect, environment


def affine(matrix, x, y):
    a, b, c, d, e, f = matrix
    return [a * x + b * y + c, d * x + e * y + f]


def locate(conn, customer, drawing, filename, u, v):
    row = conn.execute("""
        SELECT s.layout, s.mapping, s.width, s.height
        FROM dwg_slices s JOIN dwg_drawings d ON d.id = s.drawing_id
        JOIN cad_units u ON u.id = d.unit_id
        WHERE u.customer = %s AND s.drawing_id = %s AND s.filename = %s
        """, (customer, drawing, filename)).fetchone()
    if row is None:
        raise ValueError("Slice not found for this customer")
    if not all(math.isfinite(point) for point in (u, v)) or not (0 <= u <= row["width"] and 0 <= v <= row["height"]):
        raise ValueError("Pixel is outside the slice")
    mapping = row["mapping"]
    result = {"layout": row["layout"], "layout_xy": affine(mapping["px_to_layout"], u, v), "model_xy": None}
    if row["layout"] == "Model":
        result["model_xy"] = result["layout_xy"]
    elif mapping["layout_to_model"] is not None:
        x, y = result["layout_xy"]
        x0, y0, x1, y1 = mapping["viewport_bounds"]
        if x0 <= x <= x1 and y0 <= y <= y1:
            result["model_xy"] = affine(mapping["layout_to_model"], x, y)
            result["viewport"] = mapping["viewport"]
    return result


def arguments():
    parser = argparse.ArgumentParser(prog="python -m phase1")
    parser.add_argument("--env-file", type=Path)
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("init")
    ingest = commands.add_parser("ingest")
    ingest.add_argument("manifest", type=Path)
    ingest.add_argument("--converter", type=Path, required=True)
    ingest.add_argument("--core-dir", type=Path, default=Path("target/release"))
    ingest.add_argument("--work-dir", type=Path, required=True)
    ingest.add_argument("--report", type=Path, required=True)
    ingest.add_argument("--keep-existing", action="store_true",
                        help="Reuse matching catalog entries and retain their source and review metadata")
    for name in ("baseline", "retrieve"):
        command = commands.add_parser(name)
        command.add_argument("--customer", required=True)
        command.add_argument("--scope", choices=("pilot", "approved"), default="approved")
        if name == "retrieve":
            command.add_argument("--unit-id", type=int, required=True)
    point = commands.add_parser("locate")
    point.add_argument("--customer", required=True)
    point.add_argument("--drawing-id", type=int, required=True)
    point.add_argument("--slice", required=True)
    point.add_argument("--u", type=float, required=True)
    point.add_argument("--v", type=float, required=True)
    return parser.parse_args()


def initialize(settings):
    objects = Objects(settings, readiness_probe=True)
    deadline = monotonic() + 40.0
    while True:
        try:
            with connect(settings) as conn:
                init_schema(conn)
            objects.ensure_bucket()
        except (ConnectionError, OperationalError, ReadTimeoutError) as exc:
            if monotonic() >= deadline:
                raise ValueError(f"Phase 1 backends did not become ready: {exc}") from exc
            sleep(1.0)
        else:
            return {"status": "ready", "bucket": objects.bucket}


def run(args, settings):
    if args.action == "init":
        return initialize(settings), 0
    with connect(settings) as conn:
        if args.action == "baseline":
            baselines = rebuild_baselines(conn, args.customer, args.scope)
            return {"customer": args.customer, "scope": args.scope, "metrics": baselines,
                    "coverage": "available" if baselines else "no_eligible_metrics"}, 0
        if args.action == "retrieve":
            return retrieve(conn, args.customer, args.unit_id, args.scope), 0
        if args.action == "locate":
            return locate(conn, args.customer, args.drawing_id, args.slice, args.u, args.v), 0
        objects = Objects(settings)
        font_catalog = FontCatalog.from_settings(settings)
        args.work_dir.mkdir(parents=True, exist_ok=True)
        samples = list(load_samples(args.manifest.resolve()))
        converter, core_dir = args.converter.resolve(strict=True), args.core_dir.resolve(strict=True)
        done, failed = [], []
        for sample in samples:
            try:
                done.append(ingest_sample(conn, objects, sample, converter, core_dir, args.work_dir.resolve(),
                                          keep_existing=args.keep_existing, font_catalog=font_catalog))
            except (BotoCoreError, ClientError, DatabaseError, OSError, ValueError, subprocess.TimeoutExpired) as exc:
                failed.append({"unit_no": sample["unit_no"], "error": str(exc)})
        report = {"processed": done, "failed": failed}
        write_json(args.report, report)
        return {"processed": len(done), "failed": len(failed), "report": str(args.report)}, int(bool(failed))


def main():
    args = arguments()
    try:
        result, status = run(args, environment(args.env_file))
    except (BotoCoreError, ClientError, DatabaseError, OSError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=True, allow_nan=False, indent=2))
    return status


if __name__ == "__main__":
    raise SystemExit(main())
