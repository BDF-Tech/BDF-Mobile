from mobile.mobile.doctype.tanker_weight_log.tanker_weight_log import capture_scale_data
import frappe
import json
import re
from mobile.app_access import access_for
from frappe.utils import today, add_days, get_first_day, get_last_day, getdate, flt, formatdate
from frappe.utils.nestedset import get_descendants_of
from erpnext.accounts.party import get_dashboard_info
from collections import defaultdict
from frappe.utils import flt, now_datetime


# =========================================================
# 🛠️ HELPER: RESOLVE CUSTOMER FROM LOGGED-IN USER
# =========================================================
def get_logged_in_customer():
    """
    Finds the Customer linked to the current session user.
    Logic: Checks 'Portal User' child table inside Customer doctype.
    """
    user = frappe.session.user
    if user == "Guest":
        frappe.throw("Please login first", frappe.PermissionError)

    # 1. Primary Lookup: 'Portal User' Child Table
    customer_id = frappe.db.get_value("Portal User", {"user": user}, "parent")

    if customer_id:
        return customer_id

    # 2. Fallback: Standard Contact Link
    contact_name = frappe.db.get_value("Contact", {"email_id": user}, "name")
    if contact_name:
        customer_id = frappe.db.get_value("Dynamic Link", {
            "parent": contact_name,
            "link_doctype": "Customer"
        }, "link_name")

    if customer_id:
        return customer_id

    frappe.throw(f"No Customer linked to user {user}. Please contact support.")

# =========================================================
# 📅 HELPER: DATE FILTERS (UPDATED)
# =========================================================


def get_date_range(filter_type, start_date=None, end_date=None):
    """
    Logic: 
    1. If 'Custom' is selected AND dates are provided -> Use them.
    2. ANYTHING else (Default) -> Return Last 7 Days.
    """
    today_date = today()

    # 1. Custom Logic
    if filter_type == "Custom" and start_date and end_date:
        return start_date, end_date

    # 2. Default Fallback: Last 7 Days
    # logic: today minus 7 days covers the past week
    from_date = add_days(today_date, -7)
    to_date = today_date

    return from_date, to_date

# =========================================================
# 📦 ITEM CATALOG API
# =========================================================


@frappe.whitelist()
def get_item_list():
    try:
        customer_id = get_logged_in_customer()
        if not customer_id:
            return {"error": f"No Customer linked to user {frappe.session.user}. Please contact support."}

        customer_details = frappe.db.get_value(
            "Customer",
            customer_id,
            ["default_price_list", "customer_group", "custom_app_template"],
            as_dict=True
        )

        price_list = customer_details.get("default_price_list")
        if not price_list and customer_details.get("customer_group"):
            price_list = frappe.db.get_value("Customer Group", customer_details["customer_group"], "default_price_list")
        if not price_list:
            price_list = frappe.db.get_value("Selling Settings", None, "selling_price_list") or "Standard Selling"

        template = customer_details.get("custom_app_template")
        if not template:
            return []

        allowed_rows = frappe.get_all(
            "Item Template Item",
            filters={"parent": template, "allow_on_app": 1},
            fields=["item as item_code", "uom"]
        )

        if not allowed_rows:
            return []

        allowed_item_codes = tuple(set(r.item_code for r in allowed_rows))
        allowed_uom_map = set(f"{r.item_code}_{r.uom}" for r in allowed_rows)

        items = frappe.db.sql("""
            SELECT
                i.item_code, i.item_name, i.image, i.item_group,
                i.stock_uom, i.sales_uom,
                COALESCE(ip.price_list_rate, 0) AS base_rate
            FROM `tabItem` i
            LEFT JOIN `tabItem Price` ip
                ON ip.item_code = i.item_code AND ip.price_list = %(price_list)s 
            WHERE
                i.item_code IN %(allowed_items)s
                AND i.is_sales_item = 1 
                AND i.disabled = 0
            ORDER BY i.item_name ASC
        """, {
            "price_list": price_list,
            "allowed_items": allowed_item_codes
        }, as_dict=True)

        if not items:
            return []

        all_uoms = frappe.db.get_all(
            "UOM Conversion Detail",
            filters={"parent": ["in", allowed_item_codes]},
            fields=["parent", "uom", "conversion_factor"]
        )

        uom_lookup = defaultdict(list)
        for u in all_uoms:
            uom_lookup[u.parent].append(u)

        # --- Create MOQ & Mandatory Rules Mapping for Flutter ---
        moq_map = {}
        customer_doc = frappe.get_doc("Customer", customer_id)
        if customer_doc.get("custom_minimumn_order"):
            for m in customer_doc.get("custom_minimumn_order"):
                moq_map[m.item] = {
                    "min_qty": flt(m.qty),
                    "is_moq_only": m.get("minimum_qty", 0) # 1 = Checkbox Ticked (MOQ), 0 = Unticked (Mandatory)
                }

        result = []
        for item in items:
            item_uom_rows = uom_lookup.get(item.item_code, [])
            uom_map = {row.uom: row.conversion_factor for row in item_uom_rows}
            if item.stock_uom not in uom_map:
                uom_map[item.stock_uom] = 1.0

            final_uoms_list = []
            for uom, factor in uom_map.items():
                key = f"{item.item_code}_{uom}"
                if key in allowed_uom_map:
                    final_uoms_list.append({"uom": uom, "conversion_factor": factor})

            if not final_uoms_list or not item.item_code:
                continue
            
            # Identify if it is forced mandatory
            item_moq_data = moq_map.get(item.item_code, {})
            is_mandatory = 0
            if item.item_code in moq_map and item_moq_data.get("is_moq_only") == 0:
                is_mandatory = 1

            result.append({
                "item_code": item.item_code,
                "item_name": item.item_name,
                "image": item.image,
                "item_group": item.item_group,
                "stock_uom": item.stock_uom,
                "base_rate": flt(item.base_rate),
                "uoms": final_uoms_list,
                "price_list": price_list,
                "min_qty": item_moq_data.get("min_qty", 0.0),
                "is_mandatory": is_mandatory
            })

        # how often this customer ordered each item in the last 90 days: the app puts the most ordered groups first
        ordered = dict(frappe.db.sql(
            """select i.item_code, count(distinct i.parent) from `tabSales Order Item` i
            join `tabSales Order` s on s.name = i.parent
            where s.customer = %s and s.docstatus = 1 and s.transaction_date >= %s
            group by i.item_code""", (customer_id, add_days(today(), -90))))
        for x in result:
            x["ordered_90d"] = cint(ordered.get(x["item_code"]))

        category_priority = {"Milk FG": 1, "Dahi FG": 2, "Paneer FG": 3}
        result.sort(key=lambda x: (category_priority.get(x.get("item_group"), 999), x.get("item_name", "")))
        return result

    except Exception as e:
        frappe.log_error(frappe.get_traceback(), "get_item_list Error")
        return {"error": str(e)}
# 📊 DASHBOARD API
# =========================================================


def get_customer_dashboard_stats(customer):
    """Company-wise billing/unpaid for a customer, across every company.

    Mirrors erpnext's get_dashboard_info but reads the ledger directly instead of
    resolving each company's receivable account. get_dashboard_info permission-checks
    that account, which a logged-in customer (a portal user with no accounting access)
    always fails, so the dashboard 403'd for every customer.
    """
    from erpnext.accounts.utils import get_fiscal_year
    from frappe.utils import nowdate

    fiscal_year = get_fiscal_year(nowdate(), as_dict=True)

    companies = frappe.get_all(
        "Sales Invoice",
        filters={"docstatus": 1, "customer": customer},
        distinct=1,
        fields=["company"],
    )

    billing_this_year = frappe._dict(
        frappe.get_all(
            "Sales Invoice",
            filters={
                "docstatus": 1,
                "customer": customer,
                "posting_date": ("between", [fiscal_year.year_start_date, fiscal_year.year_end_date]),
            },
            group_by="company",
            fields=["company", "sum(base_grand_total) as total"],
            as_list=1,
        )
    )

    total_unpaid = frappe._dict(
        frappe.db.sql(
            """
            select company, sum(debit_in_account_currency) - sum(credit_in_account_currency)
            from `tabGL Entry`
            where party_type = 'Customer' and party = %s and is_cancelled = 0
            group by company
            """,
            (customer,),
        )
    )

    stats = []
    for d in companies:
        currency = frappe.get_cached_value("Company", d.company, "default_currency")
        unpaid = flt(total_unpaid.get(d.company))
        info = {
            "company": d.company,
            "currency": currency,
            "billing_this_year": flt(billing_this_year.get(d.company)),
            "total_unpaid": unpaid,
        }
        if unpaid < 0:
            info["balance_label"] = "Total Advance Received"
            info["balance_amount"] = abs(unpaid)
        else:
            info["balance_label"] = "Total Unpaid"
            info["balance_amount"] = unpaid
        stats.append(info)

    return stats


@frappe.whitelist()
def get_my_dashboard_stats():
    customer_id = get_logged_in_customer()
    user_email = frappe.session.user
    stats_data = get_customer_dashboard_stats(customer_id)

    return {
        "user_name": frappe.utils.get_fullname(user_email),
        "customer_id": customer_id,
        "stats": stats_data
    }

# =========================================================
# 🛒 ORDER PLACEMENT API
# =========================================================


SHIFTS = ("Morning", "Evening")


def order_shifts(customer):
    """The delivery shifts a customer may order for: Customer > Order Shift (Both / Morning / Evening)."""
    if not frappe.get_meta("Customer").has_field("custom_order_shift"):
        return list(SHIFTS)
    v = frappe.db.get_value("Customer", customer, "custom_order_shift")
    return [v] if v in SHIFTS else list(SHIFTS)


@frappe.whitelist()
def get_order_shifts():
    """For the app's order screen: which shift buttons to show."""
    return {"shifts": order_shifts(get_logged_in_customer())}


@frappe.whitelist()
def place_order(items, req_date=None, req_shift=None, po_no=None):
    try:
        customer_id = get_logged_in_customer()
        customer_doc = frappe.get_doc("Customer", customer_id)
        
        cart_items = json.loads(items) if isinstance(items, str) else items
        if not cart_items:
            frappe.throw("Cannot place empty order")

        target_date = req_date or add_days(today(), 1)
        allowed = order_shifts(customer_id)
        target_shift = req_shift or allowed[0]
        if target_shift not in allowed:
            return {"status": "error", "message": f"Your orders can only be placed for the {allowed[0]} shift."}

        existing_so = frappe.db.get_value(
            "Sales Order",
            {"customer": customer_id, "delivery_date": target_date, "delivery_shift": target_shift, "docstatus": ["<", 2]},
            ["name", "docstatus"], as_dict=True
        )
        if existing_so:
            return {"status": "error", "message": f"A {'Draft' if existing_so.docstatus == 0 else 'Confirmed'} Order ({existing_so.name}) already exists for {formatdate(target_date)} ({target_shift})."}

        so = frappe.new_doc("Sales Order")
        so.customer = customer_id
        so.run_method("set_missing_values")
        price_list = so.selling_price_list or customer_doc.default_price_list or "Standard Selling"

        so.update({
            "transaction_date": today(),
            "delivery_date": target_date,
            "delivery_shift": target_shift,
            "order_type": "Sales",
            "company": frappe.defaults.get_user_default("Company") or "Bastar Dairy Farm",
            "po_no": po_no or None,
            "territory": customer_doc.territory
        })

        # --- MERGING & VALIDATION LOGIC ---
        merged_items = {}

        # 1. Add Cart Items
        for row in cart_items:
            key = (row.get("item_code"), row.get("uom"))
            qty = flt(row.get("qty"))
            if qty > 0:
                merged_items[key] = merged_items.get(key, 0) + qty

        # 2. Process Rules (MOQ vs Mandatory)
        if customer_doc.get("custom_minimumn_order"):
            for m in customer_doc.get("custom_minimumn_order"):
                key = (m.item, m.uom)
                m_qty = flt(m.qty)
                is_moq_only = m.get("minimum_qty", 0) 

                if is_moq_only == 1:
                    # MOQ: Validate if in cart
                    if key in merged_items and merged_items[key] > 0:
                        if merged_items[key] < m_qty:
                            return {"status": "error", "message": f"Minimum order for {m.item} is {int(m_qty)} {m.uom}."}
                else:
                    # Mandatory: Always sum it
                    merged_items[key] = merged_items.get(key, 0) + m_qty

        # 3. Add rows to Sales Order
        for (item_code, uom), total_qty in merged_items.items():
            base_rate = frappe.db.get_value("Item Price", {"item_code": item_code, "price_list": price_list}, "price_list_rate") or 0.0
            conversion_factor = frappe.db.get_value("UOM Conversion Detail", {"parent": item_code, "uom": uom}, "conversion_factor") or 1.0
            actual_rate = flt(base_rate) * flt(conversion_factor)

            so.append("items", {
                "item_code": item_code,
                "qty": total_qty,
                "uom": uom,
                "rate": actual_rate,
                "delivery_date": target_date
            })

        so.set_missing_values()
        so.calculate_taxes_and_totals()

        # A customer's portal user has no accounting permissions, and erpnext's Sales
        # Order validation (set_payment_schedule) now permission-checks the company's
        # receivable account. ignore_permissions does not bypass that check, so we run
        # the insert with an elevated user and then restore the real owner for audit.
        placing_user = frappe.session.user
        try:
            frappe.set_user("Administrator")
            so.insert(ignore_permissions=True)
        finally:
            frappe.set_user(placing_user)
        frappe.db.set_value("Sales Order", so.name, "owner", placing_user, update_modified=False)

        return {"status": "success", "order_name": so.name, "territory": so.territory}

    except Exception as e:
        frappe.log_error(frappe.get_traceback(), "Order Placement Error")
        return {"status": "error", "message": str(e)}


@frappe.whitelist()
def get_order_list(filter_type="Last 7 Days", start_date=None, end_date=None):
    """
    Returns list of Sales Orders. 
    Default Filter: Last 7 Days
    """
    customer_id = get_logged_in_customer()

    # 1. Get resolved dates (Defaults to Last 7 Days if not Custom)
    from_date, to_date = get_date_range(filter_type, start_date, end_date)

    orders = frappe.db.get_list("Sales Order",
                                filters={
                                    "customer": customer_id,
                                    "transaction_date": ["between", [from_date, to_date]],
                                    "docstatus": ["!=", 2]
                                },
                                fields=["name", "transaction_date", "grand_total",
                                        "status", "delivery_date", "total_qty"],
                                order_by="transaction_date desc"
                                )
    return orders


@frappe.whitelist()
def get_order_details(order_id):
    if not frappe.db.exists("Sales Order", order_id):
        frappe.throw("Order not found")

    doc = frappe.get_doc("Sales Order", order_id)
    current_customer = get_logged_in_customer()

    if doc.customer != current_customer:
        frappe.throw("Unauthorized access to this order")

    return {
        "name": doc.name,
        "date": doc.transaction_date,
        "status": doc.status,
        "grand_total": doc.grand_total,
        "taxes": doc.total_taxes_and_charges,
        "items": [{
            "item_code": item.item_code,
            "item_name": item.item_name,
            "qty": item.qty,
            "uom": item.uom,
            "rate": item.rate,
            "amount": item.amount,
            "image": frappe.db.get_value("Item", item.item_code, "image")
        } for item in doc.items]
    }

# =========================================================
# 🧾 SALES INVOICE LIST (UPDATED)
# =========================================================


@frappe.whitelist()
def get_invoice_list(filter_type="Last 7 Days", start_date=None, end_date=None):
    """
    Returns list of Sales Invoices. 
    Default Filter: Last 7 Days
    """
    customer_id = get_logged_in_customer()

    # 1. Get resolved dates (Defaults to Last 7 Days if not Custom)
    from_date, to_date = get_date_range(filter_type, start_date, end_date)

    invoices = frappe.db.get_list("Sales Invoice",
                                  filters={
                                      "customer": customer_id,
                                      "posting_date": ["between", [from_date, to_date]],
                                      "docstatus": 1
                                  },
                                  fields=["name", "posting_date", "grand_total",
                                          "outstanding_amount", "status"],
                                  order_by="posting_date desc"
                                  )
    return invoices


@frappe.whitelist()
def get_invoice_details(invoice_id=None):

    # 🔥 If not provided → return safe response
    if not invoice_id:
        return {
            "status": "error",
            "message": "Invoice ID not provided"
        }

    if not frappe.db.exists("Sales Invoice", invoice_id):
        return {
            "status": "error",
            "message": "Invoice not found"
        }

    doc = frappe.get_doc("Sales Invoice", invoice_id)
    current_customer = get_logged_in_customer()

    # 🔒 Security check
    if doc.customer != current_customer:
        return {
            "status": "error",
            "message": "Unauthorized access"
        }

    return {
        "status": "success",

        "name": doc.name,
        "date": doc.posting_date,
        "status_label": doc.status,
        "grand_total": float(doc.grand_total or 0),
        "outstanding": float(doc.outstanding_amount or 0),

        "items": [
            {
                "item_code": item.item_code,
                "item_name": item.item_name,
                "qty": float(item.qty or 0),
                "uom": item.uom,
                "rate": float(item.rate or 0),
                "amount": float(item.amount or 0),
                "image": frappe.db.get_value("Item", item.item_code, "image")
            }
            for item in doc.items
        ]
    }

# =========================================================
# 📒 LEDGER REPORT
# =========================================================


@frappe.whitelist()
def get_customer_ledger(filter_type="This Year", start_date=None, end_date=None, voucher_type=None, selected_company=None):
    # (Assuming get_logged_in_customer and get_date_range are defined elsewhere in your file)
    customer_id = get_logged_in_customer()

    # 1. Get resolved dates
    from_date, to_date = get_date_range(filter_type, start_date, end_date)

    # 🔥 DEBUG (remove later)
    frappe.log_error(f"Company received: {selected_company}", "Ledger Debug")

    # 2. Build SQL Conditions
    conditions = """
        WHERE party_type = 'Customer'
        AND party = %s
        AND posting_date BETWEEN %s AND %s
        AND is_cancelled = 0
    """

    params = [customer_id, from_date, to_date]

    # 🔥 Company filter (STRICT) - Updated variable name
    if selected_company:
        conditions += " AND company = %s"
        params.append(selected_company)

    # 3. Voucher Type Filter
    if voucher_type:
        conditions += " AND voucher_type = %s"
        params.append(voucher_type)
    else:
        conditions += " AND voucher_type != 'Payment Ledger Entry'"

    # 4. Fetch GL Entries (STRICT SQL)
    gl_entries = frappe.db.sql(f"""
        SELECT
            posting_date,
            voucher_type,
            voucher_no,
            debit,
            credit,
            remarks
        FROM `tabGL Entry`
        {conditions}
        ORDER BY posting_date ASC, creation ASC
    """, tuple(params), as_dict=True)

    # 5. Opening Balance (STRICT SQL)
    opening_conditions = """
        WHERE party_type = 'Customer'
        AND party = %s
        AND posting_date < %s
        AND is_cancelled = 0
    """

    opening_params = [customer_id, from_date]

    # 🔥 Apply the same selected_company filter to Opening Balance
    if selected_company:
        opening_conditions += " AND company = %s"
        opening_params.append(selected_company)

    opening_balance_data = frappe.db.sql(f"""
        SELECT SUM(debit - credit) as balance
        FROM `tabGL Entry`
        {opening_conditions}
    """, tuple(opening_params), as_dict=True)

    running_balance = opening_balance_data[0].balance or 0.0

    data = []

    # 6. Process Transactions
    for entry in gl_entries:
        running_balance += (entry.debit - entry.credit)

        data.append({
            "date": entry.posting_date,
            "voucher_type": entry.voucher_type,
            "voucher_no": entry.voucher_no,
            "debit": entry.debit,
            "credit": entry.credit,
            "balance": running_balance
        })

    return data

# =========================================================
# 👤 PROFILE API
# =========================================================


@frappe.whitelist()
def get_user_profile():
    try:
        try:
            customer_id = get_logged_in_customer()
        except Exception:
            customer_id = None

        user = frappe.session.user
        if user == "Guest":
            return {"error": "Not Logged In"}

        user_doc = frappe.get_doc("User", user)

        customer_data = {}
        if customer_id:
            customer_doc = frappe.db.get_value(
                "Customer",
                customer_id,
                [
                    "custom_starting_date_of_the_contract",
                    "food_license_number",
                    "food_license_validity",
                    "custom_security_deposit_amount",   # ✅ added
                    "custom_rent_amount"                # ✅ added
                ],
                as_dict=True
            )

            if customer_doc:
                customer_data = {
                    "contract_date": formatdate(customer_doc.get("custom_starting_date_of_the_contract")) if customer_doc.get("custom_starting_date_of_the_contract") else None,
                    "license_no": customer_doc.get("food_license_number"),
                    "license_validity": formatdate(customer_doc.get("food_license_validity")) if customer_doc.get("food_license_validity") else None,

                    # 🔥 NEW FIELDS
                    "security_deposit": customer_doc.get("custom_security_deposit_amount"),
                    "rent_amount": customer_doc.get("custom_rent_amount")
                }

        return {
            "full_name": user_doc.full_name,
            "email": user_doc.email,
            "gender": user_doc.gender,
            "dob": formatdate(user_doc.birth_date) if user_doc.birth_date else None,
            "image": user_doc.user_image,
            "customer_id": customer_id,
            **customer_data
        }

    except Exception as e:
        frappe.log_error(f"Profile Error: {str(e)}")
        return {"error": str(e)}


'''@frappe.whitelist()
def fetch_customer_catalog(customer_id):

    # 1. Security Check
    if not frappe.has_permission("Customer", "write"):
        frappe.throw("You do not have permission to edit Customers.")

    # 2. Fetch Items + UOMs + Sales/Stock Preference
    # We added 'i.sales_uom' and 'i.stock_uom' to the query
    data = frappe.db.sql("""
        SELECT 
            i.item_code, 
            i.item_name, 
            i.sales_uom,
            i.stock_uom,
            u.uom
        FROM `tabItem` i
        JOIN `tabUOM Conversion Detail` u ON u.parent = i.item_code
        WHERE 
            i.is_sales_item = 1 
            AND i.disabled = 0
        ORDER BY i.item_name ASC
    """, as_dict=True)

    if not data:
        return "No sales items found"

    # 3. Get the Customer Doc
    doc = frappe.get_doc("Customer", customer_id)

    # 4. Clear existing table
    doc.set("custom_app_item_setting", [])

    # 5. Fill the table with Smart Logic
    enabled_count = 0

    for row in data:
        should_enable = 0

        # Priority 1: Exact match with Sales UOM
        if row.sales_uom and row.uom == row.sales_uom:
            should_enable = 1

        # Priority 2: If no Sales UOM defined, fallback to Stock UOM
        elif not row.sales_uom and row.uom == row.stock_uom:
            should_enable = 1

        doc.append("custom_app_item_setting", {
            "item_code": row.item_code,
            "item_name": row.item_name,
            "uom": row.uom,
            "allow_on_app": should_enable  # 1 or 0 based on logic above
        })

        if should_enable:
            enabled_count += 1

    # 6. Save (bypassing permissions since we already checked write access above)
    doc.save(ignore_permissions=True)

    return f"Successfully fetched catalog. Auto-enabled {enabled_count} default UOMs."
'''


# =========================================================
# CRATE MODULE — EMAIL-BASED IDENTITY HELPERS
# =========================================================

MASTER_DEPARTMENTS = {"it", "md"}
SECURITY_ROLES = {"Security Read Only", "Security Entry"}

DEPARTMENT_MAP = {
    "driver":     "driver",
    "dispatch":   "dispatch",
    "production": "production",
    "it":         "master",
    "md":         "master",
}


def _get_department(email):
    """Extract department from email: sanskar.driver@bastardairyfarm.com → driver"""
    try:
        local = email.split("@")[0]
        return local.split(".")[-1].lower()
    except Exception:
        return None


# Which app home screen(s) a user gets = which "App ..." roles they have. The roles are given to users
# in the ERP (User > Roles); this table only says which screen each role opens.
APP_DASHBOARD_ROLES = {
    "App Admin": "master",
    "App Customer": "customer",
    "App Driver": "driver",
    "App Dispatch": "dispatch",
    "App Production": "production",
    "App Security": "security",
    "App Employee": "employee",
}
APP_DASHBOARD_LABELS = {
    "master": "System Admin", "customer": "Customer", "driver": "Driver", "dispatch": "Dispatch",
    "production": "Production", "security": "Security", "employee": "Employee",
}


def _legacy_dashboard(user):
    """OLD email rule (sanskar.driver@ -> driver ...). Used ONLY for users who have no "App ..." role yet,
    so nobody is locked out during the switch. Remove once every app user has an App role."""
    user_type = DEPARTMENT_MAP.get(_get_department(user), "customer")
    if user_type == "customer" and SECURITY_ROLES.intersection(frappe.get_roles(user)):
        user_type = "security"
    if user_type == "customer":
        try:
            customer_id = get_logged_in_customer()
        except Exception:
            customer_id = None
        if not customer_id and frappe.db.exists("Employee", {"user_id": user, "status": "Active"}):
            user_type = "employee"
    return user_type


def _app_dashboards(user=None):
    """(dashboards, from_roles): the user's app screens from their App roles, else the old email rule."""
    user = user or frappe.session.user
    roles = set(frappe.get_roles(user))
    dashboards = [d for r, d in APP_DASHBOARD_ROLES.items() if r in roles]
    if dashboards:
        return dashboards, True
    return [_legacy_dashboard(user)], False


def _is_master(user=None):
    return "master" in _app_dashboards(user)[0]


def _require(*departments):
    """Allow if the user's app dashboards (from App roles; old email rule as fallback) include one of these,
    or the user is System Admin."""
    if frappe.session.user == "Guest":
        frappe.throw("Please login first", frappe.PermissionError)
    dashboards = _app_dashboards()[0]
    if "master" in dashboards or set(departments) & set(dashboards):
        return
    frappe.throw("You don't have permission to access this.", frappe.PermissionError)


def get_logged_in_driver():
    user = frappe.session.user
    if user == "Guest":
        frappe.throw("Please login first", frappe.PermissionError)
    driver = frappe.db.get_value("Driver", {"custom_user": user}, "name")
    if not driver:
        frappe.throw(f"No Driver linked to user {user}. Please contact admin.")
    return driver


# =========================================================
# GET USER INFO — called right after login
# =========================================================

@frappe.whitelist()
def get_user_info():
    """Which home screen(s) to open. `user_type` = the first one (kept for older app versions);
    `dashboards` = all of them: more than one -> the app shows a "Choose dashboard" screen."""
    user = frappe.session.user
    if user == "Guest":
        frappe.throw("Please login first", frappe.PermissionError)

    full_name = frappe.utils.get_fullname(user)
    dashboards, from_roles = _app_dashboards(user)
    out = {
        "user_type": dashboards[0],
        "dashboards": [{"type": d, "label": APP_DASHBOARD_LABELS.get(d, d.title())} for d in dashboards],
        "from_roles": from_roles,
        "full_name": full_name,
        "email": user,
        # which features the user may use, from their ERP permissions (mobile/app_access.py)
        "access": access_for(user),
    }

    if "driver" in dashboards:
        driver = frappe.db.get_value("Driver", {"custom_user": user}, ["name", "full_name"], as_dict=True)
        out["driver_id"] = driver.name if driver else None
        out["driver_name"] = driver.full_name if driver else full_name

    if "customer" in dashboards:
        try:
            out["customer_id"] = get_logged_in_customer()
        except Exception:
            out["customer_id"] = None

    if "employee" in dashboards:
        employee = frappe.db.get_value("Employee", {"user_id": user, "status": "Active"},
                                       ["name", "employee_name", "department", "designation"], as_dict=True)
        if employee:
            out.update({
                "employee_id": employee.name,
                "department": employee.department,
                "designation": employee.designation,
            })
            if dashboards[0] == "employee":
                out["full_name"] = employee.employee_name or full_name

    return out


# =========================================================
# DRIVER ENDPOINTS
# =========================================================

@frappe.whitelist()
def get_driver_vmls(date=None):
    _require("driver")
    driver = get_logged_in_driver()

    # Active trips the driver acts on: still loading OR dispatched (crate
    # delivery is created once the trip is Submitted).
    filters = {
        "driver": driver,
        "workflow_state": ["in", ["Dispatch Loading", "Submitted"]],
    }
    if date:
        filters["date_and_time"] = ["between", [f"{date} 00:00:00", f"{date} 23:59:59"]]

    return frappe.db.get_list(
        "Vehicle Movement Log",
        filters=filters,
        fields=["name", "date_and_time", "vehicle", "route", "workflow_state"],
        order_by="creation desc"
    )


@frappe.whitelist()
def get_driver_vml_details(vml):
    _require("driver", "dispatch")

    if not frappe.db.exists("Vehicle Movement Log", vml):
        frappe.throw("VML not found")

    doc = frappe.get_doc("Vehicle Movement Log", vml)

    # Drivers can only view their own VML (dispatch and System Admin see all)
    if not ({"dispatch", "master"} & set(_app_dashboards()[0])):
        driver = get_logged_in_driver()
        if doc.driver != driver:
            frappe.throw("You are not assigned to this VML", frappe.PermissionError)

    rows = []
    for row in doc.crate_summary:
        if row.sales_invoice:
            # Check for submitted CD first, then draft (OTP pending)
            cd = frappe.db.get_value(
                "Crate Delivery",
                {"sales_invoice": row.sales_invoice, "docstatus": 1},
                ["name", "crates_delivered", "crates_returned", "customer_confirmed"],
                as_dict=True
            )
            cd_is_draft = False
            if not cd:
                cd = frappe.db.get_value(
                    "Crate Delivery",
                    {"sales_invoice": row.sales_invoice, "docstatus": 0},
                    ["name", "crates_delivered", "crates_returned", "customer_confirmed"],
                    as_dict=True
                )
                if cd:
                    cd_is_draft = True
            si_data = frappe.db.get_value(
                "Sales Invoice", row.sales_invoice,
                ["customer", "customer_name"], as_dict=True
            )
            otp_confirmed = bool(cd and cd.customer_confirmed)
            customer_id = si_data.customer if si_data else None
            customer_crate_balance = flt(
                frappe.db.get_value("Customer", customer_id, "custom_current_crate_balance")
            ) if customer_id else 0
            rows.append({
                "row_type": "invoice",
                "sales_invoice": row.sales_invoice,
                "stock_entry": None,
                "customer": customer_id,
                "customer_name": si_data.customer_name if si_data else None,
                "customer_crate_balance": customer_crate_balance,
                "total_crate_out": flt(row.total_crate_out),
                "crate_delivery": cd.name if cd else None,
                "crates_delivered": flt(cd.crates_delivered) if cd else None,
                "crates_returned": flt(cd.crates_returned) if cd else None,
                "customer_confirmed": 1 if otp_confirmed else 0,
                # delivery_done = True only when customer has confirmed via OTP
                "delivery_done": otp_confirmed,
                # delivery_recorded = True once crate numbers have been entered
                "delivery_recorded": bool(cd),
                # otp_pending = CD exists but OTP not yet confirmed
                "otp_pending": bool(cd and not otp_confirmed),
            })
        elif row.stock_entry:
            try:
                se_cd = frappe.db.get_value(
                    "Crate Delivery",
                    {"stock_entry": row.stock_entry, "docstatus": 1},
                    ["name", "crates_delivered", "crates_returned"],
                    as_dict=True
                )
            except Exception:
                se_cd = None

            # Target (transit) warehouse of the stock entry, and the warehouse
            # it is mapped to in Crate Settings → Transit → Warehouse Mapping.
            target_warehouse = frappe.db.get_value(
                "Stock Entry", row.stock_entry, "to_warehouse"
            )
            if not target_warehouse:
                target_warehouse = frappe.db.get_value(
                    "Stock Entry Detail",
                    {"parent": row.stock_entry, "t_warehouse": ["is", "set"]},
                    "t_warehouse"
                )
            mapped_warehouse = frappe.db.get_value(
                "Crate Transit Warehouse Map",
                {"parenttype": "Crate Settings", "transit_warehouse": target_warehouse},
                "warehouse"
            ) if target_warehouse else None

            rows.append({
                "row_type": "stock_entry",
                "sales_invoice": None,
                "stock_entry": row.stock_entry,
                "customer": None,
                "target_warehouse": target_warehouse,
                "mapped_warehouse": mapped_warehouse,
                "total_crate_out": flt(row.total_crate_out),
                "crate_delivery": se_cd.name if se_cd else None,
                "crates_delivered": flt(se_cd.crates_delivered) if se_cd else None,
                "crates_returned": flt(se_cd.crates_returned) if se_cd else None,
                "customer_confirmed": 0,
                "delivery_done": bool(se_cd)
            })

    loose_crates = []
    for lc in doc.loose_crate_detail:
        loose_crates.append({
            "crate_type": lc.crate_item,
            "crates_out": flt(lc.crates_out),
            "crates_in": flt(lc.crates_in),
            "balance": flt(lc.balance)
        })

    driver_crate_balance = flt(frappe.db.get_value("Driver", doc.driver, "custom_invoice_crate_balance"))

    return {
        "name": doc.name,
        "date": str(doc.date_and_time),
        "driver": doc.driver,
        "vehicle": doc.vehicle,
        "route": doc.route,
        "workflow_state": doc.workflow_state,
        "invoice_crate_balance": driver_crate_balance,
        "deliveries": rows,
        "loose_crates": loose_crates
    }


@frappe.whitelist()
def get_driver_profile():
    _require("driver")
    driver = get_logged_in_driver()

    d = frappe.db.get_value(
        "Driver", driver,
        ["full_name", "license_number", "cell_number", "issuing_date", "expiry_date",
         "custom_invoice_crate_balance"],
        as_dict=True
    )
    user = frappe.session.user
    user_doc = frappe.db.get_value("User", user, ["full_name", "user_image"], as_dict=True)

    return {
        "driver_id": driver,
        "full_name": d.full_name,
        "license_number": d.license_number,
        "cell_number": d.cell_number,
        "issuing_date": str(d.issuing_date) if d.issuing_date else None,
        "expiry_date": str(d.expiry_date) if d.expiry_date else None,
        "crate_balance": flt(d.custom_invoice_crate_balance),
        "email": user,
        "image": user_doc.user_image if user_doc else None,
    }


@frappe.whitelist()
def get_driver_pending_deliveries(vml=None):
    _require("driver")
    driver = get_logged_in_driver()

    filters = {"driver": driver, "docstatus": 0}
    if vml:
        filters["vehicle_movement_log"] = vml

    return frappe.db.get_list(
        "Crate Delivery",
        filters=filters,
        fields=["name", "date", "sales_invoice", "customer", "vehicle_movement_log",
                "crates_delivered", "crates_returned", "invoice_crate_qty"],
        order_by="creation desc"
    )


# =========================================================
# DRIVER — CREATE CRATE DELIVERY
# =========================================================

@frappe.whitelist()
def create_crate_delivery(vml, sales_invoice=None, stock_entry=None, crates_delivered=0, crates_returned=0,
                          latitude=None, longitude=None):
    _require("driver")
    driver = get_logged_in_driver()

    if not sales_invoice and not stock_entry:
        frappe.throw("Either sales_invoice or stock_entry is required.")

    # GPS is required for mobile deliveries
    if latitude in (None, "", 0, "0") or longitude in (None, "", 0, "0"):
        frappe.throw("Location (GPS) is required to record a crate delivery. Please enable location and try again.")

    vml_state = frappe.db.get_value("Vehicle Movement Log", vml, "workflow_state")
    if vml_state != "Submitted":
        frappe.throw(f"Crate Delivery can only be created after the trip is submitted. Current status: {vml_state}")

    if sales_invoice:
        existing = frappe.db.get_value("Crate Delivery", {"sales_invoice": sales_invoice, "docstatus": 1}, "name")
        if existing:
            frappe.throw(f"A Crate Delivery ({existing}) already exists for this invoice.")
        # Draft exists → return it so driver can re-open the OTP screen
        draft = frappe.db.get_value(
            "Crate Delivery",
            {"sales_invoice": sales_invoice, "docstatus": 0},
            ["name", "crates_delivered", "crates_returned", "actual_customer",
             "customer_phone", "otp_phone_override"],
            as_dict=True
        )
        if draft:
            # Refresh the captured GPS on the existing draft
            frappe.db.set_value("Crate Delivery", draft.name, {
                "location_source": "Mobile GPS",
                "delivery_latitude": flt(latitude),
                "delivery_longitude": flt(longitude),
                "location_captured_at": now_datetime(),
            })
            return {
                "status": "success",
                "crate_delivery": draft.name,
                "crates_delivered": flt(draft.crates_delivered),
                "crates_returned": flt(draft.crates_returned),
                "customer_phone": draft.otp_phone_override or draft.customer_phone,
                "customer": draft.actual_customer
            }
    else:
        existing = frappe.db.get_value("Crate Delivery", {"stock_entry": stock_entry, "docstatus": 1}, "name")
        if existing:
            frappe.throw(f"A Crate Delivery ({existing}) already exists for this stock entry.")
        draft = frappe.db.get_value("Crate Delivery", {"stock_entry": stock_entry, "docstatus": 0}, "name")
        if draft:
            frappe.throw(f"A draft Crate Delivery ({draft}) already exists for this stock entry.")

    cd = frappe.new_doc("Crate Delivery")
    cd.vehicle_movement_log = vml
    if sales_invoice:
        cd.sales_invoice = sales_invoice
    if stock_entry:
        cd.stock_entry = stock_entry
    cd.crates_delivered = flt(crates_delivered)
    cd.crates_returned = flt(crates_returned)
    cd.location_source = "Mobile GPS"
    cd.delivery_latitude = flt(latitude)
    cd.delivery_longitude = flt(longitude)
    cd.location_captured_at = now_datetime()
    cd.insert(ignore_permissions=True)

    # Stock entries have no customer to confirm; submit immediately.
    # Invoice deliveries stay as draft until customer OTP is verified.
    if stock_entry:
        cd.submit()

    return {
        "status": "success",
        "crate_delivery": cd.name,
        "crates_delivered": cd.crates_delivered,
        "crates_returned": cd.crates_returned,
        "customer_phone": (cd.otp_phone_override or cd.customer_phone) if sales_invoice else None,
        "customer": cd.actual_customer if sales_invoice else None
    }


@frappe.whitelist()
def confirm_customer_otp(crate_delivery):
    _require("driver")

    if not frappe.db.exists("Crate Delivery", crate_delivery):
        frappe.throw("Crate Delivery not found")

    doc = frappe.get_doc("Crate Delivery", crate_delivery)

    if doc.docstatus != 1:
        frappe.throw("Crate Delivery must be submitted before confirming OTP.")

    if doc.customer_confirmed:
        return {"status": "already_confirmed", "crate_delivery": crate_delivery}

    frappe.db.set_value("Crate Delivery", crate_delivery, "customer_confirmed", 1)

    return {"status": "confirmed", "crate_delivery": crate_delivery}


# =========================================================
# DISPATCH ENDPOINTS
# =========================================================

@frappe.whitelist()
def get_dispatch_vmls(date=None):
    _require("dispatch")
    target_date = date or today()

    return frappe.db.get_list(
        "Vehicle Movement Log",
        filters={
            "date_and_time": ["between", [f"{target_date} 00:00:00", f"{target_date} 23:59:59"]],
            "workflow_state": ["!=", "Cancelled"]
        },
        fields=["name", "date_and_time", "driver", "vehicle", "route", "workflow_state",
                "custom_invoice_crate_balance"],
        order_by="creation desc"
    )


@frappe.whitelist()
def get_dispatch_driver_balances():
    _require("dispatch")

    return frappe.db.get_list(
        "Driver",
        filters={"status": "Active"},
        fields=["name", "full_name", "custom_invoice_crate_balance"]
    )


# =========================================================
# DISPATCH: TRIP SCHEDULE (daily driver / helper plan → VMLs at Route Planning)
# =========================================================

# A vehicle / driver / route is busy for a shift when it already has an open trip on the same date and shift.
# (Old trips are rarely closed in the ERP, so "open on any date" would mark everything busy.)
TRIP_OPEN_STATES = ("Route Planning", "Dispatch Loading", "Gate Check", "Submitted")


def _open_trips_on(date):
    return frappe.get_list(
        "Vehicle Movement Log",
        filters={"date_and_time": ["between", [f"{date} 00:00:00", f"{date} 23:59:59"]],
                 "workflow_state": ["in", TRIP_OPEN_STATES]},
        fields=["name", "vehicle", "driver", "route", "shift", "workflow_state"],
        limit_page_length=0,
    )


@frappe.whitelist()
def get_trip_plan_options(date=None):
    """For the trip schedule screen: routes (with their default vehicle / driver), vehicles, active drivers,
    and the trips already on the date (shown as the first cards; only Route Planning ones can be edited)."""
    _require("dispatch")
    date = str(getdate(date or today()))
    routes = frappe.get_list("Route Master", filters={"enable": 1}, fields=["name", "vehicle", "driver"],
                             order_by="name asc", limit_page_length=0)
    vehicles = frappe.get_list("Vehicle", fields=["name", "license_plate"], order_by="name asc", limit_page_length=0)
    drivers = frappe.get_list("Driver", filters={"status": "Active"}, fields=["name", "full_name", "cell_number"],
                              order_by="full_name asc", limit_page_length=0)
    trips = frappe.get_list(
        "Vehicle Movement Log",
        filters={"date_and_time": ["between", [f"{date} 00:00:00", f"{date} 23:59:59"]],
                 "workflow_state": ["not in", ("Cancelled", "Delete")]},
        fields=["name", "date_and_time", "route", "vehicle", "driver", "driver_name", "helper", "shift", "workflow_state"],
        order_by="date_and_time asc, creation asc",
        limit_page_length=0,
    )
    progress = _trip_progress([t.name for t in trips])
    for t in trips:
        t["progress"] = progress.get(t.name)
        t["date_and_time"] = str(t.date_and_time) if t.date_and_time else None
        t["editable"] = t.workflow_state == "Route Planning" and frappe.has_permission(
            "Vehicle Movement Log", "write", doc=t.name)
    return {"date": date, "routes": routes, "vehicles": vehicles, "drivers": drivers, "trips": trips,
            "open_states": TRIP_OPEN_STATES}


@frappe.whitelist()
def save_planned_trips(trips):
    """Rows without `name` make a new Vehicle Movement Log (starts at Route Planning); rows with `name` update
    that trip, only while it is still at Route Planning. Each row is saved on its own: a bad row is reported back
    and does not stop the others. A vehicle, driver or route can be used once per date + shift
    (open trips already in the ERP count too)."""
    _require("dispatch")
    rows = json.loads(trips) if isinstance(trips, str) else (trips or [])
    if not rows:
        frappe.throw("Nothing to save.")

    editing = {r.get("name") for r in rows if r.get("name")}
    taken = {}  # (date, shift, field, value) -> trip name
    held = {}   # trip name -> its keys in taken (to release while that trip is being edited)

    def load_day(day):
        if ("loaded", day) in taken:
            return
        taken[("loaded", day)] = True
        for t in _open_trips_on(day):
            for field in ("vehicle", "driver", "route"):
                if t.get(field):
                    key = (day, t.shift, field, t.get(field))
                    held.setdefault(t.name, []).append(key)
                    if t.name not in editing:  # trips being edited claim their new values below
                        taken.setdefault(key, t.name)

    results = []
    for i, r in enumerate(rows, start=1):
        r = frappe._dict(r)
        missing = [label for key, label in (("date_and_time", "Date & time"), ("route", "Route"),
                   ("vehicle", "Vehicle"), ("driver", "Driver"), ("shift", "Shift")) if not r.get(key)]
        if missing:
            results.append({"row": i, "ok": False, "name": r.name, "error": "Missing: " + ", ".join(missing)})
            continue

        day = str(getdate(r.date_and_time))
        load_day(day)
        shown = {"driver": frappe.db.get_value("Driver", r.driver, "full_name") or r.driver}
        clash = [f"{label} {shown.get(field, r.get(field))} is already on {taken[(day, r.shift, field, r.get(field))]} ({r.shift})"
                 for field, label in (("vehicle", "Vehicle"), ("driver", "Driver"), ("route", "Route"))
                 if taken.get((day, r.shift, field, r.get(field)), r.name) != r.name]
        if clash:
            results.append({"row": i, "ok": False, "name": r.name, "error": "\n".join(clash)})
            continue

        frappe.db.savepoint("plan_trip")
        try:
            values = {
                "date_and_time": r.date_and_time,
                "route": r.route,
                "vehicle": r.vehicle,
                "driver": r.driver,
                "helper": (r.get("helper") or "").strip(),
                "shift": r.shift,
            }
            if r.name:
                doc = frappe.get_doc("Vehicle Movement Log", r.name)
                if doc.workflow_state != "Route Planning":
                    frappe.throw(f"{doc.name} is at {doc.workflow_state}. Only Route Planning trips can be changed.")
                doc.update(values)
                doc.save()
            else:
                doc = frappe.get_doc({"doctype": "Vehicle Movement Log", **values})
                doc.insert()
            for field in ("vehicle", "driver", "route"):
                taken[(day, r.shift, field, r.get(field))] = doc.name
            results.append({"row": i, "ok": True, "name": doc.name, "updated": bool(r.name),
                            "workflow_state": doc.get("workflow_state")})
        except Exception as e:
            frappe.db.rollback(save_point="plan_trip")
            frappe.clear_messages()
            if r.name:  # the trip keeps its old values
                for key in held.get(r.name, []):
                    taken.setdefault(key, r.name)
            results.append({"row": i, "ok": False, "name": r.name,
                            "error": re.sub(r"<[^>]+>", "", re.sub(r"<br\s*/?>|</li>|</p>", "\n", str(e))).strip()
                            or "Could not save the trip."})
    return results


# =========================================================
# CUSTOMER CRATE ENDPOINTS
# =========================================================

@frappe.whitelist()
def get_customer_crate_balance():
    customer_id = get_logged_in_customer()

    balance = flt(frappe.db.get_value("Customer", customer_id, "custom_current_crate_balance"))
    return {"customer_id": customer_id, "crate_balance": balance}


@frappe.whitelist()
def get_customer_crate_ledger(filter_type="Last 7 Days", start_date=None, end_date=None):
    customer_id = get_logged_in_customer()
    from_date, to_date = get_date_range(filter_type, start_date, end_date)

    return frappe.get_all(
        "Customer Crate Ledger",
        filters={
            "customer": customer_id,
            "posting_date": ["between", [from_date, to_date]]
        },
        fields=["name", "posting_date", "creation", "entry_type", "crate_category",
                "crates_out", "crates_in", "balance_crates", "crate_type",
                "sales_invoice", "vehicle_movement_log", "crate_delivery",
                "crate_balance_adjustment"],
        order_by="creation desc",
        ignore_permissions=True
    )


@frappe.whitelist()
def get_driver_crate_ledger(filter_type="Last 30 Days", start_date=None, end_date=None):
    """
    Full crate chain from the driver's perspective:
      - Assigned from plant   (ledger_type=Driver, OUT)
      - Given to customer     (ledger_type=Customer, OUT, driver set)
      - Returned by customer  (ledger_type=Customer, IN,  driver set)
    """
    _require("driver")
    driver = get_logged_in_driver()
    from_date, to_date = get_date_range(filter_type, start_date, end_date)

    rows = frappe.get_all(
        "Customer Crate Ledger",
        filters={
            "driver": driver,
            "posting_date": ["between", [from_date, to_date]]
        },
        fields=["name", "posting_date", "creation", "ledger_type", "entry_type",
                "crate_category", "crates_out", "crates_in", "balance_crates",
                "crate_type", "customer", "sales_invoice", "vehicle_movement_log",
                "crate_delivery"],
        order_by="creation desc",
        ignore_permissions=True
    )

    # Resolve customer names for display
    customer_names = {}
    for r in rows:
        cust = r.get("customer")
        if cust and cust not in customer_names:
            customer_names[cust] = frappe.db.get_value("Customer", cust, "customer_name") or cust
        r["customer_name"] = customer_names.get(cust)

        # Classify the movement for the app
        if r.get("ledger_type") == "Driver":
            r["movement"] = "assigned"       # plant -> driver
        elif r.get("entry_type") == "OUT":
            r["movement"] = "to_customer"    # driver -> customer
        else:
            r["movement"] = "from_customer"  # customer -> driver

    return rows


@frappe.whitelist(allow_guest=True)
def s(v=None):
    # Pass 'v' from the URL to your main function
    return capture_scale_data(w=v)


@frappe.whitelist()
def fetch_template_items(template_name):

    # 1. Permission Check
    if not frappe.has_permission("Item Template Master", "write"):
        frappe.throw("No permission to edit Item Template")

    # 2. Fetch Items + UOMs + Sales/Stock Preference
    data = frappe.db.sql("""
        SELECT 
            i.item_code, 
            i.item_name, 
            i.sales_uom,
            i.stock_uom,
            i.custom_allow_on_app,
            u.uom,
            u.conversion_factor
        FROM `tabItem` i
        JOIN `tabUOM Conversion Detail` u ON u.parent = i.item_code
        WHERE 
            i.is_sales_item = 1 
            AND i.disabled = 0
            AND i.custom_allow_on_app = 1   -- 🔥 NEW FILTER
        ORDER BY i.item_name ASC
    """, as_dict=True)

    if not data:
        return "No allowed items found"

    # 3. Get Template Doc
    doc = frappe.get_doc("Item Template Master", template_name)

    # 4. Clear existing table
    doc.set("items", [])

    added_count = 0

    # 5. Loop through data
    for row in data:

        allow_on_app = 0

        # ✅ Check if UOM matches sales_uom
        if row.sales_uom and row.uom == row.sales_uom:
            allow_on_app = 1

        # (Optional fallback if no sales_uom)
        elif not row.sales_uom and row.uom == row.stock_uom:
            allow_on_app = 1

        # 🔥 Append ALL rows, but mark allow_on_app accordingly
        doc.append("items", {
            "item": row.item_code,
            "item_name": row.item_name,
            "uom": row.uom,
            "conversion_factor": row.conversion_factor,
            "allow_on_app": allow_on_app   # ✅ your new field
        })

        added_count += 1

    # 6. Save
    doc.save(ignore_permissions=True)

    return f"{added_count} rows added. Default UOM auto-selected."


# =========================================================
# SECURITY: MATERIAL GATE PASS
# Access comes from the Material Gate Pass role permissions in ERP.
# =========================================================

GATE_PASS_LIST_FIELDS = [
    "name", "gate_pass_type", "trip_type", "date", "time", "status", "docstatus",
    "supplier_name", "from_location", "to_location", "vehicle_number", "driver_name",
    "checked_out_time",
]

GATE_PASS_HEADER_FIELDS = (
    "gate_pass_type", "trip_type", "tanker_direction", "supplier", "purchase_order",
    "from_location", "to_location", "to_warehouse", "vehicle_number", "driver_name",
    "seal_number", "cip", "cleaning", "documents", "jack", "stepney",
    "accepted_by", "verified_by", "remarks",
)

# Only these masters can be searched from the app. label = text shown next to the ID.
GATE_PASS_LINKS = {
    "Supplier": {"label": "supplier_name", "filters": {"disabled": 0}},
    "Purchase Order": {"label": "supplier_name", "filters": {"docstatus": 1}, "allowed": ["supplier"]},
    "Location": {"label": None, "filters": {}},
    "Warehouse": {"label": "warehouse_name", "filters": {"disabled": 0, "is_group": 0}},
    "Vehicle": {"label": None, "filters": {}, "allowed": ["custom_type"]},
    "Item": {"label": "item_name", "filters": {"disabled": 0}},
    "UOM": {"label": None, "filters": {"enabled": 1}},
    "Employee": {"label": "employee_name", "filters": {"status": "Active"}},
}


def _gate_pass_fields():
    """tanker_direction only exists on sites that have the Tanker gate pass change."""
    fields = list(GATE_PASS_LIST_FIELDS)
    if frappe.get_meta("Material Gate Pass").has_field("tanker_direction"):
        fields.append("tanker_direction")
    return fields


def _current_employee():
    return frappe.db.get_value("Employee", {"user_id": frappe.session.user, "status": "Active"}, "name")


def _default_company():
    return (
        frappe.defaults.get_user_default("Company")
        or frappe.db.get_single_value("Global Defaults", "default_company")
    )


# =========================================================
# SECURITY: VEHICLE MOVEMENT LOG (view only)
# The guard sees which vehicle went out with which driver / helper and when it came back.
# Access = read on Vehicle Movement Log, given to the security role in Role Permission Manager.
# =========================================================

VML_LIST_FIELDS = ["name", "date_and_time", "vehicle", "route", "shift", "purpose", "driver", "driver_name", "helper",
                   "datetime_xacd", "vehicle_in_time", "workflow_state", "total_invoice_crates"]
VML_HIDDEN_STATES = ["Cancelled", "Delete"]
VML_ACTIVE_STATES = ["Dispatch Loading", "Gate Check", "Submitted", "Vehicle Returned"]
VML_ACTIVE_DAYS = 2  # "Active" = still moving and planned in the last 2 days (old trips never closed are left out)

# Trip stages shown in the app, in order. Workflow: ... Gate Check -> Submitted (vehicle out) -> Vehicle Returned
# -> Completed. Older trips were closed as "Submitted" again after the return; the change history tells those apart.
VML_STAGES = [
    ("planned", "Planned"), ("loading", "Loading"), ("gate", "Gate check"),
    ("road", "On road"), ("returned", "Returned"), ("closed", "Completed"),
]
VML_STATE_STAGE = {"Route Planning": "planned", "Dispatch Loading": "loading", "Gate Check": "gate",
                   "Vehicle Returned": "returned", "Completed": "closed"}


def _vml_history(names):
    """{trip: [(from_state, to_state, time, user)]} oldest first, from the trip's change history.
    Called only for trips the user may already read (get_list / check_permission above it)."""
    if not names:
        return {}
    out = {}
    for v in frappe.get_all("Version", filters={"ref_doctype": "Vehicle Movement Log", "docname": ["in", list(names)],
                                                "data": ["like", '%"workflow_state"%']},
                            fields=["docname", "creation", "owner", "data"], order_by="creation asc"):
        for c in (frappe.parse_json(v.data) or {}).get("changed") or []:
            if c[0] == "workflow_state":
                out.setdefault(v.docname, []).append((c[1], c[2], v.creation, v.owner))
    return out


def _vml_stage(state, history, in_time=None):
    if state in VML_HIDDEN_STATES:
        return "cancelled"
    if state == "Submitted":
        returned = in_time or any(to == "Vehicle Returned" for _f, to, _t, _u in history or [])
        return "closed" if returned else "road"
    return VML_STATE_STAGE.get(state, "planned")


def _vml_row(r, history=None):
    stage = _vml_stage(r.workflow_state, history, r.vehicle_in_time)
    return {
        "name": r.name, "date_and_time": str(r.date_and_time or ""), "vehicle": r.vehicle, "route": r.route,
        "shift": r.shift, "purpose": r.purpose, "driver": r.driver, "driver_name": r.driver_name, "helper": r.helper,
        "out_time": str(r.datetime_xacd or ""), "in_time": str(r.vehicle_in_time or ""),
        "status": r.workflow_state, "total_crates": flt(r.total_invoice_crates),
        "stage": stage, "stage_label": dict(VML_STAGES).get(stage, "Cancelled"),
    }


def _vml_timeline(doc, history):
    """Each stage with when it happened and who did it (the last time, if the trip was sent back)."""
    when = {"planned": (doc.creation, doc.owner)}
    for frm, to, at, user in history:
        if to == "Submitted":
            key = "closed" if frm == "Vehicle Returned" else "road"
        else:
            key = VML_STATE_STAGE.get(to)
        if not key:
            continue
        when[key] = (at, user)
        # sent back: the later steps did not happen (yet)
        order = [k for k, _l in VML_STAGES]
        for later in order[order.index(key) + 1:]:
            when.pop(later, None)
    if doc.datetime_xacd and "road" not in when and doc.workflow_state == "Submitted":
        when["road"] = (doc.datetime_xacd, None)
    if doc.vehicle_in_time and "returned" not in when:
        when["returned"] = (doc.vehicle_in_time, None)
    names = {}
    return [
        {"stage": key, "label": label, "time": str(when[key][0]) if key in when else "",
         "by": names.setdefault(when[key][1], frappe.utils.get_fullname(when[key][1])) if key in when and when[key][1] else ""}
        for key, label in VML_STAGES
    ]


def _stop_deliveries(names):
    """{trip: {invoice or stock entry: its Crate Delivery}}, read with the user's own access; None = no access."""
    if not frappe.has_permission("Crate Delivery", "read"):
        return None
    out = {}
    if names:
        for d in frappe.get_list(
            "Crate Delivery",
            filters={"vehicle_movement_log": ["in", list(names)], "docstatus": ["<", 2]},
            fields=["vehicle_movement_log", "sales_invoice", "stock_entry", "docstatus", "crates_delivered",
                    "crates_returned", "customer_confirmed", "otp_bypassed"],
            order_by="docstatus asc, creation asc",  # a submitted delivery wins over a draft
            limit_page_length=0,
        ):
            out.setdefault(d.vehicle_movement_log, {})[d.sales_invoice or d.stock_entry] = d
    return out


def _trip_progress(names):
    """{trip: how many customers are completed / waiting for the OTP / left}. Used by the security screen, the trip
    schedule and the Command Center, so the numbers match. Called only for trips the user may already read.
    completed = Crate Delivery submitted; otp_pending = crates entered, customer OTP not given yet.
    A customer with several invoices counts once, and is completed when all of them are."""
    names = list(names)
    if not names:
        return {}
    deliveries = _stop_deliveries(names)
    stops = {n: {} for n in names}
    crates = dict.fromkeys(names, 0)
    for d in frappe.get_all("Vehicle Invoice Crate Detail",
                            filters={"parent": ["in", names], "parenttype": "Vehicle Movement Log",
                                     "parentfield": "crate_summary"},
                            fields=["parent", "sales_invoice", "stock_entry", "customer_name", "total_crate_out"],
                            limit_page_length=0):
        ref = d.sales_invoice or d.stock_entry
        if not ref:
            continue
        crates[d.parent] += flt(d.total_crate_out)
        cd = ((deliveries or {}).get(d.parent) or {}).get(ref)
        state = "left" if not cd else ("completed" if cd.docstatus == 1 else "otp_pending")
        key = ("customer", d.customer_name) if d.sales_invoice and d.customer_name else ("doc", ref)
        stops[d.parent].setdefault(key, set()).add(state)

    out = {}
    for n in names:
        row = {"visible": deliveries is not None, "total": len(stops[n]), "crates_out": crates[n]}
        if deliveries is not None:
            count = {"completed": 0, "otp_pending": 0, "left": 0}
            for states in stops[n].values():
                count["left" if "left" in states else "otp_pending" if "otp_pending" in states else "completed"] += 1
            done = (deliveries.get(n) or {}).values()
            row.update(count, crates_delivered=sum(flt(d.crates_delivered) for d in done),
                       crates_returned=sum(flt(d.crates_returned) for d in done))
        out[n] = row
    return out


@frappe.whitelist()
def get_security_vmls(scope="today", search=None):
    """scope: today = trips dated today; road = active (loading, gate check, on road, returned not closed)
    and planned in the last VML_ACTIVE_DAYS days."""
    filters = {"workflow_state": ["not in", VML_HIDDEN_STATES]}
    if scope == "road":
        filters.update({"workflow_state": ["in", VML_ACTIVE_STATES],
                        "date_and_time": [">=", f"{add_days(today(), -VML_ACTIVE_DAYS)} 00:00:00"]})
    else:
        filters["date_and_time"] = ["between", [f"{today()} 00:00:00", f"{today()} 23:59:59"]]
    or_filters = None
    if search:
        like = ["like", f"%{search}%"]
        or_filters = {"name": like, "vehicle": like, "driver_name": like, "helper": like, "route": like}
    rows = frappe.get_list("Vehicle Movement Log", filters=filters, or_filters=or_filters, fields=VML_LIST_FIELDS,
                           order_by="date_and_time desc, creation desc", limit_page_length=100)
    history = _vml_history([r.name for r in rows if r.workflow_state == "Submitted"])
    progress = _trip_progress([r.name for r in rows])
    out = [dict(_vml_row(r, history.get(r.name)), progress=progress.get(r.name)) for r in rows]
    if scope == "road":
        out = [r for r in out if r["stage"] != "closed"]
    return out


@frappe.whitelist()
def get_security_vml(name):
    doc = frappe.get_doc("Vehicle Movement Log", name)
    doc.check_permission("read")
    history = _vml_history([doc.name]).get(doc.name, [])
    out = _vml_row(doc, history)
    out["timeline"] = _vml_timeline(doc, history)
    # for the printed gate slip
    company = _default_company()
    out["company_name"] = (frappe.db.get_value("Company", company, "company_name") if company else None) or company
    out["printed_by"] = frappe.utils.get_fullname(frappe.session.user)
    # the driver's phone, only if the user may read the Driver
    phone = None
    if doc.driver and frappe.has_permission("Driver", "read"):
        rows = frappe.get_list("Driver", filters={"name": doc.driver}, fields=["cell_number"], limit_page_length=1)
        phone = rows[0].cell_number if rows else None
    out.update({
        "driver_phone": phone,
        "remark": doc.remark,
        "invoices": [{"sales_invoice": d.sales_invoice, "stock_entry": d.stock_entry, "customer_name": d.customer_name,
                      "crates_out": flt(d.total_crate_out), "balance": flt(d.balance_crate)} for d in doc.crate_summary],
        "invoice_count": len({d.sales_invoice for d in doc.crate_summary if d.sales_invoice}),
        "stock_entry_count": len({d.stock_entry for d in doc.crate_summary if d.stock_entry}),
        "loose_crates": [{"crate": d.crate_item, "crates_out": flt(d.crates_out), "balance": flt(d.balance)}
                         for d in doc.loose_crate_detail],
        "security_crates_in": flt(doc.get("security_total_crates_in")),
        "security_loose_in": [{"crate": d.crate_type, "crates_in": flt(d.crates_in)}
                              for d in (doc.get("security_loose_crate_entries") or [])],
        "crew_changes": [{"type": d.change_type, "on": str(d.changed_on or ""), "stage": d.trip_stage,
                          "from_driver": d.from_driver, "to_driver": d.to_driver, "from_vehicle": d.from_vehicle,
                          "to_vehicle": d.to_vehicle, "reason": d.reason} for d in (doc.get("crew_changes") or [])],
    })
    _security_crate_check(doc, out)
    out["progress"] = _trip_progress([doc.name]).get(doc.name)
    return out


def _security_crate_check(doc, out):
    """For the gate: what the driver says each customer gave back (Crate Delivery, read with the user's own access),
    and one crate account for the trip: out, should come back, counted at the gate, short / extra."""
    deliveries = _stop_deliveries([doc.name])
    out["driver_returns_visible"] = deliveries is not None
    returns = (deliveries or {}).get(doc.name) or {}
    for row in out["invoices"]:
        d = returns.get(row["sales_invoice"] or row["stock_entry"])
        row.update({
            "delivered": flt(d.crates_delivered) if d else None,
            "returned": flt(d.crates_returned) if d else None,  # None = driver has not recorded this stop
            "confirmed": bool(d and d.customer_confirmed and not d.otp_bypassed),
            "otp_pending": bool(d and d.docstatus == 0),  # crates entered, customer OTP not given yet
        })

    counted = doc.workflow_state in ("Vehicle Returned", "Completed") or bool(doc.get("security_loose_crate_entries")) \
        or flt(doc.get("security_total_crates_in")) > 0
    inv_out = sum(r["crates_out"] for r in out["invoices"])
    inv_back = sum(r["returned"] or 0 for r in out["invoices"])
    stops_done = sum(1 for r in out["invoices"] if r["returned"] is not None)
    rows = [{
        "label": "Invoice + stock entry crates",
        "out": inv_out,
        # what the driver says customers gave back; only a sure figure once every stop is recorded
        "expected": inv_back if out["driver_returns_visible"] and stops_done == len(out["invoices"]) else None,
        "driver_back": inv_back if out["driver_returns_visible"] else None,
        "counted": flt(doc.get("security_total_crates_in")) if counted else None,
    }]
    loose_in = {}
    for r in out["security_loose_in"]:
        loose_in[r["crate"]] = loose_in.get(r["crate"], 0) + r["crates_in"]
    loose_out = {}
    for r in out["loose_crates"]:
        loose_out[r["crate"]] = loose_out.get(r["crate"], 0) + r["crates_out"]
    for crate in list(loose_out) + [c for c in loose_in if c not in loose_out]:
        rows.append({
            "label": f"Loose · {crate}",
            "out": loose_out.get(crate, 0),
            "expected": loose_out.get(crate, 0),  # loose crates all come back
            "counted": loose_in.get(crate, 0) if counted else None,
        })
    for r in rows:
        r["diff"] = flt(r["counted"] - r["expected"]) if r["counted"] is not None and r["expected"] is not None else None
    total = {k: sum(r[k] for r in rows if r[k] is not None) for k in ("out", "counted")}
    total["expected"] = sum(r["expected"] for r in rows) if all(r["expected"] is not None for r in rows) else None
    total["counted"] = total["counted"] if counted else None
    total["diff"] = sum(r["diff"] for r in rows if r["diff"] is not None) if counted else None
    total["diff"] = total["diff"] if all(r["diff"] is not None for r in rows) else None
    out["crate_ledger"] = {"rows": rows, "total": total, "counted": counted,
                           "stops": len(out["invoices"]), "stops_recorded": stops_done}


@frappe.whitelist()
def search_gate_pass_link(doctype, txt="", filters=None):
    # Pickers return only ID + label from the fixed list above, so the guard
    # does not need read access to Employee, Supplier and the rest.
    frappe.has_permission("Material Gate Pass", "create", throw=True)

    config = GATE_PASS_LINKS.get(doctype)
    if not config:
        frappe.throw("This list is not available in the app.", frappe.PermissionError)

    conditions = dict(config["filters"])
    meta = frappe.get_meta(doctype)
    for key, value in (frappe.parse_json(filters) or {}).items():
        # Ignore filters the site does not have, e.g. Vehicle.custom_type
        if key in config.get("allowed", []) and meta.has_field(key) and value:
            conditions[key] = value

    label = config["label"]
    or_filters = None
    if txt:
        or_filters = {"name": ["like", f"%{txt}%"]}
        if label:
            or_filters[label] = ["like", f"%{txt}%"]

    return frappe.get_all(
        doctype,
        filters=conditions,
        or_filters=or_filters,
        fields=["name", f"{label or 'name'} as label"],
        order_by="modified desc",
        limit_page_length=20,
    )


@frappe.whitelist()
def get_gate_pass_access():
    """Lets the app hide buttons the user cannot use. The API still enforces this."""
    return {"can_create": bool(frappe.has_permission("Material Gate Pass", "create"))}


@frappe.whitelist()
def get_gate_passes(scope="today", search=None):
    """scope: today = dated today, open = any date and still not closed."""
    filters = {"docstatus": ["<", 2]}
    if scope == "open":
        filters["status"] = ["not in", ["Completed", "Rejected"]]
    else:
        filters["date"] = today()

    or_filters = None
    if search:
        like = ["like", f"%{search}%"]
        or_filters = {"name": like, "vehicle_number": like, "driver_name": like, "supplier_name": like}

    return frappe.get_list(
        "Material Gate Pass",
        filters=filters,
        or_filters=or_filters,
        fields=_gate_pass_fields(),
        order_by="creation desc",
        limit_page_length=100,
    )


@frappe.whitelist()
def get_gate_pass(name):
    doc = frappe.get_doc("Material Gate Pass", name)
    doc.check_permission("read")
    data = doc.as_dict(convert_dates_to_str=True)

    employee_ids = {
        doc.get(field)
        for field in ("security_guard", "accepted_by", "verified_by", "return_security_guard")
        if doc.get(field)
    }
    data["can_submit"] = bool(frappe.has_permission("Material Gate Pass", "submit", doc=doc))
    # for the printed gate slip
    data["company_name"] = (frappe.db.get_value("Company", doc.company, "company_name") if doc.company else None) or doc.company
    data["printed_by"] = frappe.utils.get_fullname(frappe.session.user)
    data["employee_names"] = (
        dict(frappe.get_all("Employee", filters={"name": ["in", list(employee_ids)]},
                            fields=["name", "employee_name"], as_list=True))
        if employee_ids else {}
    )
    return data


@frappe.whitelist()
def create_gate_pass(data, submit=0):
    data = frappe.parse_json(data) or {}
    doc = frappe.new_doc("Material Gate Pass")
    doc.update({key: data.get(key) for key in GATE_PASS_HEADER_FIELDS if data.get(key) not in (None, "")})
    doc.naming_series = "GATE-.YYYY.-.#####"
    doc.company = _default_company()
    doc.date = today()
    doc.status = "Draft"
    doc.checked_out_time = now_datetime()
    doc.security_guard = _current_employee()

    for row in data.get("items") or []:
        source = row.get("item_source") or "Item with ERP"
        if flt(row.get("qty")) <= 0:
            frappe.throw("Qty must be greater than zero for every item.")
        if source == "Item with ERP" and not row.get("item_code"):
            frappe.throw("Please select an item for every ERP row.")
        if source != "Item with ERP" and not row.get("item_name"):
            frappe.throw("Please enter the item name for every non-ERP row.")
        doc.append("items", {
            "item_source": source,
            "item_code": row.get("item_code") if source == "Item with ERP" else None,
            "item_name": row.get("item_name"),
            "qty": flt(row.get("qty")),
            "uom": row.get("uom"),
            "remarks": row.get("remarks"),
        })

    doc.insert()
    if frappe.utils.cint(submit):
        doc.submit()

    return {"status": "success", "name": doc.name, "docstatus": doc.docstatus}


@frappe.whitelist()
def submit_gate_pass(name):
    doc = frappe.get_doc("Material Gate Pass", name)
    if doc.docstatus != 0:
        frappe.throw("Only a draft gate pass can be submitted.")
    doc.submit()
    return {"status": "success", "name": doc.name, "docstatus": doc.docstatus}


@frappe.whitelist()
def update_gate_pass_status(name, status, return_remarks=None):
    """Same status rules as the Actions buttons on the Material Gate Pass form."""
    doc = frappe.get_doc("Material Gate Pass", name)
    # db_set below skips the permission check, so require submit rights here.
    doc.check_permission("submit")
    if doc.docstatus != 1:
        frappe.throw("Please submit the gate pass first.")

    current = doc.status
    is_return_trip = doc.trip_type == "Return Trip"
    allowed = (
        (status == "In Transit" and current in ("Draft", "Checked Out"))
        or (status == "Returned" and is_return_trip and current in ("In Transit", "Checked Out"))
        or (status == "Completed" and current not in ("Completed", "Rejected"))
    )
    if not allowed:
        frappe.throw(f"Cannot change status from {current} to {status}.")

    values = {"status": status}
    if status == "Returned":
        values["return_checked_in_time"] = now_datetime()
        values["return_security_guard"] = _current_employee()
        if return_remarks:
            values["return_remarks"] = return_remarks

    # db_set because these fields are not editable after submit. It skips the
    # version log, so record who changed the status as a comment.
    doc.db_set(values)
    doc.add_comment("Info", f"Marked {status} from the mobile app by {frappe.session.user}")

    return {"status": "success", "name": doc.name, "gate_pass_status": status}


# =========================================================
# COMPLAINTS & FEEDBACK (Customer Complaint, dairy app)
# =========================================================
# Access comes ONLY from roles (Role Permission Manager on Customer Complaint): nothing here bypasses
# permissions. Remove the role from a user and the app's complaint screens stop working for them.
# On top of the role, results are narrowed to the caller's own complaints (never widened).

COMPLAINT_DT = "Customer Complaint"
COMPLAINT_PAGE = 20
COMPLAINT_MAX_UPLOAD_MB = 10  # one photo
COMPLAINT_MAX_VIDEO_MB = 20  # one video (the app records max 30 s, low quality)
COMPLAINT_MAX_PHOTOS = 5
COMPLAINT_MAX_VIDEOS = 1
COMPLAINT_MAX_ITEMS = 20
COMPLAINT_IMAGE_EXT = {"jpg", "jpeg", "png", "webp", "heic"}
COMPLAINT_VIDEO_EXT = {"mp4", "mov", "3gp"}
# What the raiser sees: approvals are internal, so they read as "In Progress".
COMPLAINT_STATUS_LABEL = {
    "Open": "Registered",
    "Assigned": "In Progress",
    "Pending Approval": "In Progress",
    "Accounts Approval": "In Progress",
    "Resolved": "Resolved",
    "Closed": "Closed",
    "Rejected": "Rejected",
}
COMPLAINT_OPEN_STATES = ("Open", "Assigned", "Pending Approval", "Accounts Approval")
COMPLAINT_CUSTOMER_TYPE = {"Franchise": "Franchise", "Sub Franchise": "Sub-Franchise", "Line Customer": "Line Customer"}


def _complaint_identity(as_=None):
    """Customer (Portal User) or Employee (Employee.user_id). as_ lets IT/MD test either side."""
    user = frappe.session.user
    if user == "Guest":
        frappe.throw("Please login first", frappe.PermissionError)
    # who-am-I takes 3-4 lookups and never changes mid-session: cache it for 10 minutes
    key = f"mobile_complaint_identity:{user}"
    links = frappe.cache.get_value(key, expires=True)
    if links is None:
        try:
            customer = get_logged_in_customer()
        except Exception:
            customer = None
        if customer and frappe.db.get_value("Customer", customer, "disabled"):
            customer = None  # a disabled customer link must not turn staff into a "customer"
        employee = frappe.db.get_value("Employee", {"user_id": user, "status": "Active"},
                                       ["name", "employee_name"], as_dict=True)
        links = {"customer": customer, "employee": dict(employee) if employee else None}
        frappe.cache.set_value(key, links, expires_in_sec=600)
    customer = links["customer"]
    employee = frappe._dict(links["employee"]) if links["employee"] else None
    # the app sends as_ from the dashboard it was opened on (Customer dashboard -> Customer, staff dashboards -> Employee)
    kind = as_ if as_ in ("Customer", "Employee") else ("Customer" if customer else "Employee" if employee else None)
    if kind == "Customer" and not customer:
        frappe.throw("Your login is not linked to a customer. Please contact Bastar Dairy.", frappe.PermissionError)
    if kind == "Employee" and not employee:
        frappe.throw("Your login is not linked to an employee record. Please contact HR.", frappe.PermissionError)
    if not kind:
        frappe.throw("Your login is not linked to a customer or employee. Please contact support.", frappe.PermissionError)
    return frappe._dict(user=user, kind=kind, customer=customer,
                        employee=employee.name if employee else None,
                        employee_name=employee.employee_name if employee else None)


def _complaint_need(ptype, doc=None):
    if not frappe.has_permission(COMPLAINT_DT, ptype, doc=doc):
        frappe.throw("You don't have access to complaints. Please contact Bastar Dairy.", frappe.PermissionError)


def _complaint_own_filters(me):
    """A customer sees complaints about their customer; staff see the ones they raised."""
    if me.kind == "Customer":
        return {"complaint_from": "Customer", "customer_id": me.customer}
    return {"complaint_from": "Employee", "employee": me.employee}


def _complaint_get_own(name, me, fields, ptype="read"):
    _complaint_need("read")
    # get_list = the user's permissions apply; the own-filter only narrows it further
    rows = frappe.get_list(COMPLAINT_DT, filters=dict(_complaint_own_filters(me), name=name), fields=fields, limit_page_length=1)
    if not rows:
        frappe.throw("Complaint not found", frappe.DoesNotExistError)
    if ptype != "read":
        _complaint_need(ptype, doc=name)
    return rows[0]


def _complaint_options(fieldname):
    return [o for o in (frappe.get_meta(COMPLAINT_DT).get_field(fieldname).options or "").split("\n") if o]


def _complaint_departments():
    filters = {"is_group": 0, "disabled": 0}
    company = _default_company()
    if company:
        filters["company"] = company
    return frappe.get_all("Department", filters=filters, pluck="name", order_by="department_name")


@frappe.whitelist()
def get_complaint_options(as_=None):
    """Everything the 'New complaint' screen needs, in one call."""
    me = _complaint_identity(as_)
    _complaint_need("read")
    out = {
        "can_create": bool(frappe.has_permission(COMPLAINT_DT, "create")),
        "who": me.kind,
        "name": frappe.db.get_value("Customer", me.customer, "customer_name") if me.kind == "Customer" else me.employee_name,
        "entry_types": _complaint_options("entry_type"),
        "severities": ["Minor", "Major", "Critical"],
        "limits": {"photos": COMPLAINT_MAX_PHOTOS, "videos": COMPLAINT_MAX_VIDEOS, "video_mb": COMPLAINT_MAX_VIDEO_MB,
                   "video_seconds": 30, "items": COMPLAINT_MAX_ITEMS},
    }
    if me.kind == "Customer":
        out["complaint_types"] = _complaint_options("complaint_type")
        out["preferred_resolutions"] = _complaint_options("preferred_resolution")
    else:
        out["internal_types"] = _complaint_options("internal_type")
        # departments rarely change: cache for an hour instead of querying on every form open
        out["departments"] = _cached_departments()
    return out


def _cached_departments():
    key = "mobile_complaint_departments"
    rows = frappe.cache.get_value(key, expires=True)
    if rows is None:
        rows = _complaint_departments()
        frappe.cache.set_value(key, rows, expires_in_sec=3600)
    return rows


@frappe.whitelist()
def search_complaint_items(txt=""):
    """Product picker for the complaint form: item code + name only, 20 at a time."""
    _complaint_identity()
    _complaint_need("create")
    or_filters = None
    if txt:
        like = ["like", f"%{txt}%"]
        or_filters = {"item_name": like, "name": like}
    return frappe.get_all("Item", filters={"disabled": 0, "is_sales_item": 1, "has_variants": 0},
                          or_filters=or_filters, fields=["name as item_code", "item_name"],
                          order_by="item_name", limit_page_length=20)


def _complaint_short_address(address_name):
    if not address_name:
        return None
    a = frappe.db.get_value("Address", address_name, ["address_line1", "city"], as_dict=True)
    return ", ".join(filter(None, [a.address_line1, a.city]))[:140] if a else None


@frappe.whitelist(methods=["POST"])
def create_complaint(data, as_=None):
    me = _complaint_identity(as_)
    _complaint_need("create")
    data = frappe._dict(frappe.parse_json(data) or {})
    entry_type = data.entry_type if data.entry_type in _complaint_options("entry_type") else "Complaint"
    is_complaint = entry_type == "Complaint"

    def pick(key, field):
        return data.get(key) if data.get(key) in _complaint_options(field) else None

    doc = frappe.new_doc(COMPLAINT_DT)
    doc.update({
        "entry_type": entry_type,
        "complaint_from": me.kind,
        "source": "Mobile App",
        "date_of_complaint": today(),
        "description_of_issue": (data.description or "").strip()[:2000] or None,
        "severity_level": pick("severity", "severity_level") or ("Major" if is_complaint else None),
    })
    if entry_type == "Feedback" and data.get("rating") is not None:
        doc.rating = max(0.0, min(1.0, flt(data.rating) / 5.0))  # app sends 1-5 stars

    if me.kind == "Customer":
        c = frappe.db.get_value("Customer", me.customer, [
            "customer_name", "customer_group", "mobile_no", "custom_route_master", "territory", "customer_primary_address",
        ], as_dict=True)
        doc.update({
            "customer_id": me.customer,
            "name_of_a_customer": c.customer_name,
            "type_of_customer": COMPLAINT_CUSTOMER_TYPE.get(c.customer_group, "Other"),
            "route": c.custom_route_master,
            "contact_no": c.mobile_no or frappe.db.get_value("User", me.user, "mobile_no"),
            "address": _complaint_short_address(c.customer_primary_address) or c.territory,
        })
        if is_complaint:
            # items: [{item_code, qty, batch_no}]; older app versions send one item_code + batch_no
            raw = data.get("items") or ([{"item_code": data.item_code, "batch_no": data.batch_no}] if data.item_code else [])
            items, seen = [], set()
            for r in raw[:COMPLAINT_MAX_ITEMS]:
                r = frappe._dict(r or {})
                if not r.item_code or r.item_code in seen:
                    continue
                if not frappe.db.exists("Item", r.item_code):
                    frappe.throw(f"Product {r.item_code} not found")
                seen.add(r.item_code)
                items.append({
                    "item_code": r.item_code,
                    "qty": max(flt(r.qty) or 1, 0),
                    "batch_no": (r.batch_no or "").strip()[:140] or None,
                })
            if not items:
                frappe.throw("Please select the product")
            complaint_type = pick("complaint_type", "complaint_type")
            if not complaint_type:
                frappe.throw("Please select the problem type")
            doc.set("items", items)  # the doctype copies the first row to item_code / batch
            doc.update({
                "complaint_type": complaint_type,
                "preferred_resolution": pick("preferred_resolution", "preferred_resolution") or "Other",
                "purchase_date": getdate(data.purchase_date) if data.purchase_date else getdate(today()),
            })
    else:
        doc.update({
            "employee": me.employee,
            "confidential": frappe.utils.cint(data.confidential),
            "against_department": data.against_department
            if data.against_department and frappe.db.exists("Department", data.against_department) else None,
        })
        if is_complaint:
            internal_type = pick("internal_type", "internal_type")
            if not internal_type:
                frappe.throw("Please select the complaint type")
            doc.internal_type = internal_type

    if not is_complaint and not doc.description_of_issue:
        frappe.throw(f"Please write your {entry_type.lower()}")

    doc.insert()  # normal permission check: needs Create on Customer Complaint
    return {"status": "success", "name": doc.name, "status_label": COMPLAINT_STATUS_LABEL.get(doc.status, doc.status)}


@frappe.whitelist(methods=["POST"])
def upload_complaint_file(name, as_=None):
    """Multipart upload (field 'file') right after creating, one file per call.
    Up to 5 photos + 1 video. The first photo also goes in 'attachment', the video in 'attachment_video';
    the rest are normal attachments of the complaint."""
    me = _complaint_identity(as_)
    row = _complaint_get_own(name, me, ["name", "status", "owner"], ptype="write")
    if row.owner != me.user or row.status not in ("Open", "Assigned"):
        frappe.throw("You can add photos only to a new complaint you raised")
    f = frappe.request.files.get("file") if frappe.request and frappe.request.files else None
    if not f or not f.filename:
        frappe.throw("No file received")
    ext = f.filename.rsplit(".", 1)[-1].lower() if "." in f.filename else ""
    if ext not in COMPLAINT_IMAGE_EXT | COMPLAINT_VIDEO_EXT:
        frappe.throw("Only photos (jpg, png) or videos (mp4) can be attached")
    is_video = ext in COMPLAINT_VIDEO_EXT
    max_mb = COMPLAINT_MAX_VIDEO_MB if is_video else COMPLAINT_MAX_UPLOAD_MB
    limit = max_mb * 1024 * 1024
    content = f.stream.read(limit + 1)
    if len(content) > limit:
        frappe.throw(f"{'Video' if is_video else 'Photo'} is larger than {max_mb} MB")
    have = _complaint_media_counts([name]).get(name, {"photos": 0, "videos": 0})
    if is_video and have["videos"] >= COMPLAINT_MAX_VIDEOS:
        frappe.throw(f"Only {COMPLAINT_MAX_VIDEOS} video can be added")
    if not is_video and have["photos"] >= COMPLAINT_MAX_PHOTOS:
        frappe.throw(f"Only {COMPLAINT_MAX_PHOTOS} photos can be added")
    field = "attachment_video" if is_video else "attachment"
    first = (have["videos"] if is_video else have["photos"]) == 0
    try:
        file_doc = frappe.get_doc({
            "doctype": "File", "file_name": f.filename, "attached_to_doctype": COMPLAINT_DT,
            "attached_to_name": name, "attached_to_field": field if first else None, "is_private": 1, "content": content,
        }).insert()  # Frappe checks Write on the complaint it is attached to
    except Exception:
        # e.g. a corrupt photo (Frappe opens images to strip EXIF / location data)
        frappe.log_error("Complaint upload failed", reference_doctype=COMPLAINT_DT, reference_name=name)
        frappe.throw("This file could not be read. Please take the photo again.")
    if first:
        frappe.get_doc(COMPLAINT_DT, name).db_set(field, file_doc.file_url, update_modified=False)
    return {"status": "success", "field": field if first else None}


def _complaint_media_counts(names):
    """{complaint: {photos, videos}} from the files attached to these complaints (names already permission-checked)."""
    out = {n: {"photos": 0, "videos": 0} for n in names}
    if not names:
        return out
    rows = frappe.get_all("File", filters={"attached_to_doctype": COMPLAINT_DT, "attached_to_name": ["in", names]},
                          fields=["attached_to_name", "file_name"])
    for r in rows:
        ext = (r.file_name or "").rsplit(".", 1)[-1].lower()
        if ext in COMPLAINT_VIDEO_EXT:
            out[r.attached_to_name]["videos"] += 1
        elif ext in COMPLAINT_IMAGE_EXT:
            out[r.attached_to_name]["photos"] += 1
    return out


def _complaint_items(names):
    """{complaint: [{item_code, item_name, qty, batch_no}]} read through the complaint's own permissions."""
    out = {n: [] for n in names}
    if not names:
        return out
    rows = frappe.get_list(COMPLAINT_DT, filters={"name": ["in", names]}, fields=[
        "name", "`tabCustomer Complaint Item`.item_code as item_code", "`tabCustomer Complaint Item`.item_name as item_name",
        "`tabCustomer Complaint Item`.qty as qty", "`tabCustomer Complaint Item`.batch_no as batch_no",
        "`tabCustomer Complaint Item`.idx as idx",
    ], order_by="`tabCustomer Complaint Item`.idx asc", limit_page_length=0)
    for r in rows:
        if r.item_code:
            out[r.name].append({"item_code": r.item_code, "item_name": r.item_name, "qty": flt(r.qty), "batch_no": r.batch_no})
    return out


@frappe.whitelist()
def get_my_complaints(scope="open", start=0, as_=None):
    """scope: open | all. 20 per page, newest first."""
    me = _complaint_identity(as_)
    _complaint_need("read")
    filters = _complaint_own_filters(me)
    if scope == "open":
        filters["status"] = ["in", COMPLAINT_OPEN_STATES]
    rows = frappe.get_list(
        COMPLAINT_DT, filters=filters,
        fields=["name", "entry_type", "status", "date_of_complaint", "complaint_type", "internal_type", "item_name"],
        order_by="date_of_complaint desc, creation desc",
        start=frappe.utils.cint(start), page_length=COMPLAINT_PAGE,
    )
    items = _complaint_items([r.name for r in rows]) if me.kind == "Customer" else {}
    out = []
    for r in rows:
        extra = len(items.get(r.name) or []) - 1
        out.append({
            "name": r.name,
            "entry_type": r.entry_type,
            "title": r.internal_type if me.kind == "Employee" else (r.complaint_type or r.entry_type),
            "item_name": f"{r.item_name} +{extra} more" if r.item_name and extra > 0 else r.item_name,
            "status": r.status,
            "status_label": COMPLAINT_STATUS_LABEL.get(r.status, r.status),
            "date": str(r.date_of_complaint),
        })
    res = {"rows": out, "has_more": len(rows) == COMPLAINT_PAGE}
    if not frappe.utils.cint(start):
        # header counts, first page only: one grouped query, same permissions + own-filter
        by = frappe.get_list(COMPLAINT_DT, filters=_complaint_own_filters(me),
                             fields=["status", "count(name) as n"], group_by="status", order_by=None)
        n = {r.status: r.n for r in by}
        res["counts"] = {
            "open": sum(n.get(s, 0) for s in COMPLAINT_OPEN_STATES),
            "resolved": n.get("Resolved", 0) + n.get("Closed", 0),
            "total": sum(n.values()),
        }
    return res


@frappe.whitelist()
def get_my_complaint(name, as_=None):
    me = _complaint_identity(as_)
    d = _complaint_get_own(name, me, [
        "name", "entry_type", "status", "date_of_complaint", "creation", "complaint_type", "internal_type",
        "item_name", "data_kxgv", "purchase_date", "severity_level", "preferred_resolution", "description_of_issue",
        "against_department", "confidential", "rating", "attachment", "attachment_video", "assigned_on",
        "resolved_on", "approved_on", "closed_on", "action_taken", "resolution_type", "approver_remarks",
        "customer_satisfied", "closing_remarks",
    ])
    done = d.status in ("Resolved", "Closed")
    timeline = [{"label": "Registered", "on": str(d.creation)}]
    if d.assigned_on:
        timeline.append({"label": "In Progress", "on": str(d.assigned_on)})
    if done:
        timeline.append({"label": "Resolved", "on": str(d.approved_on or d.resolved_on or "")})
    if d.status == "Closed" and d.closed_on:
        timeline.append({"label": "Closed", "on": str(d.closed_on)})
    if d.status == "Rejected":
        timeline.append({"label": "Rejected", "on": str(d.closed_on or "")})
    return {
        "name": d.name, "entry_type": d.entry_type, "status": d.status,
        "status_label": COMPLAINT_STATUS_LABEL.get(d.status, d.status),
        "title": d.internal_type if me.kind == "Employee" else (d.complaint_type or d.entry_type),
        "date": str(d.date_of_complaint), "item_name": d.item_name, "batch_no": d.data_kxgv,
        "purchase_date": str(d.purchase_date) if d.purchase_date else None, "severity": d.severity_level,
        "preferred_resolution": d.preferred_resolution, "description": d.description_of_issue,
        "against_department": d.against_department, "confidential": frappe.utils.cint(d.confidential),
        "rating": round((d.rating or 0) * 5) if d.entry_type == "Feedback" else None,
        "has_photo": bool(d.attachment), "has_video": bool(d.attachment_video),
        "items": _complaint_items([d.name])[d.name] or (
            [{"item_code": None, "item_name": d.item_name, "qty": None, "batch_no": d.data_kxgv}] if d.item_name else []),
        "media": _complaint_media_counts([d.name])[d.name],
        "timeline": timeline,
        # the fix is shown once approved; internal approval notes never are
        "action_taken": d.action_taken if done else None,
        "resolution_type": d.resolution_type if done else None,
        "rejection_reason": d.approver_remarks if d.status == "Rejected" else None,
        "customer_satisfied": d.customer_satisfied, "closing_remarks": d.closing_remarks,
        "can_rate": done and d.entry_type == "Complaint" and not d.customer_satisfied,
    }


@frappe.whitelist(methods=["POST"])
def rate_complaint_resolution(name, satisfied, remarks=None, as_=None):
    """Raiser says whether the fix worked. Status/workflow untouched; the team sees it as a comment."""
    me = _complaint_identity(as_)
    d = _complaint_get_own(name, me, ["name", "status", "customer_satisfied"], ptype="write")
    if d.status not in ("Resolved", "Closed") or d.customer_satisfied:
        frappe.throw("This complaint can't be rated now")
    ok = str(satisfied).lower() in ("1", "yes", "true")
    remarks = (remarks or "").strip()[:500] or None
    values = {"customer_satisfied": "Yes" if ok else "No", "closing_remarks": remarks}
    if not ok:
        values["follow_up_required"] = 1
    doc = frappe.get_doc(COMPLAINT_DT, name)
    doc.db_set(values)
    doc.add_comment("Comment", ("Satisfied" if ok else "NOT satisfied") + " (via app)" + (f": {remarks}" if remarks else ""))
    if not ok and doc.assigned_user:
        doc.assign_user(doc.assigned_user, f"Customer not satisfied: {doc.title_text()}")
    from dairy.customer_service.doctype.customer_complaint.customer_complaint import notify_counters
    notify_counters()
    return {"status": "success"}


# =========================================================
# EMPLOYEE HOME: TODAY + ATTENDANCE (own records only)
# =========================================================
# Access comes from roles + the employee's User Permission on their own Employee record:
# frappe.get_list only returns what the user may read. A section the user may not read comes back
# with "access": False so the app can say "ask HR" instead of failing.

ATTENDANCE_STATUSES = ("Present", "Absent", "Half Day", "On Leave", "Work From Home")


def _my_employee():
    user = frappe.session.user
    if user == "Guest":
        frappe.throw("Please login first", frappe.PermissionError)
    emp = frappe.db.get_value("Employee", {"user_id": user, "status": "Active"},
                              ["name", "employee_name", "default_shift", "company"], as_dict=True)
    if not emp:
        frappe.throw("Your login is not linked to an employee record. Please contact HR.", frappe.PermissionError)
    return emp


def _hhmm(seconds):
    seconds = int(seconds or 0)
    return f"{seconds // 3600}:{(seconds % 3600) // 60:02d}"


def _last_punch(employee):
    """The latest check-in / out of the last 16 hours (so a night shift can check out the next morning)."""
    rows = frappe.get_list("Employee Checkin", filters={
        "employee": employee, "time": [">=", frappe.utils.add_to_date(frappe.utils.now_datetime(), hours=-16)],
    }, fields=["time", "log_type"], order_by="time desc", limit_page_length=1)
    return rows[0] if rows else None


@frappe.whitelist(methods=["POST"])
def employee_punch(log_type, latitude=None, longitude=None, accuracy=None, is_mocked=0):
    """Check in / out from the app: the logged-in employee only, on their registered phone, at an allowed location.
    The time is the server's. Saved with the employee's own permission on Employee Checkin."""
    from frappe.utils import cint, format_datetime, get_datetime, now_datetime
    from mobile.app_device import check_phone, setting
    emp = _my_employee()
    if log_type not in ("IN", "OUT"):
        frappe.throw("Choose check-in or check-out.")
    if setting("one_phone_per_employee"):
        check_phone(emp.name, frappe.session.user)
    if cint(is_mocked):
        frappe.throw("Your phone is sending a fake location. Turn off the fake GPS app and try again.")
    if not flt(latitude) or not flt(longitude):
        frappe.throw("Location (GPS) is required. Please turn on location and try again.")
    limit = cint(setting("max_gps_error"))
    if limit and flt(accuracy) > limit:
        frappe.throw("GPS is weak here. Stand near a window or outside for a few seconds and try again.")
    last = _last_punch(emp.name)
    # never two check-ins (or two check-outs) in a row, even from an old screen
    if last and last.log_type == log_type:
        at = format_datetime(last.time, "d MMM, hh:mm a")
        frappe.throw(f"You are already checked in since {at}. Please check out." if log_type == "IN"
                     else f"You have already checked out at {at}.")
    if log_type == "OUT" and not last:
        frappe.throw("You have not checked in yet. Please check in first.")

    doc = frappe.new_doc("Employee Checkin")
    doc.update({"employee": emp.name, "log_type": log_type, "time": now_datetime(),
                "latitude": flt(latitude), "longitude": flt(longitude)})
    doc.flags.from_bdf_app = True
    doc.insert()
    return {"name": doc.name, "log_type": log_type, "time": get_datetime(doc.time).strftime("%H:%M"), "location": doc.device_id}


@frappe.whitelist()
def get_my_attendance(month=None):
    """month = 'YYYY-MM' (default: this month). Returns today's shift + punches and the month's attendance."""
    from frappe.utils import get_datetime, get_time, now_datetime, getdate as _gd
    emp = _my_employee()
    today_d = _gd(today())
    first = _gd(f"{month}-01") if month else today_d.replace(day=1)
    last = get_last_day(first)

    # --- today's shift: active Shift Assignment, else the employee's default shift
    shift_name = None
    if frappe.has_permission("Shift Assignment", "read"):
        sa = frappe.get_list("Shift Assignment", filters={
            "employee": emp.name, "docstatus": 1, "status": "Active", "start_date": ["<=", today_d],
        }, or_filters=[["end_date", "is", "not set"], ["end_date", ">=", today_d]],
            fields=["shift_type", "end_date"], order_by="start_date desc", limit_page_length=1)
        shift_name = sa[0].shift_type if sa else None
    shift_name = shift_name or emp.default_shift
    shift = None
    if shift_name and frappe.has_permission("Shift Type", "read"):
        st = frappe.get_list("Shift Type", filters={"name": shift_name}, fields=["name", "start_time", "end_time"], limit_page_length=1)
        if st:
            shift = {"name": st[0].name, "start": get_time(st[0].start_time).strftime("%H:%M"),
                     "end": get_time(st[0].end_time).strftime("%H:%M")}

    # --- today's punches
    can_checkin = bool(frappe.has_permission("Employee Checkin", "read"))
    punches = []
    if can_checkin:
        punches = frappe.get_list("Employee Checkin", filters={
            "employee": emp.name, "time": ["between", [f"{today_d} 00:00:00", f"{today_d} 23:59:59"]],
        }, fields=["time", "log_type"], order_by="time asc", limit_page_length=50)
    first_in = punches[0].time if punches else None
    last_out = punches[-1].time if len(punches) > 1 else None
    worked = None
    if first_in:
        end = last_out or (now_datetime() if today_d == _gd(today()) else None)
        if end:
            worked = _hhmm((get_datetime(end) - get_datetime(first_in)).total_seconds())

    # --- the check-in button: what comes next, and where it is allowed
    checkin = None
    if can_checkin and frappe.has_permission("Employee Checkin", "create"):
        from mobile.employee_checkin import allowed_locations
        latest = _last_punch(emp.name)
        checkin = {
            "next": "OUT" if latest and latest.log_type == "IN" else "IN",
            "since": str(latest.time) if latest and latest.log_type == "IN" else None,
            "locations": [{"name": l.location_name or l.name, "latitude": l.latitude, "longitude": l.longitude,
                           "radius": l.checkin_radius} for l in allowed_locations(emp.name)],
        }

    # --- the month's attendance
    can_att = bool(frappe.has_permission("Attendance", "read"))
    days, counts, late, early = [], {s: 0 for s in ATTENDANCE_STATUSES}, 0, 0
    today_status = None
    if can_att:
        rows = frappe.get_list("Attendance", filters={
            "employee": emp.name, "docstatus": 1, "attendance_date": ["between", [first, last]],
        }, fields=["attendance_date", "status", "in_time", "out_time", "late_entry", "early_exit", "working_hours", "leave_type"],
            order_by="attendance_date asc", limit_page_length=0)
        for r in rows:
            counts[r.status] = counts.get(r.status, 0) + 1
            late += 1 if r.late_entry else 0
            early += 1 if r.early_exit else 0
            if r.attendance_date == today_d:
                today_status = r.status
            days.append({
                "date": str(r.attendance_date), "status": r.status, "late": bool(r.late_entry), "early": bool(r.early_exit),
                "in": get_time(r.in_time).strftime("%H:%M") if r.in_time else None,
                "out": get_time(r.out_time).strftime("%H:%M") if r.out_time else None,
                "hours": round(r.working_hours or 0, 1), "leave_type": r.leave_type,
            })

    return {
        "employee": emp.name,
        "today": {
            "date": str(today_d),
            "shift": shift,
            "access": can_checkin,
            "first_in": get_datetime(first_in).strftime("%H:%M") if first_in else None,
            "last_out": get_datetime(last_out).strftime("%H:%M") if last_out else None,
            "punches": len(punches),
            "worked": worked,
            "status": today_status,
            "checkin": checkin,
        },
        "month": {
            "month": first.strftime("%Y-%m"),
            "label": first.strftime("%B %Y"),
            "access": can_att,
            "counts": counts,
            "late": late,
            "early_exit": early,
            "marked_days": len(days),
            "days": days,
        },
    }


# =========================================================
# SYSTEM ADMIN DASHBOARD: TODAY AT A GLANCE
# =========================================================
# Only for users whose App roles include "App Admin". Every block is read with the admin's OWN permissions
# (frappe.get_list); a block they can't read comes back with "access": False, never bypassed.

def _admin_block(fn):
    try:
        return dict(fn(), access=True)
    except frappe.PermissionError:
        frappe.clear_last_message()
        return {"access": False}


@frappe.whitelist()
def get_admin_overview():
    _require()  # no department passes except System Admin (App Admin role)
    day = today()
    company = _default_company()
    co = {"company": company} if company else {}

    def sales_returns():
        # credit notes (Sales Invoice with is_return=1) submitted today; their totals are negative, shown as a positive value
        r = frappe.get_list("Sales Invoice", filters=dict(co, docstatus=1, posting_date=day, is_return=1),
                            fields=["count(name) as n", "sum(base_grand_total) as total"], limit_page_length=1)[0]
        return {"count": int(r.n or 0), "total": abs(flt(r.total))}

    def sales_invoices():
        r = frappe.get_list("Sales Invoice", filters=dict(co, docstatus=1, posting_date=day, is_return=0),
                            fields=["count(name) as n", "sum(base_grand_total) as total"], limit_page_length=1)[0]
        return {"count": int(r.n or 0), "total": flt(r.total)}

    def attendance():
        rows = frappe.get_list("Attendance", filters=dict(co, docstatus=1, attendance_date=day),
                               fields=["status", "count(name) as n"], group_by="status", limit_page_length=0)
        by = {r.status: int(r.n) for r in rows}
        return {"present": by.get("Present", 0) + by.get("Work From Home", 0), "absent": by.get("Absent", 0),
                "half_day": by.get("Half Day", 0), "on_leave": by.get("On Leave", 0), "marked": sum(by.values())}

    def complaints():
        from dairy.customer_service.doctype.customer_complaint.customer_complaint import get_list_counters
        c = get_list_counters()
        out = {k: c.get(k, 0) for k in ("today", "open", "in_process", "approval", "overdue")}
        # pending (not yet resolved) by who raised it: Customer / Employee / Farmer / Vendor / Other
        rows = frappe.get_list("Customer Complaint", filters={"status": ["in", ADMIN_PENDING_STATES]},
                               fields=["complaint_from", "count(name) as n"], group_by="complaint_from", limit_page_length=0)
        out["by_group"] = {r.complaint_from or "Customer": int(r.n) for r in rows}
        return out

    def trips():
        # today's vehicles: where each one is (Vehicle Movement Log) and how many customers are completed / left
        rows = frappe.get_list(
            "Vehicle Movement Log",
            filters={"date_and_time": ["between", [f"{day} 00:00:00", f"{day} 23:59:59"]],
                     "workflow_state": ["not in", VML_HIDDEN_STATES]},
            fields=VML_LIST_FIELDS, order_by="date_and_time asc, creation asc", limit_page_length=0)
        history = _vml_history([r.name for r in rows if r.workflow_state == "Submitted"])
        progress = _trip_progress([r.name for r in rows])
        out = [dict(_vml_row(r, history.get(r.name)), progress=progress.get(r.name)) for r in rows]
        total = {k: sum((t["progress"] or {}).get(k) or 0 for t in out)
                 for k in ("total", "completed", "otp_pending", "left", "crates_out")}
        total["visible"] = all((t["progress"] or {}).get("visible") for t in out)
        return {
            "trips": len(out),
            "vehicles": len({r.vehicle for r in rows if r.vehicle}),
            "stages": [{"stage": k, "label": label, "count": sum(1 for t in out if t["stage"] == k)}
                       for k, label in VML_STAGES],
            "progress": total,
            "rows": out,
        }

    return {
        "date": day,
        "company": company,
        "trips": _admin_block(trips),
        "sales_returns": _admin_block(sales_returns),
        "sales_invoices": _admin_block(sales_invoices),
        "attendance": _admin_block(attendance),
        "complaints": _admin_block(complaints),
    }


# ---------------------------------------------------------- System Admin: complaints across all groups
# Read-only management view; actions (assign, approve, close) stay in the ERP. Admin's own permissions apply.
ADMIN_PENDING_STATES = ("Open", "Assigned", "Pending Approval", "Accounts Approval")
ADMIN_COMPLAINT_GROUPS = ("Customer", "Employee", "Farmer", "Vendor", "Other")
ADMIN_COMPLAINT_FIELDS = [
    "name", "complaint_from", "entry_type", "raised_by_name", "complaint_type", "internal_type", "issue_type",
    "status", "severity_level", "date_of_complaint", "due_date", "assigned_user", "department", "item_name",
    "description_of_issue", "source", "route", "dcs",
]


def _admin_complaint_row(r):
    today_d = getdate(today())
    issue = {"Employee": r.internal_type, "Customer": r.complaint_type}.get(r.complaint_from, r.issue_type)
    pending = r.status in ("Open", "Assigned")
    return {
        "name": r.name, "group": r.complaint_from or "Customer", "entry_type": r.entry_type,
        "raised_by": r.raised_by_name, "issue": issue or r.entry_type, "status": r.status,
        "severity": r.severity_level, "date": str(r.date_of_complaint) if r.date_of_complaint else None,
        "due": str(r.due_date) if r.due_date else None,
        "overdue": bool(pending and r.due_date and getdate(r.due_date) < today_d),
        "assigned": frappe.utils.get_fullname(r.assigned_user) if r.assigned_user else None,
        "department": r.department, "item": r.item_name, "source": r.source,
        "place": r.route or r.dcs,
        "description": (r.description_of_issue or "")[:160],
    }


@frappe.whitelist()
def get_admin_complaints(group=None, scope="open", search=None, start=0):
    """scope: open (not yet resolved) | overdue | all. 20 per page, overdue first then newest."""
    _require()
    filters = {}
    if group in ADMIN_COMPLAINT_GROUPS:
        filters["complaint_from"] = group
    if scope == "open":
        filters["status"] = ["in", ADMIN_PENDING_STATES]
    elif scope == "overdue":
        filters["status"] = ["in", ("Open", "Assigned")]
        filters["due_date"] = ["<", today()]
    or_filters = None
    if search:
        like = ["like", f"%{search.strip()}%"]
        or_filters = {"name": like, "raised_by_name": like, "complaint_id": like, "item_name": like, "description_of_issue": like}
    rows = frappe.get_list("Customer Complaint", filters=filters, or_filters=or_filters, fields=ADMIN_COMPLAINT_FIELDS,
                           order_by="date_of_complaint desc, creation desc", start=frappe.utils.cint(start), page_length=20)
    return {"rows": [_admin_complaint_row(r) for r in rows], "has_more": len(rows) == 20}


@frappe.whitelist()
def get_admin_complaint(name):
    _require()
    rows = frappe.get_list("Customer Complaint", filters={"name": name}, fields=ADMIN_COMPLAINT_FIELDS + [
        "contact_no", "complaint_id", "supplier_name", "employee_name", "against_department", "confidential",
        "creation", "assigned_on", "resolved_on", "approved_on", "closed_on", "action_taken", "resolution_type",
        "root_cause", "approver_remarks", "customer_satisfied", "closing_remarks", "escalated", "resolution_hours",
    ], limit_page_length=1)
    if not rows:
        frappe.throw("Complaint not found", frappe.DoesNotExistError)
    r = rows[0]
    out = _admin_complaint_row(r)
    out["description"] = r.description_of_issue
    timeline = [{"label": "Registered", "on": str(r.creation)}]
    for label, field in (("Assigned", "assigned_on"), ("Resolution submitted", "resolved_on"),
                         ("Approved", "approved_on"), ("Closed", "closed_on")):
        if r.get(field):
            timeline.append({"label": label, "on": str(r.get(field))})
    out.update({
        "contact": r.contact_no, "complaint_id": r.complaint_id, "confidential": frappe.utils.cint(r.confidential),
        "against_department": r.against_department, "escalated": frappe.utils.cint(r.escalated),
        "action_taken": r.action_taken, "resolution_type": r.resolution_type, "root_cause": r.root_cause,
        "approver_remarks": r.approver_remarks, "customer_satisfied": r.customer_satisfied,
        "closing_remarks": r.closing_remarks, "resolution_hours": r.resolution_hours, "timeline": timeline,
    })
    return out


# =========================================================
# FRANCHISE POS
# The franchise bills its own buyers from the app. Logic and data live in the dairy app
# (dairy/franchise_pos); these endpoints only check who is asking and pass the work on.
# Access is decided in the ERP: the "Franchise POS" tick on the Customer, plus the role
# permissions on Franchise Sale / Franchise Day Close / Franchise Stock Ledger.
# =========================================================

from frappe.utils import cint
from dairy.franchise_pos import stock as fpos_stock

FPOS_SALE = "Franchise Sale"
FPOS_CLOSE = "Franchise Day Close"
FPOS_LEDGER = "Franchise Stock Ledger"
FPOS_RECEIPT = "Franchise Stock Receipt"
FPOS_BILL_FORMAT = "Franchise Bill"
FPOS_OWN_ITEM = "Franchise Item"
FPOS_CATALOG = "Franchise Catalog Item"
FPOS_OWN_RECEIPT = "Franchise Item Receipt"
FPOS_DISCOUNT_REASONS = ["Regular customer", "Damaged pack", "Near expiry", "Other"]
FPOS_OWN_UOMS = ["Nos", "Packet", "Box", "Kg", "Gram", "Litre"]
FPOS_PAGE = 20


def _fpos_franchise(doctype=FPOS_SALE, ptype="read"):
    """The franchise (Customer) of the logged-in user, after the access checks."""
    if frappe.session.user == "Guest":
        frappe.throw("Please login first", frappe.PermissionError)
    customer = get_logged_in_customer()
    if not fpos_stock.is_pos_franchise(customer):
        frappe.throw("Franchise POS is not switched on for your shop. Please contact Bastar Dairy.", frappe.PermissionError)
    if not frappe.has_permission(doctype, ptype):
        frappe.throw("You don't have access to this. Please contact Bastar Dairy.", frappe.PermissionError)
    return customer


def _fpos_json(value):
    return json.loads(value) if isinstance(value, str) else (value or {})


def _fpos_bill_row(r):
    return {
        "name": r.name, "posting_date": str(r.posting_date), "posting_time": str(r.posting_time or "")[:5],
        "buyer_name": r.buyer_name, "buyer_mobile": r.buyer_mobile, "payment_mode": r.payment_mode,
        "is_return": cint(r.is_return), "return_against": r.return_against,
        "total_qty": flt(r.total_qty), "grand_total": flt(r.grand_total),
        "total": flt(r.get("total")) or flt(r.grand_total), "discount_amount": flt(r.get("discount_amount")),
    }


FPOS_BILL_FIELDS = ["name", "posting_date", "posting_time", "buyer_name", "buyer_mobile", "payment_mode",
                    "is_return", "return_against", "total_qty", "grand_total", "total", "discount_amount"]


@frappe.whitelist()
def get_franchise_pos_access():
    """Should the app show the POS at all? Never throws: the customer dashboard calls it for everyone."""
    out = {"enabled": False, "can_bill": False, "can_close": False}
    try:
        customer = get_logged_in_customer()
    except Exception:
        return out
    if not fpos_stock.is_pos_franchise(customer) or not frappe.has_permission(FPOS_SALE, "read"):
        return out
    out.update({
        "enabled": True,
        "can_bill": bool(frappe.has_permission(FPOS_SALE, "create") and frappe.has_permission(FPOS_SALE, "submit")),
        "can_close": bool(frappe.has_permission(FPOS_CLOSE, "create") and frappe.has_permission(FPOS_CLOSE, "submit")),
        "can_stock": bool(frappe.has_permission(FPOS_LEDGER, "read")),
        "can_receive": bool(frappe.has_permission(FPOS_RECEIPT, "write") and frappe.has_permission(FPOS_RECEIPT, "submit")),
        # the shop's own items (bread, cold drinks...): its list / MRP, and stock from its own supplier
        "can_own_items": bool(frappe.has_permission(FPOS_OWN_ITEM, "create") and frappe.has_permission(FPOS_OWN_ITEM, "write")),
        "can_own_stock": bool(frappe.has_permission(FPOS_OWN_RECEIPT, "create")
                              and frappe.has_permission(FPOS_OWN_RECEIPT, "submit")),
    })
    return out


@frappe.whitelist()
def get_franchise_pos_home():
    """POS home: today's sales, stock in hand, day-close state, last bills, 7-day sales."""
    customer = _fpos_franchise()
    day = today()
    sales = fpos_stock.day_sales(customer, day)
    out = {
        "franchise": customer,
        "franchise_name": frappe.get_cached_value("Customer", customer, "customer_name"),
        "date": day,
        "today": dict(sales),
        "access": get_franchise_pos_access(),
    }

    if out["access"]["can_stock"]:
        balances = {k: v for k, v in fpos_stock.get_balances(customer).items() if v > 0}
        mrp = fpos_stock.get_mrp(list(balances))
        out["stock"] = {
            "items": len(balances),
            "value": flt(sum(q * mrp.get(c, 0) for c, q in balances.items()), 2),
        }

    last_close = fpos_stock.last_closed_date(customer)
    pending = fpos_stock.pending_close_date(customer)
    out["day_close"] = {
        "last_closed": str(last_close) if last_close else None,
        "today_closed": bool(last_close and last_close >= getdate(day)),
        # an earlier day with bills is not closed yet: billing stays locked until it is
        "pending": bool(pending),
        "pending_date": str(pending) if pending else None,
        "billing_locked": bool(pending),
    }

    # BDF deliveries waiting for the franchise to confirm
    if frappe.has_permission(FPOS_RECEIPT, "read"):
        waiting = frappe.get_list(FPOS_RECEIPT, filters={"franchise": customer, "docstatus": 0},
                                  fields=FPOS_DELIVERY_FIELDS, order_by="invoice_date, creation", limit_page_length=10)
        out["deliveries"] = {"waiting": len(waiting), "items": [_fpos_delivery_row(r) for r in waiting]}

    # get_list = the user's own permissions apply; the franchise filter only narrows further
    out["recent"] = [_fpos_bill_row(r) for r in frappe.get_list(
        FPOS_SALE, filters={"franchise": customer, "docstatus": 1}, fields=FPOS_BILL_FIELDS,
        order_by="posting_date desc, posting_time desc, creation desc", limit_page_length=5)]

    week = dict(frappe.db.sql(
        """select posting_date, sum(if(is_return, -1, 1) * grand_total) from `tabFranchise Sale`
        where franchise = %s and docstatus = 1 and posting_date >= %s group by posting_date""",
        (customer, add_days(day, -6))))
    out["week"] = [{"date": str(add_days(day, -i)), "amount": flt(week.get(getdate(add_days(day, -i))))}
                   for i in range(6, -1, -1)]
    return out


@frappe.whitelist()
def get_franchise_pos_items():
    """Every BDF item the franchise has ever received and all its own items, with MRP and stock in hand.
    Loose items (sold by weight) carry kg_per_unit. Used by billing and by the stock screen.
    An item with stock at two MRPs (old packs, new packs) comes twice, once per MRP: key = "code@mrp",
    rate_note = "Old MRP" / "New MRP". Billing sends the line's rate back."""
    customer = _fpos_franchise(FPOS_LEDGER)
    by_rate = fpos_stock.get_rate_balances(customer)
    balances = {c: flt(sum(d.values()), 3) for c, d in by_rate.items()}
    own = frappe.get_list(FPOS_OWN_ITEM, filters={"franchise": customer}, pluck="name", limit_page_length=0) \
        if frappe.has_permission(FPOS_OWN_ITEM, "read") else []
    codes = set(balances) | set(own)
    settings = fpos_stock.get_settings()
    out = {
        "items": [], "stock_value": 0,
        "allow_negative_stock": cint(settings.allow_negative_stock),
        "max_discount_percent": flt(settings.max_discount_percent),
        "discount_reasons": FPOS_DISCOUNT_REASONS,
        # kept on the tablet, so a bill can be made and printed with no internet
        "franchise": customer, "bill_head": dict(_fpos_bill_head(), shop=_fpos_shop(customer)),
    }
    if not codes:
        return out
    mrp = fpos_stock.get_mrp(list(codes))
    info = fpos_stock.item_info(list(codes))
    loose = fpos_stock.loose_items(customer)
    items = []
    for code, i in info.items():
        if i.own and i.franchise != customer:
            continue
        qty = flt(balances.get(code), 3)
        if i.disabled and qty <= 0:
            continue
        kg = loose.get(code) if not i.own else None
        rates = by_rate.get(code, {})
        have = fpos_stock.rates_in_hand(rates, mrp.get(code))
        # one line per MRP in hand when there are two or more; else one line at the stock's MRP (old packs
        # only = the old MRP), or today's MRP when nothing is in hand
        lines = [(m, flt(rates[m], 3), "New MRP" if m == fpos_stock.rate_key(mrp.get(code)) else "Old MRP")
                 for m in have] if len(have) > 1 else [(fpos_stock.default_rate(rates, mrp.get(code)), qty, None)]
        for rate, q, note in lines:
            items.append({
                "item_code": code, "key": f"{code}@{rate}" if note else code, "rate_note": note,
                "item_name": i.item_name, "uom": i.uom, "image": i.image,
                "item_group": i.item_group, "mrp": rate, "balance": q, "value": flt(max(q, 0) * rate, 2),
                "own": cint(i.own), "barcode": i.get("barcode"), "disabled": cint(i.disabled),
                "decimals": cint(bool(kg) or (i.own and i.uom in fpos_stock.PART_UOMS)),
                # loose sale: price and stock per kg (e.g. 0.9 of a 5 kg pack = 4.5 kg)
                "loose": cint(bool(kg)), "kg_per_unit": flt(kg) if kg else None,
                "rate_per_kg": flt(rate / kg, 2) if kg else None,
                "balance_kg": flt(q * kg, 3) if kg else None,
            })
    # billing order: BDF items first, then the shop's own items; in each, the shop's best sellers first
    # (times sold in the last 30 days), items out of stock after those in stock, then A-Z
    sold = dict(frappe.db.sql(
        """select i.item_code, count(*) from `tabFranchise Sale Item` i
        join `tabFranchise Sale` s on s.name = i.parent
        where s.franchise = %s and s.docstatus = 1 and s.is_return = 0 and s.posting_date >= %s
        group by i.item_code""", (customer, add_days(today(), -30))))
    for x in items:
        x["sold_30d"] = cint(sold.get(x["item_code"]))
    # an item at two MRPs: the old MRP line first (sell the old packs first)
    items.sort(key=lambda x: (x["own"], x["balance"] <= 0, -x["sold_30d"], x["item_name"] or "",
                              x["rate_note"] == "New MRP"))
    out["items"] = items
    out["stock_value"] = flt(sum(x["value"] for x in items), 2)
    return out


@frappe.whitelist()
def get_franchise_item_ledger(item_code, start=0):
    """Stock movements of one item, newest first."""
    customer = _fpos_franchise(FPOS_LEDGER)
    rows = frappe.get_list(
        FPOS_LEDGER, filters={"franchise": customer, "item_code": item_code},
        fields=["posting_date", "posting_time", "entry_type", "qty", "uom", "voucher_type", "voucher_no"],
        order_by="posting_date desc, creation desc", limit_start=cint(start), limit_page_length=FPOS_PAGE + 1)
    return {
        "rows": [{
            "date": str(r.posting_date), "entry_type": r.entry_type, "qty": flt(r.qty), "uom": r.uom,
            "voucher_type": r.voucher_type, "voucher_no": r.voucher_no,
        } for r in rows[:FPOS_PAGE]],
        "has_more": len(rows) > FPOS_PAGE,
        "balance": flt(fpos_stock.get_balances(customer, items=[item_code]).get(item_code)),
    }


@frappe.whitelist()
def get_franchise_own_items():
    """The shop's own items (bought from its own supplier) with MRP and stock, for the "My items" screen."""
    customer = _fpos_franchise(FPOS_OWN_ITEM)
    rows = frappe.get_list(FPOS_OWN_ITEM, filters={"franchise": customer, "merged_into": ["is", "not set"]},
                           fields=["name", "item_name", "uom", "mrp", "barcode", "disabled", "auto_disabled",
                                   "catalog_item", "item_group", "cost_rate"],
                           order_by="disabled asc, item_name asc", limit_page_length=0)
    # the common item list: what the shop can pick instead of typing a name (those it has already are left out)
    have = {r.catalog_item for r in rows if r.catalog_item}
    catalog = [c for c in frappe.get_list(FPOS_CATALOG, filters={"disabled": 0},
                                          fields=["name", "item_name", "item_group", "uom", "mrp", "barcode"],
                                          order_by="item_name asc", limit_page_length=0)
               if c.name not in have] if frappe.has_permission(FPOS_CATALOG, "read") else []
    balances = fpos_stock.get_balances(customer, items=[r.name for r in rows]) if rows else {}
    recent = frappe.get_list(
        FPOS_OWN_RECEIPT, filters={"franchise": customer, "docstatus": 1},
        fields=["name", "posting_date", "supplier_name", "total_qty"], order_by="posting_date desc, creation desc",
        limit_page_length=10) if frappe.has_permission(FPOS_OWN_RECEIPT, "read") else []
    return {
        "items": [{"item_code": r.name, "item_name": r.item_name, "uom": r.uom, "mrp": flt(r.mrp),
                   "barcode": r.barcode, "disabled": cint(r.disabled), "auto_disabled": cint(r.auto_disabled),
                   "catalog_item": r.catalog_item, "item_group": r.item_group,
                   "balance": flt(balances.get(r.name), 3), "cost_rate": flt(r.cost_rate),
                   "decimals": cint(r.uom in fpos_stock.PART_UOMS)} for r in rows],
        "catalog": [{"catalog_item": c.name, "item_name": c.item_name, "item_group": c.item_group, "uom": c.uom,
                     "mrp": flt(c.mrp), "barcode": c.barcode} for c in catalog],
        "uoms": FPOS_OWN_UOMS,
        "profit_30d": _fpos_own_profit(customer),
        "recent_receipts": [{"name": r.name, "date": str(r.posting_date), "supplier_name": r.supplier_name,
                             "total_qty": flt(r.total_qty)} for r in recent],
        "access": get_franchise_pos_access(),
    }


def _fpos_own_profit(customer):
    """Own items, last 30 days: sales after discount - what the shop paid. Sales with no purchase rate stand apart."""
    r = frappe.db.sql(
        """select sum(if(s.is_return, -1, 1) * if(i.cost_rate > 0, ifnull(i.net_amount, i.amount), 0)),
            sum(if(s.is_return, -1, 1) * i.qty * ifnull(i.cost_rate, 0)),
            sum(if(s.is_return, -1, 1) * if(i.cost_rate > 0, 0, ifnull(i.net_amount, i.amount)))
        from `tabFranchise Sale Item` i join `tabFranchise Sale` s on s.name = i.parent
        where s.franchise = %s and s.docstatus = 1 and i.item_doctype = %s and s.posting_date >= %s""",
        (customer, FPOS_OWN_ITEM, add_days(today(), -30)))[0]
    return {"sales": flt(r[0], 2), "cost": flt(r[1], 2), "profit": flt(flt(r[0]) - flt(r[1]), 2),
            "no_cost_sales": flt(r[2], 2)}


@frappe.whitelist(methods=["POST"])
def save_franchise_own_item(data):
    """Add or change one of the shop's own items. data = {item_code (empty = new), catalog_item, item_name, uom, mrp,
    barcode, disabled, force}. catalog_item = picked from the common item list: name, group and unit come from it. The shop sets its MRP itself; BDF checks it at reconciliation.
    The same name (any capitals / symbols / word order) is refused. A look-alike name (KISSAN-BREAD-10 vs
    BREAD-KISSHAN-10) is not saved: {similar: [...]} comes back, and the app asks "use that one, or add anyway"
    (force = 1). Look-alikes that still get in are merged by BDF on the desk."""
    from dairy.franchise_pos.doctype.franchise_item.franchise_item import same_item, similar_items

    customer = _fpos_franchise(FPOS_OWN_ITEM, "create")
    data = _fpos_json(data)
    picked = data.get("catalog_item") or None
    if picked:
        data["item_name"] = frappe.db.get_value(FPOS_CATALOG, picked, "item_name") or data.get("item_name")
    same = same_item(customer, data.get("item_name"), exclude=data.get("item_code"))
    if same:
        frappe.throw(f"{same.item_name} is already in your items. Use that item.", title="Item already there")
    if not picked and not cint(data.get("force")):
        alike = similar_items(customer, data.get("item_name"), exclude=data.get("item_code"))
        if alike:
            return {"saved": False, "similar": [{"item_code": o.name, "item_name": o.item_name, "uom": o.uom,
                                                 "mrp": flt(o.mrp)} for o in alike]}
    values = {
        "item_name": (data.get("item_name") or "").strip(),
        "uom": data.get("uom") if data.get("uom") in FPOS_OWN_UOMS else "Nos",
        "mrp": flt(data.get("mrp")),
        "barcode": (data.get("barcode") or "").strip() or None,
        "disabled": cint(data.get("disabled")),
    }
    if data.get("cost_rate") is not None:  # not sent by an older app: the saved rate stays
        values["cost_rate"] = max(flt(data.get("cost_rate")), 0)
    if picked:
        values["catalog_item"] = picked
    if data.get("item_code"):
        rows = frappe.get_list(FPOS_OWN_ITEM, filters={"name": data["item_code"], "franchise": customer},
                               pluck="name", limit_page_length=1)
        if not rows:
            frappe.throw("Item not found", frappe.DoesNotExistError)
        doc = frappe.get_doc(FPOS_OWN_ITEM, rows[0])
        doc.update(values)
        doc.save()
    else:
        doc = frappe.get_doc(dict(values, doctype=FPOS_OWN_ITEM, franchise=customer)).insert()
    return {"saved": True, "item_code": doc.name, "item_name": doc.item_name, "uom": doc.uom, "mrp": flt(doc.mrp),
            "barcode": doc.barcode, "disabled": cint(doc.disabled)}


@frappe.whitelist(methods=["POST"])
def receive_franchise_own_stock(data):
    """Stock of the shop's own items in from its own supplier. data = {supplier_name, remarks,
    items: [{item_code, qty, cost_rate}]}. cost_rate = paid per unit; empty = the item's last purchase rate."""
    customer = _fpos_franchise(FPOS_OWN_RECEIPT, "create")
    data = _fpos_json(data)
    items = [{"item_code": r.get("item_code"), "qty": flt(r.get("qty")), "cost_rate": max(flt(r.get("cost_rate")), 0)}
             for r in (data.get("items") or []) if r.get("item_code") and flt(r.get("qty")) > 0]
    if not items:
        frappe.throw("Enter the quantity of at least one item.")
    doc = frappe.get_doc({
        "doctype": FPOS_OWN_RECEIPT, "franchise": customer, "source": "Mobile App", "posting_date": today(),
        "supplier_name": (data.get("supplier_name") or "").strip() or None,
        "remarks": (data.get("remarks") or "").strip() or None,
        "items": items,
    })
    doc.insert()
    doc.submit()
    return {"name": doc.name, "total_qty": flt(doc.total_qty)}


def _fpos_shop(franchise):
    """Receipt header for the printer: same as the Franchise Bill print format."""
    fr = frappe.db.get_value("Customer", franchise, ["customer_name", "primary_address", "mobile_no", "gstin",
                                                     "food_license_number"], as_dict=True) or {}
    return {
        "name": fr.get("customer_name") or franchise,
        "address": _fpos_receipt_address(fr.get("primary_address")),
        "phone": fr.get("mobile_no"), "gstin": fr.get("gstin"), "fssai": fr.get("food_license_number"),
    }


def _fpos_bill_head():
    """Footer and logo of the printed bill (Franchise POS Settings): logo url None = the BDF logo in the app."""
    logo = frappe.db.get_value("Franchise POS Settings", None, ["print_logo", "bill_logo"], as_dict=True) or {}
    show = logo.get("print_logo")  # None until the settings are saved once: the default is to print it
    return {"footer": frappe.db.get_single_value("Franchise POS Settings", "bill_footer"),
            "logo": {"print": 1 if show is None else cint(show), "url": logo.get("bill_logo") or None}}


def _fpos_bill(doc):
    out = _fpos_bill_row(doc)
    out["franchise_name"] = doc.franchise_name
    out["shop"] = _fpos_shop(doc.franchise)
    out.update(_fpos_bill_head())
    out["items"] = [{"item_code": d.item_code, "key": f"{d.item_code}@{fpos_stock.rate_key(d.rate)}",
                     "item_name": d.item_name, "uom": d.uom, "qty": flt(d.qty),
                     "rate": flt(d.rate), "amount": flt(d.amount), "own": cint(d.item_doctype == FPOS_OWN_ITEM),
                     "weight_kg": flt(d.weight_kg) or None,
                     "rate_per_kg": flt(flt(d.rate) * flt(d.qty) / flt(d.weight_kg), 2) if flt(d.weight_kg) else None,
                     "discount_amount": flt(d.discount_amount), "net_amount": flt(d.net_amount) or flt(d.amount)}
                    for d in doc.items]
    out["discount"] = {"type": doc.discount_type, "value": flt(doc.discount_value), "reason": doc.discount_reason,
                       "amount": flt(doc.discount_amount)}
    out["pdf_url"] = ("/api/method/frappe.utils.print_format.download_pdf?doctype=" + frappe.utils.quote(FPOS_SALE)
                      + "&name=" + frappe.utils.quote(doc.name) + "&format=" + frappe.utils.quote(FPOS_BILL_FORMAT)
                      + "&no_letterhead=1")
    return out


def _fpos_receipt_address(html):
    """Customer.primary_address as one short line for a 2-inch receipt: no phone / email (printed apart), no country."""
    lines = [" ".join(frappe.utils.strip_html(l).split()) for l in re.split(r"<br\s*/?>|\n", html or "")]
    keep = [l for l in lines if l and l.lower() != "india" and not re.match(r"(phone|mobile|email|fax)\s*:", l, re.I)]
    return ", ".join(keep)


def _fpos_get_bill(name, customer):
    rows = frappe.get_list(FPOS_SALE, filters={"name": name, "franchise": customer, "docstatus": 1},
                           fields=["name"], limit_page_length=1)
    if not rows:
        frappe.throw("Bill not found", frappe.DoesNotExistError)
    return frappe.get_doc(FPOS_SALE, name)


@frappe.whitelist(methods=["POST"])
def create_franchise_sale(data):
    """Make a bill. data = {items: [{item_code, qty, rate} or {item_code, weight_kg, rate} for a loose item],
    buyer_name, buyer_mobile, payment_mode, discount_type (Amount / Percent), discount_value, discount_reason}.
    rate = which MRP when the item is in stock at two (old / new packs). The server only accepts an MRP the shop has
    stock at (or today's MRP), else it puts the oldest stock's MRP; it always checks the discount limit.
    client_id = the app's own id of this bill: sent twice (the reply got lost), it is saved once and the same bill
    comes back. offline = 1: made with no internet and sent later, with sold_at ("YYYY-MM-DD HH:MM:SS"), offline_no
    and offline_total (as printed), shop (it is refused if another shop is logged in now). If its day was closed in the
    meantime, it goes on the first open day. Stock, MRP and day rules apply as to any bill."""
    customer = _fpos_franchise(FPOS_SALE, "create")
    data = _fpos_json(data)
    if data.get("shop") and data["shop"] != customer:
        frappe.throw("This bill was made by another shop. Log in as that shop to send it.")
    client_id = (data.get("client_id") or "").strip()[:60] or None
    if client_id:
        done = frappe.db.get_value(FPOS_SALE, {"client_id": client_id, "franchise": customer, "docstatus": 1})
        if done:
            return _fpos_bill(_fpos_get_bill(done, customer))
    items = [{"item_code": r.get("item_code"), "qty": flt(r.get("qty")), "weight_kg": flt(r.get("weight_kg")),
              "rate": flt(r.get("rate"))}
             for r in (data.get("items") or [])
             if r.get("item_code") and (flt(r.get("qty")) > 0 or flt(r.get("weight_kg")) > 0)]
    if not items:
        frappe.throw("Add at least one item to the bill.")
    doc = frappe.get_doc({
        "doctype": FPOS_SALE, "franchise": customer, "source": "Mobile App",
        "buyer_name": (data.get("buyer_name") or "").strip() or None,
        "buyer_mobile": (data.get("buyer_mobile") or "").strip() or None,
        "payment_mode": data.get("payment_mode") or "Cash",
        "discount_type": "Percent" if data.get("discount_type") == "Percent" else "Amount",
        "discount_value": flt(data.get("discount_value")),
        "discount_reason": data.get("discount_reason") or None,
        "client_id": client_id,
        "items": items,
    })
    if cint(data.get("offline")):
        sold_at = frappe.utils.get_datetime(data.get("sold_at") or now_datetime())
        day = fpos_stock.receipt_stock_date(customer, sold_at)  # its own day; if closed since, the next open one
        if day > getdate(today()):
            frappe.throw("Today is already closed. This bill will be sent tomorrow.")
        doc.update({"offline_bill": 1, "offline_no": (data.get("offline_no") or "")[:40] or None,
                    "offline_total": flt(data.get("offline_total"), 2), "posting_date": day,
                    "posting_time": sold_at.strftime("%H:%M:%S")})
        if day != getdate(sold_at):
            doc.remarks = f"Made offline on {formatdate(sold_at)}, after that day was closed."
    doc.insert()
    doc.submit()
    return _fpos_bill(doc)


@frappe.whitelist()
def get_franchise_sales(date=None, start=0, search=None):
    """Bills of the franchise, newest first. date = one day (YYYY-MM-DD); empty = all."""
    customer = _fpos_franchise()
    filters = {"franchise": customer, "docstatus": 1}
    if date:
        filters["posting_date"] = getdate(date)
    or_filters = None
    if search:
        like = f"%{search.strip()}%"
        or_filters = {"name": ["like", like], "buyer_name": ["like", like], "buyer_mobile": ["like", like]}
    rows = frappe.get_list(
        FPOS_SALE, filters=filters, or_filters=or_filters, fields=FPOS_BILL_FIELDS,
        order_by="posting_date desc, posting_time desc, creation desc",
        limit_start=cint(start), limit_page_length=FPOS_PAGE + 1)
    out = {"bills": [_fpos_bill_row(r) for r in rows[:FPOS_PAGE]], "has_more": len(rows) > FPOS_PAGE}
    if date:
        out["summary"] = dict(fpos_stock.day_sales(customer, getdate(date)))
    return out


@frappe.whitelist()
def get_franchise_sale(name):
    """One bill with its items, what has already been returned, and whether it can still be returned."""
    customer = _fpos_franchise()
    doc = _fpos_get_bill(name, customer)
    out = _fpos_bill(doc)
    returned = {}
    if not doc.is_return:
        for code, rate, qty in frappe.db.sql(
            """select i.item_code, i.rate, sum(i.qty) from `tabFranchise Sale Item` i
            join `tabFranchise Sale` s on s.name = i.parent
            where s.return_against = %s and s.docstatus = 1 and s.is_return = 1 group by i.item_code, i.rate""",
                doc.name):
            k = f"{code}@{fpos_stock.rate_key(rate)}"
            returned[k] = returned.get(k, 0) + flt(qty)
    for i in out["items"]:
        i["returned_qty"] = flt(returned.get(i["key"]))
        i["returnable_qty"] = 0 if doc.is_return else flt(i["qty"] - i["returned_qty"], 3)
    last_close = fpos_stock.last_closed_date(customer)
    out["can_return"] = bool(
        not doc.is_return
        and any(i["returnable_qty"] > 0 for i in out["items"])
        and not (last_close and last_close >= getdate(today()))
        and not fpos_stock.pending_close_date(customer)
        and frappe.has_permission(FPOS_SALE, "create") and frappe.has_permission(FPOS_SALE, "submit")
    )
    return out


@frappe.whitelist(methods=["POST"])
def return_franchise_sale(name, items=None):
    """Take a bill back. items = [{item_code, qty, rate}] for a part return (rate: which line, when the item is on
    the bill at two MRPs); empty = everything that is left.
    The stock comes back to the franchise and the day's sales go down."""
    customer = _fpos_franchise(FPOS_SALE, "create")
    bill = get_franchise_sale(name)
    if bill["is_return"]:
        frappe.throw("This is already a return.")
    asked = _fpos_json(items) if items else None
    if asked:
        rows = [{"item_code": r.get("item_code"), "qty": flt(r.get("qty")), "rate": flt(r.get("rate"))}
                for r in asked if flt(r.get("qty")) > 0]
    else:
        rows = [{"item_code": i["item_code"], "qty": i["returnable_qty"], "rate": i["rate"]}
                for i in bill["items"] if i["returnable_qty"] > 0]
    if not rows:
        frappe.throw("Nothing is left to return on this bill.")
    doc = frappe.get_doc({
        "doctype": FPOS_SALE, "franchise": customer, "source": "Mobile App", "is_return": 1, "return_against": name,
        "buyer_name": bill["buyer_name"], "buyer_mobile": bill["buyer_mobile"], "payment_mode": bill["payment_mode"],
        "items": rows,
    })
    doc.insert()
    doc.submit()
    return _fpos_bill(doc)


@frappe.whitelist()
def get_franchise_day_close(date=None):
    """The day-close sheet for one day: stock per item and the day's sales. If the day is already closed,
    the saved figures come back with closed = true. No date = the oldest day still waiting, else today."""
    customer = _fpos_franchise(FPOS_CLOSE)
    pending = fpos_stock.pending_close_date(customer)
    day = getdate(date or pending or today())
    last_close = fpos_stock.last_closed_date(customer)
    out = {"date": str(day), "last_closed": str(last_close) if last_close else None, "closed": False,
           "pending_date": str(pending) if pending else None,
           "can_close": bool(frappe.has_permission(FPOS_CLOSE, "create") and frappe.has_permission(FPOS_CLOSE, "submit"))}
    if pending and day > pending:
        out["can_close"] = False
        out["blocked_reason"] = f"Close {formatdate(pending)} first. Days are closed in order."
    waiting = fpos_stock.pending_receipts(customer, day)
    out["pending_deliveries"] = [_fpos_delivery_row(r) for r in waiting]
    if waiting and not out.get("blocked_reason"):
        out["can_close"] = False
        out["blocked_reason"] = "Confirm the BDF delivery first. Its stock must be counted before the day closes."

    done = frappe.get_list(FPOS_CLOSE, filters={"franchise": customer, "posting_date": day, "docstatus": 1},
                           fields=["name"], limit_page_length=1)
    if done:
        doc = frappe.get_doc(FPOS_CLOSE, done[0].name)
        rows, sales, cash = doc.items, doc, doc
        out.update({"closed": True, "name": doc.name, "remarks": doc.remarks, "auto_closed": cint(doc.auto_closed),
                    "missed_bill": doc.missed_bill, "missed_amount": flt(doc.missed_amount),
                    "missed_payment_mode": doc.missed_payment_mode or "Cash"})
    else:
        rows = fpos_stock.day_figures(customer, day)
        sales = fpos_stock.day_sales(customer, day)
        cash = frappe.new_doc(FPOS_CLOSE)
        cash.update({"franchise": customer, "posting_date": day, "cash_sales": sales.cash_sales})
        cash.set_cash()
        if last_close and day <= last_close:
            out["can_close"] = False
            out["blocked_reason"] = "A later day is already closed."

    loose = fpos_stock.loose_items(customer)
    # one row per item and MRP: old packs and new packs are counted apart (rate_note on both rows).
    # rate = the row's MRP: the app works out the value of "sold without bill" (billed at it when the day closes)
    lines = {}
    for r in rows:
        lines[r.item_code] = lines.get(r.item_code, 0) + 1
    mrp = {} if done else fpos_stock.get_mrp([r.item_code for r in rows if not flt(r.get("mrp"))], day, quiet=True)
    newest = {}
    for r in rows:
        if lines[r.item_code] > 1:
            newest[r.item_code] = max(newest.get(r.item_code, 0), flt(r.get("mrp")))
    out["items"] = [{
        "item_code": r.item_code, "key": f"{r.item_code}@{fpos_stock.rate_key(r.get('mrp'))}",
        "mrp": flt(r.get("mrp")),
        "rate_note": (("New MRP" if flt(r.get("mrp")) == newest[r.item_code] else "Old MRP")
                      if lines[r.item_code] > 1 else None),
        "item_name": r.item_name, "uom": r.uom,
        "own": cint(r.get("item_doctype") == FPOS_OWN_ITEM), "kg_per_unit": loose.get(r.item_code),
        "opening_qty": flt(r.opening_qty), "received_qty": flt(r.received_qty), "sold_qty": flt(r.sold_qty),
        "returned_qty": flt(r.returned_qty), "expected_qty": flt(r.expected_qty),
        "wastage_qty": flt(r.get("wastage_qty")), "missed_qty": flt(r.get("missed_qty")),
        "rate": flt(r.get("mrp")) or flt(mrp.get(r.item_code)),
        "actual_qty": flt(r.get("actual_qty")) if done else flt(r.expected_qty),
        "difference_qty": flt(r.get("difference_qty")),
    } for r in rows]
    out["sales"] = {k: flt(sales.get(k)) for k in ("bill_count", "total_sales", "return_amount", "net_sales",
                                                   "cash_sales", "upi_sales", "card_sales", "credit_sales",
                                                   "discount_amount", "bdf_sales", "own_sales")}
    out["cash"] = {k: flt(cash.get(k)) for k in ("opening_cash", "cash_sales", "expected_cash", "counted_cash",
                                                 "cash_difference", "cash_handed_over", "cash_in_drawer")}
    out["cash"]["cash_remarks"] = cash.get("cash_remarks") if done else None
    return out


@frappe.whitelist(methods=["POST"])
def submit_franchise_day_close(data):
    """Close the day. data = {posting_date, remarks, counted_cash, cash_handed_over, cash_remarks,
    missed_payment_mode (Cash / UPI), items: [{item_code, mrp, wastage_qty, missed_qty, actual_qty}]}.
    mrp = which row, when the item is counted at two MRPs (old / new packs).
    missed_qty = sold without bill: one bill is made for it at MRP. Opening / received / sold / expected cash are always worked
    out by the server."""
    customer = _fpos_franchise(FPOS_CLOSE, "create")
    data = _fpos_json(data)
    if data.get("counted_cash") in (None, ""):
        frappe.throw("Count the cash in the drawer and enter it (0 if there is none).")
    doc = frappe.get_doc({
        "doctype": FPOS_CLOSE, "franchise": customer, "source": "Mobile App",
        "posting_date": getdate(data.get("posting_date") or today()),
        "remarks": (data.get("remarks") or "").strip() or None,
        "counted_cash": flt(data.get("counted_cash")),
        "cash_handed_over": flt(data.get("cash_handed_over")),
        "cash_remarks": (data.get("cash_remarks") or "").strip() or None,
        "missed_payment_mode": "UPI" if data.get("missed_payment_mode") == "UPI" else "Cash",
        "items": [{"item_code": r.get("item_code"), "mrp": flt(r.get("mrp")), "wastage_qty": flt(r.get("wastage_qty")),
                   "missed_qty": flt(r.get("missed_qty")), "actual_qty": flt(r.get("actual_qty"))} for r in (data.get("items") or []) if r.get("item_code")],
    })
    doc.insert()
    doc.submit()
    return get_franchise_day_close(str(doc.posting_date))


FPOS_DELIVERY_FIELDS = ["name", "sales_invoice", "invoice_date", "posting_date", "status", "total_invoiced_qty",
                        "total_received_qty", "total_short_qty", "total_damaged_qty", "loss_amount", "auto_received"]


def _fpos_delivery_row(r):
    return {
        "name": r.name, "sales_invoice": r.sales_invoice, "invoice_date": str(r.invoice_date or ""),
        "posting_date": str(r.get("posting_date") or ""), "status": r.get("status") or "Pending",
        "total_invoiced_qty": flt(r.total_invoiced_qty), "total_received_qty": flt(r.get("total_received_qty")),
        "total_short_qty": flt(r.get("total_short_qty")), "total_damaged_qty": flt(r.get("total_damaged_qty")),
        "loss_amount": flt(r.get("loss_amount")), "auto_received": cint(r.get("auto_received")),
    }


def _fpos_get_delivery(name, customer):
    rows = frappe.get_list(FPOS_RECEIPT, filters={"name": name, "franchise": customer, "docstatus": ["<", 2]},
                           fields=["name"], limit_page_length=1)
    if not rows:
        frappe.throw("Delivery not found", frappe.DoesNotExistError)
    return frappe.get_doc(FPOS_RECEIPT, name)


def _fpos_delivery(doc):
    out = _fpos_delivery_row(doc)
    out.update({
        "docstatus": doc.docstatus, "remarks": doc.remarks,
        "can_confirm": bool(doc.docstatus == 0 and frappe.has_permission(FPOS_RECEIPT, "write", doc=doc)
                            and frappe.has_permission(FPOS_RECEIPT, "submit", doc=doc)),
        "items": [{
            "item_code": d.item_code, "item_name": d.item_name, "uom": d.uom,
            "image": frappe.get_cached_value("Item", d.item_code, "image"),
            "invoiced_qty": flt(d.invoiced_qty), "short_qty": flt(d.short_qty), "damaged_qty": flt(d.damaged_qty),
            "received_qty": flt(d.received_qty), "reason": d.reason, "loss_amount": flt(d.loss_amount),
            "billed_qty": flt(d.billed_qty) or flt(d.invoiced_qty), "returned_qty": flt(d.returned_qty),
            "credited_qty": flt(d.credited_qty),
        } for d in doc.items],
        "credits": [{"credit_note": c.credit_note, "posting_date": str(c.posting_date or ""), "item_code": c.item_code,
                     "item_name": c.item_name, "qty": flt(c.qty), "covered_qty": flt(c.covered_qty),
                     "stock_qty": flt(c.stock_qty)} for c in doc.credits],
        "open_loss_amount": flt(doc.open_loss_amount),
        "credit_note": doc.credit_note,
        "credit_note_state": (frappe.db.get_value("Sales Invoice", doc.credit_note, "workflow_state")
                              if doc.credit_note else None),
        "reasons": [o for o in (frappe.get_meta("Franchise Stock Receipt Item").get_field("reason").options or "").split("\n") if o],
    })
    return out


@frappe.whitelist()
def get_franchise_deliveries(start=0, waiting=0):
    """BDF deliveries of the franchise, waiting ones first. waiting=1: only those still to confirm."""
    customer = _fpos_franchise(FPOS_RECEIPT)
    filters = {"franchise": customer, "docstatus": 0 if cint(waiting) else ["<", 2]}
    rows = frappe.get_list(FPOS_RECEIPT, filters=filters, fields=FPOS_DELIVERY_FIELDS + ["docstatus"],
                           order_by="docstatus asc, invoice_date desc, creation desc",
                           limit_start=cint(start), limit_page_length=FPOS_PAGE + 1)
    return {"deliveries": [_fpos_delivery_row(r) for r in rows[:FPOS_PAGE]], "has_more": len(rows) > FPOS_PAGE}


@frappe.whitelist()
def get_franchise_delivery(name):
    customer = _fpos_franchise(FPOS_RECEIPT)
    return _fpos_delivery(_fpos_get_delivery(name, customer))


@frappe.whitelist(methods=["POST"])
def confirm_franchise_delivery(name, items=None, remarks=None):
    """Confirm a BDF delivery. items = [{item_code, short_qty, damaged_qty, reason}] only for what did not arrive
    or cannot be sold; everything else is taken as received in full."""
    customer = _fpos_franchise(FPOS_RECEIPT, "write")
    doc = _fpos_get_delivery(name, customer)
    if doc.docstatus != 0:
        frappe.throw("This delivery is already confirmed.")
    given = {r.get("item_code"): r for r in (_fpos_json(items) or []) if r.get("item_code")}
    for d in doc.items:
        r = given.get(d.item_code) or {}
        d.short_qty = flt(r.get("short_qty"))
        d.damaged_qty = flt(r.get("damaged_qty"))
        d.reason = (r.get("reason") or None) if (d.short_qty or d.damaged_qty) else None
    doc.remarks = (remarks or "").strip() or None
    doc.source = "Mobile App"
    doc.save()
    doc.submit()
    return _fpos_delivery(doc)


@frappe.whitelist()
def get_franchise_reorder(shift="Morning"):
    """Tomorrow's order suggestion: average daily sales + safety margin - stock in hand - already ordered,
    rounded up to whole crates / boxes. The franchise changes what it likes and places it."""
    customer = _fpos_franchise(FPOS_LEDGER)
    from dairy.franchise_pos import reorder

    allowed = order_shifts(customer)
    out = reorder.suggest(customer, shift=shift if shift in allowed else allowed[0])
    out["shifts"] = allowed
    return out


@frappe.whitelist(methods=["POST"])
def place_franchise_reorder(items, shift="Morning"):
    """Places the order through the normal app order (place_order), so the customer's price list,
    minimum-order and mandatory-item rules all apply. items = [{item_code, qty}] in the suggested units."""
    customer = _fpos_franchise(FPOS_LEDGER)
    from dairy.franchise_pos import reorder

    allowed = order_shifts(customer)
    if shift not in allowed:
        frappe.throw(f"Your orders can only be placed for the {allowed[0]} shift.")
    plan = {r["item_code"]: r for r in reorder.suggest(customer, shift=shift)["items"]}
    orderable = reorder._orderable_items(customer)
    cart = []
    for row in _fpos_json(items) or []:
        code, qty = row.get("item_code"), flt(row.get("qty"))
        if not code or qty <= 0 or code not in orderable:
            continue
        # place_order always adds an item's fixed (mandatory) quantity on top: send only the rest
        qty -= flt((plan.get(code) or {}).get("fixed_qty"))
        if qty > 0:
            cart.append({"item_code": code, "uom": orderable[code]["uom"], "qty": qty})
    if not cart:
        frappe.throw("Add at least one item to the order (fixed items are added on their own).")
    res = place_order(json.dumps(cart), req_date=reorder.suggest(customer, shift=shift)["target_date"], req_shift=shift)
    if (res or {}).get("status") != "success":
        frappe.throw((res or {}).get("message") or "The order could not be placed.")
    return res
