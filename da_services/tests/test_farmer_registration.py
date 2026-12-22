"""Farmer Registry mock client: register_farmer / get_ingest_status."""

from frappe.tests import IntegrationTestCase

from da_services.integrations.farmer_registry.mock import MockFarmerRegistryClient


class TestMockRegister(IntegrationTestCase):
	def setUp(self):
		self.client = MockFarmerRegistryClient()

	def test_register_rejects_bad_payload(self):
		from da_services.integrations.farmer_registry.client import FarmerRegistryError

		with self.assertRaises(FarmerRegistryError):
			self.client.register_farmer({"header": {}})

	def test_ingest_status(self):
		rows = self.client.get_ingest_status("mock-corr-x")
		self.assertEqual(rows[0]["ingestion_status"], "PROCESSED")
