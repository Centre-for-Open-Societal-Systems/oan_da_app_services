"""Create the DA Clients every site needs for POST /sso/login: DA Web and DA App (Development Agents only).

Without them every login is refused as Unauthorized Application, because the X-Client header
must name an enabled DA Clients row. Rows that already exist are left as admins set them.
"""

import frappe

from da_services.da_settings.doctype.da_clients.da_clients import ensure_default_clients


def execute():
	frappe.reload_doc("da_settings", "doctype", "da_clients")
	ensure_default_clients()
