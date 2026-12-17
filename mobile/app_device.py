"""One phone per employee (like a POS login): the app login works only on the phone the employee first logged in with,
until someone with write access clicks Reset Login on Employee App Access.

Phones do not give apps their MAC address (Android 6+ and iPhone), so the app sends the phone's own ID in X-Device-Id.
Only logins linked to an active Employee are checked; customers and the web desk are not. Off until it is switched on
in App Access Settings. The records are written by the system at login, whatever the employee's own permissions are."""
import frappe
from frappe import _
from frappe.utils import now_datetime

ACCESS = "Employee App Access"


def installed():
	"""False between a deploy and its migrate: logins and check-ins must keep working as before."""
	return bool(frappe.db.exists("DocType", "App Access Settings") and frappe.db.exists("DocType", ACCESS))


def setting(field):
	return frappe.db.get_single_value("App Access Settings", field) if installed() else None


def _header(name, size=140):
	request = getattr(frappe.local, "request", None)
	return ((request.headers.get(name) if request else None) or "").strip()[:size]


def is_app_request():
	return bool(_header("X-App-Version") or _header("User-Agent").startswith("Dart/"))


def on_login(login_manager):
	if not is_app_request() or not setting("one_phone_per_employee"):
		return
	employee = frappe.db.get_value("Employee", {"user_id": login_manager.user, "status": "Active"}, "name")
	if employee:
		check_phone(employee, login_manager.user)
		frappe.db.set_value(ACCESS, employee, "last_login", now_datetime(), update_modified=False)


def check_phone(employee, user):
	"""Stop if this is not the employee's phone; register it if they have none yet."""
	device_id, device_name = _header("X-Device-Id"), _header("X-Device-Name") or _header("X-Device")
	row = frappe.db.get_value(ACCESS, employee, ["name", "device_id", "device_name", "allow_any_phone"], as_dict=True, for_update=True)
	if not row:
		doc = frappe.get_doc({"doctype": ACCESS, "employee": employee})
		doc.insert(ignore_permissions=True, ignore_if_duplicate=True)
		row = frappe._dict(name=employee, device_id=None, device_name=None, allow_any_phone=0)
	if row.allow_any_phone:
		return
	if not device_id:
		frappe.throw(_("Please update the BDF app to the latest version, then log in again."))
	if row.device_id == device_id:
		return
	if row.device_id:
		_blocked(employee, user, device_name,
			_("This login is registered on another phone ({0}). Ask HR / IT to reset your login to use this phone.").format(
				row.device_name or _("unknown phone")))
	if frappe.db.exists(ACCESS, {"device_id": device_id, "allow_any_phone": 0, "name": ["!=", employee]}):
		_blocked(employee, user, device_name,
			_("This phone is already registered to another employee. Please use your own phone."))
	frappe.db.set_value(ACCESS, employee, {"device_id": device_id, "device_name": device_name, "registered_on": now_datetime()})


def _blocked(employee, user, device_name, message):
	from mobile.app_error_log import _insert

	frappe.db.rollback()  # keep only the note below, nothing half done by this request
	frappe.db.set_value(ACCESS, employee, {"last_blocked_on": now_datetime(), "last_blocked_device": device_name},
		update_modified=False)
	_insert(user=user, api="login", error_type="Login Blocked", error_message=message, source="Login")  # commits
	frappe.throw(message, title=_("Login Not Allowed"))
