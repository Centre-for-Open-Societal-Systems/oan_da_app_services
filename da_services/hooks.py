app_name = "da_services"
app_title = "DA Services"
app_publisher = "COSS - Centre for Open Societal Systems"
app_description = "OpenAgriNet Ethiopia DA Services (Part 2): Development Agent supervision, KPI, performance, leave and lifecycle management"
app_email = "admin@openagrinet.org"
app_license = "mit"

# Apps
# ------------------

required_apps = ["oan_auth_service", "oan_messaging_service"]

# Register Werkzeug REST routes for Frappe API Map
before_request = ["da_services.api.router.ensure_routes_registered"]

# Denied-access audit rows are queued during the request (the failing transaction is
# rolled back) and persisted here in their own commit.
after_request = ["da_services.utils.audit.flush"]

add_to_apps_screen = [
	{
		"name": "da_services",
		"title": "DA Services",
		"route": "/desk/da-services",
	}
]

# Includes in <head>
# ------------------

# include js, css files in header of desk.html
# app_include_css = "/assets/da_services/css/da_services.css"
app_include_js = "/assets/da_services/js/geo_cascade.js"

# include js, css files in header of web template
# web_include_css = "/assets/da_services/css/da_services.css"
# web_include_js = "/assets/da_services/js/da_services.js"

# include custom scss in every website theme (without file extension ".scss")
# website_theme_scss = "da_services/public/scss/website"

# include js, css files in header of web form
# webform_include_js = {"doctype": "public/js/doctype.js"}
# webform_include_css = {"doctype": "public/css/doctype.css"}

# include js in page
# page_js = {"page" : "public/js/file.js"}

# include js in doctype views
# doctype_js = {"doctype" : "public/js/doctype.js"}
# doctype_list_js = {"doctype" : "public/js/doctype_list.js"}
# doctype_tree_js = {"doctype" : "public/js/doctype_tree.js"}
# doctype_calendar_js = {"doctype" : "public/js/doctype_calendar.js"}

# Svg Icons
# ------------------
# include app icons in desk
# app_include_icons = "da_services/public/icons.svg"

# Home Pages
# ----------

# application home page (will override Website Settings)
# home_page = "login"

# website user home page (by Role)
# role_home_page = {
# 	"Role": "home_page"
# }

# Generators
# ----------

# automatically create page for each record of this doctype
# website_generators = ["Web Page"]

# automatically load and sync documents of this doctype from downstream apps
# importable_doctypes = [doctype_1]

# Jinja
# ----------

# add methods and filters to jinja environment
# jinja = {
# 	"methods": "da_services.utils.jinja_methods",
# 	"filters": "da_services.utils.jinja_filters"
# }

# Installation
# ------------

# The five DA Services roles (FSD Appendix B) are seeded so a fresh site comes up
# usable; migrate re-runs the seed idempotently.
after_install = "da_services.setup.install.after_install"
after_migrate = "da_services.setup.install.after_migrate"

# Uninstallation
# ------------

# before_uninstall = "da_services.uninstall.before_uninstall"
# after_uninstall = "da_services.uninstall.after_uninstall"

# Integration Setup
# ------------------
# To set up dependencies/integrations with other apps
# Name of the app being installed is passed as an argument

# before_app_install = "da_services.utils.before_app_install"
# after_app_install = "da_services.utils.after_app_install"

# Integration Cleanup
# -------------------
# To clean up dependencies/integrations with other apps
# Name of the app being uninstalled is passed as an argument

# before_app_uninstall = "da_services.utils.before_app_uninstall"
# after_app_uninstall = "da_services.utils.after_app_uninstall"

# Build
# ------------------
# To hook into the build process

# after_build = "da_services.build.after_build"

# Desk Notifications
# ------------------
# See frappe.core.notifications.get_notification_config

# notification_config = "da_services.notifications.get_notification_config"

# Awesome Bar
# -----------
# Extra search results: list of dicts with label, description, route, index.
# route: ["List", "ToDo"], "/desk/docs/some/page", or "https://example.com"
# awesomebar_search = ["da_services.search.awesomebar_results"]

# Permissions
# -----------
# Permissions evaluated in scripted ways

# Document Events
# ---------------
# Hook on document methods and events

# doc_events = {
# 	"*": {
# 		"on_update": "method",
# 		"on_cancel": "method",
# 		"on_trash": "method"
# 	}
# }

doc_events = {
	"User": {
		# On create and on every later save of a User with a DA Registry ID: create or update
		# the DA's hierarchy node and RBAC and Kebele assignments from their DA Registry
		# record (in the request, not a job).
		"after_insert": "da_services.services.da_registry_assignment_sync.on_user_update",
		"on_update": "da_services.services.da_registry_assignment_sync.on_user_update",
	},
	"*": {
		# DocTypes of the DA Services module with an active Workflow only: approve the creator's own level
		# (Approve rows with Allow Self Approval).
		"after_insert": "da_services.services.workflow_levels.approve_creator_level",
	},
}

# Scheduled Tasks
# ---------------

scheduler_events = {
	"cron": {
		"*/5 * * * *": [
			"da_services.integrations.grievance.queue.process_pending",
			"da_services.services.farmer_updates.process_pending_farmer_updates",
			# DA Broadcast logs: the SMS states OAN Messaging has recorded since the send.
			"da_services.services.broadcast_delivery.sync_sms_status",
			# KB Send Log rows: the same, for articles sent to farmers.
			"da_services.services.kb_send_delivery.sync_sms_status",
		],
	},
	"hourly": [
		# Farmer broadcasts whose background job stopped part-way: carry on with the farmers left.
		"da_services.services.broadcast_delivery.resume_unfinished",
		"da_services.services.kb_send_delivery.resume_unfinished",
		# Password OTPs (forgot and change): mark lapsed ones Expired, delete rows older than a day.
		"da_services.da_services.doctype.da_password_reset_otp.da_password_reset_otp.cleanup_expired",
		# Planned visits whose scheduled_date + scheduled_time has passed → Missed + in-app notify.
		"da_services.services.visits.mark_past_planned_visits_missed",
	],
	"daily": [
		# Grant DA RBAC Assignment scopes as User Permissions on effective_from; revoke after effective_to.
		"da_services.services.rbac_user_permissions.sync_all_user_permissions",
		# DA Kebele User Permission for an Effective DA Kebele Assignment from its effective_date.
		"da_services.services.kebele_user_permissions.sync_all_user_permissions",
		# User Permissions on User from DA Hierarchy: each user and everyone below them.
		"da_services.services.hierarchy_user_permissions.sync_all_user_permissions",
		# DA Master code lists (DA Position, ...) from Master Data attributes, logged in with the
		# Master Data Sync account of DA Services Settings, as the geo sync.
		"da_services.services.attribute_master_sync.sync_attribute_masters_scheduled",
	],
	"daily_long": [
		# DA Country / Region / Zone / Woreda / Kebele masters, logged in with the
		# Master Data Sync account of DA Services Settings.
		"da_services.services.geo_master_sync.sync_geo_masters_scheduled",
		# DA Kebele / DA Hierarchy farmer_count from the Farmer Registry (as GET /farmers counts):
		# one long-queue job per Woreda, then the full roll-up; same Master Data Sync account.
		"da_services.services.hierarchy_farmer_count.sync_farmer_counts_scheduled",
		# DA Hierarchy nodes from the DA Registry (fields, status, parent from reports_to): one
		# long-queue job per 500 Users, at most 10 at a time, then one relink; same account.
		"da_services.services.hierarchy_rebuild.sync_hierarchy_scheduled",
		# DA Kebele grievance_count from the Grievance Service (calendar-month totals),
		# logged in with the same Master Data Sync account.
		"da_services.services.hierarchy_grievance_count.sync_grievance_counts_scheduled",
	],
}

# Testing
# -------

before_tests = "da_services.setup.install.before_tests"

# Extend DocType Class
# ------------------------------
#
# Specify custom mixins to extend the standard doctype controller.
# extend_doctype_class = {
# 	"Task": "da_services.custom.task.CustomTaskMixin"
# }

# Overriding Methods
# ------------------------------
#
# override_whitelisted_methods = {
# 	"frappe.desk.doctype.event.event.get_events": "da_services.event.get_events"
# }
#
# each overriding function accepts a `data` argument;
# generated from the base implementation of the doctype dashboard,
# along with any modifications made in other Frappe apps
# override_doctype_dashboards = {
# 	"Task": "da_services.task.get_dashboard_data"
# }

# exempt linked doctypes from being automatically cancelled
#
# auto_cancel_exempted_doctypes = ["Auto Repeat"]

# Ignore links to specified DocTypes when deleting documents
# -----------------------------------------------------------

# ignore_links_on_delete = ["Communication", "ToDo"]

# Request Events
# ----------------
# before_request = ["da_services.utils.before_request"]
# after_request = ["da_services.utils.after_request"]

# Job Events
# ----------
# before_job = ["da_services.utils.before_job"]
# after_job = ["da_services.utils.after_job"]

# User Data Protection
# --------------------

# user_data_fields = [
# 	{
# 		"doctype": "{doctype_1}",
# 		"filter_by": "{filter_by}",
# 		"redact_fields": ["{field_1}", "{field_2}"],
# 		"partial": 1,
# 	},
# 	{
# 		"doctype": "{doctype_2}",
# 		"filter_by": "{filter_by}",
# 		"partial": 1,
# 	},
# 	{
# 		"doctype": "{doctype_3}",
# 		"strict": False,
# 	},
# 	{
# 		"doctype": "{doctype_4}"
# 	}
# ]

# Authentication & Profile Resolution
# -----------------------------------
# Integrates with oan_auth_service to enrich user introspection (GET /api/v1/auth/me)
# with DA-specific scope data. Auth itself is handled by oan_auth_service's middleware.

on_user_profile = ["da_services.api.v1.profile.resolve_user_profile_hook"]
oan_service_prefix = "DA"

# Automatically update python controller files with type annotations for this app.
# export_python_type_annotations = True

# default_log_clearing_doctypes = {
# 	"Logging DocType Name": 30  # days to retain logs
# }

# Translation
# ------------
# List of apps whose translatable strings should be excluded from this app's translations.
# ignore_translatable_strings_from = []
