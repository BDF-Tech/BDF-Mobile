import frappe
from frappe import _
from frappe.model.document import Document
from frappe.sessions import clear_sessions


class EmployeeAppAccess(Document):
	@frappe.whitelist()
	def reset_login(self):
		"""Forget the registered phone and log the employee out everywhere; the next phone they log in with is registered."""
		self.check_permission("write")
		old = self.device_name or self.device_id
		self.update({"device_id": None, "device_name": None, "registered_on": None, "last_blocked_on": None,
			"last_blocked_device": None})
		self.save()
		self.add_comment("Info", _("Login reset. Old phone: {0}").format(old or _("none")))
		user = frappe.db.get_value("Employee", self.employee, "user_id")
		if user:
			clear_sessions(user, keep_current=user == frappe.session.user, force=True)
