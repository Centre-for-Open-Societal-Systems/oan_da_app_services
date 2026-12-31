// Copyright (c) 2026, COSS - Centre for Open Societal Systems and contributors
// For license information, please see license.txt

frappe.treeview_settings["DA Hierarchy"] = {
	// Like Department: the tree starts at the one root record, "All DA Hierarchy".
	ignore_fields: ["parent_da_hierarchy"],
	// "Add Child" uses Frappe's frappe.desk.treeview.add_node (the default): Desk's session is
	// accepted there, while every da_services.* method path needs a JWT (oan_auth_service).
	root_label: "All DA Hierarchy",
	get_tree_root: true,
	menu_items: [
		{
			label: __("New DA Hierarchy"),
			action: function () {
				frappe.new_doc("DA Hierarchy", true);
			},
			condition: 'frappe.boot.user.can_create.indexOf("DA Hierarchy") !== -1',
		},
		{
			// Re-read every DA's record and put each node under the boss its Reports To names.
			label: __("Rebuild from DA Registry"),
			action: function () {
				frappe.confirm(
					__(
						"Re-read every DA's record from the DA Registry and move each node under the boss it reports to? This runs in the background."
					),
					() =>
						frappe
							.call({
								// run_doc_method on the root: Desk's session is accepted there,
								// while a da_services.* method path needs a JWT.
								method: "run_doc_method",
								args: {
									dt: "DA Hierarchy",
									dn: "All DA Hierarchy",
									method: "rebuild_from_registry",
								},
							})
							.then((r) =>
								frappe.show_alert({
									message: r.message && r.message.queued
										? __("Rebuild queued. Refresh the tree when it has run.")
										: __("A rebuild is already queued."),
									indicator: "blue",
								})
							)
				);
			},
			condition: () =>
				frappe.user.has_role("System Manager") || frappe.user.has_role("OAN Administrator"),
		},
	],
	onload: function (treeview) {
		treeview.make_tree();
	},
};
