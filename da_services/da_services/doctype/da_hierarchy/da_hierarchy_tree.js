// Copyright (c) 2026, COSS - Centre for Open Societal Systems and contributors
// For license information, please see license.txt

frappe.treeview_settings["DA Hierarchy"] = {
	// Like Department: the tree starts at the one root record, "All DA Hierarchy".
	ignore_fields: ["parent_da_hierarchy"],
	add_tree_node: "da_services.da_services.doctype.da_hierarchy.da_hierarchy.add_node",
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
								method: "da_services.services.hierarchy_rebuild.enqueue_rebuild",
								type: "POST",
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
