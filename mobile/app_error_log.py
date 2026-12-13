"""App Error Log: every failed call from the mobile app, with who, which API, what was sent and why it failed.

Server side: `after_request` (hooks.py) looks at each finished `mobile.api.*` request and logs the failed ones
(HTTP 4xx/5xx, or HTTP 200 with the app's {"status": "error"} envelope). No API needs changing.
App side: `log_app_error` takes the errors that never reached the server (no internet, timeouts, app crashes).
Logins: `on_login` (hooks.py) adds one row (Source = Login) each time someone logs in from the app, with its version.
"""
import json
import re

import frappe
from frappe.rate_limiter import rate_limit
from frappe.utils import cint, strip_html

DOCTYPE = "App Error Log"
WATCHED = "/api/method/mobile.api."
SECRET = re.compile(r"pwd|password|passwd|otp|token|secret|api_key|signature|pin\b", re.I)
MAX_STR, MAX_LIST, MAX_JSON = 300, 25, 20000
# our apps only: the last of these frames in a traceback is the line that raised the error
OUR_FRAME = re.compile(r'File "(?:.*/)?apps/(?!frappe/|erpnext/)[^"]*?([^/"]+\.py)", line (\d+), in (\w+)')


def after_request(response, request):
	try:
		path = request.path or ""
		if not path.startswith(WATCHED):
			return
		body = _json_body(response)
		status = response.status_code
		envelope = _envelope_error(body)
		if status < 400 and not envelope:
			return
		_insert(
			api=path.rsplit(".", 1)[-1],
			status_code=status,
			error_type=(body or {}).get("exc_type") or ("App Error" if envelope else f"HTTP {status}"),
			error_message=envelope or _server_message(body) or f"HTTP {status}",
			traceback=_traceback(body),
			sent_data=_clean(_sent(frappe.local.form_dict)),
			source="Server",
		)
	except Exception:
		frappe.logger("app_error_log").error("could not write App Error Log", exc_info=True)


@frappe.whitelist(methods=["POST"])
@rate_limit(limit=120, seconds=60 * 60)
def log_app_error(api=None, error_type=None, error_message=None, status_code=None, sent_data=None, details=None):
	"""Errors seen by the app that the server never logged (no internet, timeout, app crash)."""
	_insert(
		api=(api or "")[:140] or None,
		status_code=cint(status_code) or None,
		error_type=(error_type or "App Error")[:140],
		error_message=(error_message or "")[:2000] or "Unknown app error",
		traceback=(details or "")[:20000] or None,
		sent_data=_clean(_parse(sent_data)) if sent_data else None,
		source="App",
	)
	return "ok"


def on_login(login_manager):
	"""A login from the mobile app: which app version the user has (one row per login, Source = Login)."""
	try:
		request = getattr(frappe.local, "request", None)
		if not request:
			return
		version = (request.headers.get("X-App-Version") or "").strip()
		# the app sends its version since 1.0.4; older apps (e.g. the Play Store one from July) are known by Dio's "Dart/..." user agent
		if not version and not (request.headers.get("User-Agent") or "").startswith("Dart/"):
			return  # the web desk, not the app
		_insert(
			user=login_manager.user,
			api="login",
			error_type="Login",
			error_message=f"Logged in with app version {version or 'unknown (old app)'}",
			source="Login",
			**({} if version else {"app_version": "Old app"}),  # so it shows in the version filter too
			commit=False,  # saved with the login itself
		)
	except Exception:
		frappe.logger("app_error_log").error("could not log app login", exc_info=True)


def _insert(user=None, commit=True, **values):
	if user is None:
		user = frappe.session.user if frappe.session.user != "Guest" else None
	headers = frappe.local.request.headers if getattr(frappe.local, "request", None) else {}
	doc = frappe.get_doc({
		"doctype": DOCTYPE,
		"user": user,
		"customer": _customer(user),
		"code_line": _code_line(values.get("traceback")),
		"app_version": (headers.get("X-App-Version") or "")[:40] or None,
		"device": (headers.get("X-Device") or "")[:140] or None,
		"ip_address": getattr(frappe.local, "request_ip", None),
		**values,
	})
	# a system log, like Frappe's own Error Log: written whatever the user's own permissions are
	doc.insert(ignore_permissions=True)
	if commit:
		frappe.db.commit()  # the failed request was rolled back; the log must stay


def _customer(user):
	if not user:
		return None
	return frappe.db.get_value("Portal User", {"user": user, "parenttype": "Customer"}, "parent")


def _json_body(response):
	if "json" not in (response.content_type or ""):
		return None
	try:
		return json.loads(response.get_data(as_text=True) or "null")
	except Exception:
		return None


def _envelope_error(body):
	"""The app's 'HTTP 200 but failed' answer: {"message": {"status": "error", "message": "..."}}."""
	inner = (body or {}).get("message") if isinstance(body, dict) else None
	if isinstance(inner, dict) and str(inner.get("status") or "").lower() in ("error", "failed", "fail"):
		return strip_html(str(inner.get("message") or "Failed"))[:2000]
	return None


def _server_message(body):
	if not isinstance(body, dict):
		return None
	try:
		msgs = [json.loads(m) for m in json.loads(body.get("_server_messages") or "[]")]
		text = " | ".join(strip_html(re.sub(r"<br\s*/?>", " ", str(m.get("message") or ""))) for m in msgs if isinstance(m, dict))
		if text.strip():
			return text.strip()[:2000]
	except Exception:
		pass
	exc = str(body.get("exception") or "")
	return re.sub(r"^[\w.]+(Error|Exception)\w*:\s*", "", exc)[:2000] or None


def _traceback(body):
	raw = (body or {}).get("exc") if isinstance(body, dict) else None
	if not raw:
		return None
	try:
		raw = "\n".join(json.loads(raw))
	except Exception:
		pass
	return str(raw)[-20000:]


def _code_line(tb):
	frames = OUR_FRAME.findall(tb or "")
	if not frames:
		return None
	f, line, fn = frames[-1]
	return f"{f} line {line}, in {fn}"[:140]


def _sent(form):
	return {k: _parse(v) for k, v in (form or {}).items() if k not in ("cmd", "csrf_token")}


def _parse(v):
	if isinstance(v, str) and v[:1] in "[{":
		try:
			return json.loads(v)
		except Exception:
			return v
	return v


def _mask(v, key=""):
	if key and SECRET.search(str(key)):
		return "***"
	if isinstance(v, dict):
		return {k: _mask(x, k) for k, x in v.items()}
	if isinstance(v, (list, tuple)):
		out = [_mask(x) for x in v[:MAX_LIST]]
		if len(v) > MAX_LIST:
			out.append(f"... {len(v) - MAX_LIST} more")
		return out
	if isinstance(v, str) and len(v) > MAX_STR:
		return v[:MAX_STR] + f"... ({len(v)} chars)"
	return v


def _clean(data):
	text = json.dumps(_mask(data), indent=1, default=str, ensure_ascii=False)
	return text if len(text) <= MAX_JSON else text[:MAX_JSON] + "\n... (cut)"
