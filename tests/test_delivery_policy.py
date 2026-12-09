"""Delivery-policy characterization through the queue and persistence adapters."""

from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
import tempfile
import unittest

import main
from db import (
    connect,
    ensure_topic_deliveries,
    get_topic_delivery_states,
    record_delivery_result,
    retry_timestamp,
    upsert_job,
)
from models import Job


class DeliveryReadinessTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 9, 12, tzinfo=UTC)

    def test_new_and_queued_topics_are_ready(self):
        for state in (None, {}, {"status": ""}, {"status": None}, {"status": "queued", "next_attempt_at": "2099-01-01T00:00:00Z"}):
            with self.subTest(state=state):
                self.assertTrue(main._topic_ready(state, self.now))

    def test_retry_wait_uses_inclusive_deadline_and_normalizes_timezones(self):
        cases = [
            (None, True), ("", True),
            ("2026-12-09T11:59:59Z", True),
            ("2026-12-09T12:00:00Z", True),
            ("2026-12-09T15:00:00+03:00", True),
            ("2026-12-09T12:00:00", True),
            ("2026-12-09T12:00:00.000001Z", False),
            ("2026-12-09T15:00:01+03:00", False),
        ]
        for timestamp, expected in cases:
            with self.subTest(timestamp=timestamp):
                self.assertEqual(main._topic_ready({"status": "retry_wait", "next_attempt_at": timestamp}, self.now), expected)
        with self.assertRaises(ValueError):
            main._topic_ready({"status": "retry_wait", "next_attempt_at": "invalid"}, self.now)

    def test_in_flight_and_terminal_topics_never_become_ready_by_age(self):
        for status in ("sending", "sent", "expired", "unknown", "config_error", "failed_permanent", "unexpected"):
            with self.subTest(status=status):
                self.assertFalse(main._topic_ready({"status": status, "next_attempt_at": "2000-01-01T00:00:00Z"}, self.now))

    def test_aggregate_status_matrix_preserves_retry_and_uncertain_outcome_priority(self):
        statuses = ("sent", "expired", "unknown", "config_error", "failed_permanent", "queued", "retry_wait", "sending")
        expected = (
            ("sent", "partial_failed", "partial_failed", "partial_failed", "partial_failed", "partial", "partial", "partial"),
            ("partial_failed", "expired", "unknown", "failed", "failed", "retry", "retry", "retry"),
            ("partial_failed", "unknown", "unknown", "unknown", "unknown", "retry", "retry", "retry"),
            ("partial_failed", "failed", "unknown", "failed", "failed", "retry", "retry", "retry"),
            ("partial_failed", "failed", "unknown", "failed", "failed", "retry", "retry", "retry"),
            ("partial", "retry", "retry", "retry", "retry", "retry", "retry", "retry"),
            ("partial", "retry", "retry", "retry", "retry", "retry", "retry", "retry"),
            ("partial", "retry", "retry", "retry", "retry", "retry", "retry", "retry"),
        )
        for left, left_status in enumerate(statuses):
            for right, right_status in enumerate(statuses):
                with self.subTest(left=left_status, right=right_status):
                    states = {"one": {"status": left_status}, "two": {"status": right_status}, "retired": {"status": "queued"}}
                    self.assertEqual(main._aggregate_delivery_status(["one", "two"], states), expected[left][right])
        self.assertEqual(main._aggregate_delivery_status([], {"retired": {"status": "sent"}}), "skipped")
        self.assertEqual(main._aggregate_delivery_status(["missing"], {}), "retry")
        self.assertEqual(main._aggregate_delivery_status(["empty"], {"empty": {"status": ""}}), "retry")


class DeliveryPersistencePolicyTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="delivery-policy-tests-")
        self.addCleanup(directory.cleanup)
        self.conn = self.enterContext(connect(Path(directory.name) / "jobs.db"))
        self.job_id, _ = upsert_job(self.conn, Job("Backend Developer", "Fixture", "Riyadh", "https://example.test/job", "linkedin"))
        self.now = datetime(2026, 12, 9, 12, 0, 0, 900000, tzinfo=UTC)
        self.deadline = "2026-12-09T13:00:00Z"

    def test_outcomes_keep_state_attempt_history_and_deadline_in_sync(self):
        cases = [
            ("sent", "SENT", "sent", "2026-12-09T12:00:00Z", None),
            ("RATE_LIMITED", "RATE_LIMITED", "retry_wait", None, "2026-12-09T12:00:18Z"),
            ("RETRYABLE", "RETRYABLE", "retry_wait", None, "2026-12-09T12:01:01Z"),
            ("UNKNOWN", "UNKNOWN", "unknown", None, None),
            ("CONFIG_ERROR", "CONFIG_ERROR", "config_error", None, None),
            ("EXPIRED", "EXPIRED", "expired", None, None),
            ("PERMANENT", "PERMANENT", "failed_permanent", None, None),
            ("unexpected", "UNEXPECTED", "failed_permanent", None, None),
            ("", "RETRYABLE", "retry_wait", None, "2026-12-09T12:01:01Z"),
        ]
        for index, (outcome, normalized, status, sent_at, next_attempt_at) in enumerate(cases):
            topic = f"fixture-{index}"
            with self.subTest(outcome=outcome):
                ensure_topic_deliveries(self.conn, self.job_id, [topic], self.deadline)
                record_delivery_result(
                    self.conn, self.job_id, topic, outcome=outcome, error="fixture error",
                    http_status=429, tg_error_code=429, retry_after_s=17,
                    telegram_message_id=123, fallback_used=True, reference_time=self.now,
                )
                state = get_topic_delivery_states(self.conn, self.job_id)[topic]
                for field, value in {
                    "status": status, "sent_at": sent_at, "next_attempt_at": next_attempt_at,
                    "last_error_class": normalized, "attempt_count": 1, "deadline_at": self.deadline,
                    "error": "fixture error", "http_status": 429, "tg_error_code": 429,
                    "retry_after_s": 17, "telegram_message_id": 123,
                }.items():
                    self.assertEqual(state[field], value, field)
                attempt = self.conn.execute("SELECT * FROM delivery_attempts WHERE job_id=? AND topic_key=?", (self.job_id, topic)).fetchone()
                self.assertEqual(attempt["attempt_no"], 1)
                self.assertEqual(attempt["attempted_at"], "2026-12-09T12:00:00Z")
                self.assertEqual(attempt["outcome"], normalized)
                self.assertEqual(attempt["fallback_used"], 1)

    def test_rate_limit_defaults_minimum_and_rounding_are_preserved(self):
        for index, (delay, timestamp) in enumerate((
            (None, "2026-12-09T12:01:01Z"),
            (0, "2026-12-09T12:01:01Z"),
            (-10, "2026-12-09T12:00:02Z"),
            (7, "2026-12-09T12:00:08Z"),
        )):
            with self.subTest(delay=delay):
                topic = f"rate-{index}"
                record_delivery_result(self.conn, self.job_id, topic, outcome="RATE_LIMITED", retry_after_s=delay, reference_time=self.now)
                state = get_topic_delivery_states(self.conn, self.job_id)[topic]
                self.assertEqual(state["next_attempt_at"], timestamp)
                self.assertIsNone(state["deadline_at"])

    def test_later_failures_preserve_acknowledged_message_and_attempt_sequence(self):
        ensure_topic_deliveries(self.conn, self.job_id, ["backend"], self.deadline)
        record_delivery_result(self.conn, self.job_id, "backend", outcome="SENT", telegram_message_id=45, reference_time=self.now)
        record_delivery_result(self.conn, self.job_id, "backend", outcome="RETRYABLE", reference_time=self.now + timedelta(seconds=10))
        record_delivery_result(self.conn, self.job_id, "backend", outcome="UNKNOWN", reference_time=self.now + timedelta(seconds=20))
        state = get_topic_delivery_states(self.conn, self.job_id)["backend"]
        self.assertEqual(state["status"], "unknown")
        self.assertEqual(state["sent_at"], "2026-12-09T12:00:00Z")
        self.assertEqual(state["telegram_message_id"], 45)
        self.assertEqual(state["attempt_count"], 3)
        self.assertEqual(state["deadline_at"], self.deadline)
        self.assertIsNone(state["next_attempt_at"])
        attempts = self.conn.execute("SELECT attempt_no, outcome FROM delivery_attempts ORDER BY attempt_no").fetchall()
        self.assertEqual([tuple(row) for row in attempts], [(1, "SENT"), (2, "RETRYABLE"), (3, "UNKNOWN")])

    def test_retry_timestamp_preserves_precision_and_utc_conversion(self):
        cases = (
            (datetime(2026, 12, 9, 12), 60, "2026-12-09T12:01:00Z"),
            (datetime(2026, 12, 9, 15, tzinfo=timezone(timedelta(hours=3))), 60, "2026-12-09T12:01:00Z"),
            (self.now, 60, "2026-12-09T12:01:01Z"),
            (datetime(2026, 12, 9, 23, 59, 59, 999999, tzinfo=UTC), 1, "2026-12-10T00:00:01Z"),
        )
        for now, delay, expected in cases:
            with self.subTest(now=now, delay=delay):
                self.assertEqual(retry_timestamp(now, delay), expected)


if __name__ == "__main__":
    unittest.main()
