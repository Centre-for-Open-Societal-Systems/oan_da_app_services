"""Seed data created on install and refreshed on migrate.

Only configuration the specification names explicitly lives here, so a fresh site is
usable rather than empty. Everything is idempotent: migrate runs it again on every
deploy and must never duplicate or clobber operator changes.
"""

import frappe
from frappe.core.doctype.user import user as user_module

from da_services.da_services.doctype.da_hierarchy.da_hierarchy import set_missing_titles
from da_services.da_settings.doctype.da_clients.da_clients import ensure_default_clients
from da_services.integrations.da_registry import client as da_registry
from da_services.services import constants as C
from da_services.services.constants import NOT_ASSIGNED_KEBELE
from da_services.services.da_registry_config import DEFAULT_SECTION_SEED
from da_services.tests.da_registry_mock import MockDARegistryClient

# Languages the portal offers besides English. Frappe ships them disabled, and a request's
# Accept-Language is matched only against enabled languages.
PORTAL_LANGUAGES = ("am",)

# User's title_field (Property Setter): the DA-ID.
USER_TITLE_FIELD = "username"

# (role name, desk_access). The DA works from the mobile app and the v1 API, so Desk is
# off for that role; widening it later is a one-line change but should be a deliberate
# decision because it exposes every doctype the role holds a DocPerm on.
ROLES = [
	(C.ROLE_DA, 0),
	(C.ROLE_SUPERVISOR, 1),
	(C.ROLE_EXECUTIVE, 1),
	(C.ROLE_ADMIN, 1),
	(C.ROLE_COMMS, 1),
	(C.ROLE_DASHBOARD_VIEWER, 0),
]


# Portal sidebar (frontend lib/rbac.ts NAV_GROUPS, FSD 2.4): (route, label, roles), in
# order. Seeded into DA Portal Menu Item; admins edit the records after that.
_ALL = (C.ROLE_DA, C.ROLE_SUPERVISOR, C.ROLE_EXECUTIVE, C.ROLE_ADMIN, C.ROLE_COMMS)
_OFFICERS = (C.ROLE_SUPERVISOR, C.ROLE_EXECUTIVE, C.ROLE_ADMIN)
PORTAL_MENU = (
	("/dashboard", "Dashboard", _ALL),
	("/farmers", "Farmers", (C.ROLE_DA, C.ROLE_SUPERVISOR, C.ROLE_EXECUTIVE)),
	("/beneficiaries", "Beneficiaries", (C.ROLE_DA, C.ROLE_SUPERVISOR, C.ROLE_ADMIN)),
	("/grievances", "Grievances", (C.ROLE_DA, C.ROLE_SUPERVISOR, C.ROLE_ADMIN)),
	("/my-teams", "My Teams", (C.ROLE_DA,)),
	("/agents", "Agents", _OFFICERS),
	("/visits", "Visits", (C.ROLE_SUPERVISOR,)),
	("/assignments", "Assignments", (C.ROLE_SUPERVISOR,)),
	# Desk Workflow Approvals (PCR Admin; Kebele Assignment may include Supervisor)
	("/approvals", "Approvals", (C.ROLE_SUPERVISOR, C.ROLE_ADMIN)),
	("/registry-sync", "Registry Sync", (C.ROLE_ADMIN,)),
	("/feedback", "Feedback", (C.ROLE_DA, C.ROLE_SUPERVISOR, C.ROLE_ADMIN)),
	("/knowledge", "Knowledge", _ALL),
	("/broadcast", "Broadcast", (C.ROLE_DA, C.ROLE_COMMS, C.ROLE_ADMIN)),
	("/alerts", "Alerts", (C.ROLE_COMMS, C.ROLE_ADMIN, C.ROLE_SUPERVISOR)),
	("/performance", "Performance", (C.ROLE_DA, C.ROLE_SUPERVISOR)),
	("/surveys", "Surveys", (C.ROLE_DA, C.ROLE_SUPERVISOR, C.ROLE_EXECUTIVE, C.ROLE_ADMIN)),
	("/admin/users", "Users", (C.ROLE_ADMIN,)),
	("/admin/reports", "Reports", _OFFICERS),
	("/admin/settings", "Settings", (C.ROLE_ADMIN,)),
)


def after_install():
	ensure_default_clients()
	seed_roles()
	seed_not_assigned_kebele()
	seed_portal_menu()
	set_user_title_field()
	enable_portal_languages()


def after_migrate():
	seed_roles()
	seed_not_assigned_kebele()
	seed_portal_menu()
	set_user_title_field()
	set_missing_titles()
	enable_portal_languages()


def enable_portal_languages():
	"""Enable the portal's languages, so `Accept-Language: am` gets the messages of translations/am.csv."""
	for code in PORTAL_LANGUAGES:
		if frappe.db.exists("Language", {"name": code, "enabled": 0}):
			language = frappe.get_doc("Language", code)
			language.enabled = 1
			language.save(ignore_permissions=True)


def set_user_title_field():
	"""User's title is its username (the DA-ID): a Property Setter, written only when it differs."""
	from frappe.custom.doctype.property_setter.property_setter import make_property_setter

	current = frappe.db.get_value(
		"Property Setter",
		{"doc_type": "User", "doctype_or_field": "DocType", "property": "title_field"},
		"value",
	)
	if current != USER_TITLE_FIELD:
		make_property_setter("User", None, "title_field", USER_TITLE_FIELD, "Data", for_doctype=True)


def seed_portal_menu():
	"""Create the portal menu items that are missing (matched by route).

	An existing item is left as it is, so changes made in Desk survive migrate.
	"""
	existing = set(frappe.get_all("DA Portal Menu Item", pluck="route"))
	for sequence, (route, label, roles) in enumerate(PORTAL_MENU, start=1):
		if route in existing:
			continue
		frappe.get_doc(
			{
				"doctype": "DA Portal Menu Item",
				"route": route,
				"label": label,
				"sequence": sequence * 10,
				"enabled": 1,
				"roles": [{"role": role} for role in roles],
			}
		).insert(ignore_permissions=True)


def seed_not_assigned_kebele():
	"""Create the "Not Assigned" DA Kebele when it is missing.

	It has no Woreda, so it is inserted without the mandatory check. It is inactive:
	the geo master sync only deactivates active rows Master Data does not list, so an
	inactive row is left alone, and active-only pickers do not offer it.
	"""
	if frappe.db.exists("DA Kebele", NOT_ASSIGNED_KEBELE):
		return
	frappe.get_doc(
		{
			"doctype": "DA Kebele",
			"kebele_code": NOT_ASSIGNED_KEBELE,
			"kebele_name": NOT_ASSIGNED_KEBELE,
			"is_active": 0,
		}
	).insert(ignore_permissions=True, ignore_mandatory=True)


def before_tests():
	"""Disable Frappe's user-creation throttle for this process, and put the tests' DA
	Registry in place of the real one.

	``User.before_insert`` rejects the 61st User created in a 60-minute window.
	The suite inserts one user per role fixture. On a fresh CI database, and on
	any rerun inside that window, later tests die in ``setUp`` with
	``ValidationError: Throttled``.

	``frappe.init`` reloads site config from disk, so writing
	``frappe.conf.throttle_user_limit`` does not survive the first test. Replace
	the checker itself for the rest of the process.
	"""
	user_module.throttle_user_creation = lambda: None
	# The suite calls no DA Registry: get_client() answers with the tests' in-memory one.
	da_registry.test_double = MockDARegistryClient.shared
	seed_da_registry_config_for_tests()


def seed_da_registry_config_for_tests():
	"""Fill Settings host + Config buckets/sections so ``get_config()`` works under tests.

	``get_config()`` reads domain/register/tab from DA Services Settings and buckets/sections
	from DA Registry Config. CI sites start with blank Settings, so mapper ``section_id()``
	and Approve sync fail closed without this seed.
	"""
	settings_defaults = {
		"da_registry_domain": "https://staff-da.example",
		"da_registry_form_register_id": "6f1c2d8e-4a7b-4c3e-9d2f-8b5a1e7c3f90",
		"da_registry_tab_id": "da_details_tab",
	}
	if frappe.db.exists("DocType", "DA Services Settings"):
		settings = frappe.get_single("DA Services Settings")
		settings_changed = False
		for field, value in settings_defaults.items():
			if not str(settings.get(field) or "").strip():
				settings.set(field, value)
				settings_changed = True
		if settings_changed:
			settings.save(ignore_permissions=True)
			frappe.clear_cache(doctype="DA Services Settings")

	if not frappe.db.exists("DocType", "DA Registry Config"):
		frappe.db.commit()
		return

	doc = frappe.get_single("DA Registry Config")
	changed = False
	defaults = {
		"document_bucket": "documents",
		"import_bucket": "import-files",
	}
	for field, value in defaults.items():
		current = doc.get(field)
		if not str(current or "").strip():
			doc.set(field, value)
			changed = True
	if not doc.get("sections"):
		for key, section_id, register_id in DEFAULT_SECTION_SEED:
			doc.append(
				"sections",
				{
					"section_key": key,
					"section_id": section_id,
					"section_register_id": register_id or "",
				},
			)
		changed = True
	if changed:
		doc.save(ignore_permissions=True)
		frappe.clear_cache(doctype="DA Registry Config")
	frappe.db.commit()


def seed_roles():
	"""Create the DA Services roles if missing and enforce their Desk access.

	Another app on the bench may have created a role with the same name first
	(oan_auth_service seeds roles too, with Frappe's default desk_access = 1), so the
	spec-defined desk_access is applied to existing rows as well; nothing else on an
	existing role is touched.
	"""
	for role_name, desk_access in ROLES:
		if frappe.db.exists("Role", role_name):
			if frappe.db.get_value("Role", role_name, "desk_access") != desk_access:
				frappe.db.set_value("Role", role_name, "desk_access", desk_access, update_modified=False)
			continue
		role = frappe.new_doc("Role")
		role.role_name = role_name
		role.desk_access = desk_access
		role.is_custom = 0
		role.insert(ignore_permissions=True)
	frappe.db.commit()
