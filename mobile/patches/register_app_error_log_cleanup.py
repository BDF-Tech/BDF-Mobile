import frappe


def execute():
	"""Delete App Error Log entries older than 30 days (Log Settings)."""
	if not frappe.db.exists("DocType", "App Error Log"):
		return
	ls = frappe.get_single("Log Settings")
	ls.register_doctype("App Error Log", 30)
	ls.save(ignore_permissions=True)
