"""The background jobs of a DA Broadcast, started by its ``after_insert``.

1. ``build_recipient_logs`` runs as the sender, so their permissions limit the recipients. It
   writes one log row for each recipient: the Delivery Log for Development Agents (the POST
   /da-agents query) or a DA Broadcast Farmer Log row for farmers (the GET /farmers search).
   Agents get their In-App notification here. Then it sets ``logs_ready``.
2. ``queue_broadcast_sms`` runs once ``logs_ready`` is set. It queues one SMS for each log row with
   a phone number and keeps the OAN Message on the row (``oan_message``), then, for a broadcast with
   Telegram, one Telegram message to the chat linked to each phone (``queue_telegram``; the OAN
   Message goes in ``telegram_message``, and a phone with no linked chat is Not sent).

A log row keeps the SMS (or In-App) state in ``status`` and the Telegram state in
``telegram_status``; each is empty when the broadcast did not use that channel.

Both can run again after a failure: a farmer already logged is skipped, and so is a row that has its
OAN Message. The farmer search uses the Master Data Sync account, as a job has no caller tokens.
"""

from __future__ import annotations

import frappe
import requests
from frappe.utils import add_to_date, create_batch, now_datetime
from oan_messaging_service.api import queue_sms

from da_services.da_services.doctype.da_hierarchy.da_hierarchy import ROOT
from da_services.integrations import da_farmer_registry
from da_services.services import da_service, geo, notifications, utils

BROADCAST = "DA Broadcast"
AGENT_LOG = "DA Broadcast Delivery Log"
FARMER_LOG = "DA Broadcast Farmer Log"
PAGE_SIZE = 200
JOB_TIMEOUT_SECONDS = 4 * 60 * 60
# An unfinished send is taken up again for this long; an older message may be out of date.
RESUME_HOURS = 6
PHONE = "primary_phone_number"
# Phones per queue_sms call for Telegram: OAN Messaging looks up their linked chats together.
TELEGRAM_BATCH = 200


class SyncAccountRegistry:
	"""Runs requests on a Farmer Registry client signed in with the Master Data Sync account; signs
	in again once when the token expires."""

	def __init__(self):
		self._client = None
		self._session = requests.Session()  # one open connection for the whole job

	def __call__(self, request):
		if self._client is None:
			self._login()
		try:
			return request(self._client)
		except da_farmer_registry.FarmerRegistryError as exc:
			if exc.kind != "unauthorized":
				raise
		self._login()
		return request(self._client)

	def _login(self) -> None:
		tokens = utils.sync_account_login()
		self._client = da_farmer_registry.client_from_settings(
			tokens.access_token, tokens.csrf_token, session=self._session
		)


def team_agents(area: dict[str, str]) -> list[dict]:
	"""The Development Agents the session user sees in ``area`` ({level: code}; empty is every area).

	The rows of POST /da-agents: ``frappe.get_list`` applies DocPerm and User Permissions, the root
	is left out, the designation is an active Development Agent position, and the node is Active.
	"""
	positions = da_service.development_agent_positions()
	if not positions:  # "in" with no values: nobody is a Development Agent
		return []
	return frappe.get_list(
		da_service.HIERARCHY,
		filters={"name": ("!=", ROOT), "designation": ("in", positions), "status": "Active", **area},
		fields=["user", "da_id", "mobile_number"],
		order_by="full_name asc, name asc",
		limit=0,
	)


def enqueue_job(method: str, broadcast_name: str) -> None:
	"""Queue one of this module's jobs after commit; one at a time for a broadcast."""
	frappe.enqueue(
		f"da_services.services.broadcast_delivery.{method}",
		queue="long",
		timeout=JOB_TIMEOUT_SECONDS,
		job_id=f"{method}:{broadcast_name}",
		deduplicate=True,
		enqueue_after_commit=True,
		broadcast_name=broadcast_name,
	)


# ---------------------------------------------------------------- stage 1: the logs


def build_recipient_logs(broadcast_name: str, registry: SyncAccountRegistry | None = None) -> None:
	"""Background job: log every recipient of the broadcast, then mark it ready for SMS."""
	broadcast = frappe.get_doc(BROADCAST, broadcast_name)
	if broadcast.logs_ready:
		return
	# Pending / Rejected DA submissions must not deliver (empty = legacy, treat as Approved).
	if (broadcast.get("approval_status") or "Approved") != "Approved":
		return
	job_user = frappe.session.user
	frappe.set_user(broadcast.owner)
	try:
		if broadcast.recipient_group == "Farmers":
			recipients = _build_farmer_log(broadcast, registry or SyncAccountRegistry())
		else:
			recipients = _build_delivery_log(broadcast)
		broadcast.db_set(
			{
				"logs_ready": 1,
				"logs_ready_at": now_datetime(),
				"recipients": recipients,
				"delivery_status": "Queued" if _sends_messages(broadcast) else "Completed",
			}
		)
	except Exception:
		_mark_failed(broadcast)
		raise
	finally:
		frappe.set_user(job_user)
	if _sends_messages(broadcast):
		enqueue_job("queue_broadcast_sms", broadcast.name)


def _sends_messages(broadcast) -> bool:
	"""True when the broadcast goes out through OAN Messaging (SMS or Telegram), not only In-App."""
	return bool(broadcast.sms or broadcast.telegram)


def _first_status(phone: str | None) -> str:
	"""The first state of a message to ``phone``: Queued when there is one to send to."""
	return "Queued" if phone else "Not sent"


def _build_delivery_log(broadcast) -> int:
	"""One Delivery Log row, and the In-App notification, for each agent of the sender's My Team list."""
	agents = team_agents(broadcast.area_filter())
	now = now_datetime()
	for agent in agents:
		# In-App reaches the agent at once; else the SMS decides; else (Telegram only) none.
		status = "Sent" if broadcast.in_app else _first_status(agent.mobile_number) if broadcast.sms else None
		if broadcast.in_app:
			notifications.notify(
				agent.user,
				kind="Broadcast",
				title=broadcast.title,
				body=broadcast.body,
				href=broadcast.href,
				event=f"broadcast:{broadcast.name}",
				source=broadcast.source,
				reference_doctype=BROADCAST,
				reference_name=broadcast.name,
			)
		broadcast.append(
			"delivery_log",
			{
				"user": agent.user,
				"da_id": agent.da_id,
				"phone": agent.mobile_number,
				"status": status,
				"telegram_status": _first_status(agent.mobile_number) if broadcast.telegram else None,
				"sent_date": now.date() if broadcast.in_app else None,
				"sent_time": now.time() if broadcast.in_app else None,
			},
		)
	broadcast.flags.ignore_version = True  # the rest of the same send, not an edit
	# No role has write: the log is the system's record of the send.
	broadcast.save(ignore_permissions=True)
	return len(agents)


def _build_farmer_log(broadcast, registry: SyncAccountRegistry) -> int:
	"""One DA Broadcast Farmer Log row for each farmer of the sender's My Farmers list in the area."""
	done = set(frappe.get_all(FARMER_LOG, filters={"broadcast": broadcast.name}, pluck="farmer_id"))
	return log_area_farmers(broadcast, registry, done, lambda row: _log_farmer(broadcast, row, registry))


def log_area_farmers(record, registry: SyncAccountRegistry, done: set, log_farmer) -> int:
	"""Call ``log_farmer(row)`` for each farmer of the session user's My Farmers list in the area of
	``record`` (its Region / Zone / Woreda / Kebele) whose ``internal_record_id`` is not in ``done``.

	As GET /farmers: the area asked for, limited to the session user's User Permissions. Commits
	after each page, so a job that stops carries on from there. Returns how many are logged in all.
	"""
	filter_by = utils.apply_geo_user_permissions(
		{f"{level}_code": {"eq": record.get(level)} for level in geo.LEVEL_DOCTYPE if record.get(level)}
	)
	page, outside = 1, 0
	while True:
		rows, pagination = registry(
			lambda client, page=page: client.search_in_a_register(
				current_page=page, page_size=PAGE_SIZE, filter_by=filter_by
			)
		)
		rows = [r for r in rows or [] if isinstance(r, dict)]
		for row in rows:
			farmer_id = row.get("internal_record_id")
			if not farmer_id or farmer_id in done:
				continue
			if not in_area(row, filter_by):
				outside += 1
				continue
			log_farmer(row)
			done.add(farmer_id)
		frappe.db.commit()  # nosemgrep: frappe-semgrep-rules.rules.frappe-manual-commit
		if not rows or page * PAGE_SIZE >= int((pagination or {}).get("number_of_items") or 0):
			break
		page += 1
	if outside:
		frappe.logger("da_services").warning(
			"%s %s: %s registry rows outside %s were skipped",
			record.doctype,
			record.name,
			outside,
			filter_by,
		)
	return len(done)


def in_area(row: dict, filter_by: dict) -> bool:
	"""Whether the row is inside the area asked for: a filter the registry did not apply must not
	widen the send. The row has to name the lowest level, and no level may name another place."""
	lowest = None
	for level in geo.LEVEL_DOCTYPE:
		asked = filter_by.get(f"{level}_name")
		if not asked:
			continue
		names = asked["in"] if "in" in asked else [asked["eq"]]
		lowest = row.get(f"{level}_name")
		if lowest and lowest not in names:
			return False
	return bool(lowest) or not any(f"{level}_name" in filter_by for level in geo.LEVEL_DOCTYPE)


def area_of(record, row: dict) -> dict:
	"""The farmer's own Region / Zone / Woreda / Kebele codes, for the log's area Links.

	The record's area where it names one; below it, the registry's names, each looked up under the
	level above. It stops at a name the geo masters do not hold exactly once and leaves the rest empty.
	"""
	area = {level: record.get(level) for level in geo.LEVEL_DOCTYPE}
	above = None
	for level, doctype in geo.LEVEL_DOCTYPE.items():
		if not area[level]:
			name = row.get(f"{level}_name")
			filters = {geo.NAME_FIELD[doctype]: name, "is_active": 1}
			if above:
				filters[geo.PARENT_FIELD[doctype]] = above
			codes = frappe.get_all(doctype, filters=filters, pluck="name", limit=2) if name else []
			if len(codes) != 1:
				break
			area[level] = codes[0]
		above = area[level]
	return area


def farmer_contact(row: dict, registry: SyncAccountRegistry) -> tuple[str | None, str]:
	"""The farmer's phone, and the log status to use: Queued with a phone, else Not sent, or Failed
	when the registry refused to read the record."""
	phone, without_phone = row.get(PHONE), "Not sent"
	try:
		if PHONE not in row:  # not a column of the registry's list view: read the farmer's record
			farmer_id = row["internal_record_id"]
			phone = (registry(lambda client: client.get_subject_record(farmer_id)) or {}).get(PHONE)
	except da_farmer_registry.FarmerRegistryError as exc:
		if exc.kind != "rejected":  # the registry itself is out of reach: stop, and resume later
			raise
		without_phone = "Failed"
	return phone, "Queued" if phone else without_phone


def farmer_name(row: dict) -> str | None:
	return row.get("record_name") or " ".join(p for p in (row.get("first_name"), row.get("last_name")) if p)


def _log_farmer(broadcast, row: dict, registry: SyncAccountRegistry) -> None:
	phone, status = farmer_contact(row, registry)
	frappe.get_doc(
		{
			"doctype": FARMER_LOG,
			"broadcast": broadcast.name,
			"farmer_id": row["internal_record_id"],
			"reg_id": row.get("functional_record_id"),
			"farmer_name": farmer_name(row),
			"phone": phone,
			"status": status if broadcast.sms else None,
			"telegram_status": status if broadcast.telegram else None,
			**area_of(broadcast, row),
		}
	).insert(ignore_permissions=True)  # no role has create: only this job writes the log


# ---------------------------------------------------------------- stage 2: the SMS


def queue_broadcast_sms(broadcast_name: str) -> None:
	"""Background job: queue the SMS, then the Telegram message, of every log row that has a phone
	number and no OAN Message for that channel yet. (The name is kept for the queued jobs.)"""
	broadcast = frappe.get_doc(BROADCAST, broadcast_name)
	if not (_sends_messages(broadcast) and broadcast.logs_ready) or broadcast.delivery_status == "Completed":
		return
	broadcast.db_set("delivery_status", "Sending", commit=True)
	if broadcast.recipient_group == "Farmers":
		log, parent = FARMER_LOG, {"broadcast": broadcast.name}
	else:
		log, parent = AGENT_LOG, {"parenttype": BROADCAST, "parent": broadcast.name}
	try:
		if broadcast.sms:
			for row in frappe.get_all(
				log,
				filters={
					**parent,
					"phone": ("is", "set"),
					"oan_message": ("is", "not set"),
					"status": ("in", ("Queued", "Sent")),
				},
				fields=["name", "phone"],
				order_by="name asc",
			):
				_queue_row(broadcast, log, row)
		if broadcast.telegram:
			queue_telegram(
				log,
				parent,
				notifications.sms_text(broadcast.title, broadcast.body),
				reference_doctype=BROADCAST,
				reference_name=broadcast.name,
				event=notifications.BROADCAST_SENT,
				# The In-App or SMS time stays the row's; a Telegram-only row takes the Telegram one.
				sent_fields=() if broadcast.in_app or broadcast.sms else ("sent_date", "sent_time"),
			)
	except Exception:
		_mark_failed(broadcast)
		raise
	broadcast.db_set("delivery_status", "Completed")


def _queue_row(broadcast, log: str, row) -> None:
	message = queue_sms(
		recipient=row.phone,
		text=notifications.sms_text(broadcast.title, broadcast.body),
		purpose="broadcast",
		source_reference=row.name,
		reference_doctype=BROADCAST,
		reference_name=broadcast.name,
		event=notifications.BROADCAST_SENT,
	)
	values = {"oan_message": message}
	if not broadcast.in_app:  # an agent who has it In-App stays Sent, whatever becomes of the SMS
		now = now_datetime()
		values |= {"sent_date": now.date(), "sent_time": now.time()} if message else {"status": "Not sent"}
	frappe.db.set_value(log, row.name, values)
	# With the OAN Message, so a restart does not send this SMS again.
	frappe.db.commit()  # nosemgrep: frappe-semgrep-rules.rules.frappe-manual-commit


def queue_telegram(
	log: str,
	filters: dict,
	text: str,
	*,
	reference_doctype: str,
	reference_name: str,
	event: str,
	language: str | None = None,
	sent_fields: tuple[str, ...] = (),
) -> None:
	"""Queue a Telegram message for each row of ``log`` matching ``filters`` that has a phone, is
	Queued for Telegram and has no Telegram OAN Message yet.

	OAN Messaging messages the chat linked to each phone (``by="phone"``); a phone with no linked
	chat gets nothing and its row becomes Not sent. The phones go ``TELEGRAM_BATCH`` at a time, so
	their chats are looked up together, and each batch is committed with its OAN Messages, so a
	restart does not send them again. ``sent_fields`` (sent_on, sent_date, sent_time) are set on a
	row whose message was queued.
	"""
	rows = frappe.get_all(
		log,
		filters={
			**filters,
			"phone": ("is", "set"),
			"telegram_message": ("is", "not set"),
			"telegram_status": "Queued",
		},
		fields=["name", "phone"],
		order_by="name asc",
	)
	for batch in create_batch(rows, TELEGRAM_BATCH):
		messages = queue_sms(
			recipient=[row.phone for row in batch],
			text=text,
			channel="Telegram",
			by="phone",
			purpose="broadcast",
			# One per call; each row keeps its own message in telegram_message.
			source_reference=f"{reference_name}:telegram",
			reference_doctype=reference_doctype,
			reference_name=reference_name,
			event=event,
			language=language,
		) or [None] * len(batch)
		now = now_datetime()
		sent = {
			field: {"sent_on": now, "sent_date": now.date(), "sent_time": now.time()}[field]
			for field in sent_fields
		}
		for row, message in zip(batch, messages, strict=True):
			values = {"telegram_message": message, **sent} if message else {"telegram_status": "Not sent"}
			frappe.db.set_value(log, row.name, values)
		frappe.db.commit()  # nosemgrep: frappe-semgrep-rules.rules.frappe-manual-commit


# ---------------------------------------------------------------- failures and SMS states


def _mark_failed(broadcast) -> None:
	"""Keep what was committed and record the failure; resume_unfinished takes up the rest."""
	frappe.db.rollback()
	broadcast.db_set("delivery_status", "Failed")
	frappe.log_error(title="Broadcast stopped", reference_doctype=BROADCAST, reference_name=broadcast.name)
	frappe.db.commit()  # nosemgrep: frappe-semgrep-rules.rules.frappe-manual-commit


def resume_unfinished() -> None:
	"""Scheduled: queue again the stage that the broadcasts of the last hours did not finish."""
	for broadcast in frappe.get_all(
		BROADCAST,
		filters={
			"delivery_status": ("in", ("Queued", "Sending", "Failed")),
			"creation": (">=", add_to_date(now_datetime(), hours=-RESUME_HOURS)),
		},
		fields=["name", "logs_ready"],
	):
		enqueue_job("queue_broadcast_sms" if broadcast.logs_ready else "build_recipient_logs", broadcast.name)


def sync_sms_status() -> None:
	"""Scheduled: copy the SMS states OAN Messaging recorded in the last day to the log rows.

	OAN Messaging updates its rows without document events, so they are read. A broadcast that
	also went In-App has reached the agent already: only Delivered changes its row.
	"""
	messages = {
		m.name: m
		for m in frappe.get_all(
			"OAN Message",
			filters={
				"reference_doctype": BROADCAST,
				"event": notifications.BROADCAST_SENT,
				"channel": "SMS",
				"status": ("!=", "Queued"),
				"modified": (">=", add_to_date(now_datetime(), days=-1)),
			},
			fields=["name", "status", "reference_name"],
		)
	}
	for batch in create_batch(list(messages), 1000):
		names = list({messages[m].reference_name for m in batch})
		in_app = set(frappe.get_all(BROADCAST, filters={"name": ("in", names), "in_app": 1}, pluck="name"))
		for log in (AGENT_LOG, FARMER_LOG):
			for row in frappe.get_all(
				log, filters={"oan_message": ("in", batch)}, fields=["name", "status", "oan_message"]
			):
				message = messages[row.oan_message]
				if message.reference_name in in_app and message.status != "Delivered":
					continue
				if row.status != message.status:
					frappe.db.set_value(log, row.name, "status", message.status)
	sync_telegram_status(BROADCAST, notifications.BROADCAST_SENT, (AGENT_LOG, FARMER_LOG))


def sync_telegram_status(reference_doctype: str, event: str, logs: tuple[str, ...]) -> None:
	"""Copy the Telegram states OAN Messaging recorded in the last day to ``telegram_status`` of the
	rows of ``logs``. Telegram reports no delivery: a sent message stays Sent."""
	messages = dict(
		frappe.get_all(
			"OAN Message",
			filters={
				"reference_doctype": reference_doctype,
				"event": event,
				"channel": "Telegram",
				"status": ("!=", "Queued"),
				"modified": (">=", add_to_date(now_datetime(), days=-1)),
			},
			fields=["name", "status"],
			as_list=True,
		)
	)
	for batch in create_batch(list(messages), 1000):
		for log in logs:
			for row in frappe.get_all(
				log,
				filters={"telegram_message": ("in", batch)},
				fields=["name", "telegram_status", "telegram_message"],
			):
				if row.telegram_status != messages[row.telegram_message]:
					frappe.db.set_value(log, row.name, "telegram_status", messages[row.telegram_message])
