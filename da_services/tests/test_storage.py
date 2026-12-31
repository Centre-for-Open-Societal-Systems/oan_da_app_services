# Copyright (c) 2026, COSS - Centre for Open Societal Systems and contributors
# For license information, please see license.txt

from io import BytesIO
from types import SimpleNamespace
from unittest.mock import patch

from frappe.tests import IntegrationTestCase

from da_services.services import storage


class _FakeS3Client:
	def __init__(self):
		self.objects = {}

	def put_object(self, Bucket, Key, Body, ContentType):
		self.objects[(Bucket, Key)] = (Body, ContentType)

	def get_object(self, Bucket, Key):
		body, _ = self.objects[(Bucket, Key)]
		return {"Body": BytesIO(body)}

	def delete_object(self, Bucket, Key):
		self.objects.pop((Bucket, Key), None)

	def generate_presigned_url(self, ClientMethod, Params=None, ExpiresIn=300):
		params = Params or {}
		return f"https://garage.test/{params.get('Bucket')}/{params.get('Key')}?exp={ExpiresIn}"


class TestStorage(IntegrationTestCase):
	def test_parse_s3_uri(self):
		bucket, key = storage.parse_s3_uri("s3://da-docs/prefix/VISIT-1/file.png")
		self.assertEqual(bucket, "da-docs")
		self.assertEqual(key, "prefix/VISIT-1/file.png")

		with self.assertRaises(ValueError):
			storage.parse_s3_uri("/private/files/file.png")

	def test_s3_roundtrip_store_read_delete(self):
		fake_client = _FakeS3Client()
		fake_settings = SimpleNamespace(
			use_external_storage=1,
			s3_bucket="da-docs",
			s3_key_prefix="da-services",
			s3_endpoint="http://garage:3900",
			s3_region="us-east-1",
			s3_access_key="key",
			get_password=lambda *_a, **_k: "secret",
		)

		with (
			patch.object(storage, "_get_settings", return_value=fake_settings),
			patch.object(storage, "_s3_client", return_value=fake_client),
		):
			stored = storage.store_bytes("DA-VIS-1", "plot.png", b"PNGdata", "image/png")
			self.assertIsNone(stored.file)
			self.assertTrue(stored.file_url.startswith("s3://da-docs/da-services/DA-VIS-1/"))
			self.assertEqual(storage.read_bytes(stored.file_url), b"PNGdata")

			storage.delete_object(file_url=stored.file_url)
			self.assertIsNone(storage.read_bytes(stored.file_url))

	def test_store_fails_closed_when_external_disabled(self):
		disabled = SimpleNamespace(
			use_external_storage=0,
			s3_bucket="da-docs",
			s3_endpoint="http://garage:3900",
			s3_region="us-east-1",
			s3_access_key="key",
			get_password=lambda *_a, **_k: "secret",
		)
		with patch.object(storage, "_get_settings", return_value=disabled):
			with self.assertRaises(Exception):
				storage.store_bytes("DA-VIS-1", "plot.png", b"PNGdata", "image/png")

	def test_read_bytes_ignores_private_file_paths(self):
		self.assertIsNone(storage.read_bytes("/private/files/legacy.png"))

	def test_presigned_url_for_s3_pointer(self):
		fake_client = _FakeS3Client()
		fake_settings = SimpleNamespace(
			use_external_storage=1,
			s3_bucket="da-docs",
			s3_key_prefix="da-services",
			s3_endpoint="http://garage:3900",
			s3_region="us-east-1",
			s3_access_key="key",
			get_password=lambda *_a, **_k: "secret",
		)
		with (
			patch.object(storage, "_get_settings", return_value=fake_settings),
			patch.object(storage, "_s3_client", return_value=fake_client),
		):
			url = storage.presigned_url("s3://da-docs/da-services/B1/file.png", expires_in=60)
		self.assertEqual(url, "https://garage.test/da-docs/da-services/B1/file.png?exp=60")
		self.assertIsNone(storage.presigned_url("/private/files/x.png"))
