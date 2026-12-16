"""List and file helpers for DA profile change requests.

FE owns submit payloads (``section`` + ``action`` + ``changes[{property,old,new}]``) in
``services/profile.py``. This module covers:

- Form limits and upload checks for certificates / photos (``POST /profile/uploads``).
- Rebuilding a request's change map from child rows (``diff_from_doc``).
- Local ``DA Certificate`` rows and legacy staged-file reads.
- Deferred registry section payloads (``registry_change`` / ``already_applied``) for when
  sync after Approved is wired; not called from the live approve path today.

Sections: Education records, Certificates, Family members, Photo.
"""

from __future__ import annotations

import io
import json
import re
from datetime import date

import frappe
from frappe import _
from pypdf import PdfReader

from da_services.integrations.da_registry.mapper import (
	dependent_register_id,
	dependent_section_id,
	identity_section_id,
	qualification_register_id,
	qualification_section_id,
)
from da_services.integrations.da_registry.schemas import DA_PLACEHOLDER, DAReference, SectionChange
from da_services.services import profile_fields as pf
from da_services.services import storage

SECTION_RECORDS = "Education records"
SECTION_CERTIFICATES = "Certificates"
SECTION_FAMILY = "Family members"
SECTION_PHOTO = "Photo"
SECTIONS = (SECTION_RECORDS, SECTION_CERTIFICATES, SECTION_FAMILY, SECTION_PHOTO)
FILE_SECTIONS = (SECTION_CERTIFICATES, SECTION_PHOTO)
MAX_CERTIFICATES = 3  # per Education & Professional record, as the registry allows
# The registry attaches a certificate or a photo of up to 2 MB (its portal refuses a larger
# photo; 18 Nov 2026). Its upload endpoint takes larger files, so the size is checked here,
# before any upload.
MAX_CERTIFICATE_BYTES = 2 * 1024 * 1024
MAX_PHOTO_BYTES = 2 * 1024 * 1024
MAX_FILE_BYTES = max(MAX_CERTIFICATE_BYTES, MAX_PHOTO_BYTES)  # the most an upload request is read
PASSOUT_FIRST_YEAR = 1950
CERTIFICATE_TYPES = {
	".pdf": "application/pdf",
	".jpg": "image/jpeg",
	".jpeg": "image/jpeg",
	".png": "image/png",
	".webp": "image/webp",
}
PHOTO_TYPES = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".webp": "image/webp"}
CERTIFICATE = "DA Certificate"


def form_options() -> dict:
	"""The limits a screen needs to draw the list and file forms without repeating the rules.

	Fixed values only: nothing is read from the registry or Master Data. The options of
	the coded values (education level: DA_EDUCATION_LEVEL, relationship: DA_RELATIONSHIP)
	are read by the screen from Master Data."""
	return {
		"passout_year": {"min": PASSOUT_FIRST_YEAR, "max": pf.ethiopian_year(date.today())},
		"certificate": {
			"extensions": sorted(CERTIFICATE_TYPES),
			"max_bytes": MAX_CERTIFICATE_BYTES,
			"max_per_record": MAX_CERTIFICATES,
		},
		"photo": {"extensions": sorted(PHOTO_TYPES), "max_bytes": MAX_PHOTO_BYTES},
	}


# -- files -----------------------------------------------------------------------------


def _sniff(content: bytes) -> str | None:
	"""The type a file really is, from its first bytes (an extension can lie)."""
	if content.startswith(b"%PDF-"):
		return "application/pdf"
	if content.startswith(b"\x89PNG\r\n\x1a\n"):
		return "image/png"
	if content.startswith(b"\xff\xd8\xff"):
		return "image/jpeg"
	if content[:4] == b"RIFF" and content[8:12] == b"WEBP":
		return "image/webp"
	return None


def check_file(filename: str | None, content: bytes | None, *, photo: bool) -> tuple[str, str]:
	"""(file name, content type) of an acceptable certificate or photo, or a 400."""
	allowed = PHOTO_TYPES if photo else CERTIFICATE_TYPES
	label = _("photo") if photo else _("certificate")
	name = re.sub(r"[\\/\x00-\x1f]", "_", (filename or "").strip())[-120:]
	if not name or not content:
		pf._fail(_("Choose a {0} file.").format(label), "file")
	extension = name[name.rfind(".") :].lower() if "." in name else ""
	if extension not in allowed:
		kinds = ", ".join(sorted({e.lstrip(".").upper() for e in allowed}))
		pf._fail(_("A {0} must be a {1} file.").format(label, kinds), "file")
	limit = MAX_PHOTO_BYTES if photo else MAX_CERTIFICATE_BYTES
	if len(content) > limit:
		pf._fail(
			_(
				"{0} is larger than {1} MB. Choose a smaller file, or scan it again at a lower resolution."
			).format(name, limit // (1024 * 1024)),
			"file",
		)
	if _sniff(content) != allowed[extension]:
		pf._fail(_("{0} is not a real {1} file.").format(name, extension.lstrip(".").upper()), "file")
	if allowed[extension] == "application/pdf":
		# Frappe opens a PDF when it stores it: one that cannot be opened is refused here
		# with its own message instead of an error there (as services/visits.py does).
		try:
			PdfReader(io.BytesIO(content))
		except Exception:
			pf._fail(_("{0} cannot be opened as a PDF.").format(name), "file")
	return name, allowed[extension]


# -- values ----------------------------------------------------------------------------


def _record(ref: DAReference, record_id: str | None) -> dict:
	record = next((q for q in ref.qualifications if q.get("id") == record_id), None) if record_id else None
	if not record:
		pf._fail(
			_("DA {0} has no Education & Professional record {1}.").format(ref.da_id, record_id), "record_id"
		)
	return record


def _member(ref: DAReference, member_id: str | None) -> dict:
	member = next((d for d in ref.dependents if d.get("id") == member_id), None) if member_id else None
	if not member:
		pf._fail(_("DA {0} has no family member {1}.").format(ref.da_id, member_id), "member_id")
	return member


def pf_keys_core() -> tuple[str, ...]:
	return ("education_level", "passout_year")


def _same(a, b) -> bool:
	return pf._text(a).casefold() == pf._text(b).casefold()


# -- to the registry ----------------------------------------------------------------------

_RECORD_FIELDS = ("education_level", "passout_year")


def registry_change(
	doc, ref: DAReference, *, document_id: str | None, approver: str, section: str | None = None
) -> SectionChange:
	"""The registry change request for an approved request, built against the DA's live
	record. ``document_id`` is the file this request uploaded (certificate or photo)."""
	section = (section or request_section(doc) or "").strip()
	diff = diff_from_doc(doc, section=section)
	if not diff:
		frappe.throw(_("No changes for section {0}.").format(section), frappe.ValidationError)
	entry = next(iter(diff.values()))
	action = entry.get("action")
	if section == SECTION_PHOTO:
		rows = [
			{
				"internal_record_id": DA_PLACEHOLDER,
				"edit_action": "UPDATE",
				"record_image_document_id": document_id if action == "set" else None,
			}
		]
		return SectionChange(doc.da_id, identity_section_id(), None, rows, approver, doc.name)
	if section == SECTION_FAMILY:
		row = {"link_internal_record_id": DA_PLACEHOLDER}
		if action == "add":
			row.update({"edit_action": "ADD", "internal_record_id": ""})
		else:
			_member(ref, entry["member_id"])  # still there
			row.update({"edit_action": action.upper(), "internal_record_id": entry["member_id"]})
		values = entry.get("to") or {}
		if action != "delete":
			for ours, theirs in (
				("name", "member_name"),
				("relationship", "relationship"),
				("date_of_birth", "date_of_birth"),
			):
				if ours in values:
					row[theirs] = values[ours]
		return SectionChange(
			doc.da_id, dependent_section_id(), dependent_register_id(), [row], approver, doc.name
		)
	if section == SECTION_RECORDS:
		row = {"link_internal_record_id": DA_PLACEHOLDER}
		if action == "add":
			row.update({"edit_action": "ADD", "internal_record_id": ""})
		else:
			_record(ref, entry["record_id"])
			row.update({"edit_action": action.upper(), "internal_record_id": entry["record_id"]})
		if action != "delete":
			row.update({f: v for f, v in (entry.get("to") or {}).items() if f in _RECORD_FIELDS})
		return SectionChange(
			doc.da_id,
			qualification_section_id(),
			qualification_register_id(),
			[row],
			approver,
			doc.name,
		)
	# Certificates: the record's whole list as the registry holds it now, changed.
	record = _record(ref, entry["record_id"])
	held = []
	for c in record.get("certificates") or []:
		row_c = {"document_id": c["document_id"], "name": c.get("name")}
		if c.get("title"):
			row_c["title"] = c["title"]
		held.append(row_c)
	removed = (entry.get("from") or {}).get("document_id") if action in ("replace", "remove") else None
	held = [c for c in held if c["document_id"] != removed]
	if action in ("add", "replace") and document_id not in {c["document_id"] for c in held}:
		to = entry.get("to") or {}
		cert = {
			"document_id": document_id,
			"name": to.get("name") or to.get("file_name"),
		}
		if to.get("title"):
			cert["title"] = to["title"]
		held.append(cert)
	if len(held) > MAX_CERTIFICATES:
		pf._fail(
			_("Record {0} would hold more than {1} certificates.").format(
				entry["record_id"], MAX_CERTIFICATES
			)
		)
	row = {
		"edit_action": "UPDATE",
		"internal_record_id": entry["record_id"],
		"link_internal_record_id": DA_PLACEHOLDER,
		"certificates": held,
	}
	return SectionChange(
		doc.da_id,
		qualification_section_id(),
		qualification_register_id(),
		[row],
		approver,
		doc.name,
	)


def _entry_document_id(entry: dict) -> str | None:
	"""``document_id`` from a list/photo change's ``to`` payload, if present."""
	to = entry.get("to")
	if not isinstance(to, dict):
		return None
	return pf._text(to.get("document_id")) or None


def already_applied(doc, ref: DAReference, *, section: str | None = None) -> bool:
	"""True when the DA's live record already shows this request (an earlier attempt whose
	answer was lost): a retry then marks it applied instead of sending it twice."""
	section = (section or request_section(doc) or "").strip()
	diff = diff_from_doc(doc, section=section)
	if not diff:
		return False
	entry = next(iter(diff.values()))
	action = entry.get("action")
	if section == SECTION_PHOTO:
		expected = _entry_document_id(entry) or doc.get("uploaded_document_id")
		return (
			(ref.photo_document_id is None)
			if action == "remove"
			else bool(expected) and ref.photo_document_id == expected
		)
	if section == SECTION_CERTIFICATES:
		record = next((q for q in ref.qualifications if q.get("id") == entry["record_id"]), None)
		if not record:
			return False
		held = {c.get("document_id") for c in record.get("certificates") or []}
		removed = (entry.get("from") or {}).get("document_id")
		if action == "remove":
			return removed not in held
		expected = _entry_document_id(entry) or doc.get("uploaded_document_id")
		return bool(expected) and expected in held and (action == "add" or removed not in held)
	rows, key_id, keys = (
		(ref.qualifications, "record_id", pf_keys_core())
		if section == SECTION_RECORDS
		else (ref.dependents, "member_id", ("name", "relationship"))
	)
	if action == "delete":
		return not any(r.get("id") == entry[key_id] for r in rows)
	to = entry.get("to") or {}
	if action == "add":
		return any(all(_same(r.get(k), to.get(k)) for k in keys if k in to) for r in rows)
	row = next((r for r in rows if r.get("id") == entry[key_id]), None)
	return bool(row) and all(_same(row.get(k), v) for k, v in to.items() if not k.endswith("_label"))


def _read_cell(value):
	"""A stored change-item value back as Python: parsed JSON, else the raw string."""
	if value is None:
		return None
	if not isinstance(value, str):
		return value
	text = value.strip()
	if not text:
		return None
	try:
		return json.loads(text)
	except ValueError, TypeError:
		return text


def request_section(doc) -> str | None:
	"""Primary section: parent field (legacy) or first change item."""
	section = (doc.get("section") or "").strip()
	if section:
		return section
	items = doc.get("change_items") or []
	return (items[0].get("section") or "").strip() or None if items else None


def groups_from_doc(doc) -> list[dict]:
	"""Section groups from child rows: ``[{section, action, items}]`` in first-seen order."""
	groups: list[dict] = []
	index: dict[str, int] = {}
	for item in doc.get("change_items") or []:
		section = (item.get("section") or "").strip()
		if not section:
			continue
		if section not in index:
			index[section] = len(groups)
			action = (item.get("action") or doc.get("action") or "").strip().lower() or None
			groups.append({"section": section, "action": action, "items": []})
		groups[index[section]]["items"].append(item)
	return groups


def diff_from_doc(doc, *, section: str | None = None) -> dict:
	"""Rebuild ``{property: entry}`` from a request's change items.

	FE-owned rows store ``old`` / ``new`` in ``original_value`` / ``new_value``; per-row
	``action`` (else legacy parent ``action``) is applied. Optional ``section`` limits
	to that group's items. Legacy rows kept ``from`` in original and the rest of the
	entry (including ``to`` / ``action``) as JSON in ``new_value``.
	"""
	diff: dict = {}
	parent_action = (doc.get("action") or "").strip().lower() or None
	for item in doc.get("change_items") or []:
		item_section = (item.get("section") or "").strip()
		if section and item_section != section:
			continue
		prop = item.get("property")
		old = _read_cell(item.get("original_value"))
		raw_new = _read_cell(item.get("new_value"))
		row_action = (item.get("action") or "").strip().lower() or parent_action
		if not row_action:
			# Legacy rows: new_value held the entry minus ``from``.
			if not isinstance(raw_new, dict):
				raw_new = {"to": raw_new}
			diff[prop] = {"from": old, **raw_new}
			continue
		mapped = row_action
		sec = item_section or request_section(doc)
		if row_action == "delete" and sec in FILE_SECTIONS:
			mapped = "remove"
		entry = {"from": old, "to": raw_new, "action": mapped}
		if prop == "family":
			member_id = None
			if isinstance(raw_new, dict):
				member_id = (raw_new.get("record_id") or "").strip() or None
			if not member_id and isinstance(old, dict):
				member_id = (old.get("record_id") or "").strip() or None
			if member_id:
				entry["member_id"] = member_id
		elif prop and prop.startswith("family:") and prop != "family:new":
			entry["member_id"] = prop.split(":", 1)[1]  # legacy property family:<id>
		elif prop and prop.startswith("record:") and prop != "record:new":
			entry["record_id"] = prop.split(":", 1)[1]
		elif prop and prop.startswith("certificates:"):
			entry["record_id"] = (
				raw_new.get("record_id") if isinstance(raw_new, dict) else None
			) or prop.split(":", 1)[1]
		diff[prop] = entry
	return diff


# -- the file a request carries ----------------------------------------------------------------


def _legacy_attached_file_name(doc) -> str | None:
	"""Private File linked to the change request before ``staging_file_url`` existed."""
	return frappe.db.get_value(
		"File",
		{"attached_to_doctype": doc.doctype, "attached_to_name": doc.name, "is_private": 1},
		"name",
		order_by="creation desc",
	)


def request_file_bytes(doc) -> tuple[str, bytes] | None:
	"""``(file_name, content)`` for a staged certificate/photo, or None."""
	pointer = (doc.get("staging_file_url") or "").strip()
	if pointer:
		content = storage.read_bytes(pointer)
		if content is None:
			return None
		name = (doc.get("staging_file_name") or "").strip()
		if not name:
			name = pointer.rsplit("/", 1)[-1] or "file"
		return name, content

	# Legacy rows: private File linked to the change request before staging_file_url existed.
	name = _legacy_attached_file_name(doc)
	if not name:
		return None
	file_doc = frappe.get_doc("File", name)
	content = file_doc.get_content(encodings=[])
	if isinstance(content, str):
		content = content.encode("utf-8")
	return file_doc.file_name, content


def save_certificate(doc, entry: dict, *, document_id: str | None = None) -> None:
	"""The certificate's own details, kept in DA Services (the registry keeps the file only)."""
	to = entry.get("to") or {}
	frappe.get_doc(
		{
			"doctype": CERTIFICATE,
			"da_id": doc.da_id,
			"record_id": entry.get("record_id"),
			"title": to.get("title"),
			"issuer": to.get("issuer"),
			"issued_on": to.get("issued_on"),
			"expires_on": to.get("expires_on"),
			"file_name": to.get("name"),
			"change_request": doc.name,
			"replaces_document_id": (entry.get("from") or {}).get("document_id"),
			"registry_document_id": document_id,
		}
	).insert(ignore_permissions=True)


def after_applied(doc) -> None:
	"""The registry applied a certificate request: its details now name the registry document."""
	if request_section(doc) == SECTION_CERTIFICATES and doc.get("uploaded_document_id"):
		frappe.db.set_value(
			CERTIFICATE,
			{"change_request": doc.name},
			"registry_document_id",
			doc.uploaded_document_id,
			update_modified=False,
		)
