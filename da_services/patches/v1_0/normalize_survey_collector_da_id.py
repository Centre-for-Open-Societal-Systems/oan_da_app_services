"""Store readable DA-IDs on survey responses that hold a registry record UUID."""

import frappe

from da_services.services.da_lookup import DA_RECORD_ID_PATTERN, normalize_da_id

BATCH_SIZE = 500


def execute(names: list[str] | None = None):
	"""Convert only UUID-shaped collector values from the local User; skip and log the rest.

	``names`` limits the run to those responses (tests); ``None`` means every response.
	"""
	failures: list[str] = []
	resolved: dict[str, str | None] = {}
	failed: dict[str, str] = {}
	filters: dict = {"da_id": ("is", "set")}
	if names:
		filters["name"] = ("in", list(names))
	start = 0

	while True:
		rows = frappe.get_all(
			"DA Survey Response",
			filters=filters,
			fields=["name", "da_id"],
			order_by="name asc",
			limit_start=start,
			limit_page_length=BATCH_SIZE,
		)
		if not rows:
			break

		for row in rows:
			record_id = (row.da_id or "").strip()
			if not DA_RECORD_ID_PATTERN.fullmatch(record_id):
				continue

			if record_id in failed:
				failures.append(f"{row.name}: {record_id}: {failed[record_id]}")
				continue
			if record_id not in resolved:
				try:
					resolved[record_id] = normalize_da_id(record_id, allow_registry=False)
				except frappe.ValidationError as exc:
					failed[record_id] = str(exc)
					failures.append(f"{row.name}: {record_id}: {exc}")
					continue

			readable = resolved[record_id]
			if readable:
				frappe.db.set_value("DA Survey Response", row.name, "da_id", readable, update_modified=False)

		start += len(rows)
		if len(rows) < BATCH_SIZE:
			break

	if failures:
		frappe.log_error(
			title="Survey collector DA-ID patch skipped rows",
			message="\n".join(failures),
		)
