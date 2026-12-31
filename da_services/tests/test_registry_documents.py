"""Common GET /documents/<id>?registry= and Config section-table resolver."""

from io import BytesIO
from types import SimpleNamespace
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from da_services.services import da_registry_config as cfg
from da_services.services import registry_documents as svc
from da_services.services import storage
from da_services.services.da_registry_config import DARegistryConfigValues, SectionRow
from da_services.services.utils import StaffAPIError
from da_services.tests.da_registry_mock import MockDARegistryClient
from da_services.tests.fixtures import da_registry_settings, staff_request


class _FakeS3Client:
	def __init__(self):
		self.objects = {}

	def put_object(self, Bucket, Key, Body, ContentType):
		self.objects[(Bucket, Key)] = (Body, ContentType)

	def get_object(self, Bucket, Key):
		body, _ = self.objects[(Bucket, Key)]
		return {"Body": BytesIO(body)}

	def generate_presigned_url(self, ClientMethod, Params=None, ExpiresIn=300):
		params = Params or {}
		return f"https://garage.test/{params.get('Bucket')}/{params.get('Key')}?exp={ExpiresIn}"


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

	def test_da_services_registry_presigns_broadcast_attachment(self):
		# Farmers skips DA-area before_insert; patch enqueue so after_insert is a no-op.
		doc = frappe.get_doc(
			{
				"doctype": "DA Broadcast",
				"title": "doc link",
				"recipient_group": "Farmers",
				"in_app": 1,
			}
		)
		doc.append(
			"evidence",
			{
				"file": "s3://da-docs/da-services/B1/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa-plot.png",
				"file_name": "plot.png",
				"content_hash": "abc",
			},
		)
		doc.flags.ignore_permissions = True
		with patch(
			"da_services.da_services.doctype.da_broadcast.da_broadcast.broadcast_delivery.enqueue_job"
		):
			doc.insert()
		child_name = doc.evidence[0].name
		try:
			fake = _FakeS3Client()
			settings = SimpleNamespace(
				use_external_storage=1,
				s3_bucket="da-docs",
				s3_key_prefix="da-services",
				s3_endpoint="http://garage:3900",
				s3_region="us-east-1",
				s3_access_key="key",
				get_password=lambda *_a, **_k: "secret",
			)
			with (
				patch.object(storage, "_get_settings", return_value=settings),
				patch.object(storage, "_s3_client", return_value=fake),
			):
				out = svc.document_link(document_id=child_name, registry="da-services")
			self.assertEqual(out["document_id"], child_name)
			self.assertEqual(out["registry"], "da-services")
			self.assertIn("garage.test/da-docs/", out["url"])
		finally:
			frappe.db.delete("DA Broadcast Attachment", {"parent": doc.name})
			frappe.db.delete("DA Broadcast", {"name": doc.name})

	def test_da_services_missing_document_raises(self):
		with self.assertRaises(frappe.DoesNotExistError):
			svc.document_link(document_id="no-such-attachment", registry="da-services")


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
