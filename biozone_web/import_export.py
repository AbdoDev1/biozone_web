"""Bulk item Import/Export for the staff panel (Arabic UI).

Same conventions as the existing staff_* functions in api.py:
- @frappe.whitelist (+ methods=["POST"] for writes), require_staff_access()
  as the first statement, {ok: True/False, ...} response shape.
- Writes only via frappe.new_doc/insert/save/set_value — never bulk_insert,
  never direct SQL writes, never Frappe's internal Data Import/Export
  whitelisted methods.
- System fields (owner/creation/modified/modified_by/docstatus/permissions)
  are never accepted as input and never written directly.
- Large files run as Background Jobs on the "long" queue; progress and the
  final result live on the Biozone Item Import run record, so they survive
  a closed browser.

Locked product decisions implemented here (section 12.6 of the plan):
1. Quantity cells are ADDED deltas posted via submitted Material Receipt to
   the single resolved default warehouse. Optional Reset mode sets the
   listed items' balance to the sheet quantity via Stock Reconciliation
   (blank = leave unchanged, 0 = zero the item's balance).
2. Public price overwrites Item Price / Standard Selling (site currency).
3. One simple Pricing Rule per (Item, Customer Group); no priority/min_qty.
4. item_code alone is a valid key; barcode+code must agree or the row fails.
5. Blank cell in ANY column = leave unchanged (no clearing via blanks).
6. Discount columns keyed by Customer Group docname; unknown/inactive/
   renamed/duplicate headers are detected and reported, never guessed.
7. Export gated by require_staff_access() only.
"""

import csv
import hashlib
import io

import frappe
from frappe import _

# ---------------------------------------------------------------------------
# Constants (implementation parameters, not product decisions)
# ---------------------------------------------------------------------------

IMPORT_QUEUE = "long"
IMPORT_TIMEOUT = 3600
IMPORT_BATCH_SIZE = 50
IMPORT_LOCK_TTL = 3600
IMPORT_LOCK_KEY = "biozone_item_import_lock"
MAX_UPLOAD_BYTES = 5 * 1024 * 1024
MAX_ROWS = 2000
PREVIEW_ROWS = 25
PUBLIC_PRICE_LIST = "Standard Selling"
QTY_MODE_ADD = "Add"
QTY_MODE_RESET = "Reset"


def normalize_qty_mode(value):
	"""Normalize the import quantity mode; unknown/blank defaults to Add."""
	mode = str(value or "").strip().lower()
	return QTY_MODE_RESET if mode in ("reset", "replace") else QTY_MODE_ADD

# Internal column keys -> Arabic headers (template order).
# Phase-2 columns: large unit BEFORE small unit, then the count.
BASE_COLUMNS = [
	("name", "الاسم"),
	("barcode", "الباركود"),
	("item_code", "الكود"),
	("price", "سعر الجمهور"),
	("qty", "الكمية"),
	("large_uom", "الوحدة الكبرى"),
	("uom", "الوحدة"),
	("factor", "عدد الوحدات في الكبرى"),
	("item_group", "القسم"),
	("brand", "البراند"),
]
BASE_KEY_BY_HEADER = {label: key for key, label in BASE_COLUMNS}
DISCOUNT_PREFIX = "خصم:"

QTY_HELP_COPY = (
	"الكمية = كمية مضافة جديدة إلى المخزن الافتراضي، وليست الرصيد الكلي الحالي."
)


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def _discount_header(group_name):
	"""Header text for a per-Customer-Group discount column (decision 6)."""
	return f"{DISCOUNT_PREFIX} {group_name}"


def _parse_discount_header(header):
	"""Return the Customer Group docname encoded in a discount header, or
	None when the header is not a discount column."""
	text = (header or "").strip()
	if text.startswith(DISCOUNT_PREFIX):
		return text[len(DISCOUNT_PREFIX):].strip() or None
	return None


# Header cells are matched against the canonical Arabic constants above, but
# real spreadsheets arrive with cosmetic differences that are NOT different
# headers: a BOM leaking into the first cell, zero-width spaces from a
# copy-paste, NBSP / other nonstandard Unicode whitespace, repeated interior
# spaces, a space before the discount colon, and the common colon look-alikes.
# Normalization here is for MATCHING ONLY — the raw cell text is still what
# gets echoed back to the user in diagnostics (unknown/duplicate reports) and
# in the _meta snapshot.
_HEADER_BOM = "\ufeff"
_HEADER_ZERO_WIDTH_SPACE = "\u200b"
_HEADER_COLON_VARIANTS = ("\uff1a", "\u2236")  # U+FF1A fullwidth, U+2236 ratio


def _normalize_header_for_match(header):
	"""Return the comparison form of one raw header cell (never displayed).

	Pure string work: no DB access, no translation, no aliases. The canonical
	Arabic constants (BASE_COLUMNS / DISCOUNT_PREFIX) stay the only source of
	truth, and a header that already matches them exactly is returned unchanged
	(no regression).
	"""
	text = (header or "").replace(_HEADER_BOM, "").replace(_HEADER_ZERO_WIDTH_SPACE, "")
	for colon in _HEADER_COLON_VARIANTS:
		text = text.replace(colon, ":")
	# str.split() splits on every Unicode whitespace character — NBSP
	# (U+00A0) and the other nonstandard spaces included — so this one pass
	# turns nonstandard whitespace into regular spaces AND collapses repeated
	# / outer whitespace into single spacing.
	text = " ".join(text.split())
	if ":" in text:
		# Only the whitespace *before* the colon is dropped ("خصم : فئة" ->
		# "خصم: فئة"); the canonical "خصم: فئة" form (single space after the
		# colon) is therefore returned unchanged.
		text = ":".join(part.rstrip() for part in text.split(":"))
	return text


def _echo_raw_header_text(messages, raw_headers, match_headers):
	"""Re-echo the raw header cells inside map_headers diagnostics.

	Normalization is a matching-only concern: a diagnostic must show the cell
	text the user actually typed, not the comparison form. map_headers returns
	unknown headers as bare text and duplicate-header messages with the header
	embedded, so both shapes are restored. When two different raw spellings
	collapse to the same comparison form, the first spelling is used.
	"""
	raw_by_match = {}
	for raw, match in zip(raw_headers, match_headers, strict=True):
		if match and match not in raw_by_match:
			raw_by_match[match] = raw
	out = []
	for message in messages:
		if message in raw_by_match:
			out.append(raw_by_match[message])
			continue
		restored = message
		for match, raw in raw_by_match.items():
			if match != raw and match in restored:
				restored = restored.replace(match, raw)
		out.append(restored)
	return out


def _active_customer_groups():
	"""Live active leaf Customer Groups, ordered by name."""
	return frappe.get_all(
		"Customer Group",
		filters={"is_group": 0, "disabled": 0},
		fields=["name"],
		order_by="name asc",
	)


def _resolve_warehouse():
	"""Single fixed default warehouse (locked decision 1 + task A).

	Raises a clear setup error instead of guessing when none resolves.
	"""
	from biozone_web.utils import get_default_warehouse

	return get_default_warehouse()


def _item_group_item_rules_conflict():
	"""Read-only conflict check (task B): active Item-Group-level rules.

	Warning-only by design — never changes the simple per-pair rule design.
	Returns a list of {name, customer_group, item_group, discount_percentage}.
	"""
	rows = frappe.get_all(
		"Pricing Rule",
		filters={"disable": 0, "apply_on": "Item Group"},
		fields=["name", "customer_group", "discount_percentage"],
	)
	out = []
	for r in rows:
		groups = frappe.get_all(
			"Pricing Rule Item Group",
			filters={"parent": r.name},
			fields=["item_group"],
		)
		for g in groups:
			out.append(
				{
					"name": r.name,
					"customer_group": r.customer_group,
					"item_group": g.item_group,
					"discount_percentage": r.discount_percentage,
				}
			)
	return out


def _conflict_warning_text(conflicts):
	if not conflicts:
		return ""
	names = ", ".join(
		f"{c['name']} ({c['customer_group'] or '—'} / {c['item_group']} "
		f"{c['discount_percentage']}%)" for c in conflicts[:10]
	)
	more = f" +{len(conflicts) - 10} أخرى" if len(conflicts) > 10 else ""
	return (
		"تنبيه: توجد قواعد خصم على مستوى مجموعة الأصناف قد تتداخل مع "
		f"خصومات الأصناف المستوردة: {names}{more}. تصميم الاستيراد ينشئ "
		"قواعد بسيطة لكل (صنف، فئة) فقط، دون تغيير هذه القواعد."
	)


def _zero_valuation_warnings(staged, warehouse):
	"""Read-only preview disclosure: positive-qty rows with no usable valuation.

	Mirrors the write path exactly (_import_apply_qty): a receipt is valued from
	Bin.valuation_rate for the run's single resolved warehouse — the same single
	source staff_log_stock_movement pre-checks before its own submit — never
	from Item.valuation_rate, Item Price, or a get_valuation_rate fallback
	chain.

	These rows are ACCEPTED at temporary zero valuation (cost zero) under the
	approved interim policy — this message discloses that, it no longer predicts
	a rejection. A broader check would disclose rows that need no disclosure,
	which is worse than no message.

	Applies to rows that satisfy BOTH conditions:
	(a) a positive quantity cell — a blank cell means "leave unchanged" and
	    posts no stock movement, so it is never checked;
	(b) no existing validation errors — the error is already the signal, and a
	    warning layered on top of it is noise.

	Returns one single-line Arabic string per triggering row (never one
	aggregated message). Read-only: one batched query for all rows, no writes.
	"""
	if not warehouse:
		return []
	targets = []
	for row in staged:
		if row.get("errors") or not row.get("item_code"):
			continue
		qty_raw = (row.get("values", {}).get("qty") or "").strip()
		if not qty_raw:
			continue
		ok, qty = _strict_num(qty_raw)
		if not ok or qty <= 0:
			continue
		targets.append(row)
	if not targets:
		return []
	# One batched query for every row (same pattern as staff_export_items uses
	# for Bin) — never one query per row.
	valued = {
		r.item_code
		for r in frappe.get_all(
			"Bin",
			filters={
				"item_code": ["in", sorted({row["item_code"] for row in targets})],
				"warehouse": warehouse,
				"valuation_rate": [">", 0],
			},
			fields=["item_code"],
			limit_page_length=0,
		)
	}
	out = []
	for row in targets:
		if row["item_code"] in valued:
			continue
		# Single line by construction (concatenated literals, no "\n"): the
		# warnings list is joined with "\n" into a Long Text field and split
		# back on "\n" for display.
		out.append(
			"الصف {0} — الصنف {1}: لا يوجد له تقييم أو رصيد مخزون سابق في المخزن "
			"الحالي — سيُقبل بتقييم صفري مؤقتًا (تكلفة صفر) لحين تسويته لاحقًا.".format(row["n"], row["item_code"])
		)
	return out


# ---------------------------------------------------------------------------
# File parsing (pure: bytes in, rows out — no DB)
# ---------------------------------------------------------------------------


def _read_xlsx_rows(content):
	"""Return (headers, data_rows, meta). data_rows are lists of raw cells."""
	import openpyxl

	wb = openpyxl.load_workbook(io.BytesIO(content), read_only=True, data_only=True)
	ws = wb["الأصناف"] if "الأصناف" in wb.sheetnames else wb.active
	rows = list(ws.iter_rows(values_only=True))
	if not rows:
		return [], [], {}
	headers = [(str(c).strip() if c is not None else "") for c in rows[0]]
	data = []
	for r in rows[1:]:
		cells = [(str(c).strip() if c is not None else "") for c in r]
		if any(cells):
			data.append(cells)
	meta = {}
	if "_meta" in wb.sheetnames:
		for r in list(wb["_meta"].iter_rows(values_only=True))[1:]:
			if r and r[0]:
				meta[str(r[0]).strip()] = str(r[1]).strip() if len(r) > 1 and r[1] is not None else ""
	return headers, data, meta


def _read_csv_rows(content):
	"""Return (headers, data_rows, {}). Tries UTF-8-SIG then Windows-1256."""
	last_error = None
	for encoding in ("utf-8-sig", "cp1256", "windows-1252"):
		try:
			text = content.decode(encoding)
			break
		except (UnicodeDecodeError, LookupError) as e:
			last_error = e
			continue
	else:
		raise ValueError(f"تعذر قراءة ترميز الملف: {last_error}")
	reader = csv.reader(io.StringIO(text))
	rows = [[(c or "").strip() for c in r] for r in reader]
	rows = [r for r in rows if any(r)]
	if not rows:
		return [], [], {}
	return rows[0], rows[1:], {}


def parse_upload_bytes(content, filename):
	"""Parse uploaded bytes. Returns dict with headers/rows/meta or raises
	ValueError with an Arabic message. No DB access."""
	# The HTTP upload hands over raw `bytes`, but the background re-read uses
	# `File.get_content()`, which decodes any non-OLE payload to `str`. Both
	# readers below want bytes, so normalise here once (CSV + XLSX).
	if isinstance(content, str):
		content = content.encode("utf-8")
	name = (filename or "").lower()
	if name.endswith(".xlsx"):
		headers, data, meta = _read_xlsx_rows(content)
	elif name.endswith(".csv"):
		headers, data, meta = _read_csv_rows(content)
	else:
		raise ValueError("صيغة الملف غير مدعومة — المسموح: xlsx أو csv فقط")
	return {"headers": headers, "rows": data, "meta": meta}


def map_headers(headers):
	"""Map header texts to internal keys.

	Returns (key_by_index, missing_base, unknown_headers, duplicate_errors,
	discount_groups_in_file). Never guesses a group from label text: the
	group part after 'خصم:' must equal a group docname check done later
	against live data (decision 6).
	"""
	key_by_index = {}
	seen = {}
	duplicate_errors = []
	unknown_headers = []
	discount_groups_in_file = []
	for i, h in enumerate(headers):
		if not h:
			continue
		if h in BASE_KEY_BY_HEADER:
			key = BASE_KEY_BY_HEADER[h]
		else:
			group = _parse_discount_header(h)
			if group is not None:
				if not group:
					duplicate_errors.append(f"عمود خصم بلا اسم فئة (العمود {i + 1})")
					continue
				key = ("discount", group)
				discount_groups_in_file.append(group)
			else:
				unknown_headers.append(h)
				continue
		if key in seen:
			duplicate_errors.append(f"رأس مكرر: {h}")
			continue
		seen[key] = True
		key_by_index[i] = key
	present = set(key_by_index.values())
	missing = [label for key, label in BASE_COLUMNS if key not in present]
	return key_by_index, missing, unknown_headers, duplicate_errors, discount_groups_in_file


# ---------------------------------------------------------------------------
# Row key resolution + validation (reads only)
# ---------------------------------------------------------------------------


def _strict_num(raw):
	"""Strict numeric parse: returns (ok_bool, float_value).

	frappe.utils.flt() silently coerces garbage ('abc' -> 0.0), so range
	checks alone can never catch invalid numbers. Every numeric import
	cell goes through here instead.
	"""
	text = (str(raw) if raw is not None else "").strip().replace(",", "")
	if not text:
		return False, 0.0
	try:
		return True, float(text)
	except (ValueError, TypeError):
		return False, 0.0


def _resolve_item_key(barcode, code):
	"""Resolve barcode/code cells to an Item, mirroring B6a + decision 4.

	Returns (item_code_or_None, error_or_None). Never writes.
	"""
	barcode = (barcode or "").strip()
	code = (code or "").strip()
	by_barcode = None
	by_code = None
	if barcode:
		parent = frappe.db.get_value("Item Barcode", {"barcode": barcode}, "parent")
		if parent:
			by_barcode = parent
		elif frappe.db.exists("Item", barcode):
			by_barcode = barcode
	if code and frappe.db.exists("Item", code):
		by_code = code
	if by_barcode and by_code and by_barcode != by_code:
		return None, _(
			"تعارض الباركود والكود: الباركود يخص {0} والكود يخص {1}"
		).format(by_barcode, by_code)
	return (by_barcode or by_code), None


def _brand_lookup_map():
	"""خريطة {الاسم الصغير: الاسم المعياري} لكل البراندات — استعلام واحد بدل N+1."""
	names = frappe.get_all("Brand", pluck="name") or []
	return {str(n).strip().lower(): n for n in names if n and str(n).strip()}


def _resolve_brand_name(raw, brand_map=None):
	"""Return canonical Brand name for `raw`, or raise ValidationError."""
	brand = (raw or "").strip()
	if not brand:
		return ""
	lookup = brand_map if brand_map is not None else _brand_lookup_map()
	canonical = lookup.get(brand.lower())
	if not canonical:
		raise frappe.ValidationError(_("البراند غير موجود: {0}").format(brand))
	return canonical


def validate_rows(raw_rows, key_by_index, active_groups):
	"""Full read-only validation of every row.

	Returns (staged, counts, file_errors). staged items carry action
	create|update, resolved item_code, normalized values, and errors[].
	Blank in ANY column = leave unchanged (decision 5).
	"""
	active_set = {g.name for g in active_groups}
	brand_map = _brand_lookup_map()
	staged = []
	for idx, cells in enumerate(raw_rows):
		n = idx + 2  # header is row 1
		values = {}
		for i, key in key_by_index.items():
			v = cells[i] if i < len(cells) else ""
			if isinstance(key, tuple):
				values.setdefault("discounts", {})[key[1]] = v
			else:
				values[key] = v
		row = {
			"n": n,
			"values": values,
			"action": None,
			"item_code": None,
			"errors": [],
		}
		barcode = values.get("barcode", "")
		code = values.get("item_code", "")
		target, key_error = _resolve_item_key(barcode, code)
		if key_error:
			row["errors"].append(key_error)
			staged.append(row)
			continue
		if target:
			row["action"] = "update"
			row["item_code"] = target
		else:
			# Create path: needs name + group; code = code or barcode.
			new_code = code or barcode
			if not new_code:
				row["errors"].append(_("الصف يحتاج باركود أو كودًا لتحديد الصنف"))
				staged.append(row)
				continue
			if frappe.db.exists("Item", new_code):
				# Re-resolved between upload and now — treat as update.
				row["action"] = "update"
				row["item_code"] = new_code
			else:
				if not (values.get("name") or "").strip():
					row["errors"].append(_("الاسم مطلوب للصنف الجديد"))
				if not (values.get("item_group") or "").strip():
					row["errors"].append(_("القسم مطلوب للصنف الجديد"))
				row["action"] = "create"
				row["item_code"] = new_code
		# Field-level checks (present cells only; blanks are always OK).
		group = (values.get("item_group") or "").strip()
		if group:
			if not frappe.db.exists("Item Group", {"name": group, "is_group": 0}):
				row["errors"].append(_("القسم غير موجود أو ليس قسمًا فرعيًا: {0}").format(group))
		brand = (values.get("brand") or "").strip()
		if brand:
			canonical_brand = brand_map.get(brand.lower())
			if not canonical_brand:
				row["errors"].append(_("البراند غير موجود: {0}").format(brand))
			else:
				values["brand"] = canonical_brand
		uom = (values.get("uom") or "").strip()
		if uom and not frappe.db.exists("UOM", uom):
			row["errors"].append(_("الوحدة غير معرّفة: {0}").format(uom))
		# Phase-2 unit columns: large unit + count per large.
		large = (values.get("large_uom") or "").strip()
		factor_raw = (values.get("factor") or "").strip()
		small_unit = uom or "Nos"
		if large and large == small_unit:
			# الكبرى المطابقة للصغرى (ومنها الصف التافه الذي تولده النواة
			# تلقائيًا) تُتجاهل بدل رفضها — الصنف الوحيد بلا كبرى حقيقية.
			values["large_uom"] = ""
			values["factor"] = ""
			large = ""
			factor_raw = ""
		if large:
			if not frappe.db.exists("UOM", {"name": large, "enabled": 1}):
				row["errors"].append(_("الوحدة الكبرى غير معرّفة أو معطّلة: {0}").format(large))
			if not factor_raw:
				row["errors"].append(_("عدد الوحدات في الكبرى مطلوب مع الوحدة الكبرى"))
			else:
				ok, factor_value = _strict_num(factor_raw)
				if not ok or factor_value <= 0:
					row["errors"].append(_("عدد الوحدات في الكبرى يجب أن يكون رقمًا أكبر من صفر"))
		elif factor_raw:
			row["errors"].append(_("عدد وحدات بلا وحدة كبرى"))
		price = (values.get("price") or "").strip()
		if price:
			ok, amount = _strict_num(price)
			if not ok:
				row["errors"].append(_("سعر الجمهور ليس رقمًا صالحًا"))
			elif amount < 0:
				row["errors"].append(_("سعر الجمهور يجب ألا يكون سالبًا"))
		qty = (values.get("qty") or "").strip()
		if qty:
			ok, amount = _strict_num(qty)
			if not ok:
				row["errors"].append(_("الكمية ليست رقمًا صالحًا"))
			elif amount < 0:
				row["errors"].append(_("الكمية يجب ألا تكون سالبة"))
		for gname, raw in (values.get("discounts") or {}).items():
			v = (raw or "").strip()
			if not v:
				continue
			if gname not in active_set:
				row["errors"].append(
					_("فئة الخصم غير معروفة أو غير مفعّلة: {0}").format(gname)
				)
				continue
			ok, p = _strict_num(v)
			if not ok:
				row["errors"].append(_("خصم {0} ليس رقمًا صالحًا").format(gname))
				continue
			if p < 0 or p > 100:
				row["errors"].append(_("خصم {0} يجب أن يكون بين 0 و100").format(gname))
		staged.append(row)
	counts = {
		"to_create": sum(1 for r in staged if r["action"] == "create" and not r["errors"]),
		"to_update": sum(1 for r in staged if r["action"] == "update" and not r["errors"]),
		"failed": sum(1 for r in staged if r["errors"] or not r["action"]),
	}
	return staged, counts, []


# ---------------------------------------------------------------------------
# Write helpers (mirror staff_save_item / staff_set_item_discount /
# staff_log_stock_movement semantics; ORM only)
# ---------------------------------------------------------------------------


def _import_apply_price(item_code, price_cell):
	"""Overwrite Standard Selling rate when the cell is non-blank.

	Returns (changed_bool, rule_name_or_None). Blank = leave unchanged.
	"""
	price = (price_cell or "").strip()
	if not price:
		return False, None
	ok, price_value = _strict_num(price)
	if not ok:
		raise frappe.ValidationError(_("سعر الجمهور ليس رقمًا صالحًا"))
	existing = frappe.db.get_value(
		"Item Price",
		{"item_code": item_code, "price_list": PUBLIC_PRICE_LIST},
		"name",
	)
	if existing:
		current = frappe.db.get_value("Item Price", existing, "price_list_rate")
		if frappe.utils.flt(current) == price_value:
			return False, existing
		frappe.db.set_value("Item Price", existing, "price_list_rate", price_value)
		return True, existing
	frappe.get_doc(
		{
			"doctype": "Item Price",
			"item_code": item_code,
			"price_list": PUBLIC_PRICE_LIST,
			"price_list_rate": price_value,
		}
	).insert(ignore_permissions=True)
	return True, None


def _import_apply_discount(item_code, group, percent_cell):
	"""One simple rule per (Item, Customer Group), mirrored from
	staff_set_item_discount (legacy-title healing + disable-on-0).

	Returns (changed_bool, rule_name_or_None). Blank = leave unchanged.
	"""
	raw = (percent_cell or "").strip()
	if not raw:
		return False, None
	ok, percent = _strict_num(raw)
	if not ok:
		raise frappe.ValidationError(_("نسبة الخصم ليست رقمًا صالحًا"))
	existing = frappe.db.sql(
		"""
		select pr.name
		from `tabPricing Rule Item Code` pri
		inner join `tabPricing Rule` pr on pr.name = pri.parent
		where pr.apply_on = 'Item Code'
			and pri.item_code = %(item_code)s
			and (
				pr.customer_group = %(customer_group)s
				or (
					ifnull(pr.customer_group, '') = ''
					and pr.title = %(legacy_title)s
				)
			)
		limit 1
		""",
		{
			"customer_group": group,
			"item_code": item_code,
			"legacy_title": f"{item_code} - {group}",
		},
		as_dict=True,
	)
	existing_name = existing[0].name if existing else None
	if percent <= 0:
		if existing_name:
			frappe.db.set_value("Pricing Rule", existing_name, "disable", 1)
			return True, existing_name
		return False, None
	if existing_name:
		doc = frappe.get_doc("Pricing Rule", existing_name)
		if (
			frappe.utils.flt(doc.discount_percentage) == percent
			and doc.applicable_for == "Customer Group"
			and doc.customer_group == group
			and not doc.disable
		):
			return False, existing_name
		doc.discount_percentage = percent
		doc.applicable_for = "Customer Group"
		doc.customer_group = group
		doc.disable = 0
		doc.save(ignore_permissions=True)
		return True, existing_name
	doc = frappe.get_doc(
		{
			"doctype": "Pricing Rule",
			"title": f"{item_code} - {group}",
			"apply_on": "Item Code",
			"price_or_product_discount": "Price",
			"selling": 1,
			"applicable_for": "Customer Group",
			"customer_group": group,
			"rate_or_discount": "Discount Percentage",
			"discount_percentage": percent,
			"items": [{"item_code": item_code}],
		}
	)
	doc.insert(ignore_permissions=True)
	return True, doc.name


def _import_apply_qty(item_code, qty_cell, uom_cell, warehouse, run_name, row_n):
	"""Post an ADDED delta via submitted Material Receipt (decision 1).

	Returns the Stock Entry name. Blank = no movement (None).
	Raises frappe.ValidationError with an Arabic message on failure.
	"""
	qty_raw = (qty_cell or "").strip()
	if not qty_raw:
		return None
	ok, qty = _strict_num(qty_raw)
	if not ok or qty < 0:
		raise frappe.ValidationError(_("الكمية المضافة يجب أن تكون رقمًا أكبر من صفر"))
	if qty == 0:
		# Zero means "add nothing": success with no stock movement, no receipt.
		return None
	item = frappe.db.get_value(
		"Item", item_code, ["stock_uom"], as_dict=True
	)
	uom = (uom_cell or "").strip() or item.stock_uom
	conversion_factor = 1.0
	if uom != item.stock_uom:
		conversion_factor = frappe.db.get_value(
			"UOM Conversion Detail",
			{"parent": item_code, "parenttype": "Item", "uom": uom},
			"conversion_factor",
		)
		if not conversion_factor:
			frappe.throw(_("الوحدة {0} غير معرّفة للصنف {1}").format(uom, item_code))
	valuation = frappe.utils.flt(
		frappe.db.get_value(
			"Bin", {"item_code": item_code, "warehouse": warehouse}, "valuation_rate"
		)
	)
	stock_entry = frappe.get_doc(
		{
			"doctype": "Stock Entry",
			"stock_entry_type": "Material Receipt",
			"purpose": "Material Receipt",
			"to_warehouse": warehouse,
			"remarks": f"استيراد الأصناف {run_name} — صف {row_n}",
			"items": [
				{
					"item_code": item_code,
					"qty": qty,
					"uom": uom,
					"conversion_factor": conversion_factor,
					"t_warehouse": warehouse,
					"basic_rate": valuation or 0,
					# Temporary policy: a row with no usable valuation posts at
					# zero instead of being rejected — scoped to this receipt
					# line only, never to the Item card or other movements.
					"allow_zero_valuation_rate": 1 if not valuation else 0,
				}
			],
		}
	)
	stock_entry.insert()
	stock_entry.submit()
	return stock_entry.name


def _import_apply_reset_qty(item_code, qty_cell, uom_cell, warehouse, run_name, row_n):
	"""Set the item's warehouse balance to the sheet quantity (Reset mode).

	Blank cell = leave current balance unchanged. Zero = set balance to zero.
	Uses a submitted Stock Reconciliation per changed row; returns its name or
	None when the cell is blank or the target already equals the current Bin qty.
	"""
	qty_raw = (qty_cell or "").strip()
	if not qty_raw:
		return None
	ok, qty = _strict_num(qty_raw)
	if not ok or qty < 0:
		raise frappe.ValidationError(_("الكمية المستهدفة يجب أن تكون رقمًا غير سالب"))
	item = frappe.db.get_value("Item", item_code, ["stock_uom"], as_dict=True)
	uom = (uom_cell or "").strip() or item.stock_uom
	conversion_factor = 1.0
	if uom != item.stock_uom:
		conversion_factor = frappe.db.get_value(
			"UOM Conversion Detail",
			{"parent": item_code, "parenttype": "Item", "uom": uom},
			"conversion_factor",
		)
		if not conversion_factor:
			frappe.throw(_("الوحدة {0} غير معرّفة للصنف {1}").format(uom, item_code))
	target_qty = frappe.utils.flt(qty) * frappe.utils.flt(conversion_factor)
	current = frappe.db.get_value(
		"Bin",
		{"item_code": item_code, "warehouse": warehouse},
		["actual_qty", "valuation_rate"],
		as_dict=True,
	) or {}
	current_qty = frappe.utils.flt(current.get("actual_qty"))
	if abs(current_qty - target_qty) < 1e-9:
		return None
	company = frappe.db.get_value("Warehouse", warehouse, "company")
	if not company:
		raise frappe.ValidationError(_("المخزن {0} غير مرتبط بشركة").format(warehouse))
	valuation = frappe.utils.flt(current.get("valuation_rate"))
	recon = frappe.get_doc(
		{
			"doctype": "Stock Reconciliation",
			"purpose": "Stock Reconciliation",
			"company": company,
			"set_warehouse": warehouse,
			"items": [
				{
					"item_code": item_code,
					"warehouse": warehouse,
					"qty": target_qty,
					"valuation_rate": valuation or 0,
					"allow_zero_valuation_rate": 0 if valuation else 1,
				}
			],
		}
	)
	recon.insert()
	recon.submit()
	return recon.name


def _import_upsert_conversion(doc, large, factor_raw, min_raw):
	"""Create/update the single large-unit conversion row (Phase 2).

	Blank large = leave conversions untouched (decision 5). Returns True
	when a row was created or changed. Raises ValidationError (Arabic) on
	bad numbers — validation pre-catches these; this is the race-safe net.
	"""
	large = (large or "").strip()
	if not large:
		return False
	ok, factor = _strict_num(factor_raw or "")
	if not ok or factor <= 0:
		raise frappe.ValidationError(_("معامل التحويل يجب أن يكون رقمًا أكبر من صفر"))
	min_value = 1.0
	if (min_raw or "").strip():
		ok, min_value = _strict_num(min_raw)
		if not ok or min_value < 0:
			raise frappe.ValidationError(_("الحد الأدنى يجب أن يكون رقمًا لا يقل عن صفر"))
	for r in (doc.get("uoms") or []):
		if (r.uom or "").strip() == large:
			changed = False
			if frappe.utils.flt(r.conversion_factor) != factor:
				r.conversion_factor = factor
				changed = True
			if frappe.utils.flt(r.min_qty) != min_value:
				r.min_qty = min_value
				changed = True
			return changed
	doc.append(
		"uoms", {"uom": large, "conversion_factor": factor, "min_qty": min_value}
	)
	return True


def _process_staged_row(row, warehouse, run_name, brand_map=None, qty_mode=QTY_MODE_ADD):
	"""Create/update one staged row. Returns (item_outcome, pricing_outcomes).

	Raises on unexpected errors; validation errors are pre-caught at staging
	and re-checked lightly here (final re-validation per B6a).
	"""
	values = row["values"]
	barcode = (values.get("barcode") or "").strip()
	code = (values.get("item_code") or "").strip()
	target, key_error = _resolve_item_key(barcode, code)
	if key_error:
		raise frappe.ValidationError(key_error)
	name = (values.get("name") or "").strip()
	group = (values.get("item_group") or "").strip()
	uom = (values.get("uom") or "").strip()
	canonical_brand = _resolve_brand_name(values.get("brand"), brand_map)
	if target:
		if not frappe.db.exists("Item", target):
			raise frappe.ValidationError(_("الصنف {0} لم يعد موجودًا").format(target))
		doc = frappe.get_doc("Item", target)
		if name:
			doc.item_name = name
		if group:
			if not frappe.db.exists("Item Group", {"name": group, "is_group": 0}):
				raise frappe.ValidationError(_("القسم غير موجود: {0}").format(group))
			doc.item_group = group
		if canonical_brand:
			# Sheet-wins: a filled brand cell overwrites the item's brand.
			doc.brand = canonical_brand
		if uom and uom != doc.stock_uom:
			if not frappe.db.exists("UOM", uom):
				raise frappe.ValidationError(_("الوحدة غير معرّفة: {0}").format(uom))
			doc.stock_uom = uom
		if barcode:
			existing_bcs = {
				(r.barcode or "").strip()
				for r in (doc.get("barcodes") or [])
				if (r.barcode or "").strip()
			}
			if barcode not in existing_bcs:
				conflict = frappe.db.get_value("Item Barcode", {"barcode": barcode}, "parent")
				if conflict and conflict != doc.name:
					raise frappe.ValidationError(
						_(
							"BARCODE_CONFLICT_WITH_OTHER_ITEM: الباركود {0} مسجل بالفعل للصنف {1}"
						).format(barcode, conflict)
					)
				if barcode != doc.name and frappe.db.exists("Item", barcode):
					raise frappe.ValidationError(
						_(
							"BARCODE_CONFLICT_WITH_OTHER_ITEM: الباركود {0} يطابق كود صنف آخر موجود"
						).format(barcode)
					)
				doc.append("barcodes", {"barcode": barcode})
		# Phase-2: conversion only (large + count); min defaults to 1 —
		# flag/extras/status are staff-screen concerns, not sheets.
		_import_upsert_conversion(
			doc,
			values.get("large_uom", ""),
			values.get("factor", ""),
			"",
		)
		doc.save(ignore_permissions=True)
		action = "update"
	else:
		if not name:
			raise frappe.ValidationError(_("الاسم مطلوب للصنف الجديد"))
		if not group:
			raise frappe.ValidationError(_("القسم مطلوب للصنف الجديد"))
		if not frappe.db.exists("Item Group", {"name": group, "is_group": 0}):
			raise frappe.ValidationError(_("القسم غير موجود: {0}").format(group))
		if uom and not frappe.db.exists("UOM", uom):
			raise frappe.ValidationError(_("الوحدة غير معرّفة: {0}").format(uom))
		new_barcodes = [barcode] if barcode else []
		for bc in new_barcodes:
			conflict = frappe.db.get_value("Item Barcode", {"barcode": bc}, "parent")
			if conflict:
				raise frappe.ValidationError(
					_(
						"BARCODE_CONFLICT_WITH_OTHER_ITEM: الباركود {0} مسجل بالفعل للصنف {1}"
					).format(bc, conflict)
				)
		large = (values.get("large_uom") or "").strip()
		conv_rows = []
		if large:
			ok, factor = _strict_num(values.get("factor", ""))
			if not ok or factor <= 0:
				raise frappe.ValidationError(_("عدد الوحدات في الكبرى يجب أن يكون رقمًا أكبر من صفر"))
			conv_rows = [{"uom": large, "conversion_factor": factor, "min_qty": 1.0}]
		doc = frappe.get_doc(
			{
				"doctype": "Item",
				"item_code": code or barcode,
				"item_name": name,
				"item_group": group,
				"stock_uom": uom or "Nos",
				"is_stock_item": 1,
				"brand": canonical_brand or None,
				"barcodes": [{"barcode": bc} for bc in new_barcodes],
				"uoms": conv_rows,
			}
		)
		doc.insert(ignore_permissions=True)
		action = "create"
	item_outcome = {"row": row["n"], "item_code": doc.name, "action": action}
	price_changed, _price_rule = _import_apply_price(doc.name, values.get("price", ""))
	if price_changed:
		item_outcome["price_updated"] = True
	pricing_outcomes = []
	for gname, raw in (values.get("discounts") or {}).items():
		if not (raw or "").strip():
			continue
		changed, rule = _import_apply_discount(doc.name, gname, raw)
		if changed:
			pricing_outcomes.append(
				{"row": row["n"], "item_code": doc.name, "group": gname, "rule": rule}
			)
	if normalize_qty_mode(qty_mode) == QTY_MODE_RESET:
		recon_name = _import_apply_reset_qty(
			doc.name, values.get("qty", ""), uom, warehouse, run_name, row["n"]
		)
		if recon_name:
			item_outcome["stock_reconciliation"] = recon_name
	else:
		se_name = _import_apply_qty(
			doc.name, values.get("qty", ""), uom, warehouse, run_name, row["n"]
		)
		if se_name:
			item_outcome["stock_entry"] = se_name
	return item_outcome, pricing_outcomes


# ---------------------------------------------------------------------------
# Redis batch lock (the agreed B6a simple batch lock — one import commits
# at a time; additive deltas must never race)
# ---------------------------------------------------------------------------


def _acquire_import_lock(run_name, ttl=IMPORT_LOCK_TTL):
	"""Atomic NX lock. Returns True when acquired.

	The value is pickled to match frappe.cache().get_value(), which
	unpickles on read — a raw-bytes value would break every later
	get_value() with an unpickling error and wedge the lock until TTL.
	"""
	import pickle

	try:
		cache = frappe.cache()
		key = cache.make_key(IMPORT_LOCK_KEY)
		acquired = cache.set(
			name=key, value=pickle.dumps(run_name), ex=ttl, nx=True
		)
		return bool(acquired)
	except Exception:
		if frappe.cache().get_value(IMPORT_LOCK_KEY) == run_name:
			return True
		if frappe.cache().get_value(IMPORT_LOCK_KEY):
			return False
		frappe.cache().set_value(IMPORT_LOCK_KEY, run_name, expires_in_sec=ttl)
		return True


def _release_import_lock(run_name):
	try:
		if frappe.cache().get_value(IMPORT_LOCK_KEY) == run_name:
			frappe.cache().delete_value(IMPORT_LOCK_KEY)
	except Exception:
		pass


# ---------------------------------------------------------------------------
# Run-record helpers
# ---------------------------------------------------------------------------


def _get_run(run_name):
	if not frappe.db.exists("Biozone Item Import", run_name):
		frappe.throw(_("جلسة الاستيراد غير موجودة"))
	return frappe.get_doc("Biozone Item Import", run_name)


def _prior_completed_runs(file_hash, exclude):
	if not file_hash:
		return []
	rows = frappe.get_all(
		"Biozone Item Import",
		filters={
			"name": ["!=", exclude],
			"file_hash": file_hash,
			"status": ["in", ["Completed", "Partial"]],
			"run_type": "Import",
		},
		fields=["name", "creation", "requested_by", "done_created", "done_updated"],
		order_by="creation desc",
		limit_page_length=5,
	)
	return rows


# ---------------------------------------------------------------------------
# Whitelisted API — upload / validate-status / confirm / result / export
# ---------------------------------------------------------------------------


@frappe.whitelist(methods=["POST"])
def staff_upload_import_file():
	"""Upload + parse only (fast, in-memory), then queue background validation.

	Stages: uploading (here) -> Validating (job) -> Preview (user confirms).
	"""
	from biozone_web.utils import require_staff_access

	require_staff_access()

	upload = (frappe.request.files or {}).get("file")
	if upload is None:
		return {"ok": False, "error": _("اختر ملفًا أولًا (xlsx أو csv)")}
	filename = (getattr(upload, "filename", "") or "").strip()
	content = upload.read() or b""
	if not filename.lower().endswith((".xlsx", ".csv")):
		return {"ok": False, "error": _("صيغة الملف غير مدعومة — المسموح: xlsx أو csv فقط")}
	if len(content) > MAX_UPLOAD_BYTES:
		return {"ok": False, "error": _("حجم الملف يتجاوز الحد المسموح (5MB)")}
	if not content:
		return {"ok": False, "error": _("الملف فارغ")}
	file_hash = hashlib.sha256(content).hexdigest()
	try:
		parsed = parse_upload_bytes(content, filename)
	except ValueError as e:
		return {"ok": False, "error": str(e)}
	if len(parsed["rows"]) > MAX_ROWS:
		return {
			"ok": False,
			"error": _("عدد الصفوف يتجاوز الحد المسموح (2000 صف)"),
		}
	if not parsed["rows"]:
		return {"ok": False, "error": _("الملف لا يحتوي على صفوف بيانات")}
	try:
		warehouse = _resolve_warehouse()
	except Exception as e:
		return {"ok": False, "error": str(e), "setup_error": True}
	qty_mode = normalize_qty_mode(frappe.form_dict.get("qty_mode"))
	run = frappe.get_doc(
		{
			"doctype": "Biozone Item Import",
			"run_type": "Import",
			"qty_mode": qty_mode,
			"status": "Uploaded",
			"file_name": filename,
			"file_hash": file_hash,
			"warehouse": warehouse,
			"total_rows": len(parsed["rows"]),
			"requested_by": frappe.session.user,
		}
	)
	run.insert(ignore_permissions=True)
	frappe.get_doc(
		{
			"doctype": "File",
			"file_name": f"{run.name}-{filename}",
			"content": content,
			"is_private": 1,
			"attached_to_doctype": "Biozone Item Import",
			"attached_to_name": run.name,
		}
	).insert(ignore_permissions=True)
	frappe.db.commit()
	frappe.enqueue(
		"biozone_web.import_export.run_validate_job",
		queue=IMPORT_QUEUE,
		timeout=IMPORT_TIMEOUT,
		job_id=f"biozone-import-validate-{run.name}",
		enqueue_after_commit=True,
		run_name=run.name,
	)
	return {
		"ok": True,
		"run_name": run.name,
		"total_rows": len(parsed["rows"]),
		"qty_mode": qty_mode,
	}


def run_validate_job(run_name):
	"""Background phase 1: full validation + staging + preview data."""
	run = _get_run(run_name)
	run.db_set("status", "Validating")
	frappe.db.commit()
	try:
		attached = frappe.get_all(
			"File",
			filters={
				"attached_to_doctype": "Biozone Item Import",
				"attached_to_name": run_name,
			},
			fields=["name"],
			order_by="creation desc",
			limit_page_length=1,
		)
		if not attached:
			raise frappe.ValidationError(_("ملف التشغيل غير موجود"))
		content = frappe.get_doc("File", attached[0].name).get_content()
		parsed = parse_upload_bytes(content, run.file_name)
		# Matching uses a normalized comparison form of each header cell (BOM,
		# zero-width space, nonstandard whitespace, colon variants, spacing
		# around the colon); diagnostics keep the raw cell text the user typed.
		match_headers = [_normalize_header_for_match(h) for h in parsed["headers"]]
		key_by_index, missing, unknown, duplicates, _groups = map_headers(match_headers)
		unknown = _echo_raw_header_text(unknown, parsed["headers"], match_headers)
		duplicates = _echo_raw_header_text(duplicates, parsed["headers"], match_headers)
		if duplicates:
			raise frappe.ValidationError(_("رؤوس مكررة: {0}").format("، ".join(duplicates)))
		active_groups = _active_customer_groups()
		active_set = {g.name for g in active_groups}
		unknown_group_headers = sorted(
			{g for g in _discount_group_headers(key_by_index) if g not in active_set}
		)
		staged, counts, _file_errors = validate_rows(parsed["rows"], key_by_index, active_groups)
		warnings = []
		if normalize_qty_mode(run.get("qty_mode")) == QTY_MODE_RESET:
			warnings.append(
				"وضع الكمية: تصفير وبدء بكميات الشيت — ستُضبط أرصدة الأصناف المذكورة "
				"في المخزن {0} على الكميات المكتوبة في الشيت فقط. الخلايا الفارغة "
				"تترك الرصيد الحالي، والأصناف غير المذكورة لا تتغير، والكمية 0 "
				"تعني تصفير رصيد الصنف.".format(run.warehouse or "")
			)
		if unknown:
			warnings.append(
				"أعمدة غير معروفة تم تجاهلها: " + "، ".join(unknown)
			)
		if unknown_group_headers:
			meta_groups = _template_meta_groups(parsed["meta"])
			hint = ""
			if meta_groups and any(g in meta_groups for g in unknown_group_headers):
				hint = " (كانت موجودة عند تنزيل القالب — ربما أُعيدت تسميتها أو عُطّلت؛ الفئات النشطة الآن: " + (
					"، ".join(sorted(active_set)) or "لا يوجد"
				) + ")"
			warnings.append(
				"فئات خصم غير معروفة أو غير مفعّلة تم تجاهل قيمها: "
				+ "، ".join(unknown_group_headers)
				+ hint
			)
		conflicts = _item_group_item_rules_conflict()
		conflict_text = _conflict_warning_text(conflicts)
		if conflict_text:
			warnings.append(conflict_text)
		# Disclosure (temporary zero-valuation policy): rows whose positive
		# quantity has no usable Bin.valuation_rate in the run's resolved
		# warehouse will be ACCEPTED at zero cost — a brand-new item included,
		# since it goes through the same Bin-based valuation lookup in the
		# same write path. The message discloses this; it predicts no rejection.
		warnings.extend(_zero_valuation_warnings(staged, run.warehouse))
		run.db_set("missing_columns", "\n".join(missing))
		run.db_set("warnings", "\n".join(warnings))
		run.db_set(
			"groups_snapshot",
			frappe.as_json([{"name": g.name} for g in active_groups]),
		)
		run.db_set("rows_to_create", counts["to_create"])
		run.db_set("rows_to_update", counts["to_update"])
		run.db_set("rows_failed", counts["failed"])
		run.db_set("result_json", frappe.as_json({"staged": staged}))
		run.db_set("status", "Preview")
		frappe.db.commit()
	except Exception as e:
		frappe.db.rollback()
		run.db_set("status", "Failed")
		run.db_set("error", str(e)[:500])
		frappe.db.commit()


def _discount_group_headers(key_by_index):
	return [k[1] for k in key_by_index.values() if isinstance(k, tuple)]


def _template_meta_groups(meta):
	try:
		import json as _json

		groups = _json.loads(meta.get("groups", "[]") or "[]")
		return {g.get("name") for g in groups if isinstance(g, dict) and g.get("name")}
	except Exception:
		return set()


@frappe.whitelist()
def staff_import_status(run_name):
	"""Pollable status for every stage; terminal states include the summary."""
	from biozone_web.utils import require_staff_access

	require_staff_access()
	run = _get_run(run_name)
	out = {
		"ok": True,
		"status": run.status,
		"qty_mode": normalize_qty_mode(run.get("qty_mode")),
		"total_rows": run.total_rows or 0,
		"rows_to_create": run.rows_to_create or 0,
		"rows_to_update": run.rows_to_update or 0,
		"rows_failed": run.rows_failed or 0,
		"done_created": run.done_created or 0,
		"done_updated": run.done_updated or 0,
		"done_failed": run.done_failed or 0,
		"missing_columns": (run.missing_columns or "").split("\n") if run.missing_columns else [],
		"warnings": (run.warnings or "").split("\n") if run.warnings else [],
		"error": run.error or "",
	}
	if run.status in ("Completed", "Partial", "Failed"):
		try:
			out["summary"] = frappe.parse_json(run.result_json or "{}")
		except Exception:
			out["summary"] = {}
	return out


@frappe.whitelist()
def staff_import_preview(run_name, limit=PREVIEW_ROWS):
	"""First N staged rows with per-row action/errors for the preview screen."""
	from biozone_web.utils import require_staff_access

	require_staff_access()
	run = _get_run(run_name)
	if run.status not in ("Preview", "Queued", "Running", "Completed", "Partial"):
		return {"ok": False, "error": _("المعاينة غير جاهزة بعد — الحالة الحالية: {0}").format(run.status)}
	try:
		staged = (frappe.parse_json(run.result_json or "{}") or {}).get("staged", [])
	except Exception:
		staged = []
	prior = _prior_completed_runs(run.file_hash, run.name)
	preview_rows = staged[: int(limit or PREVIEW_ROWS)]
	qty_mode = normalize_qty_mode(run.get("qty_mode"))
	if qty_mode == QTY_MODE_RESET:
		codes = sorted({r.get("item_code") for r in preview_rows if r.get("item_code")})
		bin_qty = {}
		if codes:
			for b in frappe.get_all(
				"Bin",
				filters={"item_code": ["in", codes], "warehouse": run.warehouse},
				fields=["item_code", "actual_qty"],
				limit_page_length=0,
			):
				bin_qty[b.item_code] = b.actual_qty or 0
		preview_rows = [
			dict(r, current_qty=bin_qty.get(r.get("item_code"), 0))
			for r in preview_rows
		]
	return {
		"ok": True,
		"status": run.status,
		"qty_mode": qty_mode,
		"rows": preview_rows,
		"total": len(staged),
		"missing_columns": (run.missing_columns or "").split("\n") if run.missing_columns else [],
		"warnings": (run.warnings or "").split("\n") if run.warnings else [],
		"prior_runs": [
			{
				"name": p.name,
				"creation": str(p.creation),
				"requested_by": p.requested_by,
				"done_created": p.done_created,
				"done_updated": p.done_updated,
			}
			for p in prior
		],
	}


@frappe.whitelist(methods=["POST"])
def staff_confirm_import(run_name, confirm_rerun=0, confirm_reset=0):
	"""User-confirmed commit gate: idempotency check, then queue commit job.

	Stages: Preview (here) -> Queued -> Running -> Completed/Partial/Failed.
	"""
	from biozone_web.utils import require_staff_access

	require_staff_access()
	run = _get_run(run_name)
	if run.status != "Preview":
		return {
			"ok": False,
			"error": _("لا يمكن التأكيد — الحالة الحالية: {0}").format(run.status),
		}
	qty_mode = normalize_qty_mode(run.get("qty_mode"))
	if qty_mode == QTY_MODE_RESET and not frappe.utils.cint(confirm_reset):
		return {
			"ok": False,
			"need_reset_confirm": True,
			"error": _(
				"وضع التصفير يحتاج تأكيدًا صريحًا بعد المعاينة قبل تنفيذ أي تغيير في المخزون."
			),
		}
	prior = _prior_completed_runs(run.file_hash, run.name)
	if prior and not frappe.utils.cint(confirm_rerun):
		if qty_mode == QTY_MODE_RESET:
			rerun_error = _(
				"هذا الملف نفسه سُجّل كتشغيل مكتمل من قبل ({0}) — إعادة التشغيل "
				"ستستبدل الكميات مرة أخرى. أكّد صراحة للمتابعة."
			).format(prior[0].name)
		else:
			rerun_error = _(
				"هذا الملف نفسه سُجّل كتشغيل مكتمل من قبل ({0}) — إعادة التشغيل "
				"ستضيف الكميات مرة أخرى. أكّد صراحة للمتابعة."
			).format(prior[0].name)
		return {
			"ok": False,
			"need_rerun_confirm": True,
			"error": rerun_error,
			"prior_runs": [
				{
					"name": p.name,
					"creation": str(p.creation),
					"requested_by": p.requested_by,
				}
				for p in prior
			],
		}
	run.db_set("confirmed_rerun", 1 if frappe.utils.cint(confirm_rerun) else 0)
	run.db_set("status", "Queued")
	frappe.db.commit()
	frappe.enqueue(
		"biozone_web.import_export.run_import_job",
		queue=IMPORT_QUEUE,
		timeout=IMPORT_TIMEOUT,
		job_id=f"biozone-import-commit-{run.name}",
		enqueue_after_commit=True,
		run_name=run.name,
	)
	return {"ok": True, "status": "Queued"}


def run_import_job(run_name):
	"""Background phase 2: bounded batches + periodic commits + Redis lock."""
	run = _get_run(run_name)
	if run.status != "Queued":
		# A run that was cancelled (or already handled) after enqueueing
		# must never commit anything — leave its status untouched.
		return
	run.db_set("status", "Running")
	run.db_set("error", "")
	run.db_set("done_created", 0)
	run.db_set("done_updated", 0)
	run.db_set("done_failed", 0)
	frappe.db.commit()
	if not _acquire_import_lock(run_name):
		run.db_set("status", "Failed")
		run.db_set("error", _("تشغيل استيراد آخر جارٍ الآن — أعد المحاولة بعد انتهائه"))
		frappe.db.commit()
		return
	try:
		try:
			warehouse = _resolve_warehouse()
		except Exception as e:
			raise frappe.ValidationError(str(e))
		if not frappe.db.exists("Stock Entry Type", "Material Receipt"):
			raise frappe.ValidationError(
				_('نوع حركة المخزون "Material Receipt" غير معرّف في النظام')
			)
		try:
			staged = (frappe.parse_json(run.result_json or "{}") or {}).get("staged", [])
		except Exception:
			staged = []
		if not staged:
			raise frappe.ValidationError(_("لا توجد صفوف مرحّلة لهذا التشغيل"))
		items_out, pricing_out, errors = [], [], []
		created = updated = failed = 0
		brand_map = _brand_lookup_map()
		qty_mode = normalize_qty_mode(run.get("qty_mode"))
		for i, row in enumerate(staged):
			if row.get("errors"):
				failed += 1
				errors.append(
					{
						"row": row.get("n"),
						"item_code": row.get("item_code"),
						"error": "؛ ".join(row["errors"]),
					}
				)
				continue
			sp = f"import_row_{i}"
			frappe.db.savepoint(sp)
			try:
				item_outcome, pricing_outcomes = _process_staged_row(
					row, warehouse, run_name, brand_map=brand_map, qty_mode=qty_mode
				)
				frappe.db.release_savepoint(sp)
				items_out.append(item_outcome)
				pricing_out.extend(pricing_outcomes)
				if item_outcome["action"] == "create":
					created += 1
				else:
					updated += 1
			except Exception as e:
				orig = e
				frappe.db.rollback(save_point=sp)
				try:
					frappe.db.release_savepoint(sp)
				except Exception:
					pass
				frappe.clear_messages()
				failed += 1
				_raw = str(orig)
				_err = {
					"row": row.get("n"),
					"item_code": row.get("item_code"),
					"error": _raw[:500],
				}
				if "Valuation Rate" in _raw and "is required" in _raw:
					_err["error_type"] = "zero_valuation"
				errors.append(_err)
				continue
			if (i + 1) % IMPORT_BATCH_SIZE == 0:
				run.db_set("done_created", created)
				run.db_set("done_updated", updated)
				run.db_set("done_failed", failed)
				frappe.db.commit()
		run.db_set("done_created", created)
		run.db_set("done_updated", updated)
		run.db_set("done_failed", failed)
		run.db_set(
			"result_json",
			frappe.as_json(
				{
					"qty_mode": qty_mode,
					"staged": staged,
					"items": items_out,
					"pricing": pricing_out,
					"errors": errors,
					"missing_columns": (run.missing_columns or "").split("\n")
					if run.missing_columns
					else [],
					"warnings": (run.warnings or "").split("\n") if run.warnings else [],
				}
			),
		)
		run.db_set("status", "Completed" if failed == 0 else "Partial")
		frappe.db.commit()
	except Exception as e:
		frappe.db.rollback()
		run.db_set("status", "Failed")
		run.db_set("error", str(e)[:500])
		frappe.db.commit()
	finally:
		_release_import_lock(run_name)


# ---------------------------------------------------------------------------
# Template + export (same column layout, round-trip friendly)
# ---------------------------------------------------------------------------


def _build_workbook(headers, data_rows, groups):
	"""Build an xlsx workbook: data sheet + hidden _meta sheet."""
	import openpyxl

	wb = openpyxl.Workbook()
	ws = wb.active
	ws.title = "الأصناف"
	ws.sheet_view.rightToLeft = True
	ws.append(headers)
	for row in data_rows:
		ws.append(row)
	meta = wb.create_sheet("_meta")
	meta.sheet_state = "hidden"
	meta.append(["key", "value"])
	meta.append(["downloaded_at", frappe.utils.now()])
	meta.append(["groups", frappe.as_json([{"name": g["name"]} for g in groups])])
	meta.append(["warehouse", _warehouse_for_sheet()])
	meta.append(["price_list", PUBLIC_PRICE_LIST])
	buf = io.BytesIO()
	wb.save(buf)
	return buf.getvalue()


def _warehouse_for_sheet():
	try:
		return _resolve_warehouse()
	except Exception:
		return ""


def _export_headers(groups, include_archive=False):
	headers = [label for _, label in BASE_COLUMNS]
	if include_archive:
		# أعمدة أرشفة المرحلة 1 (محفوظة للتوافق): التحويلات بصيغة حرة +
		# التقييم المخزني. الاستيراد الحالي يتجاهلها بتحذير فقط.
		headers.extend(["التحويلات", "التقييم"])
	headers.extend(_discount_header(g["name"]) for g in groups)
	return headers


@frappe.whitelist()
def staff_download_import_template():
	"""Empty template: Arabic headers + live discount columns + _meta sheet."""
	from biozone_web.utils import require_staff_access

	require_staff_access()
	groups = _active_customer_groups()
	content = _build_workbook(_export_headers(groups), [], groups)
	frappe.response["type"] = "binary"
	frappe.response["filecontent"] = content
	frappe.response["filename"] = "biozone-items-import-template.xlsx"


@frappe.whitelist()
def staff_export_items():
	"""Live-data export in the template layout plus archive columns.

	Archive columns: free-form conversions + Bin valuation (pre-wipe
	safety net). Unknown to the import (warned and ignored, never
	breaking re-upload). Discount percents are per-Item rules only
	(never group-derived).
	"""
	from biozone_web.utils import require_staff_access

	require_staff_access()
	try:
		warehouse = _resolve_warehouse()
	except Exception as e:
		frappe.throw(str(e))
	groups = _active_customer_groups()
	items = frappe.get_all(
		"Item",
		fields=["item_code", "item_name", "item_group", "brand", "stock_uom"],
		order_by="item_name asc",
	)
	codes = [i.item_code for i in items]
	stock_map, price_map, barcode_map, discount_map = {}, {}, {}, {}
	valuation_map, conversion_map = {}, {}
	if codes:
		for r in frappe.db.sql(
			"select item_code, actual_qty from `tabBin` "
			"where item_code in %(codes)s and warehouse = %(wh)s",
			{"codes": codes, "wh": warehouse},
			as_dict=True,
		):
			stock_map[r.item_code] = r.actual_qty or 0
		for r in frappe.db.sql(
			"select item_code, valuation_rate from `tabBin` "
			"where item_code in %(codes)s and warehouse = %(wh)s",
			{"codes": codes, "wh": warehouse},
			as_dict=True,
		):
			if r.valuation_rate:
				valuation_map[r.item_code] = r.valuation_rate
		for r in frappe.db.sql(
			"select item_code, price_list_rate from `tabItem Price` "
			"where price_list = 'Standard Selling' and item_code in %(codes)s",
			{"codes": codes},
			as_dict=True,
		):
			price_map[r.item_code] = r.price_list_rate
		for r in frappe.get_all(
			"Item Barcode",
			filters={"parent": ["in", codes], "parenttype": "Item"},
			fields=["parent", "barcode"],
			order_by="idx asc",
		):
			if r.barcode:
				barcode_map.setdefault(r.parent, []).append(r.barcode)
		for r in frappe.get_all(
			"UOM Conversion Detail",
			filters={"parent": ["in", codes], "parenttype": "Item"},
			fields=["parent", "uom", "conversion_factor", "min_qty"],
			order_by="idx asc",
		):
			if r.uom and r.conversion_factor:
				conversion_map.setdefault(r.parent, []).append(
					{
						"uom": r.uom,
						"conversion_factor": r.conversion_factor,
						"min_qty": r.min_qty,
					}
				)
		if groups:
			for r in frappe.db.sql(
				"""
				select pri.item_code, pr.customer_group, pr.discount_percentage
				from `tabPricing Rule Item Code` pri
				inner join `tabPricing Rule` pr on pr.name = pri.parent
				where pr.disable = 0 and pr.apply_on = 'Item Code'
					and pr.customer_group in %(groups)s
					and pri.item_code in %(codes)s
				""",
				{"groups": [g.name for g in groups], "codes": codes},
				as_dict=True,
			):
				discount_map[(r.item_code, r.customer_group)] = r.discount_percentage
	data_rows = []
	for it in items:
		bcs = barcode_map.get(it.item_code, [])
		convs = conversion_map.get(it.item_code, [])
		first = convs[0] if convs else {}
		large = (first.get("uom") or "").strip()
		factor = first.get("conversion_factor") or ""
		row = [
			it.item_name or "",
			bcs[0] if bcs else "",
			it.item_code,
			price_map.get(it.item_code, ""),
			stock_map.get(it.item_code, 0),
			large,
			it.stock_uom or "",
			"" if factor == "" else ("%g" % frappe.utils.flt(factor)),
			it.item_group or "",
			it.brand or "",
			";".join(
				"{}={}".format(c["uom"], "%g" % frappe.utils.flt(c["conversion_factor"]))
				for c in convs
			),
			valuation_map.get(it.item_code, ""),
		]
		for g in groups:
			v = discount_map.get((it.item_code, g.name))
			row.append("" if v is None else v)
		data_rows.append(row)
	content = _build_workbook(_export_headers(groups, include_archive=True), data_rows, groups)
	run = frappe.get_doc(
		{
			"doctype": "Biozone Item Import",
			"run_type": "Export",
			"status": "Completed",
			"file_name": "export",
			"warehouse": warehouse,
			"total_rows": len(data_rows),
			"done_updated": len(data_rows),
			"requested_by": frappe.session.user,
		}
	)
	run.insert(ignore_permissions=True)
	frappe.db.commit()
	frappe.response["type"] = "binary"
	frappe.response["filecontent"] = content
	frappe.response["filename"] = "biozone-items-export.xlsx"
