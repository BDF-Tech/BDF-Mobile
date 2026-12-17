"""Employee Checkin with several allowed locations. Frappe HR (v15, v16) allows one location per Shift Assignment, so a
check-in at the plant and a check-out at the office is refused. Here any location listed on Employee App Access is fine;
with no list, Frappe HR's own rule stays. Works for check-ins from the BDF app, the Frappe HR app and the desk."""
import frappe
from frappe import _
from frappe.utils import flt
from hrms.hr.doctype.employee_checkin.employee_checkin import CheckinRadiusExceededError, EmployeeCheckin
from hrms.hr.utils import get_distance_between_coordinates

from mobile.app_device import installed, setting


def allowed_locations(employee):
	if not installed():
		return []
	names = frappe.get_all("Employee App Location", filters={"parent": employee, "parenttype": "Employee App Access"},
		pluck="shift_location", order_by="idx")
	if not names:
		return []
	found = {r.name: r for r in frappe.get_all("Shift Location", filters={"name": ["in", names]},
		fields=["name", "location_name", "latitude", "longitude", "checkin_radius"])}
	return [found[n] for n in dict.fromkeys(names) if n in found]


def nearest(locations, latitude, longitude):
	"""(location, metres) of the closest one, locations the point is inside of first."""
	rows = [(loc, get_distance_between_coordinates(loc.latitude, loc.longitude, flt(latitude), flt(longitude))) for loc in locations]
	return min(rows, key=lambda r: (flt(r[0].checkin_radius) > 0 and r[1] > r[0].checkin_radius, r[1]))


class AppEmployeeCheckin(EmployeeCheckin):
	def validate(self):
		if self.is_new() and not self.flags.from_bdf_app and setting("checkin_only_from_app") \
				and frappe.db.get_value("Employee", self.employee, "user_id") == frappe.session.user:
			frappe.throw(_("Please check in and check out from the BDF app."))
		super().validate()

	def validate_distance_from_shift_location(self):
		locations = allowed_locations(self.employee)
		if not locations:
			return super().validate_distance_from_shift_location()
		if not frappe.db.get_single_value("HR Settings", "allow_geolocation_tracking"):
			return
		if not (self.latitude or self.longitude):
			frappe.throw(_("Latitude and longitude values are required for checking in."))
		place, metres = nearest(locations, self.latitude, self.longitude)
		if flt(place.checkin_radius) > 0 and metres > place.checkin_radius:
			away = f"{metres / 1000:.1f} km" if metres >= 1000 else f"{round(metres)} m"
			frappe.throw(
				_("You are {0} away from {1}. Check in from: {2}.").format(
					away, place.location_name or place.name, ", ".join(l.location_name or l.name for l in locations)),
				exc=CheckinRadiusExceededError)
		self.device_id = self.device_id or place.name  # Frappe HR's "Location / Device ID"
