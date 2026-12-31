"""Farmer Assignment: assign a farmer to a Development Agent posted to the farmer's Kebele.

The Assign Farmer form sends Region, Zone, Woreda, Kebele, the agent and the farmer. The
record is inserted with the caller's permissions: Frappe checks the DocPerm (create) and the
caller's User Permissions on the geo Links, so a Supervisor can only assign within their own
area. The DocType controller checks the geo chain, that the agent is posted to the Kebele,
and that the farmer is not already assigned to that agent.
"""

from __future__ import annotations

import frappe
from frappe import _

DOCTYPE = "Farmer Assignment"
FIELDS = (
	"name",
	"region",
	"zone",
	"woreda",
	"kebele",
	"agent",
	"da_id",
	"agent_name",
	"farmer_id",
	"farmer_name",
	"assigned_by",
	"assigned_at",
)
REQUIRED = ("region", "zone", "woreda", "kebele", "farmer_id")
FILTERS = ("region", "zone", "woreda", "kebele", "agent", "da_id", "farmer_id")


def create_farmer_assignment(values: dict) -> dict:
	"""Insert one Farmer Assignment; returns it as ``_as_dict``.

	``values``: region, zone, woreda, kebele, farmer_id (required), farmer_name, and the agent
	as ``agent`` (User) or ``da_id`` (the agent's DA-ID, User.username).
	"""
	values = {k: (str(v).strip() if v is not None else "") for k, v in values.items()}
	missing = [k for k in REQUIRED if not values.get(k)]
	if not (values.get("agent") or values.get("da_id")):
		missing.append("agent or da_id")
	if missing:
		frappe.throw(_("Missing required fields: {0}.").format(", ".join(missing)), frappe.ValidationError)

	doc = frappe.get_doc(
		{
			"doctype": DOCTYPE,
			"region": values["region"],
			"zone": values["zone"],
			"woreda": values["woreda"],
			"kebele": values["kebele"],
			"agent": values.get("agent") or _agent_of(values["da_id"]),
			"farmer_id": values["farmer_id"],
			"farmer_name": values.get("farmer_name") or None,
		}
	)
	doc.insert()  # DocPerm create + User Permissions on the geo Links
	return _as_dict(doc)


def list_farmer_assignments(*, limit: int = 50, start: int = 0, search: str | None = None, **filters) -> dict:
	"""The Farmer Assignments the caller may read, newest first.

	``filters``: any of FILTERS, exact match. ``search`` matches farmer name / ID, agent name
	or DA-ID. Returns ``{"assignments": [...], "total": int}``.
	"""
	where = {k: v for k, v in filters.items() if k in FILTERS and v not in (None, "")}
	or_filters = None
	if search := (search or "").strip():
		like = ("like", f"%{search}%")
		or_filters = {"farmer_name": like, "farmer_id": like, "agent_name": like, "da_id": like}
	rows = frappe.get_list(
		DOCTYPE,
		filters=where,
		or_filters=or_filters,
		fields=list(FIELDS),
		order_by="creation desc",
		start=start,
		page_length=limit,
	)
	total = len(frappe.get_list(DOCTYPE, filters=where, or_filters=or_filters, pluck="name", limit=0))
	return {"assignments": [_as_dict(row) for row in rows], "total": total}


def _agent_of(da_id: str) -> str:
	user = frappe.db.get_value("User", {"username": da_id})
	if not user:
		frappe.throw(_("No agent has DA-ID {0}.").format(da_id), frappe.ValidationError)
	return user


def _as_dict(row) -> dict:
	out = {field: row.get(field) for field in FIELDS}
	out["id"] = out.pop("name")
	if out["assigned_at"] is not None:
		out["assigned_at"] = str(out["assigned_at"])
	return out
