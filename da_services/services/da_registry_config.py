"""Desk **DA Registry Config** reader: host / register / tab / buckets and section rows.

No registry section or register UUIDs are hard-coded in Python. Section ids come from
the Config child table (addable from Desk). Missing required keys fail closed.
Domain / register / tab may fall back to DA Services Settings during migration.
Intake / import ids stay on Settings (agent import only). Document/import buckets are
Config fields sent as the ``bucket`` form parameter on ``upload_documents``.
"""

from __future__ import annotations

from dataclasses import dataclass

import frappe
from frappe.utils import cint

from da_services.services.utils import SETTINGS_DOCTYPE, StaffAPIError, base_url_from_domain

CONFIG_DOCTYPE = "DA Registry Config"

# Logical section keys used by the mapper (not registry section_id strings).
SEC_IDENTITY = "identity"
SEC_SERVICE = "service"
SEC_CONTACT = "contact"
SEC_QUALIFICATION = "qualification"
SEC_DEPENDENT = "dependent"

REQUIRED_SECTION_KEYS = frozenset({SEC_IDENTITY, SEC_SERVICE, SEC_CONTACT, SEC_QUALIFICATION, SEC_DEPENDENT})
# List sections must carry a section_register_id on their Config row.
LIST_SECTION_KEYS = frozenset({SEC_QUALIFICATION, SEC_DEPENDENT})


def _required(value: str | None, label: str) -> str:
	value = (value or "").strip()
	if not value:
		raise StaffAPIError(f"{CONFIG_DOCTYPE}: set {label}", kind="config")
	return value


@dataclass(frozen=True)
class SectionRow:
	section_id: str
	section_register_id: str | None = None


@dataclass(frozen=True)
class DARegistryConfigValues:
	base_url: str
	register_id: str
	tab_id: str
	timeout_seconds: int
	document_bucket: str
	import_bucket: str
	intake_form_id: str | None
	import_data_model_id: str | None
	sections: dict[str, SectionRow]
	master_data_url: str | None


def _section_map(config) -> dict[str, SectionRow]:
	rows: dict[str, SectionRow] = {}
	for row in config.get("sections") or []:
		key = (row.get("section_key") or "").strip().lower()
		section_id = (row.get("section_id") or "").strip()
		if not key or not section_id:
			continue
		if key in rows:
			raise StaffAPIError(f"{CONFIG_DOCTYPE}: duplicate section key {key}", kind="config")
		reg = (row.get("section_register_id") or "").strip() or None
		rows[key] = SectionRow(section_id=section_id, section_register_id=reg)
	for key in REQUIRED_SECTION_KEYS:
		if key not in rows:
			raise StaffAPIError(f"{CONFIG_DOCTYPE}: add a Sections row for {key}", kind="config")
	for key in LIST_SECTION_KEYS:
		if not rows[key].section_register_id:
			raise StaffAPIError(
				f"{CONFIG_DOCTYPE}: set Section Register ID on the {key} row",
				kind="config",
			)
	return rows


def get_config() -> DARegistryConfigValues:
	"""Load DA Registry Config (fail closed). Domain may fall back to DA Services Settings."""
	config = frappe.get_cached_doc(CONFIG_DOCTYPE)
	settings = frappe.get_cached_doc(SETTINGS_DOCTYPE)

	# Config first; Settings is migration fallback for domain / register / tab only.
	domain = _required(
		(config.get("domain") or "").strip() or (settings.get("da_registry_domain") or "").strip(),
		"Domain",
	)
	base_url = base_url_from_domain(domain, "Domain")

	register_id = _required(
		(config.get("form_register_id") or "").strip()
		or (settings.get("da_registry_form_register_id") or "").strip(),
		"Form Register ID",
	)
	tab_id = _required(
		(config.get("tab_id") or "").strip() or (settings.get("da_registry_tab_id") or "").strip(),
		"Tab ID",
	)
	document_bucket = _required(config.get("document_bucket"), "Document Bucket")
	import_bucket = _required(config.get("import_bucket"), "Import Bucket")

	timeout = cint(config.get("timeout_seconds")) or cint(settings.get("da_registry_timeout_seconds")) or 10

	intake = (settings.get("da_registry_intake_form_id") or "").strip()
	import_model = (settings.get("da_registry_import_data_model_id") or "").strip()

	sections = _section_map(config)

	master_domain = (settings.get("master_data_domain") or "").strip()
	master_data_url = None
	if master_domain:
		master_data_url = base_url_from_domain(master_domain, "Master Data Domain")

	return DARegistryConfigValues(
		base_url=base_url,
		register_id=register_id,
		tab_id=tab_id,
		timeout_seconds=timeout,
		document_bucket=document_bucket,
		import_bucket=import_bucket,
		intake_form_id=intake or None,
		import_data_model_id=import_model or None,
		sections=sections,
		master_data_url=master_data_url,
	)


def section_row(logical: str, config: DARegistryConfigValues | None = None) -> SectionRow:
	"""Config section row for a logical key."""
	cfg = config or get_config()
	key = (logical or "").strip().lower()
	row = cfg.sections.get(key)
	if not row:
		raise StaffAPIError(f"{CONFIG_DOCTYPE}: unknown or unset section key {key}", kind="config")
	return row


def section_id(logical: str, config: DARegistryConfigValues | None = None) -> str:
	"""Registry section_id for a logical key (identity, service, contact, …)."""
	return section_row(logical, config).section_id


def section_register_id(logical: str, config: DARegistryConfigValues | None = None) -> str:
	"""section_register_id for a list-section logical key."""
	row = section_row(logical, config)
	if not row.section_register_id:
		raise StaffAPIError(
			f"{CONFIG_DOCTYPE}: set Section Register ID on the {logical} row",
			kind="config",
		)
	return row.section_register_id


DEFAULT_SECTION_SEED = (
	(SEC_IDENTITY, "da_identity_section_01", None),
	(SEC_SERVICE, "da_service_section_02", None),
	(SEC_CONTACT, "da_contact_section_04", None),
	(SEC_QUALIFICATION, "da_qualification_section_05", "6f1c2d8e-4a7b-4c3e-9d2f-8b5a1e7c3fa0"),
	(SEC_DEPENDENT, "da_dependent_section_06", "6f1c2d8e-4a7b-4c3e-9d2f-8b5a1e7c3fb0"),
)
