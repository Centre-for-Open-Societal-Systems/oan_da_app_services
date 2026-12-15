"""Common GET /documents/<id>?registry= and Config section-table resolver."""

import frappe
from frappe.tests import IntegrationTestCase

from da_services.services import da_registry_config as cfg
from da_services.services import registry_documents as svc
from da_services.services.da_registry_config import DARegistryConfigValues, SectionRow
from da_services.services.utils import StaffAPIError
from da_services.tests.da_registry_mock import MockDARegistryClient
from da_services.tests.fixtures import da_registry_settings, staff_request


class TestRegistryDocuments(IntegrationTestCase):
	def setUp(self):
		frappe.set_user("Administrator")
		MockDARegistryClient.reset()
		staff_request(self)

	def test_da_registry_returns_document_id_and_url(self):
		out = svc.document_link(document_id="doc-abc", registry="da")
		self.assertEqual(out["document_id"], "doc-abc")
		self.assertIn("doc-abc", out["url"])
		self.assertEqual(out["registry"], "da")

	def test_unknown_registry_is_rejected(self):
		with self.assertRaises(frappe.ValidationError) as ctx:
			svc.document_link(document_id="doc-abc", registry="farmer")
		self.assertIn("Unsupported registry", str(ctx.exception))

	def test_empty_document_id_is_rejected(self):
		with self.assertRaises(frappe.ValidationError):
			svc.document_link(document_id="  ", registry="da")

	def test_missing_registry_is_rejected(self):
		with self.assertRaises(frappe.ValidationError) as ctx:
			svc.document_link(document_id="doc-abc", registry="")
		self.assertIn("registry is required", str(ctx.exception))


class TestDARegistryConfigSections(IntegrationTestCase):
	def setUp(self):
		frappe.set_user("Administrator")

	def test_required_section_keys_resolve_from_child_table(self):
		with da_registry_settings("https://staff-da.example", "6f1c2d8e-4a7b-4c3e-9d2f-8b5a1e7c3f90"):
			values = cfg.get_config()
			self.assertEqual(cfg.section_id(cfg.SEC_SERVICE, values), "da_service_section_02")
			self.assertTrue(cfg.section_register_id(cfg.SEC_QUALIFICATION, values))
			self.assertTrue(cfg.section_register_id(cfg.SEC_DEPENDENT, values))

	def test_missing_section_key_fails_closed(self):
		empty = DARegistryConfigValues(
			base_url="https://x.example",
			register_id="r",
			tab_id="t",
			timeout_seconds=10,
			document_bucket="documents",
			import_bucket="import-files",
			intake_form_id=None,
			import_data_model_id=None,
			sections={cfg.SEC_IDENTITY: SectionRow("da_identity_section_01")},
			master_data_url=None,
		)
		with self.assertRaises(StaffAPIError) as ctx:
			cfg.section_id(cfg.SEC_SERVICE, empty)
		self.assertIn("service", str(ctx.exception))
