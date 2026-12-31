"""Agent ↔ Kebele assignment: assign / reassign (FSD FR-05; DA-37, DA-38).

What is ours and what is not:

- The DA's posting of record lives in the DA Registry. We read it (`list_das`,
  `get_da`) and, when a Supervisor assigns a Kebele here, push the decision back
  (`push_lifecycle_outcome`, transition Transfer). If the registry cannot take it the
  row stays `registry_sync_state = Failed` with the error; the Registry Sync screen
  (DA-36) retries.
- `DA Kebele Assignment` is the decision record: who, when, why, farmer-association
  mode, geofence result, and the chain of superseded rows. Only an Effective row is a
  posting in force; a Flagged row is a pending decision shown next to it.
- Farmer counts come from the registry projection (`farmer_count`) until the Farmer
  Registry link exists; households are unknown today and returned as null.
- Geofence: the geo masters (DA Region / Zone / Woreda / Kebele) hold no boundaries, so
  the result is always "Not checked", recorded, not blocking.

Consistency: the decision (new row + supersessions) is committed before the registry push and the notification, which are best-effort and
recorded on the row; a failure there never loses the decision.

Scope: Supervisor acts within their Woreda, Executive reads their Region, Admin all;
a DA reads their own row only.
"""

from __future__ import annotations

import frappe
from frappe import _
from frappe.utils import getdate

from da_services.integrations.da_registry.client import (
	DARegistryContractPending,
	DARegistryUnavailable,
)
from da_services.services import geo
from da_services.utils import geofence
from da_services.utils.permissions import require_permission

ASSIGNMENT_FIELDS = [
	"name",
	"da_id",
	"kebele",
	"state",
	"mode",
	"effective_date",
	"reason",
	"is_system_generated",
	"assigned_by",
	"region",
	"zone",
	"woreda",
	"geofence_result",
	"geofence_reason",
	"supersedes",
	"superseded_by",
	"registry_sync_state",
	"registry_reference",
	"registry_error",
	"client_op_id",
	"modified",
]


# -- master data ------------------------------------------------------------------


def areas(*, level: str | None = None, parent: str | None = None, q: str | None = None) -> list[dict]:
	"""Active geo master rows of one level (Region, Zone, Woreda or Kebele)."""
	return geo.list_masters(level=level, parent=parent, q=q)


# -- rows ---------------------------------------------------------------------------


def _resolve_officer_scope(woreda: str | None) -> tuple[str | None, str | None]:
	"""(woreda, region) to list: the Woreda asked for. Required."""
	if not woreda:
		frappe.throw(_("woreda is required."), frappe.ValidationError)
	if not frappe.db.exists("DA Woreda", woreda):
		frappe.throw(_("{0} is not a Woreda in the geography masters.").format(woreda))
	return woreda, None


def serialize(doc) -> dict:
	out = {f: doc.get(f) for f in ASSIGNMENT_FIELDS}
	for f in ("effective_date", "modified"):
		if out.get(f) is not None and hasattr(out[f], "isoformat"):
			out[f] = out[f].isoformat()
	return out


# -- assign / reassign ----------------------------------------------------------------


def _replayed(client_op_id):
	"""The same device operation landed from a parallel request: answer with its row."""
	existing = client_op_id and frappe.db.get_value(
		"DA Kebele Assignment", {"client_op_id": client_op_id}, "name"
	)
	if not existing:
		raise
	return serialize(frappe.get_doc("DA Kebele Assignment", existing))


def assign(
	*,
	da_id: str,
	kebele: str,
	effective_date=None,
	reason: str | None = None,
	mode: str = "Automatic",
	da_location: dict | None = None,
	client_op_id: str | None = None,
	push_to_registry: bool = True,
) -> dict:
	"""Assign or reassign a DA to a Kebele with geofence validation (DA-38).

	``push_to_registry=False`` saves an Effective row without sending its Kebele to the DA
	Registry (seed data, made with no caller tokens).
	"""
	require_permission("DA Kebele Assignment", "create")
	if not da_id or not kebele:
		frappe.throw(_("da_id and kebele are required."), frappe.ValidationError)
	if mode not in ("Automatic", "Manual"):
		frappe.throw(_("mode must be Automatic or Manual."), frappe.ValidationError)
	client_op_id = (client_op_id or "").strip() or None

	loc = dict(da_location or {})
	if loc.get("lat") is not None or loc.get("lng") is not None:
		try:
			loc["lat"], loc["lng"] = geofence.validate_coordinates(loc.get("lat"), loc.get("lng"))
		except ValueError as exc:
			frappe.throw(_("da_location: {0}.").format(exc), frappe.ValidationError)

	if client_op_id:
		existing = frappe.db.get_value("DA Kebele Assignment", {"client_op_id": client_op_id}, "name")
		if existing:
			return serialize(frappe.get_doc("DA Kebele Assignment", existing))

	# The assignment belongs to the User whose username is this DA-ID.
	user = frappe.db.get_value("User", {"username": da_id}, "name")
	if not user:
		frappe.throw(
			_("No user has username (DA-ID) {0}; set it on the DA's User before assigning a Kebele.").format(
				da_id
			),
			frappe.ValidationError,
		)

	area = frappe.db.get_value("DA Kebele", kebele, ["is_active", "kebele_name"], as_dict=True)
	if not area or not area.is_active:
		frappe.throw(_("{0} is not an active Kebele in the geography masters.").format(kebele))
	# Scope: the officer's User Permissions (DA Woreda, through DA Kebele.woreda) must
	# reach the Kebele. The row itself is inserted with ignore_permissions below.
	require_permission("DA Kebele", "read", doc=kebele)

	# The geo masters hold no Kebele boundary: the check records "Not checked".
	result, why = geofence.check(loc.get("lat"), loc.get("lng"), None, area.kebele_name)
	state = "Flagged" if result == geofence.OUT_OF_BOUNDS else "Effective"

	doc = frappe.get_doc(
		{
			"doctype": "DA Kebele Assignment",
			"user": user,
			"da_id": da_id,
			"kebele": kebele,
			"state": state,
			"mode": mode,
			"effective_date": getdate(effective_date) if effective_date else getdate(),
			"reason": reason,
			"assigned_by": frappe.session.user,
			"geofence_result": result,
			"geofence_reason": why,
			"da_lat": loc.get("lat"),
			"da_lng": loc.get("lng"),
			"registry_sync_state": "Not sent",
			"client_op_id": client_op_id,
		}
	)
	doc.flags.skip_registry_push = not push_to_registry
	try:
		doc.insert(ignore_permissions=True)
	except frappe.DuplicateEntryError:
		return _replayed(client_op_id)
	except frappe.UniqueValidationError:
		return _replayed(client_op_id)
	frappe.db.commit()  # nosemgrep: frappe-semgrep-rules.rules.frappe-manual-commit

	doc.reload()
	return serialize(doc)
