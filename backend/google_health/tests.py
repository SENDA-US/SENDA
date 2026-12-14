from django.test import TestCase
from django.test import SimpleTestCase
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from google_health.tasks import _sync_start_for_assignment


class SyncStartForAssignmentTests(SimpleTestCase):
    def setUp(self):
        self.now = datetime(2026, 11, 13, tzinfo=timezone.utc)
        self.assignment = SimpleNamespace(
            id='new-assignment',
            start_date=self.now - timedelta(days=30),
        )

    def test_new_assignment_backfills_from_its_start_date(self):
        cursor = SimpleNamespace(
            assignment_id='previous-assignment',
            last_synced_at=self.now - timedelta(days=1),
        )

        since, assignment_changed = _sync_start_for_assignment(
            cursor, self.assignment, self.now
        )

        self.assertEqual(since, self.assignment.start_date)
        self.assertTrue(assignment_changed)

    def test_same_assignment_continues_from_its_cursor(self):
        last_synced_at = self.now - timedelta(minutes=5)
        cursor = SimpleNamespace(
            assignment_id=self.assignment.id,
            last_synced_at=last_synced_at,
        )

        since, assignment_changed = _sync_start_for_assignment(
            cursor, self.assignment, self.now
        )

        self.assertEqual(since, last_synced_at)
        self.assertFalse(assignment_changed)
