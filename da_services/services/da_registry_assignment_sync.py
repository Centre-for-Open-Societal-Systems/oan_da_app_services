"""Create a DA's DA Hierarchy node and RBAC and Kebele assignments from their DA Registry record.

Runs in the request (no background job) from the User ``after_insert`` and ``on_update``
hooks: when a User with ``da_registry_id`` set is created, and on every later save of one,
whichever field changed:

1. Sign in the Master Data Sync account (``services/utils.sync_account_login``), as the
   geo master sync does.
2. ``POST {da_registry_domain}/register-data/get_subject_record`` with
   ``subject_register_id`` = ``da_registry_form_register_id`` of DA Services Settings and
   ``subject_record_id`` = the User's ``da_registry_id``.
3. From the record, in this order:

   - the User's **DA Hierarchy** node: Region / Zone / Woreda / Kebele from the
     ``*_code`` fields, Designation from ``position`` (a DA Position code; left empty
     when DA Position has no such code), country not set, and the parent from
     ``reports_to`` (the User whose ``username`` it is), and the DA Record fields: Fayda ID
     from ``foundational_id`` and Specialisation (a DA_SPECIALISATION code) from
     ``specialisation``, and Reports To (the boss's DA-ID) from ``reports_to``. A boss with no
     node yet gets a group node under the root; a boss with no User yet leaves the node under
     the root, and the boss's own sync later moves it under them (every node whose Reports To
     is their DA-ID). Status from ``record_status``: ``ACTIVE`` is Active, any other value
     Inactive, and none leaves it as it is. Saving the node updates the hierarchy User
     Permissions on ``User`` (services/hierarchy_user_permissions.py);
   - a **DA RBAC Assignment**: role Development Agent, active, scope from ``region_code``
     / ``zone_code`` / ``woreda_code``, effective today. Skipped when the record has no
     ``region_code``;
   - a **DA Kebele Assignment** when the record has a ``kebele_code``: state Effective,
     mode Automatic, effective today. Inserting it supersedes the DA's earlier live
     Kebele assignments (see DA Kebele Assignment). When a Workflow is active on DA Kebele
     Assignment it is approved at once (``workflow_actions.auto_approve``): the DA Registry
     approved the DA before they were onboarded, so it does not wait in the approvals inbox.

An assignment that already says the same thing is not created again. An earlier active
Development Agent RBAC assignment this sync created for the User, with a different scope,
is made inactive, so a DA moved to another area does not keep the old one. Assignments
made by hand are left alone.

A failure (settings missing, login or registry refused, a code not in the geo masters,
...) never blocks saving the User: it is logged (Error Log "DA Registry assignment sync
failed"), shown as a message, and whatever this sync had created is rolled back.
"""

from __future__ import annotations

import frappe
from frappe import _
from frappe.utils import cint, today

from da_services.da_services.doctype.da_hierarchy.da_hierarchy import ACTIVE, INACTIVE, ROOT, ensure_root
from da_services.da_services.doctype.da_kebele_assignment.da_kebele_assignment import LIVE_STATES
from da_services.services import constants as C
from da_services.services import utils
from da_services.services.kebele_user_permissions import sync_user_permissions
from da_services.services.workflow_actions import auto_approve

API_NOTE = "it is created from api"
AUTO_APPROVE_REMARK = "Approved automatically: the DA Registry approved this DA before onboarding."
GET_SUBJECT_RECORD = "/register-data/get_subject_record"
RBAC = "DA RBAC Assignment"
KEBELE_ASSIGNMENT = "DA Kebele Assignment"
HIERARCHY = "DA Hierarchy"
# DA Hierarchy field -> DA Registry record key.
HIERARCHY_FIELDS = {
	"designation": "position",
	"region": "region_code",
	"zone": "zone_code",
	"woreda": "woreda_code",
	"kebele": "kebele_code",
}
_SAVEPOINT = "da_registry_assignment_sync"
_SYNCING = "in_da_registry_assignment_sync"  # frappe.flags key: a sync is running


class AssignmentSyncError(Exception):
	"""The registry record cannot be turned into assignments."""


# ---------------------------------------------------------------- hook


def on_user_update(doc, method=None) -> None:
	"""User ``after_insert`` and ``on_update``: sync every save of a User that has a DA-ID.

	On create Frappe runs ``after_insert`` and then ``on_update`` (with ``flags.in_insert``);
	the flag set here makes the second one skip, so the registry is asked once per save.
	The sync itself saves the User (a new RBAC assignment adds the role); ``_SYNCING`` makes
	that inner save skip too.
	"""
	if (
		method != "after_insert"
		and doc.flags.in_insert
		and doc.flags.pop("da_registry_synced_on_insert", False)
	):
		return  # on_update of an insert whose after_insert already synced
	da_id = (doc.get("da_registry_id") or "").strip()
	if not da_id or frappe.flags.get(_SYNCING):
		return
	if method == "after_insert":
		doc.flags.da_registry_synced_on_insert = True
	frappe.flags[_SYNCING] = True
	try:
		sync_user_assignments(doc.name, da_id)
	finally:
		frappe.flags[_SYNCING] = False


def sync_user_assignments(user: str, da_id: str, *, fetch=None) -> dict | None:
	"""Create the assignments for ``user`` from DA Registry record ``da_id``.

	Created in this order: the DA Hierarchy node, the RBAC assignment, the Kebele assignment.
	Returns ``{"hierarchy": name, "rbac": name | None, "kebele": name | None}`` (rbac /
	kebele None when nothing new was needed), or None when the sync failed; a failure is
	logged, shown, and rolled back.
	``fetch`` replaces the registry call (``fetch(da_id) -> record``), for tests.
	"""
	frappe.db.savepoint(_SAVEPOINT)
	try:
		record = (fetch or fetch_registry_record)(da_id)
		# In this order: the DA Hierarchy node, then the RBAC assignment, then the Kebele assignment.
		result = {
			"hierarchy": _ensure_hierarchy(user, record),
			"rbac": _ensure_rbac_assignment(user, record),
			"kebele": _ensure_kebele_assignment(user, record),
		}
	except Exception as exc:
		frappe.db.rollback(save_point=_SAVEPOINT)
		frappe.log_error(
			title="DA Registry assignment sync failed",
			message=f"user={user} da_registry_id={da_id}\n\n{frappe.get_traceback()}",
		)
		frappe.msgprint(
			_("Could not create the DA assignments from the DA Registry: {0}").format(_user_message(exc)),
			title=_("DA Registry"),
			indicator="orange",
			alert=True,
		)
		return None
	return result


def _user_message(exc: Exception) -> str:
	"""What the person saving the User is told. Settings and record problems are shown as
	they are; anything else (it can name internal hosts) points to the Error Log."""
	if isinstance(exc, AssignmentSyncError) or (
		isinstance(exc, utils.StaffAPIError) and exc.kind == "config"
	):
		return str(exc)
	if isinstance(exc, frappe.ValidationError):
		return frappe.utils.strip_html(str(exc))
	return _("see the Error Log")


# ---------------------------------------------------------------- registry


def fetch_registry_record(da_id: str) -> dict:
	"""The DA Registry record ``da_id`` (``response_payload`` of get_subject_record)."""
	settings = frappe.get_cached_doc(utils.SETTINGS_DOCTYPE)
	register_id = (settings.get("da_registry_form_register_id") or "").strip()
	tokens = utils.sync_account_login(
		also_required={
			"DA Registry Domain": settings.get("da_registry_domain"),
			"DA Registry Form Register ID": register_id,
		}
	)
	base_url = utils.base_url_from_domain(settings.get("da_registry_domain"), "DA Registry Domain")
	record = utils.post_staff_api(
		base_url + GET_SUBJECT_RECORD,
		{"subject_register_id": register_id, "subject_record_id": da_id},
		tokens=tokens,
		action="get the DA Registry record",
		timeout=cint(settings.get("da_registry_timeout_seconds")) or 20,
	)
	if not isinstance(record, dict) or not record:
		raise AssignmentSyncError(f"The DA Registry has no record {da_id}")
	return record


def _code(record: dict, key: str) -> str | None:
	value = str(record.get(key) or "").strip()
	return value or None


# ---------------------------------------------------------------- assignments


def _ensure_rbac_assignment(user: str, record: dict) -> str | None:
	"""The Development Agent RBAC assignment for the record's area; None if already in place,
	or when the record has no ``region_code`` (no RBAC assignment is made then)."""
	scope = {
		"region_scope": _code(record, "region_code"),
		"zone_scope": _code(record, "zone_code"),
		"woreda_scope": _code(record, "woreda_code"),
	}
	if not scope["region_scope"]:
		return None

	live = frappe.get_all(
		RBAC,
		filters={"user": user, "role": C.ROLE_DA, "active": 1},
		fields=["name", "notes", *scope],
	)
	if any(all((row.get(k) or None) == v for k, v in scope.items()) for row in live):
		return None
	# A DA moved to another area: end what this sync granted before, never a manual grant.
	for row in live:
		if (row.notes or "").strip() == API_NOTE:
			old = frappe.get_doc(RBAC, row.name)
			old.active = 0
			old.save(ignore_permissions=True)

	doc = frappe.get_doc(
		{
			"doctype": RBAC,
			"user": user,
			"role": C.ROLE_DA,
			"active": 1,
			**scope,
			"effective_from": today(),
			"notes": API_NOTE,
		}
	)
	doc.insert(ignore_permissions=True)
	return doc.name


def _ensure_kebele_assignment(user: str, record: dict) -> str | None:
	"""An Effective Kebele assignment when the record has a kebele_code; None otherwise."""
	kebele = _code(record, "kebele_code")
	if not kebele:
		return None
	# Same Kebele under the User's current DA-ID; a row under an old DA-ID is replaced, or a
	# later Effective row for the new DA-ID would not supersede it.
	da_id = frappe.db.get_value("User", user, "username")  # DA Kebele Assignment.da_id fetches it
	if frappe.db.exists(
		KEBELE_ASSIGNMENT, {"user": user, "kebele": kebele, "state": "Effective", "da_id": da_id}
	):
		return None
	doc = frappe.get_doc(
		{
			"doctype": KEBELE_ASSIGNMENT,
			"user": user,
			"kebele": kebele,
			"state": "Effective",
			"mode": "Automatic",
			"effective_date": today(),
			"reason": API_NOTE,
		}
	)
	doc.flags.skip_registry_push = True  # it comes from the registry record: nothing to send back
	doc.insert(ignore_permissions=True)
	auto_approve(doc, AUTO_APPROVE_REMARK)  # no-op without an active Workflow
	_supersede_other_da_ids(user, doc.name)
	return doc.name


def _supersede_other_da_ids(user: str, new_name: str) -> None:
	"""Supersede the User's live Kebele assignments made under another DA-ID.

	Inserting an Effective assignment supersedes the earlier live rows of the same
	``da_id`` only; when the User's DA-ID changed, their rows under the old one would stay
	Effective, and the User would keep the old Kebele's User Permission.
	"""
	new_da_id = frappe.db.get_value(KEBELE_ASSIGNMENT, new_name, "da_id")
	stale = frappe.get_all(
		KEBELE_ASSIGNMENT,
		filters={
			"user": user,
			"state": ("in", LIVE_STATES),
			"da_id": ("!=", new_da_id),
			"name": ("!=", new_name),
		},
		pluck="name",
	)
	for name in stale:
		frappe.db.set_value(KEBELE_ASSIGNMENT, name, {"state": "Superseded", "superseded_by": new_name})
	if stale:
		sync_user_permissions(user)


# ---------------------------------------------------------------- hierarchy


def _ensure_hierarchy(user: str, record: dict) -> str:
	"""Create or update ``user``'s DA Hierarchy node from the record. Returns its name."""
	ensure_root()
	values = {field: _code(record, key) for field, key in HIERARCHY_FIELDS.items()}
	# A position not in DA Position yet (before the Master Data sync) leaves designation empty.
	if values["designation"] and not frappe.db.exists("DA Position", values["designation"]):
		values["designation"] = None
	values.update(_da_record_values(record))
	values["reports_to"] = _code(record, "reports_to")
	values["parent_da_hierarchy"] = _boss_node(user, values["reports_to"]) or ROOT
	status = _node_status(record)
	if status:
		values["status"] = status
	if frappe.db.exists(HIERARCHY, {"user": user}):
		doc = frappe.get_doc(HIERARCHY, {"user": user})
		doc.update(values)
	else:
		doc = frappe.get_doc({"doctype": HIERARCHY, "user": user, **values})
	# A group when anyone reports to the user; a group stays one.
	doc.is_group = 1 if doc.is_group or _has_reports(user) else 0
	doc.save(ignore_permissions=True)
	adopt_waiting_reports(doc.name)
	return doc.name


def _node_status(record: dict) -> str | None:
	"""Active / Inactive from ``record_status`` (ACTIVE, INACTIVE, ARCHIVED); None without one."""
	value = (_code(record, "record_status") or "").upper()
	if not value:
		return None
	return ACTIVE if value == "ACTIVE" else INACTIVE


def adopt_waiting_reports(node: str) -> list[str]:
	"""Move under ``node`` every node whose Reports To is its user's DA-ID and that sits
	elsewhere, as when a DA logged in before their boss had a User. Returns the moved nodes.

	A node above ``node`` is left where it is: moving it under ``node`` would make a loop.
	"""
	row = frappe.db.get_value(HIERARCHY, node, ["user", "lft", "rgt", "is_group"], as_dict=True)
	da_id = row and frappe.db.get_value("User", row.user, "username")
	if not da_id:
		return []
	waiting = frappe.get_all(
		HIERARCHY,
		filters={"reports_to": da_id, "parent_da_hierarchy": ("!=", node), "name": ("!=", node)},
		fields=["name", "lft", "rgt"],
	)
	waiting = [w for w in waiting if not (w.lft < row.lft and w.rgt > row.rgt)]
	if not waiting:
		return []
	if not row.is_group:
		boss = frappe.get_doc(HIERARCHY, node)
		boss.is_group = 1
		boss.save(ignore_permissions=True)
	for w in waiting:
		child = frappe.get_doc(HIERARCHY, w.name)
		child.parent_da_hierarchy = node
		child.save(ignore_permissions=True)
	return [w.name for w in waiting]


def _da_record_values(record: dict) -> dict:
	"""The node's DA Record fields, which the DA's My Teams list reads (da_service.list_my_team).

	farmer_count is not one of them: the daily hierarchy farmer count sync sets it.
	"""
	return {
		"fayda_id": _code(record, "foundational_id"),
		"mobile_number": _code(record, "mobile_number"),
		"specialisation": _code(record, "specialisation"),
	}


def _boss_node(user: str, reports_to: str | None) -> str | None:
	"""The User id of the User whose ``username`` is ``reports_to``, for ``parent_da_hierarchy``.

	A DA Hierarchy node is named by its user, so the boss's User id is also their node's
	name. The node is made a group (created under the root when missing) so the DA can sit
	under it. None when ``reports_to`` is empty, names no User, or names the DA themself.
	"""
	if not reports_to:
		return None
	boss_user_id = frappe.db.get_value("User", {"username": reports_to}, "name")
	if not boss_user_id or boss_user_id == user:
		return None
	if not frappe.db.exists(HIERARCHY, boss_user_id):
		frappe.get_doc(
			{"doctype": HIERARCHY, "user": boss_user_id, "is_group": 1, "parent_da_hierarchy": ROOT}
		).insert(ignore_permissions=True)
	elif not frappe.db.get_value(HIERARCHY, boss_user_id, "is_group"):
		node = frappe.get_doc(HIERARCHY, boss_user_id)
		node.is_group = 1
		node.save(ignore_permissions=True)
	return boss_user_id


def _has_reports(user: str) -> bool:
	node = frappe.db.get_value(HIERARCHY, {"user": user})
	return bool(node and frappe.db.exists(HIERARCHY, {"parent_da_hierarchy": node}))
