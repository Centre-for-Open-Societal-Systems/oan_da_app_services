# Copyright (c) 2026, COSS - Centre for Open Societal Systems and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import format_time, get_datetime, get_fullname, getdate, now_datetime

from da_services.services import storage
from da_services.services import visit_specializations as spec_svc
from da_services.services.notifications import notify, notify_da
from da_services.services.utils import is_schedule_past
from da_services.utils.parsers import parse_time

PLANNED = "Planned"
CONFIRMED = "Confirmed"
IN_PROGRESS = "In progress"
COMPLETE = "Physical Visit Complete"
MISSED = "Missed"
CANCELLED = "Cancelled"
SUPERSEDED = "Superseded"

# HLD 9.4 / FSD 3.6: what a visit may move to from each state. Terminal states have no exits.
# Planned/Confirmed may go straight to Complete when outcome is submitted without start_visit.
# Missed may only move to Superseded when the visit is rescheduled.
TRANSITIONS = {
	PLANNED: {CONFIRMED, IN_PROGRESS, COMPLETE, MISSED, CANCELLED, SUPERSEDED},
	CONFIRMED: {IN_PROGRESS, COMPLETE, CANCELLED, SUPERSEDED},
	IN_PROGRESS: {COMPLETE, CANCELLED},
	COMPLETE: set(),
	MISSED: {SUPERSEDED},
	CANCELLED: set(),
	SUPERSEDED: set(),
}
OPEN_STATES = (PLANNED, CONFIRMED, IN_PROGRESS)
# What counts as "planned" on the dashboard tile: everything that was meant to happen.
PLANNED_STATES = (PLANNED, CONFIRMED, IN_PROGRESS, COMPLETE, MISSED)
RESCHEDULE_FROM_STATES = (PLANNED, CONFIRMED, MISSED)

FOLLOW_UP_RULE = "visit.follow_up"
FOLLOW_UP_TYPES = ("Follow-up visit", "Task")


class DAVisit(Document):
	"""A field visit (data-model 5.3).

	Status moves only along TRANSITIONS. Check-in and outcome are explicit actions
	(start_visit, submit_outcome) rather than free edits, so the dashboard counting rule
	(only ``Physical Visit Complete`` counts) cannot be gamed by editing a status field.
	A submitted outcome may create a follow-up DA Task and a follow-up Planned visit.
	"""

	def before_insert(self):
		self.physical_status = self.physical_status or PLANNED

	def after_insert(self):
		self._notify_assigned_user()

	def validate(self):
		self._validate_transition()
		self._validate_plan()
		self._mark_past_due_planned_missed()
		self._validate_reschedule_link()
		self._validate_client_op_id()

	def on_trash(self):
		"""Drop Garage evidence blobs before child rows are removed."""
		for row in self.get("attachments") or []:
			pointer = (row.file or "").strip()
			if not pointer:
				continue
			storage.delete_object(file_url=pointer)

	def _notify_assigned_user(self):
		"""Tell ``user`` about a visit someone else created for them, a reschedule included.

		Best effort: a failure is logged and never stops the visit being saved.
		"""
		if not self.user or self.owner == self.user:
			return
		try:
			farmer = self.farmer_name or self.farmer_id
			creator = get_fullname(self.owner)
			when = (
				f"{getdate(self.scheduled_date)} {format_time(self.scheduled_time, 'HH:mm')}"
				if self.scheduled_date and self.scheduled_time
				else None
			)
			if self.is_reschedule:
				event = "visit.rescheduled"
				title = _("Visit rescheduled: {0}").format(farmer)
				body = (
					_("Rescheduled by {0} to {1}.").format(creator, when)
					if when
					else _("Rescheduled by {0}.").format(creator)
				)
			else:
				event = "visit.assigned"
				title = _("New visit planned: {0}").format(farmer)
				body = (
					_("Planned by {0} for {1}.").format(creator, when)
					if when
					else _("Planned by {0}.").format(creator)
				)
			notify(
				self.user,
				kind="Visit",
				title=title,
				body=body,
				href=f"/visits/{self.name}",
				event=event,
				reference_doctype=self.doctype,
				reference_name=self.name,
				da_id=self.da_id,
			)
		except Exception:
			frappe.log_error(title=f"DA Visit {self.name}: notification failed")

	# -- rules -------------------------------------------------------------------

	def _mark_past_due_planned_missed(self):
		"""Past-due Planned becomes Missed on save of an existing row.

		New inserts keep Planned so start/submit of a just-planned past slot still
		works; the hourly job marks unsaved past Planned rows Missed.
		"""
		if self.is_new() or self.physical_status != PLANNED or not self.scheduled_date:
			return
		if is_schedule_past(self.scheduled_date, self.scheduled_time):
			self.physical_status = MISSED

	def _validate_transition(self):
		if self.physical_status not in TRANSITIONS:
			frappe.throw(_("Unknown visit status {0}.").format(self.physical_status))
		if self.is_new():
			if self.physical_status not in (PLANNED, CONFIRMED, IN_PROGRESS):
				frappe.throw(_("A new visit must start as Planned, Confirmed or In progress."))
			return
		before = self.get_doc_before_save()
		if not before or before.physical_status == self.physical_status:
			return
		allowed = TRANSITIONS[before.physical_status]
		if self.physical_status not in allowed:
			frappe.throw(
				_("Visit {0} cannot move from {1} to {2}.").format(
					self.name, before.physical_status, self.physical_status
				)
			)

	def _validate_plan(self):
		if self.physical_status in (PLANNED, CONFIRMED) and not (self.scheduled_date and self.scheduled_time):
			frappe.throw(_("A planned visit needs scheduled_date and scheduled_time."))
		if self.scheduled_date:
			self.scheduled_date = getdate(self.scheduled_date)
		if self.scheduled_time:
			self.scheduled_time = parse_time(self.scheduled_time, "scheduled_time")
		if self.next_action_time:
			self.next_action_time = parse_time(self.next_action_time, "next_action time")
		if self.visit_type != "Advisory" and self.advisory_qa:
			frappe.throw(_("Advisory Q&A belongs to Advisory visits only."))

	def _validate_reschedule_link(self):
		if not self.is_reschedule:
			return
		prev = (self.rescheduled_from or "").strip()
		if not prev:
			frappe.throw(_("A rescheduled visit needs the previous visit ID."))
		if not frappe.db.exists("DA Visit", prev):
			frappe.throw(_("Previous visit {0} does not exist.").format(prev))

	def _validate_client_op_id(self):
		if not self.client_op_id:
			return
		dup = frappe.db.exists(
			"DA Visit", {"client_op_id": self.client_op_id, "name": ("!=", self.name or "")}
		)
		if dup:
			frappe.throw(
				_("A visit with client_op_id {0} already exists ({1}).").format(self.client_op_id, dup),
				frappe.DuplicateEntryError,
			)

	# -- derived (not stored) -----------------------------------------------------

	@property
	def ui_status(self) -> str:
		"""List chip in the prototype: Planned | Confirmed | Completed | Missed."""
		if self.physical_status == COMPLETE:
			return "Completed"
		if self.physical_status == MISSED:
			return "Missed"
		if (
			self.physical_status in (PLANNED, CONFIRMED, IN_PROGRESS)
			and self.farmer_confirmation == "Confirmed"
		):
			return "Confirmed"
		return self.physical_status if self.physical_status not in OPEN_STATES else "Planned"

	@property
	def planner_status(self) -> str:
		"""Planner legend: scheduled | completed. Past-due Planned becomes Missed via the hourly job."""
		if self.physical_status == COMPLETE:
			return "completed"
		return "scheduled"

	# -- actions -----------------------------------------------------------------

	def start_visit(self, arrived_at=None, gps: dict | None = None, farmer_present: bool = True):
		"""Check in at the farm (FR-05b-iv: fix the position before any survey)."""
		if self.physical_status not in (PLANNED, CONFIRMED):
			frappe.throw(_("Only a Planned or Confirmed visit can be started."))
		if not farmer_present:
			frappe.throw(_("Confirm the farmer is present before starting the visit."))
		now = now_datetime()
		self.arrived_at = get_datetime(arrived_at) if arrived_at else now
		self.started_at = now
		self.farmer_present = 1
		gps = gps or {}
		if gps.get("lat") is not None and gps.get("lng") is not None:
			self.gps_lat = gps["lat"]
			self.gps_lng = gps["lng"]
			self.gps_accuracy_m = gps.get("accuracy_m")
			self.gps_captured_at = get_datetime(gps["captured_at"]) if gps.get("captured_at") else now
		self.physical_status = IN_PROGRESS
		self.save()

	def submit_outcome(
		self,
		*,
		purpose=None,
		farmer_response=None,
		observed=None,
		advice_given=None,
		inputs_actions=None,
		outcome=None,
		next_action: dict | None = None,
		advisory_qa: list[dict] | None = None,
	) -> dict | None:
		"""Close the physical visit and create the follow-up the DA asked for.

		Returns the open-visit conflict when the follow-up visit was skipped, else None.
		"""
		if self.physical_status not in (IN_PROGRESS, PLANNED, CONFIRMED):
			frappe.throw(_("Visit {0} is already closed ({1}).").format(self.name, self.physical_status))
		if self.physical_status != IN_PROGRESS:
			# Submitting without an explicit check-in: record the closure time as arrival.
			self.started_at = self.started_at or now_datetime()
			self.arrived_at = self.arrived_at or self.started_at
		if purpose:
			self.purpose = purpose
		self.farmer_response = farmer_response
		self.observed = observed
		self.advice_given = advice_given
		self.inputs_actions = inputs_actions
		self.outcome = outcome or (observed or "")[:140]
		next_action = next_action or {}
		if next_action.get("type") in FOLLOW_UP_TYPES and not (
			next_action.get("date") and next_action.get("time")
		):
			frappe.throw(_("A follow-up needs next_action date and time."))
		self.next_action_type = next_action.get("type") or "None"
		self.next_action_note = next_action.get("note")
		self.next_action_date = next_action.get("date")
		self.next_action_time = next_action.get("time")
		if advisory_qa is not None:
			self.set("advisory_qa", [])
			for row in advisory_qa:
				if (row.get("question") or "").strip():
					self.append(
						"advisory_qa",
						{"question": row["question"].strip(), "answer": (row.get("answer") or "").strip()},
					)
		now = now_datetime()
		self.completed_at = now
		self.outcome_submitted_at = now
		self.physical_status = COMPLETE
		self.save()
		return self._create_follow_up()

	def _create_follow_up(self) -> dict | None:
		if self.next_action_type not in FOLLOW_UP_TYPES:
			return None
		title = self.next_action_note or (
			_("Follow-up visit") if self.next_action_type == "Follow-up visit" else _("Follow-up")
		)
		due = f"{getdate(self.next_action_date)} {self.next_action_time}"
		task = frappe.get_doc(
			{
				"doctype": "DA Task",
				"user": self.user,
				"da_id": self.da_id,
				"task_type": "Follow-up",
				"title": f"{title}: {self.farmer_id}" if self.farmer_id else title,
				"description": self.next_action_note,
				"farmer_id": self.farmer_id,
				"visit": self.name,
				"due_at": due,
				"priority": "Normal",
				"generated_by_rule": FOLLOW_UP_RULE,
				"region": self.region,
				"zone": self.zone,
				"woreda": self.woreda,
				"kebele": self.kebele,
			}
		)
		task.insert(ignore_permissions=True)
		self.db_set("follow_up_task", task.name, update_modified=False)
		notify_da(
			self.da_id,
			kind="Task",
			title=_("Follow-up task created: {0}").format(task.title)[:140],
			body=self.next_action_note,
			href=f"/tasks/{task.name}",
			event="task_created",
			reference_doctype="DA Task",
			reference_name=task.name,
		)
		if self.next_action_type == "Follow-up visit":
			return self._create_follow_up_visit()
		return None

	def _create_follow_up_visit(self) -> dict | None:
		"""Planned Follow-up for the same farmer; skipped (Task kept) when an open visit covers it.

		Returns the conflict when skipped, else None.
		"""
		specializations = spec_svc.derive_visit_specializations("Follow-up", "")
		conflict = spec_svc.find_open_visit_conflict(
			self.farmer_id, self.plot_ref, specializations, exclude=self.name
		)
		if conflict:
			frappe.log_error(
				title="Follow-up visit skipped: open visit conflict",
				message=_("Visit {0}: open visit {1} already covers farmer {2}, plot {3} ({4}).").format(
					self.name,
					conflict["conflicting_visit_id"],
					f"{self.farmer_name} ({self.farmer_id})" if self.farmer_name else self.farmer_id,
					conflict.get("plot_name") or conflict["plot_ref"] or "-",
					", ".join(conflict["blocked_specializations"]),
				),
				reference_doctype="DA Visit",
				reference_name=self.name,
			)
			return conflict
		visit = frappe.get_doc(
			{
				"doctype": "DA Visit",
				"user": self.user,
				"da_id": self.da_id,
				"farmer_id": self.farmer_id,
				"farmer_name": self.farmer_name,
				"visit_type": "Follow-up",
				"purpose": self.next_action_note or _("Follow-up to {0}").format(self.name),
				"scheduled_date": getdate(self.next_action_date),
				"scheduled_time": self.next_action_time,
				"duration_min": self.duration_min,
				"priority": self.priority,
				"source": "Planned",
				"plot_ref": self.plot_ref,
				"plot_name": self.plot_name,
				"location_lat": self.location_lat,
				"location_lng": self.location_lng,
				"region": self.region,
				"zone": self.zone,
				"woreda": self.woreda,
				"kebele": self.kebele,
			}
		)
		spec_svc.set_visit_specializations(visit, specializations)
		visit.insert(ignore_permissions=True)
		self.db_set("follow_up_visit", visit.name, update_modified=False)
		return None

	def reschedule(self, scheduled_date, scheduled_time, reason: str | None = None):
		"""Supersede this visit with a new Planned one linked as a reschedule."""
		if self.physical_status not in RESCHEDULE_FROM_STATES:
			frappe.throw(_("Only a Planned, Confirmed or Missed visit can be rescheduled."))
		was_missed = self.physical_status == MISSED
		new = frappe.copy_doc(self)
		new.physical_status = PLANNED
		new.scheduled_date = scheduled_date
		new.scheduled_time = scheduled_time
		new.is_reschedule = 1
		new.rescheduled_from = self.name
		new.reschedule_reason = None
		new.is_missed = 0
		new.farmer_confirmation = "Unknown"
		new.confirmation_note = None
		new.client_op_id = None
		new.insert(ignore_permissions=True)
		self.physical_status = SUPERSEDED
		if was_missed:
			self.is_missed = 1
		self.reschedule_reason = reason or "Other"
		self.save()
		return new

	def mark_missed(self, note: str | None = None):
		if self.physical_status != PLANNED:
			frappe.throw(_("Only a Planned visit can be marked missed."))
		self.physical_status = MISSED
		if note:
			self.outcome = note
		self.save()

	def cancel_visit(self, reason: str | None = None):
		if self.physical_status not in OPEN_STATES:
			frappe.throw(_("Visit {0} is already closed.").format(self.name))
		self.physical_status = CANCELLED
		if reason:
			self.outcome = f"Cancelled: {reason}"
		self.save()
