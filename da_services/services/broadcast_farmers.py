"""A broadcast to farmers: one SMS for each farmer of its area, sent by a background job.

``notifications.broadcast`` records the DA Broadcast and enqueues ``send_to_farmers``. The job
signs in the Master Data Sync account of DA Services Settings (as the farmer count sync does),
pages through the farmers the sender's My Farmers list shows for the area (the same registry search
and the same ``apply_geo_user_permissions`` as GET /farmers), queues the SMS through OAN Messaging
and writes one DA Broadcast Farmer Log row for each.

The log row and the OAN Message are committed together, one farmer at a time, and the row's name is
the broadcast and the farmer. So a job that stopped part-way carries on where it was, and no farmer
is sent the same broadcast twice.
"""

from __future__ import annotations

import frappe
from frappe.utils import add_to_date, create_batch, now_datetime
from oan_messaging_service.api import queue_sms

from da_services.integrations import da_farmer_registry
from da_services.services import geo, utils

BROADCAST = "DA Broadcast"
LOG = "DA Broadcast Farmer Log"
FARMER_SMS = "notification.broadcast.farmer"
PAGE_SIZE = 200
JOB_TIMEOUT_SECONDS = 4 * 60 * 60
# An unfinished send is taken up again for this long; an older message may be out of date.
RESUME_HOURS = 6
AREA_LEVELS = ("region", "zone", "woreda", "kebele")
PHONE = "primary_phone_number"


class RegistryReader:
	"""Farmer Registry reads with the Master Data Sync account; signs in again when a token expires."""

	def __init__(self):
		self._client = None

	def read(self, method: str, *args, **kwargs):
		for attempt in (1, 2):
			if self._client is None:
				tokens = utils.sync_account_login()
				self._client = da_farmer_registry.client_from_settings(tokens.access_token, tokens.csrf_token)
			try:
				return getattr(self._client, method)(*args, **kwargs)
			except da_farmer_registry.FarmerRegistryError as exc:
				if exc.kind != "unauthorized" or attempt == 2:
					raise
				self._client = None


def enqueue_send(broadcast_name: str) -> None:
	"""Queue the job once the caller's transaction commits; one job at a time for a broadcast."""
	frappe.enqueue(
		"da_services.services.broadcast_farmers.send_to_farmers",
		queue="long",
		timeout=JOB_TIMEOUT_SECONDS,
		job_id=f"broadcast_farmers:{broadcast_name}",
		deduplicate=True,
		enqueue_after_commit=True,
		broadcast_name=broadcast_name,
	)


def send_to_farmers(broadcast_name: str, reader: RegistryReader | None = None) -> None:
	"""Background job: SMS the broadcast to every farmer of its area not in its log yet."""
	broadcast = frappe.get_doc(BROADCAST, broadcast_name)
	if broadcast.recipient_group != "Farmers" or broadcast.delivery_status == "Completed":
		return
	_set_progress(broadcast, "Sending")
	try:
		_send_all(broadcast, reader or RegistryReader())
	except Exception:
		# The farmers already done are committed; resume_unfinished takes up the rest.
		frappe.db.rollback()
		_set_progress(broadcast, "Failed")
		frappe.log_error(
			title="Farmer broadcast stopped", reference_doctype=BROADCAST, reference_name=broadcast.name
		)
		frappe.db.commit()  # nosemgrep: frappe-semgrep-rules.rules.frappe-manual-commit
		raise
	_set_progress(broadcast, "Completed")


def _send_all(broadcast, reader: RegistryReader) -> None:
	# The sender's own list: the area picked, and their User Permissions where they have any.
	filter_by = utils.apply_geo_user_permissions(
		{f"{level}_code": {"eq": broadcast.get(level)} for level in AREA_LEVELS if broadcast.get(level)},
		user=broadcast.owner,
	)
	done = set(frappe.get_all(LOG, filters={"broadcast": broadcast.name}, pluck="farmer_id"))
	text = (broadcast.body or "").strip() or broadcast.title
	page, outside = 1, 0
	while True:
		rows, pagination = reader.read(
			"search_in_a_register",
			current_page=page,
			page_size=PAGE_SIZE,
			filter_by=filter_by,
		)
		rows = [r for r in rows or [] if isinstance(r, dict)]
		for row in rows:
			farmer_id = row.get("internal_record_id")
			if not farmer_id or farmer_id in done:
				continue
			if not _in_area(row, filter_by):
				outside += 1
				continue
			_send_one(broadcast, row, text, reader)
			done.add(farmer_id)
		_set_progress(broadcast, "Sending")
		if not rows or page * PAGE_SIZE >= int((pagination or {}).get("number_of_items") or 0):
			break
		page += 1
	if outside:
		frappe.logger("da_services").warning(
			"Farmer broadcast %s: %s registry rows outside %s were skipped",
			broadcast.name,
			outside,
			filter_by,
		)


def _in_area(row: dict, filter_by: dict) -> bool:
	"""Whether the row is inside the area asked for: a filter the registry did not apply must not
	widen the send. The row has to name the lowest level, and no level may name another place."""
	lowest = None
	for level in AREA_LEVELS:
		asked = filter_by.get(f"{level}_name")
		if not asked:
			continue
		names = asked["in"] if "in" in asked else [asked["eq"]]
		lowest = row.get(f"{level}_name")
		if lowest and lowest not in names:
			return False
	return bool(lowest) or not any(f"{level}_name" in filter_by for level in AREA_LEVELS)


def _area_of(broadcast, row: dict) -> dict:
	"""The farmer's own Region / Zone / Woreda / Kebele codes, for the log's area Links.

	The broadcast's area where it names one; below it, the registry's names, each looked up under the
	level above. It stops at a name the geo masters do not hold exactly once, and the levels left
	empty keep the row from readers limited to some areas (see DA Broadcast Farmer Log).
	"""
	area = {level: broadcast.get(level) for level in AREA_LEVELS}
	above = None
	for level in AREA_LEVELS:
		if not area[level]:
			doctype, name = geo.LEVEL_DOCTYPE[level], row.get(f"{level}_name")
			filters = {geo.NAME_FIELD[doctype]: name, "is_active": 1}
			if above:
				filters[geo.PARENT_FIELD[doctype]] = above
			codes = frappe.get_all(doctype, filters=filters, pluck="name", limit=2) if name else []
			if len(codes) != 1:
				break
			area[level] = codes[0]
		above = area[level]
	return area


def _send_one(broadcast, row: dict, text: str, reader: RegistryReader) -> None:
	farmer_id = row["internal_record_id"]
	phone, status, message = row.get(PHONE), "Not sent", None
	try:
		if PHONE not in row:  # not a column of the registry's list view: read the farmer's record
			phone = (reader.read("get_subject_record", farmer_id) or {}).get(PHONE)
	except da_farmer_registry.FarmerRegistryError as exc:
		if exc.kind != "rejected":  # the registry itself is out of reach: stop, and resume later
			raise
		status = "Failed"
	if phone:
		message = queue_sms(
			recipient=phone,
			text=text,
			purpose="broadcast",
			source_reference=f"{broadcast.name}:{farmer_id}",
			reference_doctype=BROADCAST,
			reference_name=broadcast.name,
			event=FARMER_SMS,
		)
	now = now_datetime()
	frappe.get_doc(
		{
			"doctype": LOG,
			"broadcast": broadcast.name,
			"farmer_id": farmer_id,
			"reg_id": row.get("functional_record_id"),
			"farmer_name": row.get("record_name")
			or " ".join(p for p in (row.get("first_name"), row.get("last_name")) if p),
			"phone": phone,
			"status": "Queued" if message else status,
			"sent_date": now.date() if message else None,
			"sent_time": now.time() if message else None,
			"oan_message": message,
			**_area_of(broadcast, row),
		}
	).insert(ignore_permissions=True)
	# With the OAN Message, so a restart neither repeats this SMS nor loses its log row.
	frappe.db.commit()  # nosemgrep: frappe-semgrep-rules.rules.frappe-manual-commit


def _set_progress(broadcast, status: str) -> None:
	"""Delivery Status, and Recipients: the farmers logged so far."""
	broadcast.db_set(
		{"delivery_status": status, "recipients": frappe.db.count(LOG, {"broadcast": broadcast.name})}
	)
	frappe.db.commit()  # nosemgrep: frappe-semgrep-rules.rules.frappe-manual-commit


def resume_unfinished() -> None:
	"""Scheduled: queue again the farmer broadcasts of the last hours that did not finish."""
	for name in frappe.get_all(
		BROADCAST,
		filters={
			"recipient_group": "Farmers",
			"delivery_status": ("in", ("Queued", "Sending", "Failed")),
			"creation": (">=", add_to_date(now_datetime(), hours=-RESUME_HOURS)),
		},
		pluck="name",
	):
		enqueue_send(name)


def sync_sms_status() -> None:
	"""Scheduled: copy the SMS states OAN Messaging recorded in the last day to the farmer log."""
	states = {
		m.name: m.status
		for m in frappe.get_all(
			"OAN Message",
			filters={
				"event": FARMER_SMS,
				"status": ("!=", "Queued"),
				"modified": (">=", add_to_date(now_datetime(), days=-1)),
			},
			fields=["name", "status"],
		)
	}
	for batch in create_batch(list(states), 1000):
		for row in frappe.get_all(
			LOG, filters={"oan_message": ("in", batch)}, fields=["name", "status", "oan_message"]
		):
			if row.status != states[row.oan_message]:
				frappe.db.set_value(LOG, row.name, "status", states[row.oan_message])
