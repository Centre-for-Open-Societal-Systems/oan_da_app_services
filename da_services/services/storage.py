# Copyright (c) 2026, COSS - Centre for Open Societal Systems and contributors
# For license information, please see license.txt

"""Object storage for DA-owned blobs: Frappe File or S3-compatible external storage (Garage)."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import PurePosixPath
from uuid import uuid4

import boto3
import frappe
from botocore.config import Config as BotocoreConfig
from frappe.utils import cint

from da_services.services.utils import STORAGE_SETTINGS_DOCTYPE

S3_URI_PREFIX = "s3://"


@dataclass(frozen=True, slots=True)
class StoredObject:
	"""Reference to a persisted blob."""

	file: str | None
	file_url: str
	file_name: str


def is_s3_uri(value: str | None) -> bool:
	"""Return True when `value` points to an S3 object URI."""
	return bool(value and value.startswith(S3_URI_PREFIX))


def parse_s3_uri(uri: str) -> tuple[str, str]:
	"""Split an `s3://<bucket>/<key>` URI into `(bucket, key)`."""
	if not is_s3_uri(uri):
		raise ValueError(f"Not an S3 URI: {uri}")
	rest = uri[len(S3_URI_PREFIX) :]
	bucket, _, key = rest.partition("/")
	if not bucket or not key:
		raise ValueError(f"Malformed S3 URI: {uri}")
	return bucket, key


def store_bytes(owner_key: str, file_name: str, content: bytes, mime_type: str) -> StoredObject:
	"""Persist bytes to the configured backend (external S3 or Frappe File)."""
	settings = _get_settings()
	if settings and cint(settings.use_external_storage):
		return _store_in_s3(settings, owner_key, file_name, content, mime_type)

	stored = frappe.get_doc(
		{
			"doctype": "File",
			"file_name": file_name,
			"content": content,
			"is_private": 1,
		}
	).insert(ignore_permissions=True)
	return StoredObject(file=stored.name, file_url=stored.file_url, file_name=stored.file_name)


def link_stored_file(
	file_name: str | None,
	*,
	attached_to_doctype: str,
	attached_to_name: str,
) -> None:
	"""Attach a Frappe File record to its owner document; no-op for S3."""
	if not file_name:
		return
	frappe.db.set_value(
		"File",
		file_name,
		{"attached_to_doctype": attached_to_doctype, "attached_to_name": attached_to_name},
		update_modified=False,
	)


def read_bytes(file_or_url: str | None) -> bytes | None:
	"""Read raw bytes from S3 (`s3://`) or Frappe File."""
	if not file_or_url:
		return None
	if is_s3_uri(file_or_url):
		return _read_from_s3(file_or_url)
	return _read_from_frappe_file(file_or_url)


def delete_object(file_name: str | None = None, file_url: str | None = None) -> None:
	"""Delete an object's underlying blob from Frappe File or S3."""
	if file_name and frappe.db.exists("File", file_name):
		frappe.delete_doc("File", file_name, force=True, ignore_permissions=True)
	if is_s3_uri(file_url):
		_delete_from_s3(file_url)
	elif file_url and not file_name:
		name = frappe_file_name_for(file_url)
		if name and frappe.db.exists("File", name):
			frappe.delete_doc("File", name, force=True, ignore_permissions=True)


def frappe_file_name_for(value: str | None) -> str | None:
	if not value or is_s3_uri(value):
		return None
	if value.startswith("/"):
		return frappe.db.get_value("File", {"file_url": value}, "name")
	return value if frappe.db.exists("File", value) else None


def _store_in_s3(settings, owner_key: str, file_name: str, content: bytes, mime_type: str) -> StoredObject:
	bucket = (settings.s3_bucket or "").strip()
	key = _build_object_key(settings.s3_key_prefix, owner_key, file_name)
	client = _s3_client(settings)
	client.put_object(
		Bucket=bucket,
		Key=key,
		Body=content,
		ContentType=mime_type or "application/octet-stream",
	)
	return StoredObject(file=None, file_url=f"{S3_URI_PREFIX}{bucket}/{key}", file_name=file_name)


def _read_from_s3(uri: str) -> bytes | None:
	settings = _get_settings()
	if not settings:
		return None
	try:
		bucket, key = parse_s3_uri(uri)
		response = _s3_client(settings).get_object(Bucket=bucket, Key=key)
		return response["Body"].read()
	except Exception:
		frappe.log_error(title="da_services: S3 storage read failed")
		return None


def _delete_from_s3(uri: str) -> None:
	settings = _get_settings()
	if not settings:
		return
	try:
		bucket, key = parse_s3_uri(uri)
		_s3_client(settings).delete_object(Bucket=bucket, Key=key)
	except Exception:
		# A storage outage must not block deleting the owning document.
		frappe.log_error(title="da_services: S3 storage delete failed")


def _read_from_frappe_file(file_or_url: str) -> bytes | None:
	name = frappe_file_name_for(file_or_url)
	if not name:
		return None
	try:
		file_doc = frappe.get_doc("File", name)
	except Exception:
		return None

	try:
		content = file_doc.get_content(encodings=[])
	except Exception:
		return None
	return content.encode("utf-8") if isinstance(content, str) else content


def _build_object_key(prefix: str | None, owner_key: str, file_name: str) -> str:
	safe_name = PurePosixPath(file_name.replace("\\", "/")).name or "attachment"
	parts = [
		p.strip("/")
		for p in (prefix or "", owner_key, f"{uuid4().hex}-{safe_name}")
		if p and str(p).strip("/")
	]
	return "/".join(parts)


def _s3_client(settings):
	secret = settings.get_password("s3_secret_key", raise_exception=False)
	return boto3.client(
		"s3",
		endpoint_url=(settings.s3_endpoint or "").strip(),
		region_name=(settings.s3_region or "us-east-1").strip(),
		aws_access_key_id=(settings.s3_access_key or "").strip(),
		aws_secret_access_key=secret,
		config=BotocoreConfig(signature_version="s3v4", s3={"addressing_style": "path"}),
	)


def _get_settings():
	try:
		return frappe.get_cached_doc(STORAGE_SETTINGS_DOCTYPE)
	except frappe.DoesNotExistError:
		return None
