frappe.ui.form.on("Employee App Access", {
	refresh(frm) {
		if (frm.is_new() || !frm.perm[0]?.write || !(frm.doc.device_id || frm.doc.last_blocked_on)) return;
		frm.add_custom_button(__("Reset Login"), () => {
			frappe.confirm(
				__("{0} will be logged out everywhere. The next phone they log in with becomes their registered phone. Continue?", [
					frappe.utils.escape_html(frm.doc.employee_name || frm.doc.employee),
				]),
				() => frm.call("reset_login").then(() => {
					frappe.show_alert({ message: __("Login reset"), indicator: "green" });
					frm.reload_doc();
				})
			);
		});
	},
});
