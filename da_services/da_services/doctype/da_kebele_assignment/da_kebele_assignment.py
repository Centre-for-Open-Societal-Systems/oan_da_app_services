# Copyright (c) 2026, COSS - Centre for Open Societal Systems and contributors
# For license information, please see license.txt

"""DA Kebele Assignment: the FR-05 decision record (data-model 5.13).

States follow the portal: Proposed (drafted) → Validated (geofence in-boundary) →
Effective (applied), or Flagged (geofence out-of-bounds, needs an override), and
Superseded when a newer decision for the same DA replaces it. Only an Effective row is
a posting in force; a Flagged row is a pending decision that leaves the posting in force
untouched until a Supervisor overrides it. The DA Registry keeps the posting of record;
`registry_sync_state` says whether it has accepted this decision.

An Effective row also moves its user's DA Hierarchy node to its Region, Zone, Woreda and
Kebele (on insert and on any later save as Effective).
"""

import frappe
from frappe import _
from frappe.model.document import Document

from da_services.services.kebele_user_permissions import sync_user_permissions

LIVE_STATES = ("Proposed", "Validated", "Flagged", "Effective")
PENDING_STATES = ("Proposed", "Validated", "Flagged")
HIERARCHY = "DA Hierarchy"
# The area an Effective assignment copies onto its user's DA Hierarchy node.
AREA_FIELDS = ("region", "zone", "woreda", "kebele")


class DAKebeleAssignment(Document):
	def validate(self):
		kebele = frappe.db.get_value("DA Kebele", self.kebele, ["woreda", "is_active"], as_dict=True)
		if not kebele:
			frappe.throw(_("Kebele {0} is not in the DA Kebele master.").format(self.kebele))
		if not kebele.is_active and self.is_new():
			frappe.throw(_("Kebele {0} is inactive.").format(self.kebele))
		# Scope from the geo masters: Kebele -> Woreda -> Zone -> Region.
		self.woreda = kebele.woreda
		self.zone = frappe.db.get_value("DA Woreda", self.woreda, "zone") if self.woreda else None
		self.region = frappe.db.get_value("DA Zone", self.zone, "region") if self.zone else None
		self.client_op_id = (self.client_op_id or "").strip() or None  # NULL, so the unique index ignores it
		if self.is_new() and self.client_op_id:
			# Fast path with a clear message; the unique index on client_op_id is the guarantee.
			dup = frappe.db.get_value("DA Kebele Assignment", {"client_op_id": self.client_op_id}, "name")
			if dup:
				frappe.throw(
					_("Assignment {0} already exists for client_op_id {1}.").format(dup, self.client_op_id),
					frappe.DuplicateEntryError,
				)

	def after_insert(self):
		"""Supersede what this decision replaces.

		An Effective decision replaces every live row of the DA. A pending one (Flagged /
		Proposed / Validated) replaces only earlier pending rows, so the posting in force
		stays Effective until a Supervisor overrides the flag. The rows being replaced are
		read without a lock: two decisions for one DA saved at the same moment are not
		serialised.
		"""
		prior = self._supersede_prior()
		# User Permission on the Kebele; the superseded rows fire no hooks, so their users too.
		users = {self.user}
		if prior:
			users |= set(
				frappe.get_all("DA Kebele Assignment", filters={"name": ("in", prior)}, pluck="user")
			)
		for user in users:
			sync_user_permissions(user)
		self._notify_da()

	def _notify_da(self):
		"""Tell the DA about a new Effective or Flagged decision with a DA Notification.

		Best effort: a failure is logged and never fails the assignment.
		"""
		if self.state not in ("Effective", "Flagged") or not self.user:
			return
		from da_services.services.notifications import notify

		try:
			kebele_name = frappe.db.get_value("DA Kebele", self.kebele, "kebele_name") or self.kebele
			flagged = self.state == "Flagged"
			notify(
				self.user,
				kind="Assignment",
				title=(
					_("Assignment to {0} flagged").format(kebele_name)
					if flagged
					else _("Assigned to {0}").format(kebele_name)
				),
				body=(self.geofence_reason if flagged else self.reason) or None,
				href="/assignments",
				event="assignment_flagged" if flagged else "assignment_created",
				reference_doctype=self.doctype,
				reference_name=self.name,
				da_id=self.da_id,
			)
		except Exception:
			frappe.log_error(title=f"DA Kebele Assignment {self.name}: notification failed")

	def on_update(self):
		self._update_hierarchy()  # on insert too: Frappe runs on_update after after_insert
		if self.flags.in_insert:
			return  # after_insert has superseded, synced and notified
		before = self.get_doc_before_save()
		# A row moved to another state (e.g. Proposed -> Effective) supersedes and notifies as a
		# new row in that state would. Only on a change of state: any other save (an edit, a
		# workflow action) must not notify the DA again or supersede their newer pending rows.
		state_changed = bool(before) and before.state != self.state
		prior = self._supersede_prior() if state_changed else []
		users = {self.user}
		if prior:
			users |= set(
				frappe.get_all("DA Kebele Assignment", filters={"name": ("in", prior)}, pluck="user")
			)
		if before and before.user and before.user != self.user:
			users.add(before.user)
		for user in users:
			sync_user_permissions(user)
		if state_changed:
			self._notify_da()

	def _update_hierarchy(self):
		"""An Effective assignment moves its user's DA Hierarchy node to its area: Region, Zone,
		Woreda and Kebele. Saved (with the node's own hooks) only when something differs; a
		user with no node is left alone."""
		if self.state != "Effective" or not self.user:
			return
		name = frappe.db.get_value(HIERARCHY, {"user": self.user}, "name")
		if not name:
			return
		node = frappe.get_doc(HIERARCHY, name)
		area = {field: self.get(field) for field in AREA_FIELDS}
		if all(node.get(field) == value for field, value in area.items()):
			return
		node.update(area)
		node.save(ignore_permissions=True)

	def _update_hierarchy(self):
		"""An Effective assignment moves its user's DA Hierarchy node to its area: Region, Zone,
		Woreda and Kebele. Saved (with the node's own hooks) only when something differs; a
		user with no node is left alone."""
		if self.state != "Effective" or not self.user:
			return
		name = frappe.db.get_value(HIERARCHY, {"user": self.user}, "name")
		if not name:
			return
		node = frappe.get_doc(HIERARCHY, name)
		area = {field: self.get(field) for field in AREA_FIELDS}
		if all(node.get(field) == value for field, value in area.items()):
			return
		node.update(area)
		node.save(ignore_permissions=True)

	def _supersede_prior(self) -> list[str]:
		"""Mark the rows this decision replaces Superseded; returns their names."""
		if self.state not in LIVE_STATES:
			return []
		replace = LIVE_STATES if self.state == "Effective" else PENDING_STATES
		prior = frappe.get_all(
			"DA Kebele Assignment",
			filters={"user": self.user, "state": ("in", replace), "name": ("!=", self.name)},
			order_by="creation asc",
			pluck="name",
		)
		for name in prior:
			frappe.db.set_value(
				"DA Kebele Assignment",
				name,
				{"state": "Superseded", "superseded_by": self.name},
				update_modified=True,
			)
		if prior:
			self.db_set("supersedes", prior[-1], update_modified=False)
		return prior

	# def on_trash(self):
	# 	frappe.throw(_("Assignments are history; supersede them instead of deleting."))
