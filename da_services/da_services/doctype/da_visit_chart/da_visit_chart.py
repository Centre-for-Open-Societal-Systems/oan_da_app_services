# Copyright (c) 2026, OpenAgriNet and contributors
# For license information, please see license.txt

from frappe.model.document import Document


class DAVisitChart(Document):
	"""Holds no data: read permission on it opens the visits chart feeder (`/charts/visits`)."""
