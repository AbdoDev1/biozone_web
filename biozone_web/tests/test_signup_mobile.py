"""Tests for mandatory unique Egyptian mobile number on storefront signup
and its display/search across /account, /staff/customers, and /staff/customer-detail.

Run inside dev container:
    bench --site development.localhost run-tests --module biozone_web.tests.test_signup_mobile
"""

import uuid
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import frappe
from frappe.tests.utils import FrappeTestCase

from biozone_web.services.signup import (
	DUPLICATE_MOBILE_MESSAGE,
	MOBILE_INVALID_CODE,
	create_signup_records,
	mobile_exists,
	normalize_egypt_mobile,
)


def _unique_mobile(prefix="010"):
	"""Generate a unique valid 11-digit Egyptian mobile for isolated tests."""
	num = int(uuid.uuid4().hex[:8], 16) % 90_000_000 + 10_000_000
	return f"{prefix}{num:08d}"


def _cleanup_signup_artifacts(emails):
	"""Delete test Customers, Portal Users, Contacts, and Users cleanly."""
	for email in emails:
		if not email:
			continue
		customers = frappe.get_all(
			"Portal User",
			filters={"user": email, "parenttype": "Customer"},
			pluck="parent",
		)
		for cust in customers:
			if frappe.db.exists("Customer", cust):
				frappe.delete_doc("Customer", cust, ignore_permissions=True, force=True)
		contacts = frappe.get_all("Contact", filters={"user": email}, pluck="name")
		for c in contacts:
			if frappe.db.exists("Contact", c):
				frappe.delete_doc("Contact", c, ignore_permissions=True, force=True)
		if frappe.db.exists("User", email):
			frappe.delete_doc("User", email, ignore_permissions=True, force=True)
	frappe.db.commit()


class TestNormalizeEgyptMobileUnit(unittest.TestCase):
	def test_valid_formats_normalize_to_canonical_11_digits(self):
		cases = [
			("01012345678", "01012345678"),
			("011 1234 5678", "01112345678"),
			("012-1234-5678", "01212345678"),
			("015.1234.5678", "01512345678"),
			("+201012345678", "01012345678"),
			("+20 11 1234-5678", "01112345678"),
			("00201212345678", "01212345678"),
			("201512345678", "01512345678"),
			("٠١٠١٢٣٤٥٦٧٨", "01012345678"),
			("+٢٠ ١٥ ١٢٣٤ ٥٦٧٨", "01512345678"),
			("۰۱۱۱۲۳۴۵۶۷۸", "01112345678"),
		]
		for raw, expected in cases:
			with self.subTest(raw=raw):
				self.assertEqual(normalize_egypt_mobile(raw), expected)

	def test_invalid_formats_return_none(self):
		bad = [
			None,
			"",
			"   ",
			"0101234567",  # 10 digits
			"010123456789",  # 12 digits
			"01312345678",  # invalid carrier
			"01412345678",
			"01912345678",
			"0223456789",  # Cairo landline
			"+2001012345678",  # extra leading zero after +20
			"0101234abcd",
			1012345678,  # non-str
		]
		for raw in bad:
			with self.subTest(raw=raw):
				self.assertIsNone(normalize_egypt_mobile(raw))


class TestSignupMobileIntegration(FrappeTestCase):
	def setUp(self):
		super().setUp()
		self._emails = []
		self._orig_user = frappe.session.user

	def tearDown(self):
		frappe.set_user(self._orig_user or "Administrator")
		_cleanup_signup_artifacts(self._emails)
		super().tearDown()

	def _new_email(self, tag):
		email = f"tst-mob-{tag}-{uuid.uuid4().hex[:8]}@example.com"
		self._emails.append(email)
		return email

	def test_signup_rejects_empty_or_invalid_mobile_with_422(self):
		from biozone_web.api import biozone_sign_up

		for bad_phone in ("", "   ", "01312345678", "12345"):
			email = self._new_email("bad")
			frappe.local.response["http_status_code"] = 200
			res = biozone_sign_up.__wrapped__(
				email=email, full_name="عميل اختبار", phone=bad_phone, pwd="StrongPass!123"
			)
			self.assertEqual(frappe.local.response.get("http_status_code"), 422)
			self.assertIsInstance(res, dict)
			self.assertFalse(res.get("ok"))
			self.assertEqual(res.get("error_code"), MOBILE_INVALID_CODE)
			self.assertFalse(frappe.db.exists("User", email))

	def test_signup_saves_normalized_mobile_and_blocks_duplicates(self):
		from biozone_web.api import biozone_sign_up

		email1 = self._new_email("ok1")
		email2 = self._new_email("dup")
		canonical = _unique_mobile("010")
		formatted = f"+20 {canonical[1:3]} {canonical[3:7]}-{canonical[7:]}"

		mock_lm = MagicMock()
		had_lm = hasattr(frappe.local, "login_manager")
		orig_lm = getattr(frappe.local, "login_manager", None)
		frappe.local.login_manager = mock_lm
		try:
			res = biozone_sign_up.__wrapped__(
				email=email1, full_name="د. اختبار موبايل", phone=formatted, pwd="StrongPass!123"
			)
			self.assertEqual(res.get("message"), "Account Created")
			mock_lm.authenticate.assert_called_once()
		finally:
			if had_lm:
				frappe.local.login_manager = orig_lm
			else:
				del frappe.local.login_manager

		row = frappe.db.get_value("User", email1, ["mobile_no", "phone"], as_dict=True)
		self.assertEqual(row.mobile_no, canonical)
		self.assertEqual(row.phone, canonical)
		self.assertTrue(mobile_exists(canonical))

		# Duplicate with Arabic digits must be rejected without creating user2
		arabic_dup = canonical.translate(str.maketrans("0123456789", "٠١٢٣٤٥٦٧٨٩"))
		with self.assertRaises(frappe.ValidationError) as ctx:
			biozone_sign_up.__wrapped__(
				email=email2, full_name="عميل مكرر", phone=arabic_dup, pwd="StrongPass!123"
			)
		self.assertIn(DUPLICATE_MOBILE_MESSAGE, str(ctx.exception))
		self.assertFalse(frappe.db.exists("User", email2))

	def test_signup_blocks_collision_with_legacy_user_phone_only(self):
		from biozone_web.api import biozone_sign_up

		legacy_email = self._new_email("legacy")
		new_email = self._new_email("clash")
		canonical = _unique_mobile("011")
		legacy_formatted = f"+20 {canonical[1:3]} {canonical[3:7]} {canonical[7:]}"

		legacy_user = frappe.get_doc(
			{
				"doctype": "User",
				"email": legacy_email,
				"first_name": "عميل قديم",
				"phone": legacy_formatted,
				"send_welcome_email": 0,
				"enabled": 1,
				"user_type": "Website User",
			}
		)
		legacy_user.insert(ignore_permissions=True)
		frappe.db.commit()

		self.assertTrue(mobile_exists(canonical))
		with self.assertRaises(frappe.ValidationError) as ctx:
			biozone_sign_up.__wrapped__(
				email=new_email, full_name="عميل جديد", phone=canonical, pwd="StrongPass!123"
			)
		self.assertIn(DUPLICATE_MOBILE_MESSAGE, str(ctx.exception))
		self.assertFalse(frappe.db.exists("User", new_email))

	def test_mobile_unique_collision_in_signup_records_does_not_retry_username(self):
		email1 = self._new_email("race1")
		email2 = self._new_email("race2")
		canonical = _unique_mobile("012")

		create_signup_records(email1, "اختبار تزامن", canonical, "StrongPass!123")
		frappe.db.commit()

		with self.assertRaises(frappe.ValidationError) as ctx:
			create_signup_records(email2, "اختبار تزامن", canonical, "StrongPass!123")
		self.assertIn(DUPLICATE_MOBILE_MESSAGE, str(ctx.exception))
		self.assertFalse(frappe.db.exists("User", email2))

	def test_legacy_create_customer_for_user_without_phone_still_works(self):
		from biozone_web.utils import create_customer_for_user

		email = self._new_email("nophone")
		u = frappe.get_doc(
			{
				"doctype": "User",
				"email": email,
				"first_name": "بلا هاتف",
				"send_welcome_email": 0,
				"enabled": 1,
				"user_type": "Website User",
			}
		)
		u.insert(ignore_permissions=True)
		cust = create_customer_for_user(email, full_name="بلا هاتف")
		frappe.db.commit()
		self.assertTrue(frappe.db.exists("Customer", cust))

	def test_account_and_staff_views_display_and_search_mobile(self):
		from biozone_web.www.account import index as account_index
		from biozone_web.www.staff import customer_detail, customers as staff_customers

		email = self._new_email("views")
		canonical = _unique_mobile("015")
		create_signup_records(email, "عميل عرض وبحث", canonical, "StrongPass!123")
		frappe.db.commit()

		cust_name = frappe.db.get_value(
			"Portal User", {"user": email, "parenttype": "Customer"}, "parent"
		)
		self.assertTrue(cust_name)

		# 1) /account shows mobile_no for the customer
		frappe.set_user(email)
		acct_ctx = frappe._dict()
		account_index.get_context(acct_ctx)
		self.assertEqual(acct_ctx.phone_display, canonical)

		# 2) /staff/customers displays phone and searches by full, +20, Arabic, and partial digits
		# (تبرير صريح لحقن Host: require_staff_access تفرض نطاق staff.* في غياب HTTP request)
		frappe.set_user("Administrator")
		had_req = hasattr(frappe.local, "request")
		orig_req = getattr(frappe.local, "request", None)
		frappe.local.request = SimpleNamespace(host="staff.biozone.pro:8000", headers={"Host": "staff.biozone.pro:8000"})
		try:
			for query in (
				canonical,
				f"+20{canonical[1:]}",
				canonical.translate(str.maketrans("0123456789", "٠١٢٣٤٥٦٧٨٩")),
				canonical[-6:],
			):
				frappe.form_dict = frappe._dict({"q": query, "st": "all"})
				list_ctx = frappe._dict()
				staff_customers.get_context(list_ctx)
				found = {c["name"]: c for c in list_ctx.customers}
				self.assertIn(cust_name, found, f"search query {query!r} did not find {cust_name}")
				self.assertEqual(found[cust_name]["phone"], canonical)

			# 3) /staff/customers/<name> exposes customer_phone
			frappe.form_dict = frappe._dict({"customer_name": cust_name})
			detail_ctx = frappe._dict()
			customer_detail.get_context(detail_ctx)
			self.assertFalse(detail_ctx.error_state)
			self.assertEqual(detail_ctx.customer_phone, canonical)
		finally:
			if had_req:
				frappe.local.request = orig_req
			else:
				del frappe.local.request


if __name__ == "__main__":
	unittest.main()
