"""Grievance counts: DA Kebele from the Grievance charts API
(services/hierarchy_grievance_count.py). Mocked client — no live Grievance calls."""

from unittest.mock import MagicMock, patch

import frappe
from frappe.tests import IntegrationTestCase

from da_services.integrations.grievance.client import (
	GrievanceServiceError,
	GrievanceServiceUnavailable,
)
from da_services.integrations.sso import SSOLoginResult
from da_services.services import constants as C
from da_services.services import hierarchy_grievance_count
from da_services.services.hierarchy_grievance_count import GrievanceSyncError
from da_services.tests.fixtures import ensure_geo_masters

_SAVED: dict[str, int] | None = None


def _save_counts():
	global _SAVED
	_SAVED = {
		row.name: int(row.grievance_count or 0)
		for row in frappe.get_all(
			"DA Kebele",
			filters={"is_active": 1, "name": ("!=", C.NOT_ASSIGNED_KEBELE)},
			fields=["name", "grievance_count"],
		)
	}


def _restore_counts():
	global _SAVED
	if _SAVED is None:
		return
	for name, count in _SAVED.items():
		if frappe.db.exists("DA Kebele", name):
			frappe.db.set_value("DA Kebele", name, "grievance_count", count, update_modified=False)
	_SAVED = None


class TestFetchKebeleCounts(IntegrationTestCase):
	"""_fetch_kebele_counts calls grvByAdminLevel and returns a code→count dict."""

	def test_chart_response_mapped_to_dict(self):
		mock_client = MagicMock()
		mock_client.get_admin_level_chart.return_value = [
			{
				"level": "kebele",
				"code": "ET04-W01-K03",
				"name": "K03 Name",
				"region_code": "ET04",
				"count": 12,
			},
			{
				"level": "kebele",
				"code": "ET04-W01-K07",
				"name": "K07 Name",
				"region_code": "ET04",
				"count": 5,
			},
		]

		def fake_factory(token):
			return mock_client

		tokens = SSOLoginResult(access_token="tok", csrf_token="csrf", user={})
		with patch.object(hierarchy_grievance_count.utils, "sync_account_login", return_value=tokens):
			result = hierarchy_grievance_count._fetch_kebele_counts(token_client_factory=fake_factory)

		self.assertEqual(result, {"ET04-W01-K03": 12, "ET04-W01-K07": 5})
		mock_client.get_admin_level_chart.assert_called_once_with(level="kebele")

	def test_retries_once_on_401(self):
		call_count = 0

		def side_effect(**kwargs):
			nonlocal call_count
			call_count += 1
			if call_count == 1:
				raise GrievanceServiceError("401 Unauthorized")
			return [{"level": "kebele", "code": "K1", "count": 7}]

		def fake_factory(token):
			c = MagicMock()
			c.get_admin_level_chart.side_effect = side_effect
			return c

		tokens = SSOLoginResult(access_token="tok", csrf_token="csrf", user={})
		with patch.object(
			hierarchy_grievance_count.utils, "sync_account_login", return_value=tokens
		) as login:
			result = hierarchy_grievance_count._fetch_kebele_counts(token_client_factory=fake_factory)

		self.assertEqual(result, {"K1": 7})
		self.assertEqual(login.call_count, 2)

	def test_unavailable_not_retried_as_auth(self):
		mock_client = MagicMock()
		mock_client.get_admin_level_chart.side_effect = GrievanceServiceUnavailable("timeout")

		def fake_factory(token):
			return mock_client

		tokens = SSOLoginResult(access_token="tok", csrf_token="csrf", user={})
		with patch.object(hierarchy_grievance_count.utils, "sync_account_login", return_value=tokens):
			with self.assertRaises(GrievanceServiceUnavailable):
				hierarchy_grievance_count._fetch_kebele_counts(token_client_factory=fake_factory)

	def test_non_kebele_rows_ignored(self):
		mock_client = MagicMock()
		mock_client.get_admin_level_chart.return_value = [
			{"level": "federal", "code": "ET", "name": "Ethiopia", "count": 100},
			{"level": "kebele", "code": "K1", "name": "K1", "count": 3},
		]

		def fake_factory(token):
			return mock_client

		tokens = SSOLoginResult(access_token="tok", csrf_token="csrf", user={})
		with patch.object(hierarchy_grievance_count.utils, "sync_account_login", return_value=tokens):
			result = hierarchy_grievance_count._fetch_kebele_counts(token_client_factory=fake_factory)

		self.assertEqual(result, {"K1": 3})


class TestSyncKebeleGrievanceCounts(IntegrationTestCase):
	"""sync_kebele_grievance_counts writes counts, zeros missing, and tracks unmatched."""

	def setUp(self):
		frappe.set_user("Administrator")
		ensure_geo_masters()
		_save_counts()
		self.addCleanup(_restore_counts)
		self.commit_patcher = patch.object(frappe.db, "commit")
		self.commit_patcher.start()
		self.addCleanup(self.commit_patcher.stop)

	def _kebele_count(self, name):
		return frappe.db.get_value("DA Kebele", name, "grievance_count")

	def test_counts_written_from_chart(self):
		chart = {"ET04-W01-K01": 10, "ET04-W01-K03": 5}
		result = hierarchy_grievance_count.sync_kebele_grievance_counts(chart)

		self.assertEqual(self._kebele_count("ET04-W01-K01"), 10)
		self.assertEqual(self._kebele_count("ET04-W01-K03"), 5)
		self.assertGreaterEqual(result["updated"], 2)

	def test_missing_kebele_gets_zero(self):
		frappe.db.set_value("DA Kebele", "ET04-W01-K01", "grievance_count", 99, update_modified=False)
		chart = {}
		result = hierarchy_grievance_count.sync_kebele_grievance_counts(chart)

		self.assertEqual(self._kebele_count("ET04-W01-K01"), 0)
		self.assertGreaterEqual(result["updated"], 1)

	def test_unmatched_upstream_counted(self):
		chart = {"UNKNOWN-CODE-1": 5, "UNKNOWN-CODE-2": 3}
		result = hierarchy_grievance_count.sync_kebele_grievance_counts(chart)

		self.assertEqual(result["unmatched_upstream"], 2)

	def test_not_assigned_excluded(self):
		# Geo-master sync tests empty DA Kebele; ensure_geo_masters does not recreate
		# the inactive placeholder, so seed it here before reading its count.
		from da_services.setup.install import seed_not_assigned_kebele

		seed_not_assigned_kebele()
		frappe.db.set_value("DA Kebele", C.NOT_ASSIGNED_KEBELE, "grievance_count", 99, update_modified=False)
		chart = {C.NOT_ASSIGNED_KEBELE: 50}
		result = hierarchy_grievance_count.sync_kebele_grievance_counts(chart)

		self.assertEqual(
			frappe.db.get_value("DA Kebele", C.NOT_ASSIGNED_KEBELE, "grievance_count"),
			99,
		)
		self.assertEqual(result["unmatched_upstream"], 1)


class TestSyncScheduled(IntegrationTestCase):
	"""sync_grievance_counts_scheduled logs and re-throws on login failure."""

	def test_login_failure_logged_and_thrown(self):
		with patch.object(
			hierarchy_grievance_count,
			"sync_grievance_counts",
			side_effect=GrievanceSyncError("config missing"),
		):
			with patch.object(frappe, "log_error") as log:
				with self.assertRaises(Exception):
					hierarchy_grievance_count.sync_grievance_counts_scheduled()
			log.assert_called_once()
