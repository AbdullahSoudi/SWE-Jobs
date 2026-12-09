"""Regression coverage for the historical-data cost of cross-source matching."""
import os
import tempfile
import unittest
from datetime import UTC, datetime, timedelta

from db import connect, init_db, upsert_job
from dedup import find_cross_source_match
from freshness import iso_utc
from models import Job


class RecentJobQueryTests(unittest.TestCase):
    def test_existing_database_gets_index_without_changing_matching_result(self):
        with tempfile.TemporaryDirectory() as tmp:
            with connect(os.path.join(tmp, "jobs.db")) as conn:
                # Simulate a database created before the supporting index existed.
                conn.execute("DROP INDEX IF EXISTS idx_jobs_first_seen_at")
                old = iso_utc(datetime.now(UTC) - timedelta(days=90))
                conn.executemany(
                    """
                    INSERT INTO jobs (
                        source, title, company, location, url, canonical_url,
                        content_hash, first_seen_at, last_seen_at
                    ) VALUES ('archive', 'Old Developer', 'Archive', 'Riyadh', ?, ?, ?, ?, ?)
                    """,
                    [(f"https://example.test/old/{i}", f"https://example.test/old/{i}",
                      f"old-{i}", old, old) for i in range(5000)],
                )
                for number in range(2):
                    upsert_job(conn, Job(
                        title="Senior Backend Developer", company="Acme",
                        location="Riyadh, Saudi Arabia", source="original",
                        source_job_id=str(number), url=f"https://example.test/new/{number}",
                    ))
                # Equal timestamps exercise the pre-existing candidate tie order.
                recent = iso_utc(datetime.now(UTC))
                conn.execute("UPDATE jobs SET first_seen_at = ? WHERE source = 'original'", (recent,))
                incoming = Job(
                    title="Senior Backend Developer", company="Acme",
                    location="Riyadh, Saudi Arabia", source="second",
                    source_job_id="new", url="https://example.test/second/new",
                )
                cutoff = iso_utc(datetime.now(UTC) - timedelta(days=14))
                before = find_cross_source_match(conn, incoming, recent_since=cutoff)
                self.assertIsNotNone(before)

                # Normal schema initialization upgrades both existing and new DBs.
                init_db(conn)
                init_db(conn)
                queries = []
                conn.set_trace_callback(queries.append)
                after = find_cross_source_match(conn, incoming, recent_since=cutoff)
                conn.set_trace_callback(None)
                self.assertEqual(after, before)

                candidate_query = next(query for query in queries if "FROM jobs j" in query)
                plan = [row["detail"] for row in conn.execute("EXPLAIN QUERY PLAN " + candidate_query)]
                self.assertTrue(any("SEARCH j USING INDEX idx_jobs_first_seen_at" in row for row in plan), plan)
                self.assertFalse(any("TEMP B-TREE" in row for row in plan), plan)


if __name__ == "__main__":
    unittest.main()
