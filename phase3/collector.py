"""Collect completed revision reviews and retain accepted feedback across runs."""

import json
import sys
from pathlib import Path
from time import sleep

from botocore.exceptions import BotoCoreError, ClientError
from psycopg import Error as DatabaseError
from psycopg import OperationalError
from psycopg.errors import DeadlockDetected, SerializationFailure
from psycopg.types.json import Jsonb

from phase1.storage import Objects, connect, environment
from phase2.acceptance import AcceptanceParser, load_document
from phase3.feedback import collect_pair, fingerprint, record_assets

SCHEMA = """
CREATE TABLE IF NOT EXISTS phase3_records (
    customer text NOT NULL,
    edge text NOT NULL,
    policy_sha256 text NOT NULL,
    record jsonb NOT NULL,
    PRIMARY KEY (customer, edge)
);
CREATE TABLE IF NOT EXISTS phase3_asset_splits (
    customer text NOT NULL,
    sha256 text NOT NULL,
    split text NOT NULL CHECK (split IN ('train','holdout')),
    PRIMARY KEY (customer, sha256)
);
CREATE TABLE IF NOT EXISTS phase3_captures (
    customer text NOT NULL,
    after_review_id bigint NOT NULL REFERENCES phase2_reviews(id),
    state text NOT NULL CHECK (state IN ('collected','duplicate','rejected','retry')),
    attempts integer NOT NULL DEFAULT 1,
    retry_at timestamptz,
    detail text,
    PRIMARY KEY (customer, after_review_id)
);
"""


def initialize(conn):
    with conn.transaction():
        conn.execute("SELECT pg_advisory_xact_lock(7634701503)")
        conn.execute(SCHEMA)


def assign_splits(conn, customer, assets, split):
    for digest in sorted(set(assets)):
        assigned = conn.execute("""INSERT INTO phase3_asset_splits(customer,sha256,split) VALUES (%s,%s,%s)
            ON CONFLICT(customer,sha256) DO UPDATE SET split=excluded.split
            WHERE phase3_asset_splits.split=excluded.split RETURNING sha256""",
                                (customer, digest, split)).fetchone()
        if not assigned:
            raise ValueError("Identical CAD or image content already exists in the other split")


def observed_version(record):
    return (record["pipeline_version"], record["feature_version"], record["engine_version"],
            record["after_verification"]["method"], list(record_assets(record)), fingerprint(record["resolved_findings"]))


def persist(conn, customer, policy_hash, record):
    edge = fingerprint([record["unit_no"], record["drawing_no"], policy_hash, *[
        [record[side]["revision"], record[side]["step_sha256"], record[side]["dwg_sha256"]]
        for side in ("before", "after")]])
    existing = conn.execute("SELECT record FROM phase3_records WHERE customer=%s AND edge=%s FOR UPDATE",
                            (customer, edge)).fetchone()
    if existing and observed_version(existing["record"]) == observed_version(record):
        return "duplicate"
    assign_splits(conn, customer, record_assets(record), record["split"])
    conn.execute("""INSERT INTO phase3_records(customer,edge,policy_sha256,record) VALUES (%s,%s,%s,%s)
        ON CONFLICT(customer,edge) DO UPDATE SET record=excluded.record""", (customer, edge, policy_hash, Jsonb(record)))
    return "collected"


def due(conn, customer, policy_hash):
    return conn.execute("""SELECT r.id,r.previous_review_id FROM phase2_reviews r
        LEFT JOIN phase3_captures c ON c.customer=r.customer AND c.after_review_id=r.id
        WHERE r.customer=%s AND r.previous_review_id IS NOT NULL AND r.status IN ('complete','partial')
            AND r.report->>'policy_sha256'=%s AND (c.after_review_id IS NULL OR c.retry_at <= now())
        ORDER BY r.id LIMIT 32""", (customer, policy_hash)).fetchall()


def save_state(conn, customer, review_id, state, detail):
    conn.execute("""INSERT INTO phase3_captures(customer,after_review_id,state,detail,retry_at)
        VALUES (%s,%s,%s,%s,CASE WHEN %s='retry' THEN now()+interval '30 seconds' END)
        ON CONFLICT(customer,after_review_id) DO UPDATE SET state=excluded.state,detail=excluded.detail,
            attempts=phase3_captures.attempts+1,retry_at=CASE WHEN excluded.state='retry'
                THEN now()+least(1800,30*(1+phase3_captures.attempts))*interval '1 second' END""",
                 (customer, review_id, state, detail, state))


def scan(conn, objects, customer, executable, policy, policy_hash, outline_layer):
    counts = {"collected": 0, "duplicate": 0, "rejected": 0, "retry": 0}
    for task in due(conn, customer, policy_hash):
        pair = task["previous_review_id"], task["id"]
        try:
            state = capture(conn, objects, customer, executable, policy, policy_hash, outline_layer, pair)
        except (SerializationFailure, DeadlockDetected) as error:
            state = "retry"
            save_state(conn, customer, pair[1], state, type(error).__name__)
        counts[state] += 1
    return counts


def capture(conn, objects, customer, executable, policy, policy_hash, outline_layer, pair):
    with conn.transaction():
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        detail = None
        try:
            with conn.transaction():
                record = collect_pair(conn, objects, customer, executable, policy, policy_hash, outline_layer, pair)
                state = persist(conn, customer, policy_hash, record)
        except (OSError, BotoCoreError, ClientError) as error:
            state, detail = "retry", type(error).__name__
        except (ValueError, TypeError, KeyError) as error:
            state, detail = "rejected", str(error)[:512]
        save_state(conn, customer, pair[1], state, detail)
    return state


def serve(settings, args, executable, policy, policy_hash):
    with connect(settings) as conn:
        lock = conn.execute("SELECT pg_try_advisory_lock(hashtextextended(%s,0)) AS acquired",
                            (f"phase3-collector:{args.customer}",)).fetchone()
        if not lock or not lock["acquired"]:
            raise ValueError("A feedback collector already owns this customer in the selected database")
        initialize(conn)
        objects = Objects(settings)
        while True:
            counts = scan(conn, objects, args.customer, executable, policy, policy_hash, args.outline_layer)
            if any(counts.values()) or args.once:
                print(json.dumps(counts), flush=True)
            if not any(counts.values()):
                if args.once:
                    return
                sleep(2)


def main():
    parser = AcceptanceParser(description=__doc__)
    parser.add_argument("--env-file", type=Path)
    parser.add_argument("--customer", required=True)
    parser.add_argument("--policy", type=Path, required=True)
    parser.add_argument("--compare-bin", type=Path, required=True)
    parser.add_argument("--outline-layer", default="OUTLINE")
    parser.add_argument("--once", action="store_true", help="Process the current queue and return")
    args = parser.parse_args()
    try:
        settings = environment(args.env_file)
        executable = args.compare_bin.resolve(strict=True)
        policy, policy_hash = load_document(args.policy)
        while True:
            try:
                serve(settings, args, executable, policy, policy_hash)
                break
            except OperationalError as error:
                if args.once:
                    raise
                print(f"Feedback collector waiting to reconnect ({type(error).__name__})", file=sys.stderr, flush=True)
                sleep(5)
    except KeyboardInterrupt:
        return 0
    except (DatabaseError, OSError, ValueError) as error:
        print(f"Feedback collector failed: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
