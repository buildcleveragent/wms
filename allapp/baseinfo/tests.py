from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.test import TestCase
from django.urls import reverse

from allapp.baseinfo.models import CarrierCompany, Customer, Employee, Owner, OwnerCustomerBinding


class OwnerTraceabilityTests(TestCase):
    def test_admin_can_opt_one_owner_in_and_out(self):
        owner = Owner.objects.create(name="批次追溯货主", code="TRACE")
        other = Owner.objects.create(name="普通货主", code="NORMAL")
        self.assertFalse(owner.require_batch_traceability)
        self.client.force_login(get_user_model().objects.create_superuser(username="trace-admin"))
        url = reverse("admin:baseinfo_owner_change", args=[owner.pk])
        page = self.client.get(url)
        self.assertContains(page, "强制批次追溯")
        self.assertContains(page, "启用前请核对历史流水")
        self.assertContains(page, "可能影响关账")
        data = {
            "name": owner.name,
            "code": owner.code,
            "warehouse_bindings-TOTAL_FORMS": "0",
            "warehouse_bindings-INITIAL_FORMS": "0",
            "_save": "保存",
        }
        for required in (True, False):
            payload = dict(data, require_batch_traceability="on") if required else data
            response = self.client.post(url, payload)
            self.assertEqual(response.status_code, 302)
            owner.refresh_from_db()
            other.refresh_from_db()
            self.assertEqual(owner.require_batch_traceability, required)
            self.assertFalse(other.require_batch_traceability)


class BaseinfoWarehouseScopeTests(TestCase):
    def test_employee_without_warehouse_stays_null(self):
        employee = Employee.objects.create(code="EMP-1", name="Employee 1")

        self.assertIsNone(employee.warehouse_id)

    def test_carrier_company_without_warehouse_stays_null(self):
        carrier = CarrierCompany.objects.create(name="Carrier 1", manager="Manager 1")

        self.assertIsNone(carrier.warehouse_id)


class CustomerTenantConstraintTests(TestCase):
    def setUp(self):
        self.owner = Owner.objects.create(name="Customer Owner", code="CUSTOWN1")
        self.other_owner = Owner.objects.create(
            name="Other Customer Owner",
            code="CUSTOWN2",
        )
        self.salesperson = get_user_model().objects.create_user(username="customer-salesperson")

    def test_customer_code_is_unique_per_owner_but_reusable_across_owners(self):
        Customer.objects.create(
            owner=self.owner,
            salesperson=self.salesperson,
            code="CUSTOMER-001",
            name="First customer",
        )
        other_owner_customer = Customer.objects.create(
            owner=self.other_owner,
            salesperson=self.salesperson,
            code="CUSTOMER-001",
            name="Other owner's customer",
        )

        with self.assertRaises(ValidationError):
            with transaction.atomic():
                Customer.objects.create(
                    owner=self.owner,
                    salesperson=self.salesperson,
                    code="CUSTOMER-001",
                    name="Duplicate customer",
                )

        self.assertIsNotNone(other_owner_customer.pk)
        self.assertEqual(Customer.objects.count(), 2)
        # The same uniqueness is enforced by MySQL even when model validation is bypassed.
        with self.assertRaises(IntegrityError), transaction.atomic():
            OwnerCustomerBinding.objects.bulk_create(
                [
                    OwnerCustomerBinding(
                        owner=self.owner,
                        customer=other_owner_customer,
                        code="CUSTOMER-001",
                        salesperson=self.salesperson,
                    )
                ]
            )

    def test_blank_external_codes_are_normalized_and_do_not_collide(self):
        first = Customer.objects.create(
            owner=self.owner,
            salesperson=self.salesperson,
            code="CUSTOMER-002",
            name="Blank external code one",
            external_code="   ",
        )
        second = Customer.objects.create(
            owner=self.owner,
            salesperson=self.salesperson,
            code="CUSTOMER-003",
            name="Blank external code two",
            external_code="",
        )

        self.assertIsNone(first.external_code)
        self.assertIsNone(second.external_code)
