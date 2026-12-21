"""Shared test fixtures for DA Services tests."""

from contextlib import contextmanager

import frappe
from frappe.utils import get_datetime
from werkzeug.test import EnvironBuilder
from werkzeug.wrappers import Request

from da_services.services.da_registry_config import DEFAULT_SECTION_SEED

# DocTypes whose JSON can be ahead of a site that has not been migrated yet.
# Integration tests reload them so the DB columns and Select options match the app.
_SCHEMA_DOCTYPES = (
	("da_profile_change_request", "DA Profile Change Request"),
	("da_profile_change_item", "DA Profile Change Item"),
	("da_integration_event", "DA Integration Event"),
	("da_survey_parameter", "DA Survey Parameter"),
	("da_task", "DA Task"),
)


def ensure_doctype_schema(*doctypes: str) -> None:
	"""Reload DocType JSON into the site so missing columns and Select options exist.

	Does not change application logic. Call from setUp when a test hits a field
	that the current site's table may not have yet.
	"""
	wanted = set(doctypes) if doctypes else {name for _file, name in _SCHEMA_DOCTYPES}
	for file_name, name in _SCHEMA_DOCTYPES:
		if name not in wanted:
			continue
		frappe.reload_doc("DA Services", "doctype", file_name, force=True)


# Administrative area hierarchy for tests
ADMINISTRATIVE_AREAS = [
	("ET04", "Region", None, "Oromia"),
	("ET04-Z01", "Zone", "ET04", "West Shewa"),
	("ET04-W01", "Woreda", "ET04-Z01", "Bako Tibe"),
	("ET04-W01-K01", "Kebele", "ET04-W01", "Bako 01"),
	("ET04-W01-K02", "Kebele", "ET04-W01", "Bako 02"),
	("ET04-W01-K03", "Kebele", "ET04-W01", "Dambi Gobu"),
	("ET04-W01-K04", "Kebele", "ET04-W01", "Dambi 04"),
	("ET04-W01-K05", "Kebele", "ET04-W01", "Kebele 05"),
	("ET04-W01-K06", "Kebele", "ET04-W01", "Kebele 06"),
	("ET04-W01-K07", "Kebele", "ET04-W01", "Gombo"),
	("ET03", "Region", None, "Amhara"),
	("ET03-Z02", "Zone", "ET03", "North Shewa"),
	("ET03-W02", "Woreda", "ET03-Z02", "Ankober"),
	("ET03-W02-K01", "Kebele", "ET03-W02", "Ankober 01"),
]
# Posting chain of DA-000001 (ET04 / ET04-W01) in the tests that grant it by code.
ET04_W01_GEO = {"region": "ET04", "zone": "ET04-Z01", "woreda": "ET04-W01", "kebele": "ET04-W01-K03"}


def ensure_administrative_area(code: str, level: str, parent: str | None, name_en: str):
	"""Create one administrative area when it is not already in the master."""
	if frappe.db.exists("DA Administrative Area", code):
		return
	doc = frappe.new_doc("DA Administrative Area")
	doc.code = code
	doc.level = level
	doc.parent_area = parent
	doc.name_en = name_en
	doc.active = True
	doc.insert(ignore_permissions=True, ignore_links=True)


# Geo masters (DA Country / Region / Zone / Woreda / Kebele) with the same codes as the
# administrative areas above, plus the extra Zones / Woredas that RBAC scopes in tests use.
# DA Kebele Assignment.kebele and DA RBAC Assignment scopes link to these masters.
GEO_COUNTRY = ("ET", "Ethiopia")
GEO_EXTRA = [
	("ET04-Z02", "Zone", "ET04", "Zone 02"),
	("ET03-Z01", "Zone", "ET03", "Zone 01"),
	("ET04-W02", "Woreda", "ET04-Z01", "Woreda 02"),
	("ET04-W09", "Woreda", "ET04-Z02", "Woreda 09"),
	("ET03-W01", "Woreda", "ET03-Z01", "Woreda 01"),
	("ET04-W09-K01", "Kebele", "ET04-W09", "Kebele 09-01"),
]
# level -> (doctype, parent link field)
GEO_LEVELS = {
	"Country": ("DA Country", None),
	"Region": ("DA Region", "country"),
	"Zone": ("DA Zone", "region"),
	"Woreda": ("DA Woreda", "zone"),
	"Kebele": ("DA Kebele", "woreda"),
}


def ensure_geo_masters() -> None:
	"""Create the test geo master rows that are missing and reactivate inactive ones.

	Idempotent; test_geo_master_sync empties these tables, so call it from setUp.
	"""
	rows = [(GEO_COUNTRY[0], "Country", None, GEO_COUNTRY[1])]
	rows += [
		(code, level, parent or GEO_COUNTRY[0], name) for code, level, parent, name in ADMINISTRATIVE_AREAS
	]
	rows += GEO_EXTRA
	order = list(GEO_LEVELS)
	for code, level, parent, name_en in sorted(rows, key=lambda r: order.index(r[1])):
		doctype, parent_field = GEO_LEVELS[level]
		if frappe.db.exists(doctype, code):
			if not frappe.db.get_value(doctype, code, "is_active"):
				frappe.db.set_value(doctype, code, "is_active", 1, update_modified=False)
			continue
		prefix = level.lower()
		doc = {"doctype": doctype, f"{prefix}_code": code, f"{prefix}_name": name_en, "is_active": 1}
		if parent_field:
			doc[parent_field] = parent
		frappe.get_doc(doc).insert(ignore_permissions=True)


def set_da_registry_id(user: str, da_id: str) -> None:
	"""Give `user` the DA Registry ID `da_id`, taking it off any other user (it is unique)."""
	User = frappe.qb.DocType("User")
	(
		frappe.qb.update(User)
		.set(User.da_registry_id, None)
		.where((User.da_registry_id == da_id) & (User.name != user))
	).run()
	frappe.db.set_value("User", user, "da_registry_id", da_id, update_modified=False)


def set_username(user: str, username: str | None) -> None:
	"""Give `user` the username `username`, taking it off any other user (it is unique)."""
	if username:
		User = frappe.qb.DocType("User")
		(
			frappe.qb.update(User)
			.set(User.username, None)
			.where((User.username == username) & (User.name != user))
		).run()
	frappe.db.set_value("User", user, "username", username, update_modified=False)


def ensure_da_user(da_id: str) -> str:
	"""The User that holds DA-ID `da_id`, for a DA Kebele Assignment.

	DA Kebele Assignment requires `user` and fetches `da_id` from its username; the DA
	Registry ID is set too, for the RBAC and other rows that still fetch it.
	The user of the DA's latest RBAC assignment is preferred, so the posting belongs to
	the login the test acts as; then a user already holding the ID; else one is created.
	"""
	user = frappe.db.get_value("DA RBAC Assignment", {"da_id": da_id}, "user", order_by="creation desc")
	if not user:
		user = frappe.db.get_value("User", {"username": da_id}) or frappe.db.get_value(
			"User", {"da_registry_id": da_id}
		)
	if not user:
		user = f"{da_id.lower()}@da-test.local"
		if not frappe.db.exists("User", user):
			frappe.get_doc(
				{"doctype": "User", "email": user, "first_name": da_id, "send_welcome_email": 0}
			).insert(ignore_permissions=True)
	set_da_registry_id(user, da_id)
	set_username(user, da_id)
	return user


def kebele_chain(kebele: str) -> dict:
	"""Region / zone / woreda / kebele codes for a master Kebele name."""
	woreda = frappe.db.get_value("DA Kebele", kebele, "woreda")
	zone = frappe.db.get_value("DA Woreda", woreda, "zone")
	region = frappe.db.get_value("DA Zone", zone, "region")
	return {"kebele": kebele, "woreda": woreda, "zone": zone, "region": region}


def live_geo() -> dict:
	"""Active master chain for this site (do not invent Admin Area / dummy codes).

	Seeds/reactivates the shared test masters first so callers stay green after
	``test_geo_master_sync`` clears tables (or on a fresh CI site with no kebeles).
	"""
	ensure_geo_masters()
	rows = frappe.get_all(
		"DA Kebele", filters={"is_active": 1}, fields=["name", "woreda"], order_by="name asc", limit=1
	)
	if not rows:
		frappe.throw("ensure_geo_masters left no active DA Kebele for live_geo()")
	row = rows[0]
	primary = kebele_chain(row.name)
	siblings = frappe.get_all(
		"DA Kebele",
		filters={"woreda": primary["woreda"], "is_active": 1, "name": ("!=", primary["kebele"])},
		pluck="name",
		order_by="name asc",
		limit=1,
	)
	foreign = None
	for other_region in frappe.get_all(
		"DA Region", filters={"name": ("!=", primary["region"])}, pluck="name", order_by="name asc"
	):
		zones = frappe.get_all("DA Zone", filters={"region": other_region}, pluck="name", limit=1)
		if not zones:
			continue
		woredas = frappe.get_all("DA Woreda", filters={"zone": zones[0]}, pluck="name", limit=1)
		if not woredas:
			continue
		kebeles = frappe.get_all(
			"DA Kebele", filters={"woreda": woredas[0], "is_active": 1}, pluck="name", limit=1
		)
		if kebeles:
			foreign = kebele_chain(kebeles[0])
			break
	if foreign is None:
		cand = frappe.get_all(
			"DA Kebele",
			filters={"is_active": 1, "woreda": ("!=", primary["woreda"])},
			pluck="name",
			order_by="name asc",
			limit=1,
		)
		if not cand:
			frappe.throw("ensure_geo_masters left no foreign DA Kebele for live_geo()")
		foreign = kebele_chain(cand[0])
	return {
		**primary,
		"other_kebele": siblings[0] if siblings else primary["kebele"],
		"foreign_kebele": foreign["kebele"],
		"foreign_woreda": foreign["woreda"],
		"foreign_region": foreign["region"],
	}


def schedule_fields(scheduled) -> dict:
	"""``scheduled_date`` / ``scheduled_time`` for a datetime or ``YYYY-MM-DD HH:MM[:SS]`` string."""
	when = get_datetime(scheduled)
	return {"scheduled_date": str(when.date()), "scheduled_time": when.strftime("%H:%M:%S")}


def visit_plan_fields(scheduled, *, geo: dict | None = None, **overrides) -> dict:
	"""The required ``plan_visit`` inputs for a test visit at ``scheduled`` (datetime or string).

	Splits ``scheduled`` into ``scheduled_date`` / ``scheduled_time`` and sends the geo codes of
	``geo`` (``live_geo()`` when omitted). ``overrides`` replace or add any plan field.
	"""
	geo = geo or live_geo()
	fields = {
		**schedule_fields(scheduled),
		"visit_type": "Crop Survey",
		"duration_min": 45,
		"plot_ref": "PLOT-TEST-1",
		"region_code": geo["region"],
		"zone_code": geo["zone"],
		"woreda_code": geo["woreda"],
		"kebele_code": geo["kebele"],
	}
	fields.update(overrides)
	return fields


def stamp_visit_geo(name: str, geo: dict) -> None:
	"""Overwrite visit posting codes with live master links (registry mock may use legacy codes)."""
	frappe.db.set_value(
		"DA Visit",
		name,
		{
			"region": geo["region"],
			"zone": geo["zone"],
			"woreda": geo["woreda"],
			"kebele": geo["kebele"],
		},
		update_modified=False,
	)


def stamp_task_geo(name: str, geo: dict) -> None:
	"""Overwrite task posting codes with live master links (no registry geo fill)."""
	values = {
		"region": geo["region"],
		"zone": geo["zone"],
		"woreda": geo["woreda"],
	}
	if "kebele" in geo and geo["kebele"] is not None:
		values["kebele"] = geo["kebele"]
	frappe.db.set_value("DA Task", name, values, update_modified=False)


def insert_kebele_assignment(values: dict, **insert_kwargs):
	"""Insert a DA Kebele Assignment as test data, without the DA Registry push of an Effective
	row: the test areas and DAs are mostly not in the mock registry."""
	doc = frappe.get_doc({"doctype": "DA Kebele Assignment", **values})
	doc.flags.skip_registry_push = True
	return doc.insert(**insert_kwargs)


def ensure_kebele_assignment(da_id: str, kebele: str, *, mode: str = "Automatic") -> None:
	"""Replace this DA's assignments with one Effective posting for `kebele`.

	Visit and farmer lists for a Development Agent are scoped to Effective
	DA Kebele Assignment rows, so tests that read those lists need one.
	Uses ignore_links so the posting can reference a synced master row that
	tests already assume exists (do not invent Admin Area / master rows here).
	"""
	frappe.db.delete("DA Kebele Assignment", {"da_id": da_id})
	insert_kebele_assignment(
		{
			"user": ensure_da_user(da_id),
			"da_id": da_id,
			"kebele": kebele,
			"state": "Effective",
			"mode": mode,
			"effective_date": "2026-10-01",
		},
		ignore_permissions=True,
		ignore_links=True,
	)


def create_administrative_areas():
	"""Create DA Administrative Area records needed for tests.

	This creates a minimal hierarchy of administrative areas:
	- Regions: ET04 (Oromia), ET03 (Amhara)
	- Zones: ET04-Z01, ET03-Z02
	- Woredas: ET04-W01, ET03-W02
	- Kebeles: Multiple kebeles under each woreda

	All test files should call this in setUp() to ensure
	administrative areas exist before creating assignments.
	"""
	for code, level, parent, name_en in ADMINISTRATIVE_AREAS:
		ensure_administrative_area(code, level, parent, name_en)
	ensure_geo_masters()


def cleanup_test_data():
	"""Clean up common test data.

	Call this in tearDown() to remove test records.
	"""
	doctypes_to_clean = [
		"DA Farmer Link",
		"DA Visit",
		"DA Visit Specialization",
		"DA Farmer Reference",
		"DA Kebele Assignment",
	]

	for doctype in doctypes_to_clean:
		frappe.db.delete(doctype, {"da_id": ["like", "%TEST%"]})
		frappe.db.delete(doctype, {"farmer_id": ["like", "%TEST%"]})


def _delete_profile_change_requests(filters: dict) -> None:
	"""Delete the DA Profile Change Requests matching ``filters`` and their child change items.

	``frappe.db.delete`` on the parent leaves child rows behind, so the request names are
	read first and the ``DA Profile Change Item`` rows removed by parent. The Desk request
	is keyed by ``owner`` / ``da_id`` / ``name`` only (there is no ``requested_by`` column).
	"""
	names = frappe.get_all("DA Profile Change Request", filters=filters, pluck="name")
	if not names:
		return
	frappe.db.delete("DA Profile Change Item", {"parent": ["in", names]})
	frappe.db.delete("DA Profile Change Request", {"name": ["in", names]})


def cleanup_test_rows(
	*,
	users: list[str] | tuple[str, ...] = (),
	da_ids: list[str] | tuple[str, ...] = (),
	farmer_ids: list[str] | tuple[str, ...] = (),
) -> None:
	"""Delete only rows owned by the given test users / DA-IDs / farmers. Never wipe a whole DocType.

	Use in setUp/tearDown instead of ``frappe.db.delete("DA Visit")`` with no filters.
	"""
	users = tuple(u for u in users if u)
	da_ids = tuple(d for d in da_ids if d)
	farmer_ids = tuple(f for f in farmer_ids if f)
	if not users and not da_ids and not farmer_ids:
		return

	if da_ids:
		frappe.db.delete("DA Visit", {"da_id": ["in", da_ids]})
		frappe.db.delete("DA Gathering", {"da_id": ["in", da_ids]})
		frappe.db.delete("DA Task", {"da_id": ["in", da_ids]})
		frappe.db.delete("DA Farmer Link", {"da_id": ["in", da_ids]})
		_delete_profile_change_requests({"da_id": ["in", da_ids]})
		# Prefer user-scoped kebele deletes below so shared demo DA-IDs are not wiped.
		if not users:
			frappe.db.delete("DA Kebele Assignment", {"da_id": ["in", da_ids]})
	if farmer_ids:
		frappe.db.delete("DA Visit", {"farmer_id": ["in", farmer_ids]})
		frappe.db.delete("DA Farmer Link", {"farmer_id": ["in", farmer_ids]})
		frappe.db.delete("DA Farmer Reference", {"farmer_id": ["in", farmer_ids]})
	if users:
		frappe.db.delete("DA Visit", {"user": ["in", users]})
		frappe.db.delete("DA Visit", {"owner": ["in", users]})
		frappe.db.delete("DA Gathering", {"user": ["in", users]})
		frappe.db.delete("DA Gathering", {"assigned_by": ["in", users]})
		frappe.db.delete("DA Notification", {"user": ["in", users]})
		frappe.db.delete("DA RBAC Assignment", {"user": ["in", users]})
		_delete_profile_change_requests({"owner": ["in", users]})
		frappe.db.delete("DA Kebele Assignment", {"user": ["in", users]})


@contextmanager
def da_registry_settings(
	domain: str | None, register_id: str | None, tab_id: str | None = "da_details_tab", **more
):
	"""Name the DA Registry in DA Services Settings (host) and Config (buckets/sections).

	HTTP client reads host/register/tab/timeout from Settings; buckets and section rows
	from DA Registry Config. ``more`` sets other Settings fields by fieldname. Optional
	``document_bucket`` / ``import_bucket`` override Config upload API buckets.
	"""
	document_bucket = more.pop("document_bucket", "documents")
	import_bucket = more.pop("import_bucket", "import-files")
	values = {
		"da_registry_domain": domain,
		"da_registry_form_register_id": register_id,
		"da_registry_tab_id": tab_id,
		**more,
	}

	config_scalars = {
		"document_bucket": document_bucket,
		"import_bucket": import_bucket,
	}

	def save_settings(vals):
		doc = frappe.get_single("DA Services Settings")
		doc.update(vals)
		doc.save(ignore_permissions=True)
		# get_config() uses get_cached_doc(Settings); clear so domain/register/tab are visible.
		frappe.clear_cache(doctype="DA Services Settings")

	def save_config(scalars: dict, *, reset_sections: bool = True):
		if not frappe.db.exists("DocType", "DA Registry Config"):
			return
		doc = frappe.get_single("DA Registry Config")
		doc.update(scalars)
		if reset_sections:
			doc.set("sections", [])
			for key, section_id, register_id in DEFAULT_SECTION_SEED:
				doc.append(
					"sections",
					{
						"section_key": key,
						"section_id": section_id,
						"section_register_id": register_id or "",
					},
				)
		# Tests may clear required scalars to exercise fail-closed from_conf.
		# section_id is Data in JSON; older sites may still treat it as a Link.
		doc.flags.ignore_mandatory = True
		doc.flags.ignore_links = True
		doc.save(ignore_permissions=True)
		frappe.clear_cache(doctype="DA Registry Config")

	settings = frappe.get_single("DA Services Settings")
	before = {field: settings.get(field) for field in values}
	before_config = {}
	before_sections = []
	if frappe.db.exists("DocType", "DA Registry Config"):
		cfg = frappe.get_single("DA Registry Config")
		before_config = {field: cfg.get(field) for field in config_scalars}
		before_sections = [
			{
				"section_key": r.section_key,
				"section_id": r.section_id,
				"section_register_id": r.section_register_id,
				"label": r.label,
			}
			for r in cfg.get("sections") or []
		]
	save_settings(values)
	save_config(config_scalars)
	try:
		yield
	finally:
		save_settings(before)
		if before_config is not None and frappe.db.exists("DocType", "DA Registry Config"):
			doc = frappe.get_single("DA Registry Config")
			doc.update(before_config)
			doc.set("sections", [])
			for row in before_sections:
				doc.append("sections", row)
			doc.flags.ignore_mandatory = True
			doc.save(ignore_permissions=True)
			frappe.clear_cache(doctype="DA Registry Config")


STAFF_TOKEN = "h.eyJpc3MiOiAiaHR0cHM6Ly9rYy5leGFtcGxlL3JlYWxtcy9zdGFmZiJ9.s"  # iss: a staff IAM realm


def staff_request(case, *, token: str | None = STAFF_TOKEN, csrf: str | None = "csrf-from-iam") -> None:
	"""Put a request of a staff IAM user in place for the test: the DA Registry HTTP client
	forwards its bearer token and CSRF value. Removed again when the test ends."""
	headers = {}
	if token:
		headers["Authorization"] = f"Bearer {token}"
	if csrf:
		headers["X-CSRF-Token"] = csrf
	frappe.local.request = Request(
		EnvironBuilder(path="/api/v1/da-services/profile/my_profile", headers=headers).get_environ()
	)
	case.addCleanup(setattr, frappe.local, "request", None)


@contextmanager
def as_user(user: str):
	"""Run the block signed in as `user`, then restore the previous session user."""
	previous = frappe.session.user
	frappe.set_user(user)
	try:
		yield
	finally:
		frappe.set_user(previous)
