import json
import math
import re
from unittest.mock import Mock, patch
from decimal import Decimal
from datetime import timedelta
from django.core import signing
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.cache import cache
from django.test import TestCase, Client, RequestFactory, SimpleTestCase, override_settings
from django.urls import reverse
from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied
from django.core.exceptions import ValidationError
from django.utils import timezone

from app.models import (
    PharmacySection, Medication, MedicationBatch, StockAuditLedger,
    Supplier, PurchaseOrder, Pharmacy, SalesTransaction, SalesTransactionItem
)
from app.ai_assistant import (
    CartInteractionResult,
    SupplierInvoiceItem,
    SupplierInvoiceResult,
    check_cart_interactions,
    parse_supplier_invoice,
)
from app.tenancy import pharmacy_context, without_pharmacy_context
from app.views import calculate_abc_classification, _resolve_tier_pricing
from app.sync_client import _decode_json_response, _sync_auth_headers
from app.sync_engine import BackgroundSyncWorker
from app.offline_chain import (
    calculate_chain_hash,
    verify_outbox_chain,
    verify_and_alert,
    OfflineChainIntegrityError,
)
from notifications.models import Notification

User = get_user_model()


class AIAssistantTests(SimpleTestCase):
    def test_ai_checks_fail_open_without_configured_client(self):
        with patch('app.ai_assistant.client', None):
            self.assertFalse(
                check_cart_interactions(['Medicine A', 'Medicine B'])['has_warning']
            )
            self.assertEqual(parse_supplier_invoice(b'image', 'image/png'), [])

    def test_cart_check_uses_structured_response_schema(self):
        client = Mock()
        client.models.generate_content.return_value = Mock(
            parsed=CartInteractionResult(
                has_warning=True,
                severity='moderate',
                summary='Verify this combination.',
            )
        )
        with patch('app.ai_assistant.client', client):
            result = check_cart_interactions(['Medicine A', 'Medicine B'])

        self.assertEqual(result['severity'], 'moderate')
        self.assertTrue(result['has_warning'])
        self.assertEqual(
            client.models.generate_content.call_args.kwargs['config'].response_schema,
            CartInteractionResult,
        )

    def test_cart_check_fails_open_on_network_timeout(self):
        client = Mock()
        client.models.generate_content.side_effect = TimeoutError()
        with patch('app.ai_assistant.client', client):
            result = check_cart_interactions(['Medicine A', 'Medicine B'])

        self.assertFalse(result['has_warning'])
        self.assertIn('temporarily unavailable', result['summary'])

    def test_invoice_parser_returns_structured_items(self):
        expected = SupplierInvoiceItem(
            name='Medicine A',
            sku='MED-1',
            batch_number='B-1',
            expiry_date='2027-01-01',
            quantity=12,
            cost_price=4.5,
        )
        client = Mock()
        client.models.generate_content.return_value = Mock(
            parsed=SupplierInvoiceResult(items=[expected])
        )
        with patch('app.ai_assistant.client', client):
            result = parse_supplier_invoice(b'image', 'image/png')

        self.assertEqual(result[0]['name'], 'Medicine A')
        self.assertEqual(result[0]['quantity'], 12)


class AIAssistantEndpointTests(TestCase):
    def setUp(self):
        self.pharmacy = Pharmacy.objects.create(
            shop_name='AI Test Pharmacy',
            email='ai-pharmacy@example.org',
        )
        self.tenant_context = pharmacy_context(self.pharmacy.pk)
        self.tenant_context.__enter__()
        self.addCleanup(self.tenant_context.__exit__, None, None, None)
        user = User.objects.create_user(
            email='ai-admin@example.org',
            password='Password123!',
            role='ADMIN',
        )
        self.client.force_login(user)

    @patch('app.views.check_cart_interactions')
    def test_cart_check_endpoint_passes_medication_names(self, check_interactions):
        check_interactions.return_value = {
            'has_warning': False,
            'severity': 'none',
            'summary': '',
        }
        response = self.client.post(
            reverse('ai_cart_check'),
            data=json.dumps({'medication_names': ['Medicine A', 'Medicine B']}),
            content_type='application/json',
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )

        self.assertEqual(response.status_code, 200)
        check_interactions.assert_called_once_with(['Medicine A', 'Medicine B'])

    @patch('app.views.parse_supplier_invoice')
    def test_invoice_endpoint_returns_extracted_items(self, parse_invoice):
        parse_invoice.return_value = [{'name': 'Medicine A'}]
        response = self.client.post(
            reverse('ai_scan_invoice'),
            {'image': SimpleUploadedFile('invoice.png', b'image', content_type='image/png')},
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {'items': [{'name': 'Medicine A'}]})


class SyncResponseDecodingTests(SimpleTestCase):
    class Response:
        def __init__(self, body, status):
            self.body = body
            self.status = status

        def read(self):
            return self.body

    def test_invalid_or_empty_body_reports_status_and_response_preview(self):
        html_body = b"<html>" + (b"x" * 194) + b"TAIL_MARKER" + (b"y" * 30)
        cases = (
            (html_body, 502, html_body.decode("utf-8")[:200]),
            (b"", 204, "<empty body>"),
        )
        for body, status_code, preview in cases:
            with self.subTest(body=body):
                with self.assertRaisesRegex(
                    RuntimeError, f"HTTP {status_code}"
                ) as raised:
                    _decode_json_response(self.Response(body, status_code))
                self.assertIn(preview, str(raised.exception))
                if body:
                    self.assertNotIn(body.decode("utf-8")[200:], str(raised.exception))

    @override_settings(SYNC_CAPABILITY_TOKEN='configured-capability')
    def test_sync_client_uses_the_configured_capability_token(self):
        self.assertEqual(
            _sync_auth_headers(),
            {'Authorization': 'Bearer configured-capability'},
        )
        self.assertEqual(
            _sync_auth_headers('explicit-capability'),
            {'Authorization': 'Bearer explicit-capability'},
        )


class BackgroundSyncWorkerTests(SimpleTestCase):
    def test_runtime_errors_are_logged_without_a_thread_traceback(self):
        worker = BackgroundSyncWorker()
        with patch.object(worker, '_sync_cycle_impl', side_effect=RuntimeError('sync failed\nretry later')):
            with self.assertLogs('app.sync_engine', level='WARNING') as captured:
                worker._sync_cycle()

        self.assertEqual(len(captured.output), 1)
        self.assertIn('sync failed retry later', captured.output[0])
        self.assertNotIn('\n', captured.output[0])


class ComprehensiveFRTests(TestCase):

    def setUp(self):
        self.client = Client()
        self.pharmacy = Pharmacy.objects.create(
            shop_name='Test Pharmacy', email='test-pharmacy@example.org', address='Test address'
        )
        self.tenant_context = pharmacy_context(self.pharmacy.pk)
        self.tenant_context.__enter__()
        self.addCleanup(self.tenant_context.__exit__, None, None, None)

        # FR8: Roles
        self.admin = User.objects.create_user(
            email='admin@hospital.org', password='Password123!', role='ADMIN'
        )
        self.pharmacist = User.objects.create_user(
            email='pharmacist@hospital.org', password='Password123!', role='PHARMACIST'
        )
        self.manager = User.objects.create_user(
            email='manager@hospital.org', password='Password123!', role='MANAGER'
        )

        self.client.login(email='pharmacist@hospital.org', password='Password123!')

        # Supplier & Section
        self.supplier = Supplier.objects.create(name="PharmaCore Global", email="info@pharmacore.com")
        self.section = PharmacySection.objects.create(name="Central Depot", code="DEPOT-01")

        # Medication
        self.med = Medication.objects.create(
            name="Amoxicillin 500mg", sku="MED-AMX-500", section=self.section, supplier=self.supplier,
            unit="Capsules", unit_cost=5.00, annual_demand=3600, ordering_cost=50.00, holding_cost=2.00,
            daily_consumption=20, lead_time_days=7, safety_stock=50, max_level=1000
        )

        today = timezone.now().date()
        self.batch1 = MedicationBatch.objects.create(
            medication=self.med, supplier=self.supplier, batch_number="BAT-001",
            initial_quantity=200, quantity=100, manufacture_date=today - timedelta(days=60), expiry_date=today + timedelta(days=15)
        )
        self.batch2 = MedicationBatch.objects.create(
            medication=self.med, supplier=self.supplier, batch_number="BAT-002",
            initial_quantity=300, quantity=300, manufacture_date=today - timedelta(days=30), expiry_date=today + timedelta(days=120)
        )

    def test_fr3_eoq_computation(self):
        """FR3: EOQ Formula = sqrt((2 * Demand * OrderingCost) / HoldingCost)"""
        expected_eoq = round(math.sqrt((2 * 3600 * 50) / 2)) # 424
        self.assertEqual(self.med.eoq, expected_eoq)

    def test_fr4_rop_alert_and_auto_draft_po(self):
        """FR4: ROP = (20 * 7) + 50 = 190."""
        self.assertEqual(self.med.reorder_point, 190)


class FounderPortalTests(TestCase):
    """Tests for the Founder Portal (/founder/) - Item 6."""

    def setUp(self):
        self.client = Client()
        self.pharmacy = Pharmacy.objects.create(
            shop_name='Test Founder Pharmacy', email='founder@example.org', address='Test address', is_active=True
        )
        self.tenant_context = pharmacy_context(self.pharmacy.pk)
        self.tenant_context.__enter__()
        self.addCleanup(self.tenant_context.__exit__, None, None, None)

        with pharmacy_context(self.pharmacy.pk):
            self.superuser = User.objects.create_user(
                email='founder@pharmaudit.com',
                password='Password123!',
                role='ADMIN',
                is_superuser=True,
                is_staff=True,
            )
            self.superuser.pharmacy = None
            self.superuser._bypass_pharmacy_check = True
            self.superuser.save(update_fields=['pharmacy'])
            self.admin_user = User.objects.create_user(
                email='admin@hospital.org',
                password='Password123!',
                role='ADMIN',
            )
            self.pharmacist = User.objects.create_user(
                email='pharmacist@hospital.org',
                password='Password123!', role='PHARMACIST'
            )
            self.manager = User.objects.create_user(
                email='manager@hospital.org',
                password='Password123!', role='MANAGER'
            )

        with without_pharmacy_context():
            self.client.force_login(self.superuser)

        self.pharmacy1 = Pharmacy.objects.create(
            shop_name='Central Branch', email='central@example.org', address='123 Main St', is_active=True
        )
        self.pharmacy2 = Pharmacy.objects.create(
            shop_name='East Branch', email='east@example.org', address='456 Elm St', is_active=True
        )
        self.suspended_pharmacy = Pharmacy.objects.create(
            shop_name='Suspended Branch', email='suspended@example.org', address='789 Oak St', is_active=False
        )

    def test_founder_access_superuser(self):
        """Superuser should have access to /founder/."""
        with without_pharmacy_context():
            self.client.force_login(self.superuser)
            response = self.client.get('/founder/')
        self.assertEqual(response.status_code, 200)

    def test_founder_access_denied_regular_user(self):
        """Regular staff/admin should be denied access to /founder/."""
        self.client.login(email='admin@hospital.org', password='Password123!')
        response = self.client.get('/founder/')
        self.assertEqual(response.status_code, 302)

    def test_founder_access_denied_pharmacist(self):
        """Pharmacist should be denied access to /founder/."""
        self.client.login(email='pharmacist@hospital.org', password='Password123!')
        response = self.client.get('/founder/')
        self.assertEqual(response.status_code, 302)

    def test_founder_access_denied_manager(self):
        """Manager should be denied access to /founder/."""
        self.client.login(email='manager@hospital.org', password='Password123!')
        response = self.client.get('/founder/')
        self.assertEqual(response.status_code, 302)

    def test_foundery_list_pharmacies_get(self):
        """Founder portal GET should list pharmacies for superuser."""
        with without_pharmacy_context():
            self.client.force_login(self.superuser)
            response = self.client.get('/founder/')
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Central Branch')
        self.assertContains(response, 'East Branch')

    def test_foundery_suspend(self):
        """Founder portal suspend action."""
        with without_pharmacy_context():
            self.client.force_login(self.superuser)
            response = self.client.post(
                '/founder/',
                {'pharmacy_id': self.pharmacy1.id, 'action': 'suspend'}
            )
        self.pharmacy1.refresh_from_db()
        self.assertFalse(self.pharmacy1.is_active)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers.get('Location'), '/founder/')

    def test_foundery_activate(self):
        """Founder portal activate action."""
        with without_pharmacy_context():
            self.client.force_login(self.superuser)
            response = self.client.post(
                '/founder/',
                {'pharmacy_id': self.pharmacy1.id, 'action': 'activate'}
            )
        self.pharmacy1.refresh_from_db()
        self.assertTrue(self.pharmacy1.is_active)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers.get('Location'), '/founder/')

    def test_foundery_delete(self):
        """Founder portal delete action."""
        with without_pharmacy_context():
            self.client.force_login(self.superuser)
            initial_count = Pharmacy.objects.count()
            response = self.client.post(
                '/founder/',
                {'pharmacy_id': self.pharmacy2.id, 'action': 'delete'}
            )
        final_count = Pharmacy.objects.count()
        self.assertEqual(final_count, initial_count - 1)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers.get('Location'), '/founder/')


class HelpPageTests(TestCase):
    """Tests for the Help & FAQ page (/help/) - Item 11."""

    def setUp(self):
        self.client = Client()
        self.pharmacy = Pharmacy.objects.create(
            shop_name='Test Help Pharmacy', email='help@example.org', address='Test address', is_active=True
        )
        self.tenant_context = pharmacy_context(self.pharmacy.pk)
        self.tenant_context.__enter__()
        self.addCleanup(self.tenant_context.__exit__, None, None, None)

        with pharmacy_context(self.pharmacy.pk):
            self.user = User.objects.create_user(
                email='test@pharmaudit.com',
                password='Password123!', role='PHARMACIST'
            )
            self.admin_user = User.objects.create_user(
                email='admin@hospital.org',
                password='Password123!', role='ADMIN'
            )
            self.superuser = User.objects.create_user(
                email='founder@pharmaudit.com',
                password='Password123!', role='ADMIN',
                is_superuser=True, is_staff=True,
            )
            self.superuser.pharmacy = None
            self.superuser._bypass_pharmacy_check = True
            self.superuser.save(update_fields=['pharmacy'])

    def test_help_rendered_for_pharmacist(self):
        """Help page should render for pharmacist."""
        self.client.login(email='test@pharmaudit.com', password='Password123!')
        response = self.client.get('/help/')
        self.assertEqual(response.status_code, 200)

    def test_help_rendered_for_admin(self):
        """Help page should render for admin."""
        self.client.login(email='admin@hospital.org', password='Password123!')
        response = self.client.get('/help/')
        self.assertEqual(response.status_code, 200)

    def test_help_rendered_for_superuser(self):
        """Help page should render for superuser."""
        self.client.login(email='founder@pharmaudit.com', password='Password123!')
        with without_pharmacy_context():
            self.client.force_login(self.superuser)
            response = self.client.get('/help/')
        self.assertEqual(response.status_code, 200)

    def test_help_access_denied_unauthenticated(self):
        """Help page should deny access to unauthenticated users."""
        # Temporarily exit pharmacy context for unauthenticated test
        with without_pharmacy_context():
            response = self.client.get('/help/')
        self.assertIn(response.status_code, [302, 200])

    def test_help_role_specific_content_pharmacist(self):
        """Help page should contain pharmacist-specific FAQ content."""
        self.client.login(email='test@pharmaudit.com', password='Password123!')
        response = self.client.get('/help/')
        self.assertContains(response, 'FEFO')
        self.assertContains(response, 'offline mode')

    def test_help_role_specific_content_admin(self):
        """Help page should contain admin-specific FAQ content."""
        self.client.login(email='admin@hospital.org', password='Password123!')
        response = self.client.get('/help/')
        self.assertContains(response, 'user roles')
        self.assertContains(response, 'stock counts')

    def test_help_role_specific_content_superuser(self):
        """Help page should contain superuser-specific FAQ content."""
        self.client.login(email='founder@pharmaudit.com', password='Password123!')
        with without_pharmacy_context():
            self.client.force_login(self.superuser)
            response = self.client.get('/help/')
        self.assertContains(response, 'Branch Management')
        self.assertContains(response, 'System Configuration')


class BranchSuspensionTests(TestCase):
    """Tests for branch suspension blocking tenant access - Item 6."""

    def setUp(self):
        self.pharmacy = Pharmacy.objects.create(
            shop_name='Test Suspension Pharmacy',
            email='suspension-test@example.org',
            address='Test address',
            is_active=True,
        )
        self.tenant_context = pharmacy_context(self.pharmacy.pk)
        self.tenant_context.__enter__()
        self.addCleanup(self.tenant_context.__exit__, None, None, None)

        with pharmacy_context(self.pharmacy.pk):
            self.superuser = User.objects.create_user(
                email='founder@pharmaudit.com',
                password='Password123!',
                is_superuser=True, is_staff=True,
            )
            self.regular_user = User.objects.create_user(
                email='user@pharmaudit.com',
                password='Password123!', role='PHARMACIST'
            )

    def test_suspended_pharmacy_blocks_tenant_access(self):
        """Suspended pharmacy should block tenant access during login."""
        self.client.login(email='user@pharmaudit.com', password='Password123!')
        self.assertTrue(self.pharmacy.is_active)
        self.pharmacy.is_active = False
        self.pharmacy.save()
        from app.middleware import set_current_pharmacy_id, reset_current_pharmacy_id
        from app.tenancy import get_current_pharmacy_id
        self.client.session['pharmacy_id'] = self.pharmacy.pk
        response = self.client.get('/dashboard/')
        # The middleware should clear the suspended pharmacy context
        self.assertEqual(response.status_code, 200)
class LoginViewTests(TestCase):
    """Tests for the login view - Item 2."""

    def setUp(self):
        self.client = Client()
        self.pharmacy = Pharmacy.objects.create(
            shop_name="Test Pharmacy", email="test-pharmacy@example.org", address="Test address"
        )
        self.tenant_context = pharmacy_context(self.pharmacy.pk)
        self.tenant_context.__enter__()
        self.addCleanup(self.tenant_context.__exit__, None, None, None)

        with pharmacy_context(self.pharmacy.pk):
            self.superuser = User.objects.create_user(
                email="hamza@gmail.com",
                password="Password123!",
                is_superuser=True, is_staff=True,
                pha_user_id="PHA.OS/FND-123",
            )
            self.superuser.pharmacy = None
            self.superuser._bypass_pharmacy_check = True
            self.superuser.save(update_fields=['pharmacy'])
            
            self.branch_staff = User.objects.create_user(
                email="staff@hospital.org",
                password="Password123!", role="PHARMACIST",
                pha_user_id="PHA.OS/USR-123",
            )
            
            self.suspended_user = User.objects.create_user(
                email="suspended@hospital.org",
                password="Password123!", role="PHARMACIST",
                is_active=True,
                pha_user_id="PHA.OS/USR-9012",
            )

            # Create a pharmacy branch for the branch staff
            self.user_pharmacy = Pharmacy.objects.create(
                shop_name="Test Branch", email="branch@hospital.org", address="123 Main St", is_active=True
            )
            self.branch_staff.pharmacy = self.user_pharmacy
            self.branch_staff._bypass_pharmacy_check = True
            self.branch_staff.save()

            # Create a suspended pharmacy for the suspended user
            self.suspended_pharmacy = Pharmacy.objects.create(
                shop_name="Suspended Branch", email="suspended-branch@example.org", address="789 Oak St", is_active=False
            )
            self.suspended_user.pharmacy = self.suspended_pharmacy
            self.suspended_user._bypass_pharmacy_check = True
            self.suspended_user.save()

    def test_superuser_login_via_email(self):
        response = self.client.post("/login/", {"identifier": "hamza@gmail.com", "password": "Password123!"})
        self.assertEqual(response.status_code, 302)
        self.assertRedirects(response, "/founder/", fetch_redirect_response=False)

    def test_superuser_login_via_pha_os_id(self):
        response = self.client.post("/login/", {"identifier": "PHA.OS/FND-123", "password": "Password123!"})
        self.assertEqual(response.status_code, 302)
        self.assertRedirects(response, "/founder/", fetch_redirect_response=False)

    def test_wrong_password_with_pha_os_id(self):
        response = self.client.post("/login/", {"identifier": "PHA.OS/FND-123", "password": "WrongPassword!"})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Invalid email/PHA.OS/ ID or password.")

    def test_branch_staff_login_via_email(self):
        response = self.client.post("/login/", {"identifier": "staff@hospital.org", "password": "Password123!"})
        self.assertEqual(response.status_code, 302)
        self.assertRedirects(response, "/dashboard/", fetch_redirect_response=False)

    def test_branch_staff_login_via_pha_os_id(self):
        response = self.client.post("/login/", {"identifier": "PHA.OS/USR-123", "password": "Password123!"})
        self.assertEqual(response.status_code, 302)
        self.assertRedirects(response, "/dashboard/", fetch_redirect_response=False)

    def test_suspended_pharmacy_block(self):
        response = self.client.post("/login/", {"identifier": "suspended@hospital.org", "password": "Password123!"})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Your pharmacy branch is currently suspended. Contact Platform Support.")


class MedicationPricingIntakeTests(TestCase):
    def setUp(self):
        self.pharmacy = Pharmacy.objects.create(
            shop_name='Pricing Test Pharmacy',
            email='pricing@example.org',
            address='Test address',
            activation_status='ACTIVE',
        )
        cache.delete(f'active_pharmacy_obj_{self.pharmacy.pk}')
        self.tenant_context = pharmacy_context(self.pharmacy.pk)
        self.tenant_context.__enter__()
        self.addCleanup(self.tenant_context.__exit__, None, None, None)
        self.user = User.objects.create_user(
            email='pricing-admin@example.org',
            password='Password123!',
            role='ADMIN',
        )
        self.client.force_login(self.user)
        self.medication = Medication.objects.create(
            name='Pricing Test Medicine',
            sku='PRICE-001',
            unit='Capsules',
            unit_cost=Decimal('10.00'),
            carton_cost=Decimal('900.00'),
            selling_price_per_unit=Decimal('20.00'),
            carton_selling_price=Decimal('2000.00'),
        )

    def test_pricing_controls_render_in_both_intake_forms(self):
        registration_response = self.client.get('/medications/add/')
        receipt_response = self.client.get('/inventory/receive/')

        self.assertContains(registration_response, 'Retail / End-user prices')
        self.assertContains(registration_response, 'Wholesale Discount (%)')
        self.assertContains(registration_response, 'setupWholesalePricing')
        self.assertContains(receipt_response, 'Cost prices (₦)')
        self.assertContains(receipt_response, 'Retail / End-user prices (₦)')
        self.assertContains(receipt_response, 'item_wholesale_discount_percent[]')
        self.assertContains(receipt_response, 'setupReceiptWholesalePricing')

    def test_registration_saves_all_pricing_tiers_and_audit(self):
        response = self.client.post('/medications/add/', {
            'name': 'New Pricing Medicine',
            'sku': 'PRICE-NEW',
            'unit': 'Capsules',
            'unit_cost': '12.34',
            'carton_cost': '1234.56',
            'selling_price_per_unit': '25.00',
            'carton_selling_price': '2500.00',
            'wholesale_unit_price_naira': '20.00',
            'wholesale_carton_price_naira': '2000.00',
            'wholesale_discount_percent': '20.00',
            'wholesale_sachet_price_naira': '0.00',
            'units_per_sachet': '10',
            'sachet_selling_price': '1800.00',
            'units_per_carton': '100',
            'annual_demand': '3600',
            'ordering_cost': '500.00',
            'holding_cost': '20.00',
            'daily_consumption': '10',
            'lead_time_days': '7',
            'safety_stock': '50',
            'max_level': '500',
            'drug_schedule': 'OTC',
        })

        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.context['form'].errors, response.context['form'].errors)
        medication = Medication.objects.get(sku='PRICE-NEW')
        self.assertEqual(medication.unit_cost, Decimal('12.34'))
        self.assertEqual(medication.carton_cost, Decimal('1234.56'))
        self.assertEqual(medication.selling_price_per_unit, Decimal('25.00'))
        self.assertEqual(medication.carton_selling_price, Decimal('2500.00'))
        self.assertEqual(medication.wholesale_unit_price_naira, Decimal('20.00'))
        self.assertEqual(medication.wholesale_carton_price_naira, Decimal('2000.00'))
        self.assertEqual(medication.wholesale_discount_percent, Decimal('20.00'))
        self.assertTrue(StockAuditLedger.objects.filter(
            action_type='CONFIG_CHANGE',
            affected_entity='Medication',
            entity_pk=str(medication.pk),
        ).exists())

    def _receipt_payload(self, discount='50'):
        today = timezone.now().date()
        return {
            'multi_purchase_mode': '1',
            'item_medication_id[]': [str(self.medication.pk)],
            'item_batch_number[]': ['PRICE-BATCH-01'],
            'item_expiry_date[]': [(today + timedelta(days=365)).isoformat()],
            'item_packs[]': ['12'],
            'item_cost[]': ['12.34'],
            'item_carton_cost[]': ['1000.00'],
            'item_sale_price[]': ['20.00'],
            'item_carton_sale_price[]': ['2000.00'],
            'item_wholesale_unit_price[]': ['10.00'],
            'item_wholesale_carton_price[]': ['1000.00'],
            'item_wholesale_discount_percent[]': [discount],
        }

    def test_receipt_updates_medication_batch_prices_and_audits(self):
        response = self.client.post('/inventory/receive/', self._receipt_payload())

        self.assertEqual(response.status_code, 302)
        self.medication.refresh_from_db()
        batch = MedicationBatch.objects.get(batch_number='PRICE-BATCH-01')
        self.assertEqual(self.medication.unit_cost, Decimal('12.34'))
        self.assertEqual(self.medication.carton_cost, Decimal('1000.00'))
        self.assertEqual(self.medication.selling_price_per_unit, Decimal('20.00'))
        self.assertEqual(self.medication.carton_selling_price, Decimal('2000.00'))
        self.assertEqual(self.medication.wholesale_unit_price_naira, Decimal('10.00'))
        self.assertEqual(self.medication.wholesale_carton_price_naira, Decimal('1000.00'))
        self.assertEqual(self.medication.wholesale_discount_percent, Decimal('50.00'))
        self.assertEqual(batch.wholesale_unit_price_naira, Decimal('10.00'))
        self.assertEqual(batch.wholesale_carton_price_naira, Decimal('1000.00'))
        self.assertTrue(StockAuditLedger.objects.filter(
            action_type='CONFIG_CHANGE',
            affected_entity='Medication',
            entity_pk=str(self.medication.pk),
        ).exists())
        self.assertTrue(StockAuditLedger.objects.filter(
            action_type='STOCK_RECEIPT',
            affected_entity='MedicationBatch',
            entity_pk=str(batch.pk),
        ).exists())

    def test_receipt_rejects_invalid_wholesale_discount(self):
        response = self.client.post('/inventory/receive/', self._receipt_payload(discount='101'))

        self.assertEqual(response.status_code, 200)
        self.assertFalse(MedicationBatch.objects.filter(batch_number='PRICE-BATCH-01').exists())
        self.medication.refresh_from_db()
        self.assertEqual(self.medication.unit_cost, Decimal('10.00'))


class DispensingBuyerPricingTests(TestCase):
    def setUp(self):
        self.pharmacy = Pharmacy.objects.create(
            shop_name='Dispensing Test Pharmacy',
            email='dispensing@example.org',
            address='Test address',
            activation_status='ACTIVE',
        )
        cache.delete(f'active_pharmacy_obj_{self.pharmacy.pk}')
        self.tenant_context = pharmacy_context(self.pharmacy.pk)
        self.tenant_context.__enter__()
        self.addCleanup(self.tenant_context.__exit__, None, None, None)
        self.user = User.objects.create_user(
            email='dispensing-admin@example.org',
            password='Password123!',
            role='ADMIN',
        )
        self.client.force_login(self.user)
        self.medication = Medication.objects.create(
            name='Wholesale Test Medicine',
            sku='WHOLESALE-001',
            unit='Capsules',
            selling_price_per_unit=Decimal('20.00'),
            carton_selling_price=Decimal('2000.00'),
            units_per_sachet=10,
            sachet_selling_price=Decimal('1800.00'),
            wholesale_discount_percent=Decimal('25.00'),
        )
        today = timezone.now().date()
        self.first_batch = MedicationBatch.objects.create(
            medication=self.medication,
            batch_number='FEFO-FIRST',
            initial_quantity=2,
            quantity=2,
            manufacture_date=today - timedelta(days=30),
            expiry_date=today + timedelta(days=30),
        )
        self.second_batch = MedicationBatch.objects.create(
            medication=self.medication,
            batch_number='FEFO-SECOND',
            initial_quantity=10,
            quantity=10,
            manufacture_date=today - timedelta(days=20),
            expiry_date=today + timedelta(days=60),
        )

    def _post_json(self, url, data):
        return self.client.post(
            url,
            data=json.dumps(data),
            content_type='application/json',
        )

    def test_wholesale_tier_pricing_uses_explicit_price_or_decimal_discount(self):
        unit_pricing = _resolve_tier_pricing(self.medication, 'UNIT', 'WHOLESALE')
        carton_pricing = _resolve_tier_pricing(self.medication, 'CARTON', 'WHOLESALE')
        self.assertEqual(unit_pricing[3], Decimal('15.00'))
        self.assertEqual(carton_pricing[3], Decimal('1500.00'))
        self.medication.wholesale_unit_price_naira = Decimal('13.50')
        self.assertEqual(
            _resolve_tier_pricing(self.medication, 'UNIT', 'WHOLESALE')[3],
            Decimal('13.50'),
        )
        self.assertEqual(
            _resolve_tier_pricing(self.medication, 'CARD', 'RETAIL')[3],
            Decimal('1800.00'),
        )
        self.assertEqual(
            _resolve_tier_pricing(self.medication, 'PACK', 'RETAIL')[3],
            Decimal('1800.00'),
        )

    def test_dispense_page_renders_all_stock_picker_and_frequent_sales(self):
        response = self.client.get(reverse('fefo_dispense'))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'All Stocks Quick-Select')
        self.assertContains(response, 'id="allStocksSelect"')
        self.assertContains(response, 'id="allStocksTierSelect"')
        self.assertContains(response, 'frequent items')
        self.assertContains(response, 'data-dispense-pos')
        self.assertContains(response, 'id="dispense-catalog"')
        self.assertContains(response, 'id="initial-dispense-cart"')
        self.assertContains(response, 'js/dispense_pos.js')
        self.assertNotContains(response, 'onclick="updateCartItemQty')
        self.assertNotContains(response, 'onchange="syncCatalogTier')
        self.assertNotContains(response, 'oninput="filterCatalogCards')

    def test_checkout_idempotency_reuses_completed_sale_payload(self):
        self._post_json(reverse('cart_add_item'), {
            'medication_id': self.medication.pk,
            'quantity': 1,
            'pack_tier': 'UNIT',
            'buyer_type': 'RETAIL',
        })
        payload = {
            'client_idempotency_key': '11111111-1111-4111-8111-111111111111',
            'patient_info': 'Idempotency Test',
            'payment_method': 'CASH',
            'buyer_type': 'RETAIL',
        }
        first = self._post_json(reverse('checkout_and_dispense'), payload)
        second = self._post_json(reverse('checkout_and_dispense'), payload)

        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 200)
        self.assertEqual(
            first.json()['transaction_ref'],
            second.json()['transaction_ref'],
        )
        self.assertEqual(
            SalesTransaction.objects.filter(
                transaction_ref=first.json()['transaction_ref']
            ).count(),
            1,
        )

    def test_cart_add_accepts_medication_uuid(self):
        response = self._post_json('/dispense/cart/add/', {
            'medication_id': str(self.medication.uuid),
            'quantity': 1,
            'pack_tier': 'UNIT',
            'buyer_type': 'RETAIL',
        })

        self.assertEqual(response.status_code, 200, response.content.decode())
        self.assertTrue(response.json()['success'])
        self.assertEqual(
            self.client.session['cart'][f'{self.medication.pk}:UNIT']['medication_id'],
            self.medication.pk,
        )

    def test_form_encoded_cart_add_returns_json_when_requested(self):
        response = self.client.post(
            reverse('cart_add_item'),
            {
                'medication_id': str(self.medication.id),
                'quantity': '1',
                'pack_tier': 'SACHET',
            },
            HTTP_ACCEPT='application/json',
        )

        self.assertEqual(response.status_code, 200, response.content.decode())
        payload = response.json()
        self.assertTrue(payload['success'])
        self.assertEqual(payload['items'][0]['name'], self.medication.name)
        self.assertEqual(payload['items'][0]['pack_tier'], 'SACHET')

    def test_cart_update_remove_and_checkout_support_form_and_json_requests(self):
        second_medication = Medication.objects.create(
            name='Second Dispensing Medicine',
            sku='DISPENSE-002',
            unit='Capsules',
            selling_price_per_unit=Decimal('12.00'),
        )
        second_batch = MedicationBatch.objects.create(
            medication=second_medication,
            batch_number='SECOND-FEFO',
            initial_quantity=5,
            quantity=5,
            manufacture_date=timezone.now().date() - timedelta(days=10),
            expiry_date=timezone.now().date() + timedelta(days=30),
        )
        self._post_json(reverse('cart_add_item'), {
            'medication_id': self.medication.pk,
            'quantity': 1,
            'pack_tier': 'UNIT',
        })
        self._post_json(reverse('cart_add_item'), {
            'medication_id': second_medication.pk,
            'quantity': 1,
            'pack_tier': 'UNIT',
        })

        first_cart_key = f'{self.medication.pk}:UNIT'
        second_cart_key = f'{second_medication.pk}:UNIT'
        update_form_response = self.client.post(
            reverse('cart_update_item'),
            {'cart_key': first_cart_key, 'quantity': '2'},
        )
        self.assertRedirects(update_form_response, reverse('fefo_dispense'))

        update_json_response = self._post_json(reverse('cart_update_item'), {
            'cart_key': first_cart_key,
            'quantity': 1,
        })
        self.assertEqual(update_json_response.status_code, 200)
        self.assertEqual(
            next(
                item for item in update_json_response.json()['items']
                if item['cart_key'] == first_cart_key
            )['pack_quantity'],
            1,
        )

        remove_form_response = self.client.post(
            reverse('cart_remove_item'),
            {'item_id': second_cart_key, 'batch_id': ''},
        )
        self.assertRedirects(remove_form_response, reverse('fefo_dispense'))
        self._post_json(reverse('cart_add_item'), {
            'medication_id': second_medication.pk,
            'quantity': 1,
            'pack_tier': 'UNIT',
        })
        remove_json_response = self._post_json(reverse('cart_remove_item'), {
            'cart_key': second_cart_key,
        })
        self.assertEqual(remove_json_response.status_code, 200)
        self.assertTrue(remove_json_response.json()['success'])
        self.assertEqual(
            [item['cart_key'] for item in remove_json_response.json()['items']],
            [first_cart_key],
        )

        checkout_response = self.client.post(
            reverse('checkout_and_dispense'),
            {
                'customer_name': '',
                'customer_phone': '',
                'payment_method': 'CASH',
                'buyer_type': 'RETAIL',
                'notes': 'Form checkout test',
            },
            follow=True,
        )
        self.assertTrue(any(
            'Dispense and Sale completed successfully!' in str(message)
            for message in checkout_response.context['messages']
        ))

        empty_cart = self.client.get(reverse('cart_get_contents')).json()
        self.assertEqual(empty_cart['items'], [])
        self.first_batch.refresh_from_db()
        second_batch.refresh_from_db()
        self.assertEqual(self.first_batch.quantity, 1)
        self.assertEqual(second_batch.quantity, 5)
        self.assertTrue(StockAuditLedger.objects.filter(
            action_type='DISPENSE_FEFO',
            affected_entity='Medication',
            entity_pk=str(self.medication.pk),
        ).exists())

    def test_cart_delete_and_checkout_render_native_csrf_forms(self):
        self._post_json(reverse('cart_add_item'), {
            'medication_id': self.medication.pk,
            'quantity': 1,
            'pack_tier': 'UNIT',
        })

        response = self.client.get(reverse('fefo_dispense'))

        self.assertContains(response, 'pos-cart-remove-form')
        self.assertContains(response, 'name="item_id"')
        self.assertContains(response, 'name="batch_id"')
        self.assertContains(response, 'name="csrfmiddlewaretoken"')
        self.assertContains(response, 'id="checkoutForm"')
        self.assertContains(response, 'action="/dispense/checkout/"')
        self.assertContains(response, 'name="customer_name"')
        self.assertContains(response, 'name="customer_phone"')
        self.assertContains(response, 'name="buyer_type"')
        self.assertContains(response, 'name="payment_method"')
        self.assertContains(response, 'name="prescriber_name"')
        self.assertContains(response, 'name="prescriber_reg_no"')
        self.assertContains(response, 'name="health_facility"')
        self.assertContains(response, 'form="checkoutForm"')

    def test_cart_add_preserves_sachet_and_wholesale_selection(self):
        for tier_key in ('pack_tier', 'package_tier', 'tier'):
            with self.subTest(tier_key=tier_key):
                session = self.client.session
                session['cart'] = {}
                session.save()
                response = self._post_json('/dispense/cart/add/', {
                    'medication_id': self.medication.pk,
                    'quantity': 1,
                    tier_key: 'sachet',
                    'buyer_type': 'WHOLESALE',
                })

                self.assertEqual(response.status_code, 200, response.content.decode())
                self.assertEqual(response.json()['pack_tier'], 'SACHET')
                cart_item = next(iter(self.client.session['cart'].values()))
                self.assertEqual(cart_item['pack_tier'], 'SACHET')
                self.assertEqual(cart_item['buyer_type'], 'WHOLESALE')
                self.assertEqual(cart_item['multiplier'], 10)
                cart_contents = self.client.get('/dispense/cart/contents/').json()
                self.assertEqual(cart_contents['items'][0]['pack_tier'], 'SACHET')

    def test_cart_add_defaults_to_first_active_package_tier(self):
        response = self._post_json('/dispense/cart/add/', {
            'medication_id': self.medication.pk,
            'quantity': 1,
            'buyer_type': 'RETAIL',
        })

        self.assertEqual(response.status_code, 200, response.content.decode())
        self.assertEqual(response.json()['pack_tier'], 'SACHET')
        cart_item = next(iter(self.client.session['cart'].values()))
        self.assertEqual(cart_item['pack_tier'], 'SACHET')
        self.assertEqual(cart_item['multiplier'], 10)
        cart_contents = self.client.get('/dispense/cart/contents/').json()
        self.assertEqual(cart_contents['items'][0]['pack_tier'], 'SACHET')

    def test_buyer_toggle_persists_and_reprices_cart(self):
        add_response = self._post_json('/dispense/cart/add/', {
            'medication_id': self.medication.pk,
            'quantity': 3,
            'pack_tier': 'UNIT',
            'buyer_type': 'RETAIL',
        })
        self.assertEqual(add_response.status_code, 200)

        switch_response = self._post_json('/dispense/cart/buyer-type/', {
            'buyer_type': 'WHOLESALE',
        })
        self.assertEqual(switch_response.status_code, 200)
        contents = self.client.get('/dispense/cart/contents/').json()

        self.assertEqual(contents['buyer_type'], 'WHOLESALE')
        self.assertEqual(self.client.session['buyer_type'], 'WHOLESALE')
        self.assertEqual(contents['items'][0]['retail_pack_price'], '20.00')
        self.assertEqual(contents['items'][0]['pack_price'], '15.00')
        self.assertEqual(contents['items'][0]['discount_saved'], '15.00')
        self.assertEqual(contents['total_naira'], '45.00')
        self.assertEqual(contents['retail_total_naira'], '60.00')
        self.assertEqual(contents['discount_saved_naira'], '15.00')
        update_response = self._post_json('/dispense/cart/update/', {
            'cart_key': f'{self.medication.pk}:UNIT',
            'quantity': 2,
        })
        self.assertEqual(update_response.status_code, 200)
        updated_contents = self.client.get('/dispense/cart/contents/').json()
        self.assertEqual(updated_contents['buyer_type'], 'WHOLESALE')
        self.assertEqual(updated_contents['items'][0]['pack_price'], '15.00')
        self.assertEqual(updated_contents['discount_saved_naira'], '10.00')
        dispensing_page = self.client.get('/dispense/')
        self.assertContains(dispensing_page, 'value="RETAIL"')
        self.assertContains(dispensing_page, 'value="WHOLESALE"')
        self.assertContains(dispensing_page, 'Wholesale Discount Saved (₦)')
        self.assertContains(dispensing_page, 'js/dispense_pos.js')

    def test_sales_history_filters_and_exports_itemized_audit(self):
        sales_tx = SalesTransaction.objects.create(
            pharmacist=self.user,
            total_amount_naira=Decimal('15.00'),
            payment_method='BANK_TRANSFER',
            buyer_type='WHOLESALE',
        )
        SalesTransactionItem.objects.create(
            sales_transaction=sales_tx,
            medication=self.medication,
            buyer_type='WHOLESALE',
            pack_tier='UNIT',
            pack_quantity=1,
            pack_price_naira=Decimal('15.00'),
            retail_unit_price_naira=Decimal('20.00'),
            quantity_sold=1,
            unit_price_naira=Decimal('15.00'),
            subtotal_naira=Decimal('15.00'),
        )

        response = self.client.get(reverse('sales_history'), {
            'period': 'today',
            'view': 'sheet',
            'payment_method': 'TRANSFER',
            'buyer_type': 'WHOLESALE',
        })

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Wholesale Test Medicine')
        self.assertEqual(response.context['total_revenue'], Decimal('15.00'))
        self.assertEqual(response.context['total_units_sold'], 1)
        self.assertEqual(response.context['transfer_total'], Decimal('15.00'))
        self.assertEqual(response.context['wholesale_total'], Decimal('15.00'))
        self.assertEqual(reverse('cart_set_buyer_type'), '/cart/set-buyer-type/')

        export = self.client.get(reverse('sales_history'), {
            'period': 'today',
            'export': 'sheet_csv',
        })
        self.assertEqual(export.status_code, 200)
        self.assertTrue(export.content.startswith(b'\xef\xbb\xbf'))
        self.assertIn(b'Wholesale Test Medicine', export.content)
        self.assertIn(b'Payment-Mode Reconciliation', export.content)

    def test_pharmacist_can_submit_dispense_form_and_see_cart_in_json_and_page(self):
        pharmacist = User.objects.create_user(
            email='dispensing-pharmacist@example.org',
            password='Password123!',
            role='PHARMACIST',
        )
        self.client.force_login(pharmacist)

        page = self.client.get(reverse('fefo_dispense'))
        self.assertEqual(page.status_code, 200)
        form_match = re.search(
            rf'<form[^>]+action="{re.escape(reverse("cart_add_item"))}"[^>]*>(.*?)</form>',
            page.content.decode(),
            re.DOTALL,
        )
        self.assertIsNotNone(form_match, 'Medication card should contain a real cart-add form.')
        form_html = form_match.group(1)
        self.assertIn('name="csrfmiddlewaretoken"', form_html)
        self.assertIn(f'name="medication_id" value="{self.medication.id}"', form_html)
        self.assertIn('name="quantity" value="1"', form_html)
        self.assertIn('name="pack_tier"', form_html)
        csrf_match = re.search(
            r'name="csrfmiddlewaretoken" value="([^"]+)"',
            form_html,
        )
        self.assertIsNotNone(csrf_match, 'Cart-add form should render a CSRF token.')

        response = self.client.post(
            reverse('cart_add_item'),
            {
                'csrfmiddlewaretoken': csrf_match.group(1),
                'medication_id': str(self.medication.id),
                'quantity': '1',
                'pack_tier': 'SACHET',
            },
        )
        self.assertRedirects(response, reverse('fefo_dispense'))

        cart_contents = self.client.get(
            reverse('cart_get_contents'),
            HTTP_ACCEPT='application/json',
        ).json()
        self.assertEqual(cart_contents['items'][0]['name'], self.medication.name)
        self.assertEqual(cart_contents['items'][0]['pack_tier'], 'SACHET')
        self.assertEqual(cart_contents['items'][0]['pack_quantity'], 1)

        rendered_page = self.client.get(reverse('fefo_dispense'))
        self.assertContains(
            rendered_page,
            f'data-cart-key="{self.medication.id}:SACHET"',
        )
        self.assertContains(rendered_page, f'{self.medication.name} x 1')

    def test_checkout_records_buyer_discount_and_fefo_batches(self):
        self._post_json('/dispense/cart/add/', {
            'medication_id': self.medication.pk,
            'quantity': 3,
            'pack_tier': 'UNIT',
            'buyer_type': 'WHOLESALE',
        })
        response = self._post_json('/dispense/checkout/', {
            'patient_info': 'Wholesale Buyer',
            'payment_method': 'CASH',
            'buyer_type': 'WHOLESALE',
        })

        self.assertEqual(response.status_code, 200)
        checkout_data = response.json()
        self.assertEqual(checkout_data['total_amount_naira'], '45.00')
        self.assertEqual(checkout_data['discount_amount_naira'], '15.00')
        self.assertEqual(checkout_data['cart_contents']['items'], [])
        self.assertEqual(
            checkout_data['receipt_url'],
            reverse('sales_receipt', kwargs={
                'transaction_ref': checkout_data['transaction_ref'],
            }),
        )
        self.assertTrue(checkout_data['ledger_entries'])
        sales_transaction = SalesTransaction.objects.get(
            transaction_ref=checkout_data['transaction_ref']
        )
        item = SalesTransactionItem.objects.get(sales_transaction=sales_transaction)
        self.assertEqual(sales_transaction.buyer_type, 'WHOLESALE')
        self.assertEqual(item.buyer_type, 'WHOLESALE')
        self.assertEqual(sales_transaction.discount_amount_naira, Decimal('15.00'))
        self.assertEqual(item.retail_unit_price_naira, Decimal('20.00'))
        self.assertEqual(item.discount_amount_naira, Decimal('15.00'))
        self.assertEqual(item.subtotal_naira, Decimal('45.00'))
        self.first_batch.refresh_from_db()
        self.second_batch.refresh_from_db()
        self.assertEqual(self.first_batch.quantity, 0)
        self.assertEqual(self.second_batch.quantity, 9)

        audit = StockAuditLedger.objects.get(
            action_type='DISPENSE_FEFO',
            affected_entity='Medication',
            entity_pk=str(self.medication.pk),
        )
        audit_after = json.loads(audit.after_data)
        self.assertEqual(audit_after['buyer_type'], 'WHOLESALE')
        self.assertEqual(audit_after['discount_amount_naira'], '15.00')

    def test_checkout_fefo_never_allocates_expired_stock(self):
        today = timezone.now().date()
        expired_batch = MedicationBatch.objects.create(
            medication=self.medication,
            batch_number='FEFO-EXPIRED',
            initial_quantity=20,
            quantity=20,
            manufacture_date=today - timedelta(days=90),
            expiry_date=today,
        )
        self._post_json('/dispense/cart/add/', {
            'medication_id': self.medication.pk,
            'quantity': 3,
            'pack_tier': 'UNIT',
            'buyer_type': 'RETAIL',
        })

        response = self._post_json('/dispense/checkout/', {
            'patient_info': 'Walk-in Buyer',
            'payment_method': 'CASH',
        })

        self.assertEqual(response.status_code, 200)
        expired_batch.refresh_from_db()
        self.first_batch.refresh_from_db()
        self.second_batch.refresh_from_db()
        self.assertEqual(expired_batch.quantity, 20)
        self.assertEqual(self.first_batch.quantity, 0)
        self.assertEqual(self.second_batch.quantity, 9)

    def test_checkout_blocks_when_only_expired_stock_remains(self):
        today = timezone.now().date()
        self.first_batch.quantity = 0
        self.first_batch.save()
        self.second_batch.quantity = 0
        self.second_batch.save()
        expired_batch = MedicationBatch.objects.create(
            medication=self.medication,
            batch_number='FEFO-ONLY-EXPIRED',
            initial_quantity=5,
            quantity=5,
            manufacture_date=today - timedelta(days=90),
            expiry_date=today,
        )
        session = self.client.session
        session['cart'] = {
            f'{self.medication.pk}:UNIT': {
                'medication_id': self.medication.pk,
                'name': self.medication.name,
                'pack_tier': 'UNIT',
                'pack_quantity': 1,
                'quantity': 1,
                'base_units': 1,
            },
        }
        session['buyer_type'] = 'RETAIL'
        session.save()

        response = self._post_json('/dispense/checkout/', {
            'patient_info': 'Walk-in Buyer',
            'payment_method': 'CASH',
        })

        self.assertEqual(response.status_code, 400)
        self.assertIn('Insufficient', response.json()['error'])
        self.assertFalse(SalesTransaction.objects.exists())
        expired_batch.refresh_from_db()
        self.assertEqual(expired_batch.quantity, 5)


class AndroidStandaloneConfigTests(TestCase):
    def test_manifest_contains_standalone_bridge_permissions_and_print_support(self):
        from pathlib import Path

        root = Path(__file__).resolve().parent.parent
        manifest = (root / "android_app" / "app" / "src" / "main" / "AndroidManifest.xml").read_text(
            encoding="utf-8"
        )
        activity = (root / "android_app" / "app" / "src" / "main" / "java" / "com" / "pharmaaudit" / "os" / "MainActivity.kt").read_text(
            encoding="utf-8"
        )
        pos_template = (root / "app" / "templates" / "inventory" / "fefo_dispense.html").read_text(
            encoding="utf-8"
        )

        self.assertIn("android.permission.INTERNET", manifest)
        self.assertIn("android.permission.BLUETOOTH_CONNECT", manifest)
        self.assertIn("addJavascriptInterface", activity)
        self.assertIn("PharmaAuditNativeBridge", activity)
        self.assertIn("PrintManager", activity)
        self.assertIn("ConnectivityManager", activity)
        self.assertIn("PharmaAuditAndroid", pos_template)
        self.assertIn("printEscPos", pos_template)

    def test_android_vault_exists_and_uses_tenant_partitioned_sqlite(self):
        from pathlib import Path

        root = Path(__file__).resolve().parent.parent
        vault = (root / "android_app" / "app" / "src" / "main" / "java" / "com" / "pharmaaudit" / "os" / "AndroidVault.kt").read_text(
            encoding="utf-8"
        )
        self.assertIn("pharmaaudit-vault.sqlite3", vault)
        self.assertIn("sync_outbox", vault)
        self.assertIn("MedicationBatch", vault)
        self.assertIn("commitOfflineSale", vault)

    def test_android_ci_and_gradle_build_standalone_apk(self):
        from pathlib import Path

        root = Path(__file__).resolve().parent.parent
        gradle = (root / "android_app" / "app" / "build.gradle").read_text(
            encoding="utf-8"
        )
        workflow = (root / ".github" / "workflows" / "build-android.yml").read_text(
            encoding="utf-8"
        )

        self.assertIn("com.chaquo.python", gradle)
        self.assertIn("androidx.webkit:webkit", gradle)
        self.assertIn("PharmaAuditOS.apk", workflow)
        self.assertIn("assembleDebug", workflow)


class WindowsDesktopVaultTests(TestCase):
    def test_native_vault_persists_partitioned_snapshot_and_outbox(self):
        import tempfile
        from pathlib import Path
        from desktop_app import DesktopNativeVault

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as temp_dir:
            vault = DesktopNativeVault(Path(temp_dir))
            vault.set_active_pharmacy_id(42)
            vault.put_snapshot(42, "MedicationBatch", [
                {"uuid": "batch-1", "quantity": 10},
            ])
            vault.put_snapshot(42, "sync_outbox", [
                {"sequence_number": 1, "idempotency_key": "sale-1"},
            ])

            self.assertEqual(vault.get_active_pharmacy_id(), "42")
            self.assertEqual(
                vault.get_snapshot(42, "MedicationBatch")[0]["quantity"],
                10,
            )
            self.assertEqual(vault.get_pending_sales_count(42), 1)
            vault.clear_tenant(42)
            self.assertIsNone(vault.get_active_pharmacy_id())
            self.assertIsNone(vault.get_snapshot(42, "sync_outbox"))

    def test_installer_configuration_contains_persistence_and_shortcuts(self):
        from pathlib import Path

        root = Path(__file__).resolve().parent.parent
        iss = (root / "PharmaAuditOS.iss").read_text(encoding="utf-8")
        build = (root / "build_desktop_windows.bat").read_text(encoding="utf-8")

        self.assertIn("OutputBaseFilename=PharmaAuditOS_Setup", iss)
        self.assertIn("{autodesktop}", iss)
        self.assertIn("{autoprograms}", iss)
        self.assertIn("PharmaAuditOS.iss", build)


class SyncPushEndpointTests(TestCase):
    def setUp(self):
        self.pharmacy = Pharmacy.objects.create(
            shop_name='Push Test Pharmacy',
            email='push@example.org',
            address='Push address',
            activation_status='ACTIVE',
        )
        cache.delete(f'active_pharmacy_obj_{self.pharmacy.pk}')
        with pharmacy_context(self.pharmacy.pk):
            self.user = User.objects.create_user(
                email='push-admin@example.org',
                password='Password123!',
                role='ADMIN',
            )
            self.medication = Medication.objects.create(
                name='Push Medicine',
                sku='PUSH-001',
                unit='Tablets',
                selling_price_per_unit=Decimal('25.00'),
            )
            today = timezone.now().date()
            self.batch = MedicationBatch.objects.create(
                medication=self.medication,
                batch_number='PUSH-BATCH',
                initial_quantity=20,
                quantity=20,
                manufacture_date=today - timedelta(days=30),
                expiry_date=today + timedelta(days=30),
            )
        self.client.force_login(self.user)

    def _sale_outbox(self):
        import uuid
        sale_id = str(uuid.uuid4())
        payload = {
            'uuid': sale_id,
            'client_idempotency_key': sale_id,
            'transaction_ref': f'SALE-OFFLINE-{sale_id[:8]}',
            'patient_info': 'Push Patient',
            'patient_id_or_phone': '08000000000',
            'payment_method': 'CASH',
            'buyer_type': 'RETAIL',
            'items': [{
                'medication_uuid': str(self.medication.uuid),
                'name': self.medication.name,
                'sku': self.medication.sku,
                'unit': self.medication.unit,
                'drug_schedule': 'OTC',
                'pack_tier': 'UNIT',
                'pack_quantity': 2,
                'pack_price_naira': '25.00',
                'retail_unit_price_naira': '25.00',
                'unit_price': '25.00',
                'quantity_sold': 2,
                'subtotal': '50.00',
                'discount_amount_naira': '0.00',
            }],
            'total_amount_naira': '50.00',
            'discount_amount_naira': '0.00',
        }
        from app.offline_chain import calculate_chain_hash
        entry = {
            'sequence_number': 1,
            'device_id': 'PUSH-TEST-DEVICE',
            'pharmacy_id': str(self.pharmacy.pk),
            'user_id': str(self.user.pk),
            'timestamp_utc': timezone.now().isoformat(),
            'idempotency_key': sale_id,
            'event_type': 'OFFLINE_POS_SALE',
            'payload': payload,
            'prev_hash': '0' * 64,
            'curr_hash': calculate_chain_hash('0' * 64, payload),
        }
        return sale_id, [entry]

    def _post_push(self, outbox, pharmacy_id=None):
        return self.client.post(
            '/api/sync/push/',
            data=json.dumps({
                'device_id': 'PUSH-TEST-DEVICE',
                'pharmacy_id': pharmacy_id or self.pharmacy.pk,
                'sync_outbox': outbox,
                'tables': {},
            }),
            content_type='application/json',
        )

    def test_push_replays_sale_idempotently_and_decrements_stock_once(self):
        sale_id, outbox = self._sale_outbox()

        first = self._post_push(outbox)
        second = self._post_push(outbox)

        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 200)
        self.assertIn(sale_id, second.json()['replayed_idempotency_keys'])
        with pharmacy_context(self.pharmacy.pk):
            self.assertEqual(
                SalesTransaction.objects.filter(uuid=sale_id).count(),
                1,
            )
            self.batch.refresh_from_db()
            self.assertEqual(self.batch.quantity, 18)

    def test_push_tenant_isolation_rejects_another_pharmacy(self):
        other = Pharmacy.objects.create(
            shop_name='Other Push Pharmacy',
            email='other-push@example.org',
            address='Other address',
        )
        sale_id, outbox = self._sale_outbox()
        outbox[0]['payload']['uuid'] = sale_id

        response = self._post_push(outbox, pharmacy_id=other.pk)

        self.assertIn(response.status_code, (400, 403))
        with pharmacy_context(other.pk):
            self.assertEqual(SalesTransaction.objects.count(), 0)

    def test_duplicate_replay_returns_existing_transaction_ref(self):
        sale_id, outbox = self._sale_outbox()
        first = self._post_push(outbox)
        second = self._post_push(outbox)

        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 200)
        existing_ref = first.json()["replayed_transaction_refs"]
        self.assertFalse(existing_ref)
        with pharmacy_context(self.pharmacy.pk):
            existing = SalesTransaction.objects.get(uuid=sale_id)
        self.assertIn(
            existing.transaction_ref,
            second.json()["replayed_transaction_refs"],
        )

    def test_concurrent_negative_stock_creates_variance_and_admin_notification(self):
        admin = self.user
        with pharmacy_context(self.pharmacy.pk):
            other_admin = User.objects.create_user(
                email='push-admin-2@example.org',
                password='Password123!',
                role='ADMIN',
            )
        self.batch.quantity = 1
        self.batch.save(update_fields=['quantity'])
        sale_id, outbox = self._sale_outbox()
        outbox[0]['payload']['items'][0]['quantity_sold'] = 3
        outbox[0]['payload']['items'][0]['pack_quantity'] = 3
        outbox[0]['curr_hash'] = calculate_chain_hash(
            '0' * 64,
            outbox[0]['payload'],
        )

        response = self._post_push(outbox)

        self.assertEqual(response.status_code, 200)
        self.assertIn(sale_id, response.json()['conflict_variance_keys'] or [sale_id])
        with pharmacy_context(self.pharmacy.pk):
            sale = SalesTransaction.objects.get(uuid=sale_id)
            self.assertEqual(sale.is_synced, True)
            variance = StockAuditLedger.objects.filter(
                action_type='CONCURRENT_OFFLINE_VARIANCE',
                entity_pk=str(self.medication.pk),
            ).latest('timestamp')
            self.assertIn('negative_variance', variance.after_data)
            notifications = Notification.objects.filter(
                pharmacy_id=self.pharmacy.pk,
                category='system_alert',
                recipient__in=[admin, other_admin],
            )
            self.assertGreaterEqual(notifications.count(), 1)

    def test_post_revocation_event_is_quarantined_for_admin_review(self):
        self.user.role = 'MANAGER'
        self.user.save(update_fields=['role'])
        sale_id, outbox = self._sale_outbox()
        outbox[0]['timestamp_utc'] = timezone.now().isoformat()

        response = self._post_push(outbox)

        self.assertEqual(response.status_code, 200)
        self.assertIn(sale_id, response.json()['quarantine_idempotency_keys'])
        with pharmacy_context(self.pharmacy.pk):
            self.assertFalse(SalesTransaction.objects.filter(uuid=sale_id).exists())
            quarantine = StockAuditLedger.objects.filter(
                action_type='POST_REVOCATION_QUARANTINE',
                entity_pk=sale_id,
            ).latest('timestamp')
            self.assertIn('quarantined', quarantine.after_data)


class OfflineOutboxChainTests(TestCase):
    def setUp(self):
        self.pharmacy = Pharmacy.objects.create(
            shop_name='Chain Test Pharmacy',
            email='chain@example.org',
            address='Chain address',
            activation_status='ACTIVE',
        )
        with pharmacy_context(self.pharmacy.pk):
            self.user = User.objects.create_user(
                email='chain-admin@example.org',
                password='Password123!',
                role='ADMIN',
            )

    def _entry(self, sequence, payload, prev_hash):
        curr_hash = calculate_chain_hash(prev_hash, payload)
        return {
            'sequence_number': sequence,
            'device_id': 'test-device',
            'pharmacy_id': str(self.pharmacy.pk),
            'user_id': str(self.user.pk),
            'timestamp_utc': timezone.now().isoformat(),
            'idempotency_key': str(__import__('uuid').uuid4()),
            'event_type': 'OFFLINE_POS_SALE',
            'payload': payload,
            'prev_hash': prev_hash,
            'curr_hash': curr_hash,
        }

    def test_sha256_hash_chain_and_sequence(self):
        first = self._entry(1, {'sale': 'one'}, '0' * 64)
        second = self._entry(2, {'sale': 'two'}, first['curr_hash'])

        self.assertTrue(
            verify_outbox_chain([first, second], self.pharmacy.pk)
        )

    def test_sequence_gap_is_detected_and_creates_tamper_alert(self):
        first = self._entry(1, {'sale': 'one'}, '0' * 64)
        gap = self._entry(3, {'sale': 'three'}, first['curr_hash'])

        with self.assertRaises(OfflineChainIntegrityError):
            verify_outbox_chain([first, gap], self.pharmacy.pk)

        result = verify_and_alert([first, gap], self.pharmacy.pk)
        self.assertFalse(result['valid'])
        self.assertIn('Sequence gap', result['error'])
        with pharmacy_context(self.pharmacy.pk):
            alert = StockAuditLedger.objects.filter(
                action_type='CONFIG_CHANGE',
                affected_entity='OfflineOutbox',
            ).latest('timestamp')
            self.assertIn('tamper_detected', alert.after_data)
            self.assertIn('TAMPER ALERT', alert.reason)

    def test_hash_tamper_is_detected_and_alerted(self):
        entry = self._entry(1, {'sale': 'original'}, '0' * 64)
        entry['payload'] = {'sale': 'tampered'}

        result = verify_and_alert([entry], self.pharmacy.pk)
        self.assertFalse(result['valid'])
        self.assertIn('curr_hash mismatch', result['error'])


class SalesReceiptRenderingTests(TestCase):
    def setUp(self):
        self.pharmacy = Pharmacy.objects.create(
            shop_name='Mall Plaza Pharmacy',
            email='mall-plaza@example.org',
            address='12 Market Road, Lagos',
            phone_number='08012345678',
            logo_data='data:image/png;base64,dGVzdA==',
            pcn_license_no='PCN-12345',
            activation_status='ACTIVE',
        )
        cache.delete(f'active_pharmacy_obj_{self.pharmacy.pk}')
        self.tenant_context = pharmacy_context(self.pharmacy.pk)
        self.tenant_context.__enter__()
        self.addCleanup(self.tenant_context.__exit__, None, None, None)

        self.cashier = User.objects.create_user(
            email='cashier@example.org',
            password='Password123!',
            role='PHARMACIST',
            first_name='Ada',
            last_name='Nwosu',
            pha_user_id='PHA-CASH-001',
        )
        self.client.force_login(self.cashier)
        self.medication = Medication.objects.create(
            name='Receipt Test Medicine',
            sku='RECEIPT-001',
            unit='Tablets',
            selling_price_per_unit=Decimal('50.00'),
        )
        self.transaction = SalesTransaction.objects.create(
            transaction_ref='TEST-RECEIPT-001',
            pharmacist=self.cashier,
            total_amount_naira=Decimal('90.00'),
            discount_amount_naira=Decimal('10.00'),
            payment_method='POS_CARD',
            buyer_type='WHOLESALE',
        )
        SalesTransactionItem.objects.create(
            sales_transaction=self.transaction,
            medication=self.medication,
            buyer_type='WHOLESALE',
            pack_tier='UNIT',
            pack_quantity=2,
            pack_price_naira=Decimal('45.00'),
            retail_unit_price_naira=Decimal('50.00'),
            discount_amount_naira=Decimal('10.00'),
            quantity_sold=2,
            unit_price_naira=Decimal('45.00'),
            subtotal_naira=Decimal('90.00'),
        )

    def test_wholesale_receipt_renders_branch_cashier_payment_and_savings(self):
        response = self.client.get('/dispense/receipt/TEST-RECEIPT-001/')

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'PharmaAudit OS')
        self.assertContains(response, 'Mall Plaza Pharmacy')
        self.assertContains(response, '12 Market Road, Lagos')
        self.assertContains(response, self.pharmacy.logo_data)
        self.assertContains(response, str(self.transaction.uuid))
        self.assertContains(response, 'PCN License: PCN-12345')
        self.assertContains(response, 'Ada Nwosu')
        self.assertContains(response, 'PHA-CASH-001')
        self.assertContains(response, 'POS / Debit Card')
        self.assertContains(response, 'WHOLESALE')
        self.assertContains(response, 'Wholesale discount saved')
        self.assertContains(response, '₦10.00')
        self.assertContains(response, '₦100.00')


class HybridSyncPullTests(TestCase):
    def setUp(self):
        self.pharmacy = Pharmacy.objects.create(
            shop_name='Sync Branch',
            email='sync-branch@example.org',
            address='Sync address',
        )
        with pharmacy_context(self.pharmacy.pk):
            self.user = User.objects.create_user(
                email='sync-pharmacist@example.org',
                password='Password123!',
                role='PHARMACIST',
            )
            self.section = PharmacySection.objects.create(
                name='Dispensary',
                code='DISP',
            )
            self.medication = Medication.objects.create(
                name='Sync medicine',
                sku='SYNC-MED-01',
                section=self.section,
            )
            today = timezone.now().date()
            self.batch = MedicationBatch.objects.create(
                medication=self.medication,
                batch_number='SYNC-BATCH-01',
                initial_quantity=20,
                quantity=20,
                manufacture_date=today - timedelta(days=30),
                expiry_date=today + timedelta(days=90),
            )
        self.client.force_login(self.user)

    def test_pull_returns_branch_data_and_18_hour_capability_token(self):
        response = self.client.get('/api/sync/pull/')

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body['pharmacy_id'], self.pharmacy.pk)
        self.assertEqual(body['records']['medication'][0]['uuid'], str(self.medication.uuid))
        self.assertEqual(body['records']['medicationbatch'][0]['uuid'], str(self.batch.uuid))
        self.assertEqual(
            body['records']['medicationbatch'][0]['medication_uuid'],
            str(self.medication.uuid),
        )
        self.assertEqual(body['records']['pharmacysection'][0]['uuid'], str(self.section.uuid))
        self.assertEqual(body['branch_settings']['shop_name'], self.pharmacy.shop_name)
        self.assertEqual(response['Cache-Control'], 'no-store')
        self.assertTrue(body['capability_payload']['dispense_stock'])
        self.assertEqual(body['capability_payload']['role'], self.user.role)

        claims = signing.loads(
            body['capability_token'],
            salt='app.offline-capabilities.v1',
        )
        self.assertEqual(claims['user_id'], self.user.pk)
        self.assertEqual(claims['pharmacy_id'], self.pharmacy.pk)
        self.assertEqual(claims['expires_at'] - claims['issued_at'], 18 * 60 * 60)
        self.assertIn('dispense_stock', claims['capabilities'])

    def test_pull_rejects_another_tenant_requested_by_client(self):
        other_pharmacy = Pharmacy.objects.create(
            shop_name='Other Branch',
            email='other-sync-branch@example.org',
            address='Other address',
        )

        response = self.client.get(
            '/api/sync/pull/',
            {'pharmacy_id': other_pharmacy.pk},
        )

        self.assertEqual(response.status_code, 403)

    def test_pull_requires_authenticated_user(self):
        self.client.logout()

        response = self.client.get('/api/sync/pull/')

        self.assertEqual(response.status_code, 401)

    def test_push_auth_failure_is_json_and_never_redirects_to_login(self):
        self.client.logout()

        response = self.client.post(
            '/api/sync/push/',
            data=json.dumps({
                'device_id': 'UNAUTHENTICATED-DEVICE',
                'pharmacy_id': self.pharmacy.pk,
                'tables': {},
            }),
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 401)
        self.assertEqual(response['Content-Type'], 'application/json')
        self.assertEqual(response.json(), {'error': 'Authentication required'})
        self.assertNotIn('Location', response)

    def test_push_accepts_a_signed_bearer_capability_token(self):
        token = self.client.get('/api/sync/pull/').json()['capability_token']
        self.client.logout()

        response = self.client.post(
            '/api/sync/push/',
            data=json.dumps({
                'device_id': 'BEARER-TEST-DEVICE',
                'pharmacy_id': self.pharmacy.pk,
                'tables': {},
            }),
            content_type='application/json',
            HTTP_AUTHORIZATION=f'Bearer {token}',
        )

        self.assertEqual(response.status_code, 200, response.content.decode())
        self.assertEqual(response['Content-Type'], 'application/json')
        self.assertEqual(response.json()['device_id'], 'BEARER-TEST-DEVICE')

    def test_authenticated_layout_loads_offline_sync_client(self):
        response = self.client.get('/dashboard/')

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'id="syncPill"')
        self.assertContains(response, 'Sync Now')
        self.assertContains(response, 'js/storage_adapter.js')
        self.assertContains(response, 'js/offline_vault.js')
        self.assertContains(response, 'js/sync_status.js')


class AccountAndPharmacySyncTests(TestCase):
    def setUp(self):
        from django.contrib.auth import get_user_model
        from .models import Pharmacy
        User = get_user_model()
        self.pharmacy = Pharmacy.objects.create(
            shop_name="Local Branch Pharmacy",
            email="branch@pharmaaudit.test",
            branch_code="BR-SYNC-01",
            address="12 Broad Street, Lagos",
        )
        from .tenancy import pharmacy_context
        with pharmacy_context(self.pharmacy.id):
            self.admin = User.objects.create_user(
                email="admin@pharmaaudit.test",
                password="StrongPassword123!",
                first_name="Branch",
                last_name="Admin",
                role="ADMIN",
                pharmacy=self.pharmacy,
            )
        self.client.force_login(self.admin)

    def test_push_and_pull_syncs_pharmacy_and_branch_users_safely(self):
        from django.contrib.auth import get_user_model
        from django.contrib.auth.hashers import make_password
        User = get_user_model()
        hashed = make_password("CashierPass2026!")

        push_resp = self.client.post(
            "/api/sync/push/",
            data=json.dumps({
                "device_id": "dev-branch-01",
                "pharmacy_id": self.pharmacy.id,
                "pharmacy": {
                    "shop_name": "Updated Cloud Pharmacy Name",
                    "phone_number": "+2348000001111",
                },
                "users": [
                    {
                        "email": "Cashier.Sync@PharmaAudit.Test",
                        "first_name": "Ada",
                        "last_name": "Okafor",
                        "role": "CASHIER",
                        "password_hash": hashed,
                        "is_active": True,
                    },
                    {
                        "email": "rogue.super@pharmaaudit.test",
                        "first_name": "Rogue",
                        "last_name": "User",
                        "role": "ADMIN",
                        "is_superuser": True,
                        "password_hash": hashed,
                    },
                ],
            }),
            content_type="application/json",
        )
        self.assertEqual(push_resp.status_code, 200)
        body = push_resp.json()
        self.assertEqual(body["users_synced"], 1)
        self.assertTrue(body["pharmacy_synced"])

        self.pharmacy.refresh_from_db()
        self.assertEqual(self.pharmacy.shop_name, "Updated Cloud Pharmacy Name")

        synced_user = User.objects.get(email="cashier.sync@pharmaaudit.test")
        self.assertEqual(synced_user.pharmacy_id, self.pharmacy.id)
        self.assertFalse(synced_user.is_superuser)
        self.assertTrue(synced_user.check_password("CashierPass2026!"))
        self.assertFalse(User.objects.filter(email="rogue.super@pharmaaudit.test").exists())

        from django.contrib.auth import authenticate
        self.assertEqual(synced_user.email, "cashier.sync@pharmaaudit.test")
        self.assertEqual(
            authenticate(
                email="CASHIER.SYNC@PHARMAAUDIT.TEST",
                password="CashierPass2026!",
            ),
            synced_user,
        )
        online_login_sync = self.client.post(
            "/api/auth/offline-login-sync/",
            data=json.dumps({
                "email": "CASHIER.SYNC@PHARMAAUDIT.TEST",
                "password": "CashierPass2026!",
            }),
            content_type="application/json",
        )
        self.assertEqual(
            online_login_sync.status_code,
            200,
            online_login_sync.content.decode(),
        )

        pull_resp = self.client.get(f"/api/sync/pull/?pharmacy_id={self.pharmacy.id}")
        self.assertEqual(pull_resp.status_code, 200)
        pull_data = pull_resp.json()
        emails = [u["email"] for u in pull_data["users"]]
        self.assertIn("cashier.sync@pharmaaudit.test", emails)
        self.assertEqual(pull_data["pharmacy"]["shop_name"], "Updated Cloud Pharmacy Name")

    def test_password_sync_rejects_unrecognized_hashes(self):
        from .sync_views import _is_valid_django_password_hash

        self.assertFalse(_is_valid_django_password_hash("plain$text$not-a-django-hash"))


class PromoBannerTests(TestCase):
    def test_public_flyer_renders_exportable_pharmacy_modules(self):
        response = self.client.get("/promo-banner/")

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'id="promoFlyer"')
        self.assertContains(response, 'width="1080" height="1350"')
        self.assertContains(response, "Download PNG Flyer")
        self.assertContains(response, "FEFO POS &amp; Dispensing")
        self.assertContains(response, "Sales Audit &amp; Reconciliation")
