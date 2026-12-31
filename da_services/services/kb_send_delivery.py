"""Send to Farmers of a KB Article: the request, its background jobs and the SMS states.

1. ``create_send_request`` validates the form and saves a KB Send Request; its ``after_insert``
   queues ``build_farmer_logs``.
2. ``build_farmer_logs`` runs as the sender, so their User Permissions limit the farmers. It writes
   one KB Send Log row for each farmer of the GET /farmers search in the area, recounts
   ``KB Article.send_count``, then queues ``queue_farmer_sms``.
3. ``queue_farmer_sms`` queues one SMS for each row with a phone number and keeps the OAN Message
   on the row; with Telegram, it then queues one Telegram message to the chat linked to each phone
   (``broadcast_delivery.queue_telegram``): a phone with no linked chat is Not sent on Telegram.
4. ``sync_sms_status`` (scheduled) copies the SMS and Telegram states OAN Messaging records to the rows.

A row keeps the SMS state in ``status`` / ``oan_message`` and the Telegram state in
``telegram_status`` / ``telegram_message``; each is empty when the request did not use that channel.

Both jobs can run again after a failure: a farmer already logged is skipped, and so is a row that
has its OAN Message. The farmer search uses the Master Data Sync account (``SyncAccountRegistry``),
as a job has no caller tokens.
"""

from __future__ import annotations

import frappe
from frappe import _
from frappe.utils import add_to_date, create_batch, now_datetime
from oan_messaging_service.api import queue_sms

from da_services.da_services.doctype.kb_send_log.kb_send_log import refresh_send_count
from da_services.integrations.knowledge_base import common
from da_services.services import broadcast_delivery, geo, notifications
from da_services.utils import audit as audit_log
from da_services.utils.permissions import require_permission

REQUEST = "KB Send Request"
LOG = "KB Send Log"
ARTICLE = "KB Article"
KB_SENT = "knowledge_base.article.sent"
CHANNELS = ("sms", "telegram")
JOB_TIMEOUT_SECONDS = broadcast_delivery.JOB_TIMEOUT_SECONDS
RESUME_HOURS = broadcast_delivery.RESUME_HOURS


# ---------------------------------------------------------------- the request


def create_send_request(article_id: str, data: dict) -> dict:
	"""Validate a Send to Farmers form and save it as a KB Send Request; nothing is sent here.

	``data``: {message, language, channels: ["sms", "telegram"], region, zone, woreda, kebele}.
	The insert runs with the sender's permissions, so Frappe checks the create permission and
	their User Permissions on the area. Returns {send_request_id, article, language, channels,
	region, zone, woreda, kebele, delivery_status}.
	"""
	require_permission(REQUEST, "create")
	article = common.get_item(ARTICLE, article_id)
	if article.status != "Published":
		frappe.throw(_("Only a Published article can be sent to farmers."), frappe.ValidationError)

	channels = _channels(data.get("channels"))
	message = data.get("message")
	message = message.strip() if isinstance(message, str) else ""
	if not message:
		frappe.throw(_("message is required."), frappe.ValidationError)
	if "sms" in channels:
		notifications._validate_sms(article.title, message)
	if "telegram" in channels:
		notifications._validate_telegram(message)
	language = _language(article, data.get("language"))

	area = notifications._requested_area(**{level: data.get(level) for level in geo.LEVEL_DOCTYPE})
	if not any(area.values()):
		notifications._validate_every_area()

	record = frappe.get_doc(
		{
			"doctype": REQUEST,
			"article": article.name,
			"message": message,
			"language": language,
			**area,
			**{channel: int(channel in channels) for channel in CHANNELS},
			"delivery_status": "Queued",
		}
	).insert()
	saved_area = {level: record.get(level) for level in geo.LEVEL_DOCTYPE}
	audit_log.record(
		KB_SENT,
		entity_type=REQUEST,
		entity_name=record.name,
		details={**saved_area, "article": article.name, "language": language, "channels": channels},
		user=frappe.session.user,
	)
	return {
		"send_request_id": record.name,
		"article": article.name,
		"language": language,
		"channels": channels,
		**saved_area,
		"delivery_status": record.delivery_status,
	}


def _channels(channels) -> list[str]:
	"""The channels asked for (at least one), in the order of CHANNELS."""
	if not (isinstance(channels, list) and channels and all(c in CHANNELS for c in channels)):
		frappe.throw(
			_("channels must be a non-empty list of: {0}").format(", ".join(CHANNELS)), frappe.ValidationError
		)
	return [c for c in CHANNELS if c in channels]


def _language(article, language) -> str:
	"""One of the article's language versions; its first one when none is named."""
	available = [row.language for row in article.languages]
	if language in (None, ""):
		return available[0]
	if language not in available:
		frappe.throw(
			_("language must be one of this article's versions: {0}").format(", ".join(available)),
			frappe.ValidationError,
		)
	return language


def enqueue_job(method: str, request_name: str) -> None:
	"""Queue one of this module's jobs after commit; one at a time for a request."""
	frappe.enqueue(
		f"da_services.services.kb_send_delivery.{method}",
		queue="long",
		timeout=JOB_TIMEOUT_SECONDS,
		job_id=f"kb:{method}:{request_name}",
		deduplicate=True,
		enqueue_after_commit=True,
		request_name=request_name,
	)


# ---------------------------------------------------------------- job 1: the farmer rows


def build_farmer_logs(request_name: str, registry=None) -> None:
	"""Background job: a KB Send Log row for each farmer of the area, then queue the SMS."""
	request = frappe.get_doc(REQUEST, request_name)
	if request.logs_ready:
		return
	job_user = frappe.session.user
	frappe.set_user(request.owner)
	try:
		done = set(frappe.get_all(LOG, filters={"send_request": request.name}, pluck="farmer_id"))
		registry = registry or broadcast_delivery.SyncAccountRegistry()
		recipients = broadcast_delivery.log_area_farmers(
			request, registry, done, lambda row: _log_farmer(request, row, registry)
		)
		refresh_send_count(request.article)
		request.db_set(
			{
				"logs_ready": 1,
				"logs_ready_at": now_datetime(),
				"recipients": recipients,
				"delivery_status": "Queued",
			}
		)
	except Exception:
		_mark_failed(request)
		raise
	finally:
		frappe.set_user(job_user)
	enqueue_job("queue_farmer_sms", request.name)


def _log_farmer(request, row: dict, registry) -> None:
	phone, status = broadcast_delivery.farmer_contact(row, registry)
	log = frappe.get_doc(
		{
			"doctype": LOG,
			"article": request.article,
			"send_request": request.name,
			"recipient": phone or row["internal_record_id"],
			"channel": "SMS" if request.sms else "Telegram",
			"sent_by": request.owner,
			"farmer_id": row["internal_record_id"],
			"reg_id": row.get("functional_record_id"),
			"farmer_name": broadcast_delivery.farmer_name(row),
			"phone": phone,
			"status": status if request.sms else None,
			"telegram_status": status if request.telegram else None,
			**broadcast_delivery.area_of(request, row),
		}
	)
	log.flags.from_send_job = True  # send_count is recounted once, at the end of the job
	log.insert(ignore_permissions=True)  # the system's record of the send


# ---------------------------------------------------------------- job 2: the SMS


def queue_farmer_sms(request_name: str) -> None:
	"""Background job: queue the SMS, then the Telegram message, of every row that has a phone
	number and no OAN Message for that channel yet. (The name is kept for the queued jobs.)"""
	request = frappe.get_doc(REQUEST, request_name)
	if (
		not ((request.sms or request.telegram) and request.logs_ready)
		or request.delivery_status == "Completed"
	):
		return
	request.db_set("delivery_status", "Sending", commit=True)
	try:
		if request.sms:
			for row in frappe.get_all(
				LOG,
				filters={
					"send_request": request.name,
					"phone": ("is", "set"),
					"oan_message": ("is", "not set"),
					"status": "Queued",
				},
				fields=["name", "phone"],
				order_by="name asc",
			):
				_queue_row(request, row)
		if request.telegram:
			broadcast_delivery.queue_telegram(
				LOG,
				{"send_request": request.name},
				request.message,
				reference_doctype=REQUEST,
				reference_name=request.name,
				event=KB_SENT,
				language=request.language,
				# The SMS time stays the row's; a Telegram-only row takes the Telegram one.
				sent_fields=() if request.sms else ("sent_on",),
			)
	except Exception:
		_mark_failed(request)
		raise
	request.db_set("delivery_status", "Completed")


def _queue_row(request, row) -> None:
	message = queue_sms(
		recipient=row.phone,
		text=request.message,
		purpose="broadcast",
		source_reference=row.name,
		reference_doctype=REQUEST,
		reference_name=request.name,
		event=KB_SENT,
		language=request.language,
	)
	values = {"oan_message": message} if message else {"status": "Not sent"}
	if message:
		values["sent_on"] = now_datetime()
	frappe.db.set_value(LOG, row.name, values)
	# With the OAN Message, so a restart does not send this SMS again.
	frappe.db.commit()  # nosemgrep: frappe-semgrep-rules.rules.frappe-manual-commit


# ---------------------------------------------------------------- failures and SMS states


def _mark_failed(request) -> None:
	"""Keep what was committed and record the failure; resume_unfinished takes up the rest."""
	frappe.db.rollback()
	request.db_set("delivery_status", "Failed")
	frappe.log_error(
		title="KB send to farmers stopped", reference_doctype=REQUEST, reference_name=request.name
	)
	frappe.db.commit()  # nosemgrep: frappe-semgrep-rules.rules.frappe-manual-commit


def resume_unfinished() -> None:
	"""Scheduled: queue again the job that the requests of the last hours did not finish."""
	for request in frappe.get_all(
		REQUEST,
		filters={
			"delivery_status": ("in", ("Queued", "Sending", "Failed")),
			"creation": (">=", add_to_date(now_datetime(), hours=-RESUME_HOURS)),
		},
		fields=["name", "logs_ready"],
	):
		enqueue_job("queue_farmer_sms" if request.logs_ready else "build_farmer_logs", request.name)


def sync_sms_status() -> None:
	"""Scheduled: copy the SMS and Telegram states OAN Messaging recorded in the last day to the KB
	Send Log rows.

	OAN Messaging updates its rows without document events, so they are read.
	"""
	messages = dict(
		frappe.get_all(
			"OAN Message",
			filters={
				"reference_doctype": REQUEST,
				"event": KB_SENT,
				"channel": "SMS",
				"status": ("!=", "Queued"),
				"modified": (">=", add_to_date(now_datetime(), days=-1)),
			},
			fields=["name", "status"],
			as_list=True,
		)
	)
	for batch in create_batch(list(messages), 1000):
		for row in frappe.get_all(
			LOG, filters={"oan_message": ("in", batch)}, fields=["name", "status", "oan_message"]
		):
			if row.status != messages[row.oan_message]:
				frappe.db.set_value(LOG, row.name, "status", messages[row.oan_message])
	broadcast_delivery.sync_telegram_status(REQUEST, KB_SENT, (LOG,))
