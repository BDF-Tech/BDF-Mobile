"""What each app user may do, worked out from their ERP permissions (Role Permission Manager) — never from code.

Each app feature is tied to one doctype + one permission. The app shows a tile / button only when the
feature is True, so removing a role in the ERP removes the screen at the next refresh, with no APK change.
A new app feature = one new line in FEATURES (and its role rows in Role Permission Manager).
"""
import frappe

# feature: (dashboard it belongs to, label, doctype, permission)
FEATURES = {
	# customer
	"place_order": ("customer", "Place order", "Sales Order", "create"),
	"orders": ("customer", "My orders", "Sales Order", "read"),
	"invoices": ("customer", "Invoices", "Sales Invoice", "read"),
	"ledger": ("customer", "Ledger", "Sales Invoice", "read"),
	"crates": ("customer", "Crate balance", "Crate Delivery", "read"),
	# franchise POS
	"pos_bill": ("customer", "POS: make bills", "Franchise Sale", "create"),
	"pos_bills": ("customer", "POS: see bills", "Franchise Sale", "read"),
	"pos_day_close": ("customer", "POS: close the day", "Franchise Day Close", "submit"),
	"pos_deliveries": ("customer", "POS: confirm BDF deliveries", "Franchise Stock Receipt", "submit"),
	"pos_stock": ("customer", "POS: stock book", "Franchise Stock Ledger", "read"),
	"pos_own_items": ("customer", "POS: own items (list / MRP)", "Franchise Item", "create"),
	"pos_own_stock": ("customer", "POS: own items stock in", "Franchise Item Receipt", "submit"),
	# complaints (everyone who raises them)
	"complaint_raise": ("all", "Raise a complaint", "Customer Complaint", "create"),
	"complaints": ("all", "My complaints", "Customer Complaint", "read"),
	# driver
	"driver_trips": ("driver", "Trips", "Vehicle Movement Log", "read"),
	"crate_delivery": ("driver", "Deliver crates", "Crate Delivery", "create"),
	# dispatch
	"dispatch_trips": ("dispatch", "Trips today", "Vehicle Movement Log", "read"),
	"dispatch_plan_trips": ("dispatch", "Trip schedule (create VMLs)", "Vehicle Movement Log", "create"),
	# security
	"gate_pass": ("security", "Gate passes", "Material Gate Pass", "read"),
	"gate_pass_create": ("security", "New gate pass", "Material Gate Pass", "create"),
	"gate_pass_submit": ("security", "Check out a gate pass", "Material Gate Pass", "submit"),
	"security_vml": ("security", "Vehicle movement (VML)", "Vehicle Movement Log", "read"),
	# employee
	"attendance": ("employee", "My attendance", "Attendance", "read"),
	"checkin": ("employee", "Check in / out", "Employee Checkin", "create"),
	# admin overview
	"admin_sales": ("master", "Sales today", "Sales Invoice", "read"),
	"admin_attendance": ("master", "Attendance today", "Attendance", "read"),
	"admin_complaints": ("master", "All complaints", "Customer Complaint", "read"),
}


def access_for(user=None):
	"""{feature: True/False} for the user, from their own permissions."""
	user = user or frappe.session.user
	out = {}
	for key, (_d, _l, doctype, ptype) in FEATURES.items():
		try:
			out[key] = bool(frappe.db.exists("DocType", doctype)) and bool(frappe.has_permission(doctype, ptype, user=user))
		except Exception:
			out[key] = False
	return out


@frappe.whitelist()
def get_app_access():
	if frappe.session.user == "Guest":
		frappe.throw("Please login first", frappe.PermissionError)
	return access_for()
