"""Fill plot_ref on open DA Visits planned before it was required.

The plot conflict check matches on plot_ref, so open visits with none never block a new
plan. Only a farmer whose visits name exactly one plot is filled (plot_name too when that
is unambiguous); other farmers are left empty rather than guessed.
"""

from collections import defaultdict

import frappe

from da_services.da_services.doctype.da_visit.da_visit import OPEN_STATES


def execute():
	filled, skipped = backfill_plot_ref()
	print(f"backfill_visit_plot_ref: filled {filled} open visit(s), left {skipped} without a known plot")


def backfill_plot_ref(farmer_ids: list[str] | None = None) -> tuple[int, int]:
	"""Return (filled, skipped) counts of open visits that had no plot_ref."""
	filters = {"farmer_id": ("in", farmer_ids) if farmer_ids else ("is", "set")}
	plot_refs: dict[str, set[str]] = defaultdict(set)
	plot_names: dict[str, set[str]] = defaultdict(set)
	empty_open: dict[str, list[str]] = defaultdict(list)

	for row in frappe.get_all(
		"DA Visit",
		filters=filters,
		fields=["name", "farmer_id", "plot_ref", "plot_name", "physical_status"],
		limit=0,
	):
		plot_ref = (row.plot_ref or "").strip()
		if plot_ref:
			plot_refs[row.farmer_id].add(plot_ref)
			if (row.plot_name or "").strip():
				plot_names[row.farmer_id].add(row.plot_name.strip())
		elif row.physical_status in OPEN_STATES:
			empty_open[row.farmer_id].append(row.name)

	filled = skipped = 0
	for farmer_id, names in empty_open.items():
		if len(plot_refs[farmer_id]) != 1:
			skipped += len(names)
			continue
		values = {"plot_ref": next(iter(plot_refs[farmer_id]))}
		if len(plot_names[farmer_id]) == 1:
			values["plot_name"] = next(iter(plot_names[farmer_id]))
		for name in names:
			frappe.db.set_value("DA Visit", name, values, update_modified=False)
		filled += len(names)
	return filled, skipped
