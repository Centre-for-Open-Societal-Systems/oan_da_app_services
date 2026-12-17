"""Access rules and generic list / get / create / update plumbing for KB content.

Who may do what (checked in the backend on every call; hiding a card in the UI is not
authorization):

* Read:  any DA Services role. A reader sees only *Published* items, and only items whose
  audience covers them: no audience rows = everyone; otherwise at least one Region / Zone /
  Woreda row must lie inside, or above, one of the user's own grants.
* Write: OAN Administrator, Supervisor, Executive, System Manager. Writers see every
  audience, every Published item, and the Draft / Archived items whose ``owner`` their User
  Permissions on ``User`` allow: their own and their DA Hierarchy team's
  (services/hierarchy_user_permissions.py). A writer with no User Permission on ``User``, and
  Administrator, is not limited, as in Frappe. Communications Officer is read only.

An item the caller may not see is answered with "not found", not "forbidden", so its
existence is not revealed.
"""

from __future__ import annotations

import json

import frappe
from frappe import _

from da_services.services import constants as C
from da_services.services.utils import permitted_geo_values, user_full_names
from da_services.utils.permissions import granted_areas, require_permission

MAX_PAGE_LENGTH = 100
STATUSES = ("Draft", "Published", "Archived")
SCOPE_FIELDS = ("region", "zone", "woreda")
# Who created and last changed an item, and when; add_audit adds the two full names.
AUDIT_FIELDS = ["owner", "creation", "modified", "modified_by"]


# ---- request helpers -------------------------------------------------------------------


def read_ctx(doctype: str) -> None:
	require_permission(doctype, "read")


def write_ctx(doctype: str) -> None:
	require_permission(doctype, "write")


def is_writer(doctype: str) -> bool:
	"""An editor of `doctype` (its `write` permission) sees every status and audience; Draft and
	Archived items only as ``unpublished_owners`` allows."""
	return frappe.has_permission(doctype, "write", user=frappe.session.user)


def unpublished_owners(user: str | None = None) -> set[str] | None:
	"""The owners whose Draft / Archived items ``user`` may see: the Users their User Permissions
	on ``User`` allow (themselves and their DA Hierarchy team), and always themselves. None is no
	limit: Administrator, or a user with no User Permission on ``User``."""
	user = user or frappe.session.user
	if user == "Administrator":
		return None
	allowed = permitted_geo_values(user, "User")
	return {user, *allowed} if allowed else None


def _unpublished_visible(row, owners: set[str] | None) -> bool:
	return row.status == "Published" or owners is None or row.owner in owners


def add_can_archive(doctype: str, items: list[dict]) -> list[dict]:
	"""Give each item (which already has ``owner``) ``can_archive``: the caller is a writer of
	``doctype`` and the item's owner is one ``unpublished_owners`` allows (always true for a
	writer it does not limit). A reader gets false."""
	writer = is_writer(doctype)
	owners = unpublished_owners() if writer else None
	for item in items:
		item["can_archive"] = writer and (owners is None or item.get("owner") in owners)
	return items


def clamp_page(limit, start) -> tuple[int, int]:
	try:
		limit, start = int(limit), int(start)
	except TypeError, ValueError:
		frappe.throw(_("limit and start must be whole numbers."), frappe.ValidationError)
	return max(1, min(limit, MAX_PAGE_LENGTH)), max(0, start)


def request_body(kwargs: dict) -> dict:
	"""JSON body when there is one, else the call's form values (framework keys dropped)."""
	request = getattr(frappe.local, "request", None)
	data = (request.get_json(silent=True) if request is not None else None) or {}
	if not isinstance(data, dict):
		frappe.throw(_("Request body must be a JSON object."), frappe.ValidationError)
	if not data:
		data = {k: v for k, v in kwargs.items() if k not in ("cmd", "_", "sid")}
	return data


def not_found(doctype: str, name: str):
	frappe.throw(_("{0} {1} not found.").format(_(doctype), name), frappe.DoesNotExistError)


# ---- audience --------------------------------------------------------------------------


def _reach() -> set[str]:
	"""Every area the user's grants touch: the grants, everything below them, and the
	ancestors above them (content aimed at a Region reaches a Woreda user inside it)."""
	# Narrowest grant wins: the Region on an assignment that also names a Zone or Woreda is
	# context, not a grant of the Region.
	areas = granted_areas()
	grants = set(areas["zones"]) | set(areas["woredas"]) or set(areas["regions"])
	if not grants:
		return set()
	parent: dict[str, str | None] = {}
	children: dict[str, list[str]] = {}
	# The geo masters: RBAC scopes and KB Audience Scope rows both link to them.
	for doctype, parent_field in (("DA Zone", "region"), ("DA Woreda", "zone"), ("DA Kebele", "woreda")):
		for row in frappe.get_all(doctype, fields=["name", parent_field], limit_page_length=0):
			up = row.get(parent_field)
			parent[row.name] = up
			if up:
				children.setdefault(up, []).append(row.name)
	reach, stack = set(grants), list(grants)
	while stack:  # descendants
		for child in children.get(stack.pop(), []):
			if child not in reach:
				reach.add(child)
				stack.append(child)
	for g in grants:  # ancestors
		p, hops = parent.get(g), 0
		while p and p not in reach and hops < 10:
			reach.add(p)
			p, hops = parent.get(p), hops + 1
	return reach


def _audience_rows(doctype: str, names: list[str]) -> dict[str, list[dict]]:
	if not names:
		return {}
	rows = frappe.get_all(
		"KB Audience Scope",
		filters={"parenttype": doctype, "parent": ("in", names)},
		fields=["parent", "region", "zone", "woreda"],
	)
	out: dict[str, list[dict]] = {}
	for r in rows:
		out.setdefault(r.parent, []).append(r)
	return out


def _in_audience(rows: list[dict], reach: set[str]) -> bool:
	if not rows:
		return True
	for r in rows:
		narrowest = r.get("woreda") or r.get("zone") or r.get("region")
		if narrowest and narrowest in reach:
			return True
	return False


def visible_names(doctype: str, names: list[str]) -> set[str]:
	"""Subset of `names` this reader's audience covers."""
	if is_writer(doctype):
		return set(names)
	rows, reach = _audience_rows(doctype, names), _reach()
	return {n for n in names if _in_audience(rows.get(n, []), reach)}


# ---- generic operations ----------------------------------------------------------------


def list_items(
	doctype: str,
	*,
	fields: list[str],
	search_fields: tuple[str, ...],
	category=None,
	source=None,
	status=None,
	search=None,
	extra_filters: dict | None = None,
	limit=20,
	start=0,
) -> tuple[list[dict], dict]:
	limit, start = clamp_page(limit, start)
	filters: dict = dict(extra_filters or {})
	if category:
		filters["category"] = category
	if source:
		filters["source"] = source
	if is_writer(doctype):
		if status:
			if status not in STATUSES:
				frappe.throw(
					_("status must be one of {0}.").format(", ".join(STATUSES)), frappe.ValidationError
				)
			filters["status"] = status
	else:
		filters["status"] = "Published"
	or_filters = None
	if search:
		like = f"%{str(search).strip()[:100]}%"
		or_filters = [[doctype, f, "like", like] for f in search_fields]

	rows = frappe.get_all(
		doctype,
		filters=filters,
		or_filters=or_filters,
		fields=list(dict.fromkeys([*fields, "status", "owner"])),
		order_by="published_on desc, modified desc",
	)
	if is_writer(doctype):
		# Draft / Archived: only the owners the writer's User Permissions on User allow.
		owners = unpublished_owners()
		rows = [r for r in rows if _unpublished_visible(r, owners)]
	else:
		allowed = visible_names(doctype, [r.name for r in rows])
		rows = [r for r in rows if r.name in allowed]
	total = len(rows)
	page = rows[start : start + limit]
	return page, {"count": len(page), "total": total, "limit": limit, "start": start}


def get_item(doctype: str, name: str):
	if not frappe.db.exists(doctype, name):
		not_found(doctype, name)
	doc = frappe.get_doc(doctype, name)
	if is_writer(doctype):
		if not _unpublished_visible(doc, unpublished_owners()):
			not_found(doctype, name)
	elif doc.status != "Published" or name not in visible_names(doctype, [name]):
		not_found(doctype, name)
	return doc


def parse_scopes(value) -> list[dict]:
	if isinstance(value, str):
		try:
			value = json.loads(value)
		except ValueError:
			frappe.throw(_("audience_scopes must be JSON."), frappe.ValidationError)
	if not isinstance(value, list):
		frappe.throw(_("audience_scopes must be a list."), frappe.ValidationError)
	out = []
	for row in value:
		if not isinstance(row, dict):
			frappe.throw(_("Each audience scope must be an object."), frappe.ValidationError)
		out.append({k: row.get(k) or None for k in SCOPE_FIELDS})
	return out


def apply_fields(doc, data: dict, scalar_fields: tuple[str, ...], table_fields: dict[str, tuple[str, ...]]):
	"""Copy only whitelisted keys onto the doc. A table key replaces the whole table."""
	for f in scalar_fields:
		if f in data:
			doc.set(f, data[f])
	for table, allowed in table_fields.items():
		if table not in data:
			continue
		rows = data[table]
		if table == "audience_scopes":
			rows = parse_scopes(rows)
		elif not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
			frappe.throw(_("{0} must be a list of objects.").format(table), frappe.ValidationError)
		doc.set(table, [])
		for r in rows:
			doc.append(table, {k: r.get(k) for k in allowed})


def serialize_scopes(doc) -> list[dict]:
	return [{k: r.get(k) for k in SCOPE_FIELDS} for r in doc.get("audience_scopes") or []]


def add_audit(items: list[dict]) -> list[dict]:
	"""Give each item (which already has AUDIT_FIELDS) ``owner_full_name`` and
	``modified_by_full_name``: the User's full name, or None when it has none."""
	names = user_full_names({item.get(f) for item in items for f in ("owner", "modified_by")})
	for item in items:
		item["owner_full_name"] = names.get(item.get("owner"))
		item["modified_by_full_name"] = names.get(item.get("modified_by"))
	return items
