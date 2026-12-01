import os
import unittest
from pathlib import Path
from uuid import uuid4

from phase1.catalog import rebuild_baselines, retrieve
from phase1.schema import init_schema
from phase1.storage import connect, environment, store_sample


@unittest.skipUnless(os.getenv("PHASE1_TEST_ENV"), "Provide the local Phase 1 Podman settings")
class CatalogTests(unittest.TestCase):
    def test_reference_scope_customer_isolation_and_percentiles(self):
        env_file = os.environ["PHASE1_TEST_ENV"]
        with connect(environment(Path(env_file))) as conn:
            init_schema(conn)
            with conn.transaction(force_rollback=True):
                customer = "synthetic-" + uuid4().hex
                model = {"key": "test/model.step", "sha256": "0" * 64}
                drawing = {"key": "test/model.dwg", "sha256": "1" * 64}

                def create(tenant, number, state, value, *, keep_existing=False):
                    source = "phase2-upload" if keep_existing else "generated"
                    sample = {
                        "customer": tenant, "unit_no": str(number), "unit_kind": "part", "revision": "1",
                        "drawing_no": str(number), "drawing_revision": "1", "step_source": source,
                        "dwg_source": source, "review_status": state,
                        "approval_ref": "deterministic synthetic approval" if state == "approved" else None,
                    }
                    features = {"version": 1, "size_bucket": "under_100_mm", "missing": [], "values": [value / 100, 0, 0, 0, 0, 0, 0, 1]}
                    return store_sample(conn, sample, model, drawing, {}, features, {"entity_count": value},
                                        {"dwg": drawing}, [], keep_existing=keep_existing)

                query, _, _ = create(customer, 0, "pending", 0)
                candidates = [create(customer, i, "approved", 10 * i)[1] for i in range(1, 5)]
                _, same_drawing, persisted_scope = create(customer, 1, "pending", 10)
                self.assertEqual((same_drawing, persisted_scope), (candidates[0], "approved"))
                approval = conn.execute("SELECT approval_ref FROM dwg_drawings WHERE id = %s", (same_drawing,)).fetchone()
                self.assertIsNotNone(approval)
                assert approval is not None
                self.assertEqual(approval["approval_ref"], "deterministic synthetic approval")
                create(customer + "-other", 1, "approved", 1)
                pilot_unit, pilot_drawing, _ = create(customer, 5, "pilot", 2)
                self.assertEqual(create(customer, 5, "pending", 90, keep_existing=True),
                                 (pilot_unit, pilot_drawing, "pilot"))
                retained = conn.execute("""
                    SELECT u.source_ref AS step_source, d.source_ref AS dwg_source, d.metrics
                    FROM dwg_drawings d JOIN cad_units u ON d.unit_id = u.id WHERE d.id = %s
                    """, (pilot_drawing,)).fetchone()
                self.assertEqual(retained, {"step_source": "generated", "dwg_source": "generated",
                                            "metrics": {"entity_count": 2}})
                result = retrieve(conn, customer, query, "approved")
                self.assertEqual(result["coverage"], "complete")
                self.assertEqual([m["drawing_id"] for m in result["matches"]], candidates[:3])
                trial = retrieve(conn, customer, query, "pilot")
                self.assertEqual(trial["coverage"], "partial")
                self.assertEqual(len(trial["matches"]), 1)
                other_unit, _, _ = create(customer + "-other", 2, "pending", 1)
                self.assertEqual(retrieve(conn, customer + "-other", other_unit, "pilot")["coverage"], "no_matches")
                with self.assertRaisesRegex(ValueError, "requested customer"):
                    retrieve(conn, customer + "-other", query, "approved")
                metric, = rebuild_baselines(conn, customer, "approved")
                self.assertEqual((metric["sample_count"], metric["group_count"]), (4, 4))
                self.assertAlmostEqual(metric["p10"], 13.0)
                self.assertAlmostEqual(metric["p90"], 37.0)
                pilot, = rebuild_baselines(conn, customer, "pilot")
                self.assertTrue(pilot["needs_review"])
                self.assertEqual(pilot["p10"], 2.0)
