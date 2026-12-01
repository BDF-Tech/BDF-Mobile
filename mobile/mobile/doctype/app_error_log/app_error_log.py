import frappe
from frappe.model.document import Document
from frappe.query_builder import Interval
from frappe.query_builder.functions import Now


class AppErrorLog(Document):
	"""One failed call from the mobile app. Written by mobile.app_error_log, never by hand."""

	@staticmethod
	def clear_old_logs(days=30):
		table = frappe.qb.DocType("App Error Log")
		frappe.db.delete(table, filters=(table.creation < (Now() - Interval(days=days))))
