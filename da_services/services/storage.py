# Copyright (c) 2026, COSS - Centre for Open Societal Systems and contributors
# For license information, please see license.txt

"""Garage (S3) object storage for DA-owned blobs. No Frappe File fallback."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import PurePosixPath
from uuid import uuid4

import boto3
import frappe
from botocore.config import Config as BotocoreConfig
from frappe import _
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
	"""Persist bytes to Garage / S3 (DA Storage Settings)."""
	return _store_in_s3(_require_settings(), owner_key, file_name, content, mime_type)


def link_stored_file(
	file_name: str | None,
	*,
	attached_to_doctype: str,
	attached_to_name: str,
) -> None:
	"""No-op for Garage objects (no Frappe File row)."""
	return


def read_bytes(file_or_url: str | None) -> bytes | None:
	"""Read raw bytes from an `s3://` URI via Garage credentials."""
	if not file_or_url:
		return None
	if not is_s3_uri(file_or_url):
		return None
	return _read_from_s3(file_or_url)


def frappe_file_name_for(file_or_url: str | None) -> str | None:
	"""Legacy File row name for a `/private/files/...` pointer. Always None for `s3://`."""
	if not file_or_url or is_s3_uri(file_or_url):
		return None
	return frappe.db.get_value("File", {"file_url": file_or_url}, "name")


def delete_object(file_name: str | None = None, file_url: str | None = None) -> None:
	"""Delete a Garage object, or a legacy Frappe File when `file_name` is given."""
	if is_s3_uri(file_url):
		_delete_from_s3(file_url)
		return
	if file_name and frappe.db.exists("File", file_name):
		frappe.delete_doc("File", file_name, ignore_permissions=True, force=True)


def presigned_url(file_or_url: str | None, *, expires_in: int = 300) -> str | None:
	"""Short-lived GET URL for an `s3://` Garage pointer. None when missing or not S3."""
	if not file_or_url or not is_s3_uri(file_or_url):
		return None
	try:
		settings = _require_settings()
		bucket, key = parse_s3_uri(file_or_url)
		return _s3_client(settings).generate_presigned_url(
			"get_object",
			Params={"Bucket": bucket, "Key": key},
			ExpiresIn=max(1, int(expires_in)),
		)
	except frappe.ValidationError:
		raise
	except Exception:
		frappe.log_error(title="da_services: S3 presign failed")
		return None


def _require_settings():
	"""DA Storage Settings with external S3 enabled and required fields filled."""
	settings = _get_settings()
	if not settings:
		frappe.throw(
			_("{0} is missing.").format(STORAGE_SETTINGS_DOCTYPE),
			frappe.ValidationError,
		)
	if not cint(settings.use_external_storage):
		frappe.throw(
			_("Enable Use External S3 Storage on {0}.").format(STORAGE_SETTINGS_DOCTYPE),
			frappe.ValidationError,
		)
	required = {
		"s3_endpoint": _("Endpoint URL"),
		"s3_bucket": _("Bucket"),
		"s3_region": _("Region"),
		"s3_access_key": _("Access Key ID"),
	}
	missing = [
		label for field, label in required.items() if not (getattr(settings, field, None) or "").strip()
	]
	secret = settings.get_password("s3_secret_key", raise_exception=False)
	if not secret:
		missing.append(_("Secret Access Key"))
	if missing:
		frappe.throw(
			_("{0}: set {1}.").format(STORAGE_SETTINGS_DOCTYPE, ", ".join(str(m) for m in missing)),
			frappe.ValidationError,
		)
	return settings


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
	try:
		settings = _require_settings()
		bucket, key = parse_s3_uri(uri)
		response = _s3_client(settings).get_object(Bucket=bucket, Key=key)
		return response["Body"].read()
	except frappe.ValidationError:
		raise
	except Exception:
		frappe.log_error(title="da_services: S3 storage read failed")
		return None


def _delete_from_s3(uri: str) -> None:
	try:
		settings = _require_settings()
		bucket, key = parse_s3_uri(uri)
		_s3_client(settings).delete_object(Bucket=bucket, Key=key)
	except Exception:
		# A storage outage must not block deleting the owning document.
		frappe.log_error(title="da_services: S3 storage delete failed")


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
