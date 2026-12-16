"""Field catalog, value checks, and deferred registry payloads for DA profile changes.

FE owns submit (``section`` + ``action`` + ``changes``) in ``services/profile.py``; this
module provides the allow-list (``FIELDS`` / ``catalog``), shared value checks used by
that path (``_check_value``), and deferred registry helpers (``build_geo_chain``,
``registry_changes``, ``already_applied``) for when sync after Approved is wired.

PCR-submittable scalar fields (only these may be edited via profile change-requests):

- Contact: mobile, telegram, email
- Qualifications: specialisation
- Identity: marital_status

Region / zone / woreda / kebele are not PCR-editable; Kebele Assignment (or callers) push
them with ``build_geo_chain`` / ``registry_changes`` + ``client.push_profile_update``.
``reports_to`` and other identity/contact extras stay locked on profile edit.
"""

from __future__ import annotations

import calendar
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date

import frappe
from frappe import _

from da_services.integrations.da_registry.client import (
	DARegistryClient,
	DARegistryError,
	DARegistryNotConfigured,
	DARegistryUnavailable,
)
from da_services.integrations.da_registry.schemas import DAReference

SECTIONS = ("Contact", "Qualifications", "Identity")
SECTION_LOCATION = "Location"
# Shown on profile read; not PCR-editable (geo is Location section, not these extras).
LOCKED_FIELDS = (
	"reports_to",
	"region",
	"zone",
	"woreda",
	"kebele",
	"alternate_mobile",
	"home_address",
	"position",
	"joined_date",
	"prefix",
	"first_name",
	"father_name",
	"grandfather_name",
	"fayda_id",
	"gender",
	"birth_month_ec",
	"birth_year_ec",
)
GEO_LEVELS = ("region", "zone", "woreda", "kebele")

# An Ethiopian phone number as the registry takes it (mobiles and landlines): 0911234567,
# +251911234567, 911234567, 0111234567
_PHONE_RE = re.compile(r"^(?:\+251|0)?[1-9][0-9]{8}$")


@dataclass(frozen=True)
class ProfileField:
	section: str
	kind: str  # phone, email, code
	key: str | None  # ProfileUpdate.changes key (integrations/da_registry/mapper.py PROFILE_FIELDS)
	current: Callable[[DAReference], object]
	attribute: str | None = None  # Master Data list of a coded field


FIELDS: dict[str, ProfileField] = {
	"mobile": ProfileField("Contact", "phone", "phone", lambda r: r.phone),
	"telegram": ProfileField("Contact", "phone", "telegram_number", lambda r: r.telegram_number),
	"email": ProfileField("Contact", "email", "email", lambda r: r.email),
	"specialisation": ProfileField(
		"Qualifications", "code", "specialisation", lambda r: r.specialisation, "DA_SPECIALISATION"
	),
	"marital_status": ProfileField(
		"Identity", "code", "marital_status", lambda r: r.marital_status, "MARITAL_STATUS"
	),
}


# Where the profile view (services/profile.py) shows a field under another name
PROFILE_KEYS = {
	"telegram": "telegram_number",
}


def catalog(ref: DAReference | None = None) -> dict[str, dict]:
	"""What the portal may offer, per field: section, kind, Master Data list.

	Nothing is read from the registry or Master Data here. ``master_data_list`` names the
	list of a coded field; the screen reads its options from Master Data. With ``ref``,
	each field carries ``current``, the DA's value as a change request would send it (the
	code of a coded field).
	"""
	out = {}
	for name, f in FIELDS.items():
		entry = {
			"section": f.section,
			"kind": f.kind,
			"master_data_list": f.attribute,
			"note_required": False,
			"profile_key": PROFILE_KEYS.get(name, name),
		}
		if ref is not None:
			entry["current"] = f.current(ref)
		out[name] = entry
	return out


class InvalidProfileChange(frappe.ValidationError):
	"""The requested change is not acceptable (answered as 400 with this message).

	``field`` names the field the refusal is about, when it is about one.
	"""

	api_code = "VALIDATION_ERROR"

	def __init__(self, message: str, field: str | None = None):
		super().__init__(message)
		self.field = field


def _fail(message: str, field: str | None = None) -> None:
	raise InvalidProfileChange(message, field)


def ethiopian_year(day: date) -> int:
	"""The Ethiopian calendar year a Gregorian date falls in.

	The Ethiopian new year is 11 September, or 12 September in the Gregorian year
	before a leap year; the count runs 7 years behind from then and 8 before.
	"""
	new_year = date(day.year, 9, 12 if calendar.isleap(day.year + 1) else 11)
	return day.year - (7 if day >= new_year else 8)


def _text(value) -> str:
	return (str(value) if value is not None else "").strip()


def _registry_down() -> None:
	frappe.throw(_("The DA Registry is unavailable. Try again shortly."), frappe.ValidationError)


def _list(client: DARegistryClient, attribute: str, field: str) -> dict[str, str]:
	"""{code: label} of the Master Data list a coded field is checked against, or a 400."""
	try:
		return client.attribute_values(attribute)
	except DARegistryUnavailable:
		_registry_down()
	except DARegistryNotConfigured:
		raise
	except DARegistryError:
		_fail(_("The {0} list cannot be read from Master Data.").format(field))


def _code(client: DARegistryClient, attribute: str, value: str, field: str) -> tuple[str, str]:
	"""(code, label) of a Master Data value given as its code or its label."""
	values = _list(client, attribute, field)
	if value in values:
		return value, values[value]
	wanted = value.casefold()
	for code, label in values.items():
		if str(label).casefold() == wanted or code.casefold() == wanted:
			return code, label
	_fail(_("{0} must be one of {1}.").format(field, ", ".join(sorted(values.values()))))


def _check_value(
	field: str, spec: ProfileField, value, client: DARegistryClient
) -> tuple[object, str | None]:
	"""(canonical value, label for display) of one PCR-editable scalar, or a 400."""
	text = _text(value)
	if not text:
		_fail(_("{0} cannot be empty.").format(field))
	if len(text) > 140:
		_fail(_("{0} is too long.").format(field))
	if spec.kind == "phone":
		if not _PHONE_RE.match(text.replace(" ", "")):
			_fail(
				_("{0} must be an Ethiopian phone number such as 0911234567 or +251911234567.").format(field)
			)
		return text.replace(" ", ""), None
	if spec.kind == "email":
		if not frappe.utils.validate_email_address(text):
			_fail(_("{0} is not a valid address.").format(field))
		return text, None
	if spec.kind == "code":
		code, label = _code(client, spec.attribute, text, field)
		return code, label
	_fail(_("{0} cannot be changed here.").format(field))


def _same(a, b) -> bool:
	return _text(a).casefold() == _text(b).casefold()


def build_geo_chain(client: DARegistryClient, codes: dict[str, str]) -> dict:
	"""geo_code_hierarchy_json for a Region / Zone / Woreda / Kebele, from the root down.

	Level ids, mnemonics and names come from Master Data. Each level must be a child of
	the one above, or the request is refused (400). Raises the registry error when
	Master Data cannot be read. Used when pushing a kebele/location change to the registry.
	"""
	levels = {lvl["mnemonic"]: lvl for lvl in client.geo_levels()}
	missing = [m for m in ("country", *GEO_LEVELS) if m not in levels]
	if missing:
		raise DARegistryError(f"Master Data has no {', '.join(missing)} level")

	regions = client.geo_level_values(levels["region"]["level_id"])
	region = next((r for r in regions if r["code"] == codes["region"]), None)
	if not region:
		_fail(_("Region {0} is not in Master Data.").format(codes["region"]))
	countries = client.geo_level_values(levels["country"]["level_id"])
	if region.get("parent"):
		country = next((c for c in countries if c["code"] == region["parent"]), None)
	else:
		country = countries[0] if len(countries) == 1 else None
	if not country:
		raise DARegistryError(f"Master Data names no country above Region {codes['region']}")

	rows = [("country", country), ("region", region)]
	parent = region["code"]
	for level in ("zone", "woreda", "kebele"):
		values = client.geo_level_values(levels[level]["level_id"], parent)
		area = next((v for v in values if v["code"] == codes[level]), None)
		if not area:
			_fail(_("{0} {1} is not in {2}.").format(level.capitalize(), codes[level], parent))
		rows.append((level, area))
		parent = area["code"]
	return {
		"hierarchy": [
			{
				"level": mnemonic,
				"level_id": levels[mnemonic]["level_id"],
				"level_mnemonic": mnemonic,
				"level_value_id": area["code"],
				"level_value_mnemonic": area.get("name") or area["code"],
			}
			for mnemonic, area in rows
		],
		"lowest_level_value_id": codes["kebele"],
	}


def already_applied(section: str, diff: dict, ref: DAReference) -> bool:
	"""True when the DA's record already holds every value the request asks for."""
	if not diff:
		return False
	if section == SECTION_LOCATION:
		return _same(ref.kebele, (diff.get("kebele") or {}).get("to"))
	for field, entry in diff.items():
		spec = FIELDS.get(field)
		if not spec:
			return False
		if not _same(spec.current(ref), entry.get("to")):
			return False
	return True


def registry_changes(section: str, diff: dict, client: DARegistryClient) -> dict:
	"""ProfileUpdate.changes for an approved request: only the changed fields.

	A location change is sent as the Kebele id plus the full chain, rebuilt from Master
	Data with the caller's token so it matches Master Data at the moment it is sent.
	"""
	if section == SECTION_LOCATION:
		codes = {level: diff[level]["to"] for level in GEO_LEVELS}
		return {"kebele": codes["kebele"], "geo_code_hierarchy_json": build_geo_chain(client, codes)}
	return {FIELDS[field].key: entry["to"] for field, entry in diff.items() if field in FIELDS}
