"""Translate grievance service payloads into our schemas.

Field names on the right-hand side are the Grievance Service API contract names.
Change them here and nowhere else.

Responses are not translated: the DA routes return the upstream ``data``
payload as it arrives. This module only builds the submission body and reads
upstream error text.
"""

from __future__ import annotations

import re

from .schemas import GrievanceResult, GrievanceSubmission

SUBMISSION_CHANNEL = "Development Agent Assisted"
_ALREADY_FILED = re.compile(r"already been filed as\s+([A-Za-z0-9][A-Za-z0-9-]*)", re.IGNORECASE)
_TAGS = re.compile(r"<[^>]+>")


def error_text(body, fallback: str = "") -> str:
	parts = [fallback or ""]
	if isinstance(body, dict):
		message = body.get("message")
		if isinstance(message, dict):
			message = message.get("message") or ""
		parts.append(str(message or ""))
		server = body.get("_server_messages")
		if server:
			parts.append(str(server))
		exc = body.get("exception") or body.get("exc")
		if exc:
			parts.append(str(exc))
	return _TAGS.sub("", " ".join(part for part in parts if part))


def ticket_from_duplicate(text: str) -> str | None:
	"""Ticket named when the service refuses a repeated client_submission_uuid."""
	match = _ALREADY_FILED.search(_TAGS.sub("", text or ""))
	return match.group(1) if match else None


def to_upstream_submission(submission: GrievanceSubmission) -> dict:
	"""K6 body. ``subject`` has no upstream field, so it is folded into the description."""
	description = (submission.description or "").strip()
	subject = (submission.subject or "").strip()
	if subject and subject not in description:
		description = f"{subject}\n\n{description}".strip() if description else subject

	body = {
		"client_submission_uuid": submission.client_submission_uuid,
		"submission_channel": SUBMISSION_CHANNEL,
		"submitter_type": submission.submitter_type,
		"submitter_name": submission.submitter_name or submission.complainant_name,
		"farmer_id": submission.farmer_id,
		"contact_mobile": submission.contact_mobile,
		"contact_email": submission.contact_email,
		"administrative_area": submission.administrative_area,
		"administrative_unit": submission.administrative_unit,
		"service_category": submission.service_category or submission.category or None,
		"grievance_type": submission.grievance_type or submission.subcategory or None,
		"description": description,
		"desired_outcome": submission.desired_outcome,
		"is_anonymous": 1 if submission.is_anonymous else 0,
		"consent_given": 1 if submission.consent_given else 0,
	}
	if submission.skip_duplicate_check:
		body["skip_duplicate_check"] = 1
	return {key: value for key, value in body.items() if value is not None and value != ""} | {
		"submission_channel": SUBMISSION_CHANNEL,
		"is_anonymous": body["is_anonymous"],
		"consent_given": body["consent_given"],
	}


def location_text(payload: dict) -> str | None:
	"""Place label for a list row.

	A display string or hierarchy wins. A list row that only has the area id
	uses ``administrative_unit``, then that id.
	"""
	location = payload.get("location")
	if isinstance(location, str) and location.strip():
		return location.strip()
	hierarchy = payload.get("administrative_hierarchy")
	source = hierarchy if isinstance(hierarchy, dict) else payload
	parts: list[str] = []
	for level in ("kebele", "woreda", "zone", "region"):
		name = source.get(level)
		if isinstance(name, str) and name and name not in parts:
			parts.append(name)
	if parts:
		return ", ".join(parts)
	unit = payload.get("administrative_unit")
	if isinstance(unit, str) and unit.strip():
		return unit.strip()
	area = payload.get("administrative_area")
	if isinstance(area, str) and area.strip():
		return area.strip()
	return None


def to_grievance_result(payload: dict) -> GrievanceResult:
	ticket = payload.get("ticket_id") or payload.get("ticket_number")
	raw_attachments = payload.get("attachments") or []
	attachments = [row for row in raw_attachments if isinstance(row, dict)]
	return GrievanceResult(
		accepted=bool(payload.get("accepted", False)),
		ticket_id=ticket,
		ticket_number=payload.get("ticket_number") or ticket,
		message=payload.get("message"),
		retryable=bool(payload.get("retryable", False)),
		attachments=attachments,
		raw=payload,
	)
