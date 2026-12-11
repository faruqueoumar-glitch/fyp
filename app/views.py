from django.conf import settings as django_settings
from .sync_views import pull_cloud_account_to_local, _load_saved_cloud_token, bootstrap_offline_account_to_cloud
import csv
from django.views.decorators.http import require_POST
import json
import secrets
import os
from functools import wraps
from datetime import date, datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP
from django.conf import settings
from django.contrib import messages
from django.views.decorators.cache import never_cache
from django.contrib.auth import authenticate, login, logout, get_user_model
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator, EmptyPage, PageNotAnInteger
from django.db import transaction
from django.db.models import Q, Sum, F, Count, Min
from django.http import HttpResponse, HttpResponseBadRequest, JsonResponse
from django.middleware.csrf import get_token
from django.shortcuts import render, redirect, get_object_or_404
from django.urls import reverse
from django.utils import timezone

from .forms import (
    LoginForm, RegisterForm, MedicationForm, GoodsReceiptForm,
    TenantAwarePasswordResetForm,
    FEFODispenseForm, StockAdjustmentForm, PurchaseOrderForm, SupplierForm, PharmacySectionForm
)
from .ai_assistant import check_cart_interactions, parse_supplier_invoice
from .models import (
    PharmacySection, Medication, MedicationBatch, StockAuditLedger,
    Supplier, PurchaseOrder, PurchaseOrderItem, SalesTransaction, SalesTransactionItem
)
from .tenancy import get_current_pharmacy_id, pharmacy_context
from notifications.notification_services import NotificationService

User = get_user_model()


def require_permission(permission_name):
    """Decorator to explicitly enforce role-based access permissions."""
    def decorator(view_func):
        @wraps(view_func)
        def _wrapped_view(request, *args, **kwargs):
            if not request.user.is_authenticated:
                return redirect('login')
            if not request.user.has_permission(permission_name):
                # If AJAX request, return JsonResponse with 403 status
                if request.headers.get('x-requested-with') == 'XMLHttpRequest' or request.content_type == 'application/json':
                    return JsonResponse({
                        'success': False,
                        'error': f"Access Denied. You do not have the required permission: '{permission_name}'."
                    }, status=403)
                messages.error(
                    request,
                    f"Access Denied. Your role ({request.user.get_role_display()}) does not have permission to access this resource ({permission_name})."
                )
                return redirect('dashboard')
            return view_func(request, *args, **kwargs)
        return _wrapped_view
    return decorator


def log_audit_trail(request, action_type, affected_entity, entity_pk, before_data, after_data, reason=""):
    if get_current_pharmacy_id() is None:
        return
    """FR2: Helper function to record immutable audit trail entries."""
    user_id = request.user.email if (request and request.user and request.user.is_authenticated) else "system"
    ip = request.META.get('REMOTE_ADDR') if request else None
    
    return StockAuditLedger.objects.create(
        user_identity=user_id,
        action_type=action_type,
        affected_entity=affected_entity,
        entity_pk=str(entity_pk),
        before_data=json.dumps(before_data, default=str),
        after_data=json.dumps(after_data, default=str),
        ip_address=ip,
        reason=reason
    )


MEDICATION_PRICE_FIELDS = (
    'unit_cost',
    'carton_cost',
    'selling_price_per_unit',
    'carton_selling_price',
    'wholesale_unit_price_naira',
    'wholesale_carton_price_naira',
    'wholesale_discount_percent',
)


def _update_medication_prices(request, medication, pricing, reason):
    before_data = {}
    after_data = {}
    changed_fields = []
    for field in MEDICATION_PRICE_FIELDS:
        value = pricing.get(field)
        if value is not None and value != getattr(medication, field):
            before_data[field] = getattr(medication, field)
            after_data[field] = value
            setattr(medication, field, value)
            changed_fields.append(field)
    if changed_fields:
        medication.save(update_fields=changed_fields + ['updated_at'])
        log_audit_trail(
            request, 'CONFIG_CHANGE', 'Medication', medication.id,
            before_data, after_data, reason
        )
    return bool(changed_fields)


DEFAULT_SUPPLIERS = [
    {
        'name': 'Fidson Healthcare Plc',
        'contact_person': 'Dr. Alabi Williams',
        'email': 'orders@fidson.com',
        'phone': '+234-1-342-9100',
        'address': '26, Kofo Abayomi Street, Victoria Island, Lagos, Nigeria'
    },
    {
        'name': 'May & Baker Nigeria Plc',
        'contact_person': 'Mrs. Chidimma Okeke',
        'email': 'sales@may-baker.com',
        'phone': '+234-1-280-5160',
        'address': '1, May & Baker Avenue, Ikeja, Lagos, Nigeria'
    },
    {
        'name': 'Emzor Pharmaceutical Industries',
        'contact_person': 'Chief Emeka Nnamdi',
        'email': 'supply@emzorpharma.com',
        'phone': '+234-1-460-7000',
        'address': 'Plot 3C, Block E, Isolo Industrial Estate, Lagos, Nigeria'
    },
    {
        'name': 'Swiss Pharma Nigeria Limited (Swipha)',
        'contact_person': 'Pharm. Yusuf Bello',
        'email': 'info@swiphanigeria.com',
        'phone': '+234-1-492-0543',
        'address': '5, Farm Cave Road, Agege Industrial Estate, Lagos, Nigeria'
    },
    {
        'name': 'GlaxoSmithKline Consumer Nigeria',
        'contact_person': 'Pharm. Sarah Johnson',
        'email': 'ng.orders@gsk.com',
        'phone': '+234-1-271-8000',
        'address': '1, Industrial Avenue, Ilupeju, Lagos, Nigeria'
    }
]

DEFAULT_SECTIONS = [
    {
        'name': 'Main Central Pharmacy',
        'code': 'SEC-MAIN',
        'description': 'Primary inpatient and outpatient central pharmaceutical store.'
    },
    {
        'name': 'Inpatient Ward Dispensary',
        'code': 'SEC-INP',
        'description': 'Dedicated ward medication supply and inpatient prescription processing.'
    },
    {
        'name': 'Outpatient Pharmacy',
        'code': 'SEC-OUTP',
        'description': 'Outpatient prescription fulfillment and ambulatory drug storage.'
    },
    {
        'name': 'Accident & Emergency (A&E) Pharmacy',
        'code': 'SEC-EMERG',
        'description': 'Emergency medicine reserve, critical injectables, and trauma kits.'
    },
    {
        'name': 'Pediatric & Neonatal Pharmacy',
        'code': 'SEC-PED',
        'description': 'Pediatric syrup formulations, dosage adjustments, and neonatal care.'
    },
    {
        'name': 'ICU & Critical Care Pharmacy',
        'code': 'SEC-ICU',
        'description': 'Intensive Care Unit narcotics, high-alert medications, and IV solutions.'
    }
]

DEFAULT_MEDICATIONS = [
    {
        'name': 'Paracetamol 500mg',
        'sku': 'MED-PCM-500',
        'section_code': 'SEC-OUTP',
        'supplier_name': 'Emzor Pharmaceutical Industries',
        'unit': 'Tablets',
        'unit_cost': 50.00,
        'selling_price_per_unit': 100.00,
        'annual_demand': 12000,
        'ordering_cost': 500.00,
        'holding_cost': 10.00,
        'daily_consumption': 40,
        'lead_time_days': 5,
        'safety_stock': 200,
        'max_level': 2500,
        'batch_qty': 800,
        'exp_days': 365,
    },
    {
        'name': 'Amoxicillin 500mg',
        'sku': 'MED-AMX-500',
        'section_code': 'SEC-MAIN',
        'supplier_name': 'Fidson Healthcare Plc',
        'unit': 'Capsules',
        'unit_cost': 150.00,
        'selling_price_per_unit': 250.00,
        'annual_demand': 4800,
        'ordering_cost': 500.00,
        'holding_cost': 20.00,
        'daily_consumption': 15,
        'lead_time_days': 7,
        'safety_stock': 100,
        'max_level': 1000,
        'batch_qty': 450,
        'exp_days': 180,
    },
    {
        'name': 'Artemether/Lumefantrine 80/480mg',
        'sku': 'MED-ACT-80480',
        'section_code': 'SEC-MAIN',
        'supplier_name': 'Swiss Pharma Nigeria Limited (Swipha)',
        'unit': 'Tablets',
        'unit_cost': 800.00,
        'selling_price_per_unit': 1200.00,
        'annual_demand': 3600,
        'ordering_cost': 500.00,
        'holding_cost': 50.00,
        'daily_consumption': 12,
        'lead_time_days': 7,
        'safety_stock': 80,
        'max_level': 800,
        'batch_qty': 300,
        'exp_days': 240,
    },
    {
        'name': 'Ciprofloxacin 500mg',
        'sku': 'MED-CIP-500',
        'section_code': 'SEC-MAIN',
        'supplier_name': 'May & Baker Nigeria Plc',
        'unit': 'Tablets',
        'unit_cost': 200.00,
        'selling_price_per_unit': 350.00,
        'annual_demand': 3000,
        'ordering_cost': 500.00,
        'holding_cost': 25.00,
        'daily_consumption': 10,
        'lead_time_days': 7,
        'safety_stock': 60,
        'max_level': 600,
        'batch_qty': 250,
        'exp_days': 300,
    },
    {
        'name': 'Metronidazole 400mg',
        'sku': 'MED-FLG-400',
        'section_code': 'SEC-OUTP',
        'supplier_name': 'Emzor Pharmaceutical Industries',
        'unit': 'Tablets',
        'unit_cost': 60.00,
        'selling_price_per_unit': 120.00,
        'annual_demand': 6000,
        'ordering_cost': 500.00,
        'holding_cost': 12.00,
        'daily_consumption': 20,
        'lead_time_days': 5,
        'safety_stock': 120,
        'max_level': 1200,
        'batch_qty': 500,
        'exp_days': 400,
    },
    {
        'name': 'Omeprazole 20mg',
        'sku': 'MED-OMP-20',
        'section_code': 'SEC-OUTP',
        'supplier_name': 'Fidson Healthcare Plc',
        'unit': 'Capsules',
        'unit_cost': 180.00,
        'selling_price_per_unit': 300.00,
        'annual_demand': 2400,
        'ordering_cost': 500.00,
        'holding_cost': 30.00,
        'daily_consumption': 8,
        'lead_time_days': 7,
        'safety_stock': 50,
        'max_level': 500,
        'batch_qty': 200,
        'exp_days': 210,
    }
]

def ensure_master_defaults():
    if get_current_pharmacy_id() is None:
        return
    if PharmacySection.objects.count() == 0:
        for s in DEFAULT_SECTIONS:
            PharmacySection.objects.get_or_create(code=s['code'], defaults=s)
    if Supplier.objects.count() == 0:
        for sup in DEFAULT_SUPPLIERS:
            Supplier.objects.get_or_create(name=sup['name'], defaults=sup)
    if Medication.objects.count() < 10:
        try:
            from django.core.management import call_command
            call_command('seed_stock')
        except Exception:
            pass
            
    # Normalize legacy low prices to standard Nigerian Naira if any exist below ₦20
    for med in Medication.objects.all():
        updated = False
        if med.unit_cost < 20:
            med.unit_cost = 100.00
            updated = True
        if med.selling_price_per_unit < 50:
            med.selling_price_per_unit = 200.00
            updated = True
        if med.ordering_cost < 100:
            med.ordering_cost = 500.00
            updated = True
        if updated:
            med.save()


# Pharmacy Sections Management View
@require_permission('search_drug_records')
def sections_list_view(request):
    ensure_master_defaults()
    form = PharmacySectionForm(request.POST or None)
    if request.method == 'POST' and form.is_valid():
        if not request.user.can_configure_system:
            messages.error(request, "Access denied. You do not have permission to add new pharmacy sections.")
            return redirect('sections_list')
        section = form.save()
        log_audit_trail(request, 'CONFIG_CHANGE', 'PharmacySection', section.id, {}, {'name': section.name, 'code': section.code}, 'New Pharmacy Section Created')
        messages.success(request, f"Pharmacy Section '{section.name}' ({section.code}) created successfully.")
        return redirect('sections_list')

    sections = PharmacySection.objects.all().order_by('name')
    sections_data = []
    
    total_system_skus = 0
    total_system_units = 0
    total_system_valuation = 0.0

    for sec in sections:
        meds = sec.medications.all().select_related('supplier').prefetch_related('batches')
        sec_skus = meds.count()
        sec_units = sum(m.current_stock for m in meds)
        sec_valuation = sum(m.current_stock * float(m.unit_cost) for m in meds)
        
        adequate = sum(1 for m in meds if m.stock_status == 'ADEQUATE')
        at_rop = sum(1 for m in meds if m.stock_status == 'AT_REORDER_POINT')
        below_min = sum(1 for m in meds if m.stock_status == 'BELOW_MINIMUM')
        out_of_stock = sum(1 for m in meds if m.stock_status == 'OUT_OF_STOCK')
        
        total_system_skus += sec_skus
        total_system_units += sec_units
        total_system_valuation += sec_valuation

        sections_data.append({
            'section': sec,
            'medications': meds,
            'skus_count': sec_skus,
            'total_units': sec_units,
            'valuation': sec_valuation,
            'adequate_count': adequate,
            'at_rop_count': at_rop,
            'below_min_count': below_min,
            'out_of_stock_count': out_of_stock,
        })

    context = {
        'sections_data': sections_data,
        'sections': sections,
        'form': form,
        'total_system_skus': total_system_skus,
        'total_system_units': total_system_units,
        'total_system_valuation': total_system_valuation,
    }
    return render(request, 'sections/sections_list.html', context)


# Suppliers Management View
@require_permission('manage_suppliers')
def suppliers_list_view(request):
    ensure_master_defaults()
    form = SupplierForm(request.POST or None)
    if request.method == 'POST' and form.is_valid():
        supplier = form.save()
        log_audit_trail(request, 'CONFIG_CHANGE', 'Supplier', supplier.id, {}, {'name': supplier.name}, 'New Supplier Registered')
        messages.success(request, f"Supplier '{supplier.name}' registered successfully.")
        return redirect('suppliers_list')

    suppliers = Supplier.objects.all().order_by('name')
    return render(request, 'suppliers/suppliers_list.html', {'suppliers': suppliers, 'form': form})


def calculate_abc_classification():
    """FR6: Calculates ABC Classification based on Annual Consumption Value."""
    meds = list(Medication.objects.all())
    if not meds:
        return []

    # Sort descending by annual consumption value
    meds.sort(key=lambda m: m.annual_consumption_value, reverse=True)
    total_value = sum(m.annual_consumption_value for m in meds)

    cum_value = 0
    results = []
    for m in meds:
        val = m.annual_consumption_value
        prev_pct = (cum_value / total_value * 100) if total_value > 0 else 0
        cum_value += val
        cum_pct = (cum_value / total_value * 100) if total_value > 0 else 0

        # Lorenz curve ABC categorization:
        # Items starting within top 75% value -> Category A
        # Items starting between 75% and 90% -> Category B
        # Remaining items -> Category C
        if prev_pct < 75:
            category = 'A'
        elif prev_pct < 90:
            category = 'B'
        else:
            category = 'C'

        results.append({
            'medication': m,
            'annual_value': val,
            'cum_value': cum_value,
            'cum_pct': round(cum_pct, 1),
            'category': category
        })
    return results



# Auth Views
@never_cache
def login_view(request):
    from .models import CustomUser
    if request.user.is_authenticated:
        if request.user.is_superuser:
            return redirect('founder_dashboard')
        return redirect('dashboard')

    form = LoginForm(request.POST or None)
    if request.method == 'POST' and form.is_valid():
        identifier = (form.cleaned_data.get('identifier') or request.POST.get('identifier') or '').strip()
        password = form.cleaned_data['password']

        # Resolve candidate user by email or PHA.OS/ ID, then verify password
        candidate = None
        if identifier.upper().startswith('PHA.OS/'):
            id_part = identifier[7:].strip()
            candidates = [identifier]
            if not id_part.upper().startswith(('USR-', 'FND-')):
                candidates.extend([f'PHA.OS/USR-{id_part}', f'PHA.OS/FND-{id_part}'])
            for full_id in candidates:
                candidate = CustomUser._base_manager.filter(pha_user_id__iexact=full_id).first()
                if candidate is not None:
                    break
        elif identifier.upper().startswith(('USR-', 'FND-')):
            candidate = CustomUser._base_manager.filter(pha_user_id__iexact=f'PHA.OS/{identifier}').first()
        else:
            candidate = CustomUser._base_manager.filter(email__iexact=identifier).first()

        user = None
        if candidate is not None and candidate.check_password(password):
            user = candidate

        if user is None and "@" in identifier and "pythonanywhere.com" not in request.get_host().lower():
            try:
                _c_url = getattr(django_settings, "CLOUD_SYNC_URL", "https://pharmaauditos.pythonanywhere.com")
                _pulled_user = pull_cloud_account_to_local(_c_url, identifier, password)
                if _pulled_user is not None and _pulled_user.check_password(password):
                    user = _pulled_user
            except Exception:
                pass

        if user is None:
            messages.error(request, 'Invalid email/PHA.OS/ ID or password.')
            return render(request, 'auth/login.html', {'form': form, 'identifier': request.POST.get('identifier', '')})

        if not user.is_active:
            messages.error(request, 'Your account is suspended. Contact your Branch Admin or Platform Founder.')
            return render(request, 'auth/login.html', {'form': form, 'identifier': request.POST.get('identifier', '')})

        if user.is_superuser:
            login(request, user, backend='django.contrib.auth.backends.ModelBackend')
            if user.pharmacy_id:
                request.pharmacy_id = user.pharmacy_id
                request.pharmacy = user.pharmacy
                request.session['pharmacy_id'] = user.pharmacy_id
            else:
                request.session.pop('pharmacy_id', None)
            try:
                log_audit_trail(request, 'USER_LOGIN', 'User', user.id, {},
                                {'user': user.email, 'role': user.role},
                                'Founder/Superuser session initiated')
            except Exception:
                pass
        else:
            if user.pharmacy is None:
                messages.error(request, 'No pharmacy branch is assigned to this account.')
                return render(request, 'auth/login.html', {'form': form, 'identifier': request.POST.get('identifier', '')})

            if not user.pharmacy.is_active:
                messages.error(request, 'Your pharmacy branch is currently suspended. Contact Platform Support.')
                return render(request, 'auth/login.html', {'form': form, 'identifier': request.POST.get('identifier', '')})

            with pharmacy_context(user.pharmacy_id):
                login(request, user, backend='django.contrib.auth.backends.ModelBackend')
                request.pharmacy_id = user.pharmacy_id
                request.pharmacy = user.pharmacy
                request.session['pharmacy_id'] = user.pharmacy_id
                try:
                    log_audit_trail(request, 'USER_LOGIN', 'User', user.id, {},
                                    {'user': user.email, 'role': user.role},
                                    'User session initiated')
                except Exception:
                    pass

        messages.success(request, f'Welcome back, {user.first_name or user.email} [{user.get_role_display()}].')

        # Post-Login Redirect
        next_url = request.POST.get('next') or request.GET.get('next')
        if next_url and url_has_allowed_host_and_scheme(next_url, allowed_hosts={request.get_host()}, require_https=request.is_secure()):
            if next_url.rstrip('/') == '/login':
                return redirect('founder_dashboard' if user.is_superuser else 'dashboard')
            if not user.is_superuser and next_url.startswith('/founder'):
                return redirect('dashboard')
            return redirect(next_url)

        if user.is_superuser:
            return redirect('founder_dashboard')
        return redirect('dashboard')

    return render(request, 'auth/login.html', {'form': form, 'identifier': request.POST.get('identifier', '')})




def account_guide_view(request):
    return render(request, 'account_guide.html')
def register_view(request):
    if request.user.is_authenticated:
        if request.user.is_admin:
            return redirect('manage_users')
        return redirect('dashboard')
    
    if request.method == 'POST':
        form = RegisterForm(request.POST)
        if form.is_valid():
            shop_name = form.cleaned_data['shop_name']
            contact_phone = form.cleaned_data.get('contact_phone', '')
            address = form.cleaned_data.get('physical_address', '')
            full_name = form.cleaned_data['full_name']
            email = form.cleaned_data['email']
            password = form.cleaned_data['password']
            
            # Create the Pharmacy first, then create the owner User inside pharmacy_context
            from django.db import transaction
            from app.tenancy import pharmacy_context
            from app.models import Pharmacy
            
            with transaction.atomic():
                # Create the Pharmacy tenant
                full_address = f"{address} (Tel: {contact_phone})".strip() if contact_phone else address
                pharmacy = Pharmacy.objects.create(
                    shop_name=shop_name,
                    email=email,
                    address=full_address,
                )
                
                # Create the owner User inside pharmacy context
                with pharmacy_context(pharmacy.id):
                    user = User(
                        email=email,
                        first_name=full_name.split()[0] if full_name else '',
                        last_name=' '.join(full_name.split()[1:]) if len(full_name.split()) > 1 else '',
                        role='ADMIN',
                        is_staff=True,
                        is_active=True,
                        pharmacy=pharmacy,
                    )
                    user.set_password(password)
                    user.save()
                
                # Auto-login the new admin and bind tenant session
                with pharmacy_context(pharmacy.id):
                    login(request, user)
                    request.pharmacy_id = pharmacy.id
                    request.pharmacy = pharmacy
                    request.session['pharmacy_id'] = pharmacy.id
                messages.success(request, f"Welcome to PharmaAudit OS! Your pharmacy '{shop_name}' has been registered.")
                return redirect('dashboard')
    else:
        form = RegisterForm()
    
    return render(request, 'auth/register.html', {'form': form})



def _seed_demo_inventory_for_pharmacy(pharmacy):
    from django.utils import timezone
    from datetime import timedelta
    with pharmacy_context(pharmacy.id):
        if Medication.objects.exists():
            return
        sec_rx, _ = PharmacySection.objects.get_or_create(
            name='Prescription Medications',
            defaults={'code': 'RX-01', 'description': 'Prescription drugs and antibiotics'}
        )
        sec_otc, _ = PharmacySection.objects.get_or_create(
            name='Over-the-Counter',
            defaults={'code': 'OTC-01', 'description': 'Non-prescription medications and health products'}
        )
        sup1, _ = Supplier.objects.get_or_create(
            name='PharmaCo Distribution',
            defaults={'contact_person': 'Adeola Martins', 'phone': '+234 800 123 4567', 'email': 'orders@pharmaco.example'}
        )
        sample_items = [
            ('Amoxicillin 500mg Capsules', 'SAM-AMX-500', sec_rx, sup1, 'Capsules', 120.00, 200.00, 2400, 15, 60, 500, 150),
            ('Ibuprofen 400mg Tablets', 'SAM-IBU-400', sec_otc, sup1, 'Tablets', 50.00, 100.00, 3600, 20, 80, 600, 200),
            ('Cetirizine 10mg Tablets', 'SAM-CET-010', sec_otc, sup1, 'Tablets', 60.00, 120.00, 1800, 10, 40, 300, 120),
            ('Metformin 500mg Tablets', 'SAM-MET-500', sec_rx, sup1, 'Tablets', 85.00, 150.00, 2100, 15, 50, 400, 180),
        ]
        today = timezone.now().date()
        for idx, (name, sku, sec, sup, unit, cost, price, annual, lead, rop, eoq, qty) in enumerate(sample_items, start=1):
            med = Medication.objects.create(
                name=name, sku=sku, section=sec, supplier=sup, unit=unit,
                unit_cost=cost, selling_price=price, annual_demand=annual,
                lead_time_days=lead, reorder_point=rop, eoq=eoq
            )
            MedicationBatch.objects.create(
                medication=med,
                batch_number=f'DEMO-B0{idx}',
                quantity=qty,
                expiry_date=today + timedelta(days=180 + idx * 45),
                received_date=today
            )

def request_activation_view(request):
    if not request.user.is_authenticated or not getattr(request.user, 'pharmacy', None):
        return redirect('login')
    pharmacy = request.user.pharmacy
    if request.method == 'POST':
        if pharmacy.activation_status == 'ACTIVE':
            messages.info(request, 'Your pharmacy branch is already verified and active.')
            return redirect('dashboard')
        pcn = request.POST.get('pcn_license_number', '').strip()
        phone = request.POST.get('contact_phone', '').strip()
        address = request.POST.get('physical_address', '').strip()
        if not pcn or not phone or not address:
            messages.error(request, 'Please provide your PCN License Number, Contact Phone, and Physical Address.')
            return redirect('dashboard')
        pharmacy.pcn_license_number = pcn
        pharmacy.contact_phone = phone
        pharmacy.physical_address = address
        pharmacy.activation_status = 'PENDING'
        pharmacy.activation_requested_at = timezone.now()
        pharmacy.rejection_reason = ''
        pharmacy.save(update_fields=[
            'pcn_license_number', 'contact_phone', 'physical_address',
            'activation_status', 'activation_requested_at', 'rejection_reason'
        ])
        messages.success(request, 'Activation request submitted! Your branch is now queued for Founder PCN verification.')
    return redirect('dashboard')

def load_sample_data(request):
    """Load sample pharmacy data for a new pharmacy with 0 medications."""
    if not request.user.is_authenticated or not request.user.pharmacy:
        return redirect('login')

    pharmacy = request.user.pharmacy
    from django.utils import timezone
    from datetime import timedelta

    with pharmacy_context(pharmacy.id):
        if Medication.objects.exists():
            messages.warning(request, 'Your pharmacy already has medications loaded.')
            return redirect('dashboard')

        sec_rx, _ = PharmacySection.objects.get_or_create(
            name='Prescription Medications',
            defaults={'code': 'RX-01', 'description': 'Prescription drugs and antibiotics'}
        )
        sec_otc, _ = PharmacySection.objects.get_or_create(
            name='Over-the-Counter',
            defaults={'code': 'OTC-01', 'description': 'Non-prescription medications and health products'}
        )

        sup1, _ = Supplier.objects.get_or_create(
            name='PharmaCo Distribution',
            defaults={'contact_person': 'Adeola Martins', 'phone': '+234 800 123 4567', 'email': 'orders@pharmaco.example'}
        )
        sup2, _ = Supplier.objects.get_or_create(
            name='MedSupply Nigeria Ltd',
            defaults={'contact_person': 'Chinedu Okafor', 'phone': '+234 800 987 6543', 'email': 'supply@medsupply.example'}
        )

        sample_meds = [
            ('Amoxicillin 500mg Capsules', 'SAM-AMX-500', sec_rx, sup1, 'Capsules', 120.00, 200.00, 2400, 15, 60, 500, 150),
            ('Ibuprofen 400mg Tablets', 'SAM-IBU-400', sec_otc, sup1, 'Tablets', 50.00, 100.00, 3600, 20, 80, 600, 200),
            ('Cetirizine 10mg Tablets', 'SAM-CET-010', sec_otc, sup2, 'Tablets', 60.00, 120.00, 1800, 10, 40, 300, 120),
            ('Omeprazole 20mg Capsules', 'SAM-OME-020', sec_rx, sup2, 'Capsules', 90.00, 180.00, 1500, 10, 35, 250, 90),
            ('Metformin 500mg Tablets', 'SAM-MET-500', sec_rx, sup1, 'Tablets', 70.00, 140.00, 3000, 18, 70, 500, 180),
            ('Amlodipine 5mg Tablets', 'SAM-AML-005', sec_rx, sup2, 'Tablets', 85.00, 170.00, 2000, 12, 50, 400, 110),
        ]

        today = timezone.now().date()
        for idx, (name, sku, sec, sup, unit, cost, price, demand, daily, safety, max_lvl, qty) in enumerate(sample_meds, start=1):
            med = Medication.objects.create(
                name=name,
                sku=sku,
                section=sec,
                supplier=sup,
                unit=unit,
                unit_cost=cost,
                selling_price_per_unit=price,
                annual_demand=demand,
                daily_consumption=daily,
                safety_stock=safety,
                max_level=max_lvl,
            )
            MedicationBatch.objects.create(
                medication=med,
                supplier=sup,
                batch_number=f'SAMPLE-B{idx:03d}',
                initial_quantity=qty,
                quantity=qty,
                manufacture_date=today - timedelta(days=45),
                expiry_date=today + timedelta(days=365),
                received_date=today - timedelta(days=15),
            )

        messages.success(request, 'Sample pharmacy data loaded successfully!')

    return redirect('dashboard')



def logout_view(request):
    if request.user.is_authenticated:
        try:
            log_audit_trail(request, 'USER_LOGIN', 'User', request.user.id, {}, {'user': request.user.email}, 'User logged out')
        except Exception:
            pass
        logout(request)
        messages.info(request, "You have been logged out.")
    return redirect('login')


@require_permission('manage_users')
def manage_users_view(request):
    if not request.user.is_admin:
        messages.error(request, "Access denied. Only Administrators can manage users.")
        return redirect('dashboard')

    if request.method == 'POST':
        action = request.POST.get('action')

        if action == 'create_user':
            form = RegisterForm(request.POST)
            if form.is_valid():
                u = form.save(commit=False)
                u.set_password(form.cleaned_data['password'])
                u.is_staff = True
                u.save()
                log_audit_trail(request, 'USER_CREATE', 'User', u.id, {}, {'user': u.email, 'role': u.role}, f"Staff account provisioned by admin: {request.user.email}")
                messages.success(request, f"New staff account '{u.email}' ({u.get_role_display()}) provisioned successfully.")
            else:
                for field, errs in form.errors.items():
                    for err in errs:
                        messages.error(request, f"{field.replace('_', ' ').title()}: {err}")
            return redirect('manage_users')

        user_id = request.POST.get('user_id')
        target_user = get_object_or_404(User, id=user_id)

        if action == 'update_role':
            new_role = request.POST.get('role')
            if new_role in dict(User.ROLE_CHOICES):
                old_role = target_user.role
                target_user.role = new_role
                target_user.save()
                log_audit_trail(
                    request, 'ROLE_CHANGE', 'User', target_user.id,
                    {'old_role': old_role}, {'new_role': new_role},
                    f"Updated role for {target_user.email} to {new_role}"
                )
                messages.success(request, f"Updated role for {target_user.email} to {target_user.get_role_display()}.")

        elif action == 'edit_user':
            first_name = request.POST.get('first_name', '').strip()
            last_name = request.POST.get('last_name', '').strip()
            email = request.POST.get('email', '').strip()
            role = request.POST.get('role', '').strip()

            if email and User.objects.filter(email__iexact=email).exclude(id=target_user.id).exists():
                messages.error(request, f"Email address '{email}' is already in use by another user account.")
            else:
                old_info = {'email': target_user.email, 'role': target_user.role, 'first_name': target_user.first_name, 'last_name': target_user.last_name}
                target_user.first_name = first_name
                target_user.last_name = last_name
                if email:
                    target_user.email = email
                if role in dict(User.ROLE_CHOICES):
                    target_user.role = role
                target_user.save()

                log_audit_trail(
                    request, 'USER_UPDATE', 'User', target_user.id,
                    old_info,
                    {'email': target_user.email, 'role': target_user.role, 'first_name': target_user.first_name, 'last_name': target_user.last_name},
                    f"User details updated for {target_user.email}"
                )
                messages.success(request, f"User details for '{target_user.email}' updated successfully.")

        elif action == 'toggle_active':
            if target_user.id == request.user.id:
                messages.error(request, "You cannot suspend your own active administrator account.")
            else:
                target_user.is_active = not target_user.is_active
                target_user.save()
                status_text = "activated" if target_user.is_active else "suspended"
                log_audit_trail(
                    request, 'USER_UPDATE', 'User', target_user.id,
                    {}, {'is_active': target_user.is_active},
                    f"User account {status_text} for {target_user.email}"
                )
                messages.success(request, f"User account '{target_user.email}' has been {status_text}.")

        elif action == 'delete_user':
            if target_user.id == request.user.id:
                messages.error(request, "You cannot delete your own logged-in administrator account.")
            else:
                user_email = target_user.email
                log_audit_trail(
                    request, 'USER_DELETE', 'User', target_user.id,
                    {'email': user_email, 'role': target_user.role}, {},
                    f"User account deleted for {user_email}"
                )
                target_user.delete()
                messages.success(request, f"User account '{user_email}' has been deleted successfully.")

        return redirect('manage_users')

    users = User.objects.all().order_by('-date_joined')
    context = {
        'users_list': users,
        'role_choices': User.ROLE_CHOICES,
        'register_form': RegisterForm(),
    }
    return render(request, 'users/users_list.html', context)


@login_required
def medication_stock_api(request, medication_id):
    medication = get_object_or_404(Medication, id=medication_id)
    today = timezone.now().date()
    valid_batches = medication.batches.filter(expiry_date__gt=today).order_by('expiry_date')
    
    batches_data = []
    for batch in valid_batches:
        batches_data.append({
            'batch_number': batch.batch_number,
            'quantity': batch.quantity,
            'expiry_date': batch.expiry_date.strftime('%Y-%m-%d'),
            'days_to_expiry': batch.days_to_expiry
        })

    return JsonResponse({
        'id': medication.id,
        'name': medication.name,
        'sku': medication.sku,
        'non_expired_stock': medication.current_stock,
        'batches': batches_data
    })


def home_view(request):
    if request.user.is_authenticated:
        if request.user.is_superuser and not getattr(request.user, 'pharmacy_id', None):
            return redirect('founder_dashboard')
        return redirect('dashboard')
    return render(request, 'landing.html')


def promo_banner_view(request):
    """Public, self-contained product flyer with a downloadable PNG export."""
    return render(request, 'promo_banner.html')


# FR1 & Dashboard View
@require_permission('view_stock_dashboard')
def dashboard_view(request):
    if request.user.is_superuser and not getattr(request.user, 'pharmacy_id', None):
        return redirect('founder_dashboard')
    ensure_master_defaults()
    medications = Medication.objects.all()

    # FR1: Stock Status Counters
    adequate_count = 0
    at_rop_count = 0
    below_min_count = 0
    out_of_stock_count = 0

    rop_alerts = []
    for med in medications:
        status = med.stock_status
        if status == 'OUT_OF_STOCK':
            out_of_stock_count += 1
        elif status == 'BELOW_MINIMUM':
            below_min_count += 1
        elif status == 'AT_REORDER_POINT':
            at_rop_count += 1
        else:
            adequate_count += 1

        if med.current_stock <= med.reorder_point:
            rop_alerts.append(med)

    # FR6: ABC Classification Summary
    abc_summary = calculate_abc_classification()
    abc_counts = {
        'A': sum(1 for item in abc_summary if item['category'] == 'A'),
        'B': sum(1 for item in abc_summary if item['category'] == 'B'),
        'C': sum(1 for item in abc_summary if item['category'] == 'C'),
    }

    # FR7: Expiry Monitoring Alert Module
    today = timezone.now().date()
    expired_batches = MedicationBatch.objects.filter(quantity__gt=0, expiry_date__lte=today).order_by('expiry_date')
    critical_30_batches = MedicationBatch.objects.filter(quantity__gt=0, expiry_date__gt=today, expiry_date__lte=today + timedelta(days=30)).order_by('expiry_date')
    warning_90_batches = MedicationBatch.objects.filter(quantity__gt=0, expiry_date__gt=today + timedelta(days=30), expiry_date__lte=today + timedelta(days=90)).order_by('expiry_date')

    # Audit Trail Integrity Check
    recent_audits = StockAuditLedger.objects.all()[:6]
    ledger_intact = all(item.verify_integrity() for item in recent_audits) if recent_audits else True

    # Section-level stock summary breakdown
    sections = PharmacySection.objects.all().order_by('name')
    sections_summary = []
    for sec in sections:
        sec_meds = sec.medications.all()
        sec_units = sum(m.current_stock for m in sec_meds)
        sec_valuation = sum(m.current_stock * float(m.unit_cost) for m in sec_meds)
        sec_alert_count = sum(1 for m in sec_meds if m.current_stock <= m.reorder_point)
        sections_summary.append({
            'section': sec,
            'skus_count': sec_meds.count(),
            'total_units': sec_units,
            'valuation': sec_valuation,
            'alert_count': sec_alert_count,
        })

    context = {
        'total_medications': len(medications),
        'adequate_count': adequate_count,
        'at_rop_count': at_rop_count,
        'below_min_count': below_min_count,
        'out_of_stock_count': out_of_stock_count,
        'rop_alerts': rop_alerts,
        'abc_counts': abc_counts,
        'expired_batches': expired_batches,
        'critical_30_batches': critical_30_batches,
        'warning_90_batches': warning_90_batches,
        'recent_audits': recent_audits,
        'ledger_intact': ledger_intact,
        'sections_summary': sections_summary,
        'total_medications': Medication.objects.count(),
        'has_sample_data': Medication.objects.filter(sku__startswith='SAM-').exists(),
    }
    return render(request, 'dashboard.html', context)


# 3.2.2.1 Goods Receipt Intake View
@require_permission('record_stock_receipt')
def receive_batch_view(request):
    if getattr(request, 'pharmacy', None) and getattr(request.pharmacy, 'activation_status', 'DEMO') != 'ACTIVE':
        messages.warning(request, 'Live stock uploads are locked in Demo Sandbox mode. Submit your branch for Founder activation on the Dashboard to unlock live inventory.')
        return redirect('dashboard')

    medications = Medication.objects.select_related('section').order_by('name')
    suppliers = Supplier.objects.order_by('name')
    form = GoodsReceiptForm(request.POST or None)

    if request.method == 'POST' and request.POST.get('multi_purchase_mode') == '1':
        from decimal import Decimal, InvalidOperation
        supplier_id = request.POST.get('supplier_id', '').strip()
        invoice_number = request.POST.get('invoice_number', '').strip() or 'N/A'
        amount_paid = request.POST.get('amount_paid', '').strip() or '0'
        supplier_obj = Supplier.objects.filter(id=supplier_id).first() if supplier_id else None

        med_ids = request.POST.getlist('item_medication_id[]')
        batch_nums = request.POST.getlist('item_batch_number[]')
        expiries = request.POST.getlist('item_expiry_date[]')
        packs_list = request.POST.getlist('item_packs[]')
        costs = request.POST.getlist('item_cost[]')
        sale_prices = request.POST.getlist('item_sale_price[]')
        carton_costs = request.POST.getlist('item_carton_cost[]')
        carton_sale_prices = request.POST.getlist('item_carton_sale_price[]')
        wholesale_unit_prices = request.POST.getlist('item_wholesale_unit_price[]')
        wholesale_carton_prices = request.POST.getlist('item_wholesale_carton_price[]')
        wholesale_discounts = request.POST.getlist('item_wholesale_discount_percent[]')
        pricing_input_fields = {
            'unit_cost': costs,
            'carton_cost': carton_costs,
            'selling_price_per_unit': sale_prices,
            'carton_selling_price': carton_sale_prices,
            'wholesale_unit_price_naira': wholesale_unit_prices,
            'wholesale_carton_price_naira': wholesale_carton_prices,
            'wholesale_discount_percent': wholesale_discounts,
        }
        pricing_rows = []
        for idx in range(len(med_ids)):
            pricing = {}
            for field, posted_values in pricing_input_fields.items():
                raw_value = posted_values[idx].strip() if idx < len(posted_values) else ''
                if not raw_value:
                    pricing[field] = None
                    continue
                try:
                    value = Decimal(raw_value)
                except InvalidOperation:
                    value = None
                if value is None or not value.is_finite() or value < 0:
                    messages.error(request, f"Enter a valid non-negative price or discount for purchase item {idx + 1}.")
                    return render(request, 'inventory/receive_batch.html', {
                        'form': form, 'medications': medications, 'suppliers': suppliers
                    })
                maximum = Decimal('100') if field == 'wholesale_discount_percent' else Decimal('99999999.99')
                if value.as_tuple().exponent < -2 or value > maximum:
                    messages.error(request, f"Enter no more than two decimal places and a valid range for purchase item {idx + 1}.")
                    return render(request, 'inventory/receive_batch.html', {
                        'form': form, 'medications': medications, 'suppliers': suppliers
                    })
                pricing[field] = value
            pricing_rows.append(pricing)

        today = timezone.now().date()
        created_count = 0
        for idx in range(len(med_ids)):
            m_id = (med_ids[idx] or '').strip()
            if not m_id:
                continue
            med = Medication.objects.filter(id=m_id).first()
            if not med:
                continue
            b_num = (batch_nums[idx] if idx < len(batch_nums) else '').strip() or f"BAT-{today.strftime('%Y%m%d')}-{idx+1}"
            exp_str = (expiries[idx] if idx < len(expiries) else '').strip()
            if not exp_str:
                messages.error(request, f"Expiry date is required for {med.name}.")
                return render(request, 'inventory/receive_batch.html', {
                    'form': form, 'medications': medications, 'suppliers': suppliers
                })
            try:
                qty = int(packs_list[idx]) if idx < len(packs_list) and packs_list[idx].strip() else 0
            except ValueError:
                qty = 0
            if qty <= 0:
                messages.error(request, f"Quantity/Packs must be greater than 0 for {med.name}.")
                return render(request, 'inventory/receive_batch.html', {
                    'form': form, 'medications': medications, 'suppliers': suppliers
                })

            with transaction.atomic():
                med = Medication.objects.select_for_update().get(pk=med.pk)
                list(med.batches.select_for_update().values_list('id', flat=True))
                prev_stock = med.current_stock
                _update_medication_prices(
                    request, med, pricing_rows[idx],
                    f"Pricing updated during goods receipt: Invoice {invoice_number}"
                )
                batch = MedicationBatch.objects.create(
                    medication=med,
                    supplier=supplier_obj,
                    batch_number=b_num,
                    initial_quantity=qty,
                    quantity=qty,
                    manufacture_date=today,
                    expiry_date=exp_str,
                    wholesale_unit_price_naira=med.wholesale_unit_price_naira,
                    wholesale_carton_price_naira=med.wholesale_carton_price_naira,
                )
                created_count += 1
                log_audit_trail(
                    request,
                    'STOCK_RECEIPT',
                    'MedicationBatch',
                    batch.id,
                    {'medication': med.name, 'previous_stock': prev_stock},
                    {
                        'medication': med.name,
                        'batch_number': batch.batch_number,
                        'received_qty': batch.quantity,
                        'new_stock': med.current_stock,
                        'invoice_number': invoice_number,
                        'amount_paid': amount_paid,
                    },
                    f"Purchase Invoice {invoice_number}: Batch {batch.batch_number} ({qty} {med.unit}) received from {supplier_obj.name if supplier_obj else 'N/A'}"
                )
            NotificationService.send_bulk_notification(
                recipients=User.objects.all(),
                actor=request.user,
                title="Purchase Stock Intake",
                message=f"Invoice {invoice_number}: Batch {batch.batch_number} ({batch.quantity} {med.unit}) added for {med.name}.",
                target_obj=batch,
                category='stock_receipt'
            )

        if created_count == 0:
            messages.error(request, "Please select at least one medication item to record a purchase.")
        else:
            messages.success(request, f"Purchase saved & stock updated for {created_count} item(s) (Invoice: {invoice_number}).")
            return redirect('medications_list')

    elif request.method == 'POST' and form.is_valid():
        batch = form.save(commit=False)
        pricing = {
            field: form.cleaned_data.get(field)
            for field in MEDICATION_PRICE_FIELDS
        }
        with transaction.atomic():
            med = Medication.objects.select_for_update().get(pk=batch.medication_id)
            list(med.batches.select_for_update().values_list('id', flat=True))
            prev_stock = med.current_stock
            _update_medication_prices(
                request, med, pricing, 'Pricing updated during goods receipt'
            )
            batch.medication = med
            batch.quantity = batch.initial_quantity
            batch.wholesale_unit_price_naira = (
                form.cleaned_data.get('wholesale_unit_price_naira')
                if form.cleaned_data.get('wholesale_unit_price_naira') is not None
                else med.wholesale_unit_price_naira
            )
            batch.wholesale_carton_price_naira = (
                form.cleaned_data.get('wholesale_carton_price_naira')
                if form.cleaned_data.get('wholesale_carton_price_naira') is not None
                else med.wholesale_carton_price_naira
            )
            batch.wholesale_sachet_price_naira = (
                form.cleaned_data.get('wholesale_sachet_price_naira')
                if form.cleaned_data.get('wholesale_sachet_price_naira') is not None
                else med.wholesale_sachet_price_naira
            )
            batch.save()
            log_audit_trail(
                request,
                'STOCK_RECEIPT',
                'MedicationBatch',
                batch.id,
                {'medication': med.name, 'previous_stock': prev_stock},
                {'medication': med.name, 'batch_number': batch.batch_number, 'received_qty': batch.quantity, 'new_stock': med.current_stock},
                f"Goods Receipt intake: Batch {batch.batch_number} received from {batch.supplier.name if batch.supplier else 'N/A'}"
            )
        messages.success(request, f"Goods Receipt committed! Batch {batch.batch_number} ({batch.quantity} {med.unit}) added for {med.name}.")
        return redirect('medications_list')

    return render(request, 'inventory/receive_batch.html', {
        'form': form,
        'medications': medications,
        'suppliers': suppliers,
    })






# Physical Stock Count Adjustment View
@require_permission('record_stock_adjustment')
def stock_adjustment_view(request):
    form = StockAdjustmentForm(request.POST or None)
    if request.method == 'POST' and form.is_valid():
        medication = form.cleaned_data['medication']
        actual_count = form.cleaned_data['actual_physical_count']
        reason = form.cleaned_data['reason']

        current = medication.current_stock
        diff = actual_count - current

        if diff != 0:
            # Adjust latest batch or create physical adjustment batch
            today = timezone.now().date()
            latest_batch = medication.batches.filter(expiry_date__gt=today).last()
            if latest_batch:
                latest_batch.quantity = max(0, latest_batch.quantity + diff)
                latest_batch.save()

            log_audit_trail(
                request,
                'STOCK_ADJUSTMENT',
                'Medication',
                medication.id,
                {'system_stock': current},
                {'adjusted_stock': actual_count, 'variance': diff},
                f"Physical Audit Adjustment: {reason}"
            )
            messages.success(request, f"Physical Stock Count adjusted for {medication.name}. Variance: {diff} units.")
        else:
            messages.info(request, "No stock variance detected between system stock and physical count.")

        return redirect('medications_list')

    return render(request, 'inventory/stock_adjustment.html', {'form': form})


# Medications Catalog & ROP / EOQ Optimization View
@require_permission('search_drug_records')
def medications_list_view(request):
    ensure_master_defaults()
    query = request.GET.get('q', '')
    section_id = request.GET.get('section', '')
    page = request.GET.get('page', 1)

    medications_qs = Medication.objects.all().order_by('name')
    if query:
        medications_qs = medications_qs.filter(Q(name__icontains=query) | Q(sku__icontains=query))
    if section_id:
        medications_qs = medications_qs.filter(section_id=section_id)

    paginator = Paginator(medications_qs, 10)
    try:
        medications = paginator.page(page)
    except PageNotAnInteger:
        medications = paginator.page(1)
    except EmptyPage:
        medications = paginator.page(paginator.num_pages)

    sections = PharmacySection.objects.all()
    suppliers = Supplier.objects.all()
    med_form = MedicationForm()

    context = {
        'medications': medications,
        'sections': sections,
        'suppliers': suppliers,
        'form': med_form,
        'query': query,
        'selected_section': section_id,
    }
    return render(request, 'medications/list.html', context)


@require_permission('configure_system')
def add_medication_view(request):
    pharmacy = getattr(request, 'pharmacy', None) or getattr(getattr(request, 'user', None), 'pharmacy', None)
    if pharmacy is not None:
        if PharmacySection.all_objects.filter(pharmacy=pharmacy).count() == 0:
            for s in DEFAULT_SECTIONS:
                PharmacySection.all_objects.get_or_create(pharmacy=pharmacy, code=s['code'], defaults=s)
        if Supplier.all_objects.filter(pharmacy=pharmacy).count() == 0:
            for sup in DEFAULT_SUPPLIERS:
                Supplier.all_objects.get_or_create(pharmacy=pharmacy, name=sup['name'], defaults=sup)
    else:
        ensure_master_defaults()
    if pharmacy and getattr(pharmacy, 'activation_status', 'DEMO') != 'ACTIVE':
        messages.warning(request, 'Live stock uploads are locked in Demo Sandbox mode. Submit your branch for Founder activation on the Dashboard to unlock live inventory.')
        return redirect('dashboard')
    form = MedicationForm(request.POST or None, pharmacy=pharmacy)
    if request.method == 'POST' and form.is_valid():
        med = form.save()
        log_audit_trail(
            request, 'CONFIG_CHANGE', 'Medication', med.id, {},
            {
                'name': med.name,
                'sku': med.sku,
                **{field: getattr(med, field) for field in MEDICATION_PRICE_FIELDS},
            },
            'New Drug Registered'
        )
        messages.success(request, f"Medication '{med.name}' registered with computed ROP: {med.reorder_point} and EOQ: {med.eoq}.")
    return render(request, 'medications/add.html', {'form': form})

# FR3 & FR4: Purchase Orders & Automated Draft PO Generation
@require_permission('approve_purchase_orders')
def purchase_orders_view(request):
    orders = PurchaseOrder.objects.all()
    form = PurchaseOrderForm(request.POST or None)

    if request.method == 'POST' and form.is_valid():
        supplier = form.cleaned_data['supplier']
        medication = form.cleaned_data['medication']
        quantity = form.cleaned_data['quantity']
        notes = form.cleaned_data.get('notes', '')

        with transaction.atomic():
            po = PurchaseOrder.objects.create(
                supplier=supplier,
                created_by=request.user,
                status='DRAFT',
                notes=notes
            )
            PurchaseOrderItem.objects.create(
                purchase_order=po,
                medication=medication,
                quantity_ordered=quantity,
                eoq_recommended_qty=medication.eoq,
                unit_price=medication.unit_cost
            )
            log_audit_trail(request, 'PO_CREATE', 'PurchaseOrder', po.id, {}, {'po_number': po.po_number, 'supplier': supplier.name}, f"Purchase Order Draft Created with EOQ recommendation: {medication.eoq}")

        messages.success(request, f"Purchase Order {po.po_number} created as DRAFT.")
        return redirect('purchase_orders')

    context = {
        'orders': orders,
        'form': form,
    }
    return render(request, 'orders/purchase_orders.html', context)


@require_permission('acknowledge_rop')
def auto_generate_draft_po_view(request, medication_id):
    """FR4: Automatically generates a draft purchase order using supplier and EOQ guidance."""
    med = get_object_or_404(Medication, id=medication_id)
    if not med.supplier:
        messages.error(request, f"No supplier configured for {med.name}. Please select a supplier first.")
        return redirect('medications_list')

    eoq_qty = med.eoq
    po = PurchaseOrder.objects.create(
        supplier=med.supplier,
        created_by=request.user,
        status='DRAFT',
        notes=f"Auto Reorder Trigger: Stock ({med.current_stock}) reached reorder level ({med.reorder_point}). Suggested Qty: {eoq_qty}"
    )
    PurchaseOrderItem.objects.create(
        purchase_order=po,
        medication=med,
        quantity_ordered=eoq_qty,
        eoq_recommended_qty=eoq_qty,
        unit_price=med.unit_cost
    )
    log_audit_trail(request, 'PO_CREATE', 'PurchaseOrder', po.id, {}, {'po_number': po.po_number, 'medication': med.name}, 'Automated Reorder Draft PO Generation')
    NotificationService.send_bulk_notification(
        recipients=User.objects.all(),
        actor=request.user,
        title="Draft PO Created",
        message=f"Draft Purchase Order {po.po_number} created for {med.name} with suggested quantity {eoq_qty}.",
        target_obj=po,
        category='po_created'
    )
    messages.success(request, f"Draft Purchase Order {po.po_number} created for {med.name} with suggested quantity {eoq_qty}.")
    if request.user.can_approve_purchase_orders:
        return redirect('purchase_orders')
    return redirect('medications_list')


@require_permission('approve_purchase_orders')
def approve_po_view(request, po_id):
    po = get_object_or_404(PurchaseOrder, id=po_id)
    po.status = 'APPROVED'
    po.save()
    log_audit_trail(request, 'PO_APPROVE', 'PurchaseOrder', po.id, {'status': 'DRAFT'}, {'status': 'APPROVED'}, 'PO Manager Approval')
    NotificationService.send_bulk_notification(
        recipients=User.objects.all(),
        actor=request.user,
        title="Purchase Order Approved",
        message=f"Purchase Order {po.po_number} has been approved by {request.user.first_name or request.user.email}.",
        target_obj=po,
        category='po_approved'
    )
    messages.success(request, f"Purchase Order {po.po_number} Approved.")
    return redirect('purchase_orders')


# FR6: ABC Classification Console View
@require_permission('review_abc_classification')
def abc_classification_view(request):
    abc_data = calculate_abc_classification()
    context = {
        'abc_data': abc_data,
    }
    return render(request, 'analytics/abc_classification.html', context)


# FR7: Expiry Monitoring & Quarantine View
@require_permission('acknowledge_rop')
def expiries_monitoring_view(request):
    status_filter = request.GET.get('status', '')
    today = timezone.now().date()
    batches = MedicationBatch.objects.all().order_by('expiry_date')

    if status_filter == 'EXPIRED':
        batches = batches.filter(expiry_date__lte=today)
    elif status_filter == '30_DAYS':
        batches = batches.filter(expiry_date__gt=today, expiry_date__lte=today + timedelta(days=30))
    elif status_filter == '90_DAYS':
        batches = batches.filter(expiry_date__gt=today, expiry_date__lte=today + timedelta(days=90))

    context = {
        'batches': batches,
        'status_filter': status_filter,
    }
    return render(request, 'inventory/expiries.html', context)


@require_permission('acknowledge_rop')
def quarantine_batch_view(request, batch_id):
    batch = get_object_or_404(MedicationBatch, id=batch_id)
    before_qty = batch.quantity
    batch.quantity = 0
    batch.save()

    log_audit_trail(
        request,
        'QUARANTINE',
        'MedicationBatch',
        batch.id,
        {'quantity': before_qty},
        {'quantity': 0},
        f"Batch Quarantine: Batch {batch.batch_number} isolated (Expired: {batch.expiry_date})"
    )
    NotificationService.send_bulk_notification(
        recipients=User.objects.all(),
        actor=request.user,
        title="Batch Quarantined",
        message=f"Batch {batch.batch_number} for {batch.medication.name} has been quarantined.",
        target_obj=batch,
        category='quarantine_notice'
    )
    messages.warning(request, f"Batch {batch.batch_number} for {batch.medication.name} has been quarantined.")
    return redirect('expiries_monitoring')


# FR2: Immutable Audit Ledger View
@require_permission('view_audit_trail')
def stock_audit_ledger_view(request):
    action_filter = request.GET.get('action', '')
    audits = StockAuditLedger.objects.all()

    if action_filter:
        audits = audits.filter(action_type=action_filter)

    verified_logs = []
    all_intact = True
    for log in audits:
        valid = log.verify_integrity()
        if not valid:
            all_intact = False
        verified_logs.append({'log': log, 'is_valid': valid})

    context = {
        'verified_logs': verified_logs,
        'all_intact': all_intact,
        'action_choices': StockAuditLedger.ACTION_TYPES,
        'action_filter': action_filter,
    }
    return render(request, 'audit/ledger.html', context)


# FR9: Comprehensive Reporting Console & Export Engine
@require_permission('generate_reports')
def reports_view(request):
    report_type = request.GET.get('type', 'stock_status')
    medications = Medication.objects.all()

    context = {
        'report_type': report_type,
        'medications': medications,
        'abc_data': calculate_abc_classification(),
        'orders': PurchaseOrder.objects.all(),
        'audits': StockAuditLedger.objects.all()[:50],
        'expiries': MedicationBatch.objects.filter(expiry_date__lte=timezone.now().date() + timedelta(days=90)),
    }
    return render(request, 'reports/reports.html', context)


@require_permission('generate_reports')
def export_report_csv(request):
    """FR9: Exports requested report in CSV format."""
    report_type = request.GET.get('type', 'stock_status')

    response = HttpResponse(content_type='text/csv')
    response['Content-Disposition'] = f'attachment; filename="pharma_{report_type}_{timezone.now().strftime("%Y%m%d")}.csv"'
    writer = csv.writer(response)

    if report_type == 'stock_status':
        writer.writerow(['SKU', 'Medication Name', 'Section', 'Current Stock', 'Reorder Point (ROP)', 'Min Stock', 'Max Stock', 'EOQ Recommended', 'Status'])
        for med in Medication.objects.all():
            writer.writerow([med.sku, med.name, med.section.name, med.current_stock, med.reorder_point, med.min_level, med.max_level, med.eoq, med.stock_status])

    elif report_type == 'abc_classification':
        writer.writerow(['SKU', 'Medication Name', 'Annual Demand', 'Unit Cost (₦)', 'Annual Consumption Value (₦)', 'Cumulative %', 'ABC Category'])
        abc_list = calculate_abc_classification()
        for item in abc_list:
            m = item['medication']
            writer.writerow([m.sku, m.name, m.annual_demand, m.unit_cost, item['annual_value'], item['cum_pct'], item['category']])

    elif report_type == 'expiries':
        writer.writerow(['Medication', 'Batch Number', 'Supplier', 'Quantity', 'Expiry Date', 'Days to Expiry', 'Status'])
        for b in MedicationBatch.objects.all():
            writer.writerow([b.medication.name, b.batch_number, b.supplier.name if b.supplier else 'N/A', b.quantity, b.expiry_date, b.days_to_expiry, b.expiry_status])

    elif report_type == 'audit_trail':
        writer.writerow(['Transaction ID', 'Timestamp', 'User', 'Action Type', 'Affected Entity', 'Entity PK', 'IP Address', 'SHA256 Hash'])
        for a in StockAuditLedger.objects.all():
            writer.writerow([a.transaction_id, a.timestamp, a.user_identity, a.action_type, a.affected_entity, a.entity_pk, a.ip_address, a.current_hash])

    return response


# FR5+: FEFO Dispensing with Cart System and Sales Transactions
@require_permission('dispense_stock')
def fefo_dispense_view(request):
    """Multi-item FEFO dispensing and POS sales management view."""
    ensure_master_defaults()
    buyer_type = _normalize_buyer_type(request.session.get('buyer_type')) or 'RETAIL'
    request.session['buyer_type'] = buyer_type
    today = timezone.localdate()
    
    medications = (
        Medication.objects.all()
        .select_related('section', 'supplier')
        .prefetch_related('batches')
        .annotate(sales_frequency=Count('salestransactionitem'))
        .order_by('-sales_frequency', 'name')
    )
    frequent_medications = list(medications[:12])
    
    catalog = {}
    for med in medications:
        active_batches = med.batches.filter(
            quantity__gt=0, expiry_date__gt=today
        ).order_by('expiry_date', 'id')
        batches_list = [{
            'id': b.id,
            'batch_number': b.batch_number,
            'quantity': b.quantity,
            'expiry_date': b.expiry_date.strftime('%Y-%m-%d'),
            'days_to_expiry': b.days_to_expiry,
        } for b in active_batches]
        fefo_batch = active_batches.first()
        med.fefo_batch = fefo_batch
        tier_prices = {}
        for tier in ('UNIT', 'SACHET', 'CARTON'):
            _, _, _, retail_price, _ = _resolve_tier_pricing(med, tier, 'RETAIL')
            _, _, _, wholesale_price, _ = _resolve_tier_pricing(med, tier, 'WHOLESALE')
            tier_prices[tier.lower()] = {
                'retail': str(retail_price),
                'wholesale': str(wholesale_price),
            }
        catalog[str(med.id)] = {
            'id': med.id,
            'uuid': str(med.uuid),
            'name': med.name,
            'sku': med.sku,
            'unit': med.unit,
            'drug_schedule': med.drug_schedule,
            'section': med.section.name if med.section else 'General',
            'supplier': med.supplier.name if med.supplier else 'N/A',
            'selling_price': str(med.selling_price_per_unit),
            'units_per_sachet': int(getattr(med, 'units_per_sachet', 10) or 1),
            'sachet_selling_price': str(getattr(med, 'sachet_selling_price', 0) or 0),
            'units_per_carton': int(getattr(med, 'units_per_carton', 100) or 1),
            'carton_selling_price': str(getattr(med, 'carton_selling_price', 0) or 0),
            'wholesale_unit_price_naira': str(med.wholesale_unit_price_naira),
            'wholesale_sachet_price_naira': str(med.wholesale_sachet_price_naira),
            'wholesale_carton_price_naira': str(med.wholesale_carton_price_naira),
            'wholesale_discount_percent': str(med.wholesale_discount_percent),
            'tier_prices': tier_prices,
            'fefo_batch_code': fefo_batch.batch_number if fefo_batch else '',
            'fefo_expiry': fefo_batch.expiry_date.strftime('%Y-%m-%d') if fefo_batch else '',
            'non_expired_stock': med.non_expired_stock,
            'reorder_point': med.reorder_point,
            'min_level': med.min_level,
            'batches': batches_list,
        }
        
    today_sales_qs = SalesTransaction.objects.filter(created_at__date=timezone.localdate())
    pharmacy = getattr(request, 'pharmacy', None) or getattr(request.user, 'pharmacy', None)
    if pharmacy:
        today_sales_qs = today_sales_qs.filter(pharmacy=pharmacy)
    today_sales_total = today_sales_qs.aggregate(Sum('total_amount_naira'))['total_amount_naira__sum'] or 0.00
    today_tx_count = today_sales_qs.count()
    today_items_qs = SalesTransactionItem.objects.filter(sales_transaction__in=today_sales_qs).select_related(
        'sales_transaction', 'medication', 'sales_transaction__pharmacist'
    ).order_by('-sales_transaction__created_at', 'medication__name')
    today_units_total = today_items_qs.aggregate(Sum('quantity_sold'))['quantity_sold__sum'] or 0
    payment_totals = {
        'today_cash_total': today_sales_qs.filter(payment_method='CASH').aggregate(total=Sum('total_amount_naira'))['total'] or Decimal('0.00'),
        'today_pos_total': today_sales_qs.filter(payment_method='POS_CARD').aggregate(total=Sum('total_amount_naira'))['total'] or Decimal('0.00'),
        'today_transfer_total': today_sales_qs.filter(payment_method='BANK_TRANSFER').aggregate(total=Sum('total_amount_naira'))['total'] or Decimal('0.00'),
        'today_ussd_total': today_sales_qs.filter(payment_method='USSD').aggregate(total=Sum('total_amount_naira'))['total'] or Decimal('0.00'),
    }
    today_line_items = [{
        'created_at': timezone.localtime(item.sales_transaction.created_at),
        'transaction_ref': item.sales_transaction.transaction_ref,
        'medication_name': item.medication.name if item.medication else 'Deleted Item',
        'sku': item.medication.sku if item.medication else 'N/A',
        'pack_quantity': item.pack_quantity,
        'pack_tier': item.get_pack_tier_display(),
        'quantity_sold': item.quantity_sold,
        'unit': item.medication.unit if item.medication else 'Units',
        'payment_method': item.sales_transaction.get_payment_method_display(),
        'payment_code': item.sales_transaction.payment_method,
        'buyer_type': item.sales_transaction.buyer_type,
        'subtotal_naira': item.subtotal_naira,
    } for item in today_items_qs]
    
    recent_sales = SalesTransaction.objects.all().prefetch_related('items__medication', 'pharmacist').order_by('-created_at')[:15]
    initial_cart_response = cart_get_contents(request)
    initial_cart_contents = json.loads(initial_cart_response.content.decode('utf-8'))
    
    context = {
        'medications': medications,
        'frequent_medications': frequent_medications,
        'frequent_med_ids': [med.id for med in frequent_medications],
        'catalog_json': catalog,
        'initial_cart_contents': initial_cart_contents,
        'today_sales_total': float(today_sales_total),
        'today_tx_count': today_tx_count,
        'today_units_total': today_units_total,
        **payment_totals,
        'today_line_items': today_line_items,
        'recent_sales': recent_sales,
        'payment_methods': SalesTransaction.PAYMENT_METHODS,
        'selected_med_id': request.GET.get('medication', ''),
        'buyer_type': buyer_type,
        'csrf_token': get_token(request),
    }
    return render(request, 'inventory/fefo_dispense.html', context)


def _normalize_buyer_type(value):
    normalized = str(value or '').strip().upper()
    if normalized in ('RETAIL', 'END_USER'):
        return 'RETAIL'
    if normalized in ('WHOLESALE', 'RESELLER'):
        return 'WHOLESALE'
    return None


def _normalize_payment_method(value):
    normalized = str(value or 'CASH').strip().upper().replace(' ', '_')
    aliases = {
        'POS': 'POS_CARD',
        'CARD': 'POS_CARD',
        'TRANSFER': 'BANK_TRANSFER',
        'BANK': 'BANK_TRANSFER',
    }
    normalized = aliases.get(normalized, normalized)
    return normalized if normalized in dict(SalesTransaction.PAYMENT_METHODS) else None


def _money(value):
    return Decimal(str(value or '0')).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)


def _resolve_tier_pricing(medication, pack_tier, buyer_type='RETAIL'):
    """Resolve pricing based on buyer tier (RETAIL vs WHOLESALE).
    
    When buyer_type == 'WHOLESALE': resolve wholesale price for the selected pack tier,
    falling back to retail price if wholesale price is 0.
    When buyer_type == 'RETAIL': use standard retail prices.
    """
    tier = (pack_tier or 'UNIT').upper()
    if tier in ('CARD', 'PACK'):
        tier = 'SACHET'
    if tier not in ('UNIT', 'SACHET', 'CARTON'):
        tier = 'UNIT'
    
    is_wholesale = _normalize_buyer_type(buyer_type) == 'WHOLESALE'
    discount_percent = min(
        max(_money(getattr(medication, 'wholesale_discount_percent', 0)), Decimal('0.00')),
        Decimal('100.00'),
    )

    def resolve_price(retail_price, wholesale_price):
        retail_price = _money(retail_price)
        if not is_wholesale:
            return retail_price
        wholesale_price = _money(wholesale_price)
        if wholesale_price > 0:
            return wholesale_price
        if discount_percent > 0:
            return _money(retail_price * (Decimal('100') - discount_percent) / Decimal('100'))
        return retail_price
    
    if tier == 'SACHET':
        multiplier = max(1, int(getattr(medication, 'units_per_sachet', 1) or 1))
        retail_price = _money(getattr(medication, 'sachet_selling_price', 0))
        if retail_price <= 0:
            retail_price = _money(medication.selling_price_per_unit * multiplier)
        tier_price = resolve_price(
            retail_price, getattr(medication, 'wholesale_sachet_price_naira', 0)
        )
        tier_label = f"Sachet ({multiplier} {medication.unit})"
    elif tier == 'CARTON':
        multiplier = max(1, int(getattr(medication, 'units_per_carton', 1) or 1))
        retail_price = _money(getattr(medication, 'carton_selling_price', 0))
        if retail_price <= 0:
            retail_price = _money(medication.selling_price_per_unit * multiplier)
        tier_price = resolve_price(
            retail_price, getattr(medication, 'wholesale_carton_price_naira', 0)
        )
        tier_label = f"Carton ({multiplier} {medication.unit})"
    else:
        multiplier = 1
        retail_price = _money(medication.selling_price_per_unit)
        tier_price = resolve_price(
            retail_price, getattr(medication, 'wholesale_unit_price_naira', 0)
        )
        tier_label = f"Unit ({medication.unit})"
    effective_unit_price = _money(tier_price / multiplier)
    return tier, tier_label, multiplier, tier_price, effective_unit_price


def _reprice_cart_item(medication, item, buyer_type):
    tier, tier_label, multiplier, pack_price, unit_price = _resolve_tier_pricing(
        medication, item.get('pack_tier', 'UNIT'), buyer_type
    )
    _, _, _, retail_pack_price, retail_unit_price = _resolve_tier_pricing(
        medication, tier, 'RETAIL'
    )
    pack_quantity = int(item.get('pack_quantity', item.get('quantity', 1)))
    item.update({
        'pack_tier': tier,
        'tier_label': tier_label,
        'multiplier': multiplier,
        'pack_quantity': pack_quantity,
        'base_units': pack_quantity * multiplier,
        'quantity': pack_quantity * multiplier,
        'pack_price': str(pack_price),
        'unit_price': str(unit_price),
        'retail_pack_price': str(retail_pack_price),
        'retail_unit_price': str(retail_unit_price),
        'discount_per_pack': str(max(retail_pack_price - pack_price, Decimal('0.00'))),
        'buyer_type': buyer_type,
    })
    return item


def _reprice_cart(cart, buyer_type):
    for item in cart.values():
        medication = get_object_or_404(Medication, id=item['medication_id'])
        _reprice_cart_item(medication, item, buyer_type)
    return cart


@require_permission('dispense_stock')
def cart_add_item(request):
    """Add an item from a form or JSON request and return/redirect with current cart state."""
    wants_json = (
        request.headers.get('x-requested-with', '').lower() == 'xmlhttprequest'
        or 'application/json' in request.headers.get('accept', '').lower()
        or request.content_type == 'application/json'
    )

    def respond(payload, status=200, message_level='success'):
        if wants_json:
            return JsonResponse(payload, status=status)
        message = payload.get('message') or payload.get('error')
        if message:
            getattr(messages, message_level)(request, message)
        return redirect('fefo_dispense')

    if request.method != 'POST':
        return respond(
            {'success': False, 'error': 'Invalid request method'},
            status=400,
            message_level='error',
        )

    try:
        if request.content_type == 'application/json':
            data = json.loads(request.body)
        else:
            data = request.POST
        if not isinstance(data, dict) and not hasattr(data, 'get'):
            raise ValueError('Request data must be an object or form submission.')

        request_id = str(data.get('request_id') or '').strip()
        processed_request_ids = request.session.get('_dispense_cart_add_request_ids', [])
        if not isinstance(processed_request_ids, list):
            processed_request_ids = []
        if request_id and request_id in processed_request_ids:
            cart_response = cart_get_contents(request)
            cart_payload = json.loads(cart_response.content.decode('utf-8'))
            if cart_response.status_code != 200:
                raise ValueError(cart_payload.get('error', 'Unable to load the cart.'))
            cart_payload.update({
                'success': True,
                'message': 'This cart request was already processed.',
                'duplicate': True,
            })
            return respond(cart_payload, message_level='info')

        medication_id = data.get('medication_id')
        pack_quantity = int(data.get('quantity', 1))
        raw_pack_tier = next(
            (
                data.get(key)
                for key in ('pack_tier', 'package_tier', 'tier')
                if data.get(key)
            ),
            '',
        )
        pack_tier = str(raw_pack_tier).strip().upper()
        buyer_type = _normalize_buyer_type(
            data.get('buyer_type') or request.session.get('buyer_type') or 'RETAIL'
        )
        if buyer_type is None:
            return JsonResponse({'error': 'Buyer type must be RETAIL or WHOLESALE.'}, status=400)

        if pack_quantity <= 0:
            return JsonResponse({'error': 'Quantity must be greater than zero'}, status=400)

        if str(medication_id).isdecimal():
            medication = get_object_or_404(Medication, id=int(medication_id))
        else:
            medication = get_object_or_404(Medication, uuid=medication_id)
        if pack_tier not in ('UNIT', 'SACHET', 'CARTON'):
            default_sachet_units = int(getattr(medication, 'units_per_sachet', 1) or 1)
            pack_tier = 'SACHET' if default_sachet_units > 1 else 'UNIT'
        tier, tier_label, multiplier, _, _ = _resolve_tier_pricing(
            medication, pack_tier, buyer_type
        )
        base_units_to_add = pack_quantity * multiplier

        today = timezone.now().date()
        available_stock = medication.batches.filter(quantity__gt=0, expiry_date__gt=today).aggregate(Sum('quantity'))['quantity__sum'] or 0

        if available_stock <= 0:
            return JsonResponse({'error': f'{medication.name} is out of stock or expired.'}, status=400)

        cart = request.session.get('cart', {})
        _reprice_cart(cart, buyer_type)
        cart_key = f"{medication.id}:{tier}"

        # Total base units across all tiers of this medication already in cart
        existing_base_units_for_med = sum(
            int(v.get('base_units', v.get('quantity', 0)))
            for v in cart.values()
            if str(v.get('medication_id')) == str(medication.id)
        )
        if existing_base_units_for_med + base_units_to_add > available_stock:
            return JsonResponse({
                'error': f'Cannot add {pack_quantity} {tier.title()}(s) ({base_units_to_add} {medication.unit}). Only {available_stock} non-expired {medication.unit} available (in cart: {existing_base_units_for_med}).',
                'available': available_stock
            }, status=400)

        if cart_key in cart:
            cart[cart_key]['pack_quantity'] = int(cart[cart_key].get('pack_quantity', 1)) + pack_quantity
        else:
            cart[cart_key] = {
                'cart_key': cart_key,
                'medication_id': medication.id,
                'name': medication.name,
                'sku': medication.sku,
                'unit': medication.unit,
                'pack_tier': tier,
                'pack_quantity': pack_quantity,
                'base_units': base_units_to_add,
                'quantity': base_units_to_add,
            }
        cart[cart_key]['pack_tier'] = tier
        _reprice_cart_item(medication, cart[cart_key], buyer_type)

        request.session['buyer_type'] = buyer_type
        request.session['cart'] = cart
        request.session.modified = True

        if request_id:
            request.session['_dispense_cart_add_request_ids'] = (
                processed_request_ids + [request_id]
            )[-32:]
            request.session.modified = True

        cart_response = cart_get_contents(request)
        cart_payload = json.loads(cart_response.content.decode('utf-8'))
        if cart_response.status_code != 200:
            raise ValueError(cart_payload.get('error', 'Unable to load the updated cart.'))
        cart_payload.update({
            'success': True,
            'message': f'Added {pack_quantity} {tier.title()}(s) of {medication.name} to cart',
            'pack_tier': cart[cart_key]['pack_tier'],
            'cart_count': sum(int(item.get('base_units', item.get('quantity', 0))) for item in cart.values()),
            'unique_items': len(cart),
        })
        return respond(cart_payload)

    except Exception as e:
        return respond(
            {'success': False, 'error': str(e) or 'Unable to add medication to cart.'},
            status=400,
            message_level='error',
        )


@require_permission('dispense_stock')
def cart_set_buyer_type(request):
    if request.method != 'POST':
        return JsonResponse({'error': 'Invalid request method'}, status=400)
    try:
        data = _dispense_request_data(request)
        buyer_type = _normalize_buyer_type(data.get('buyer_type'))
        if buyer_type is None:
            return JsonResponse({'error': 'Buyer type must be RETAIL or WHOLESALE.'}, status=400)
        cart = request.session.get('cart', {})
        _reprice_cart(cart, buyer_type)
        request.session['buyer_type'] = buyer_type
        request.session['cart'] = cart
        request.session.modified = True
        summary = _build_cart_summary(request)
        summary.update({
            'success': True,
            'buyer_type': buyer_type,
            'cart_count': sum(int(item.get('base_units', 0)) for item in cart.values()),
            'unique_items': len(cart),
        })
        return JsonResponse(summary)
    except ValueError as e:
        return JsonResponse({'success': False, 'error': str(e)}, status=400)
    except Exception as e:
        return JsonResponse({'error': str(e)}, status=400)


def _dispense_wants_json(request):
    return (
        request.headers.get('x-requested-with', '').lower() == 'xmlhttprequest'
        or 'application/json' in request.headers.get('accept', '').lower()
        or request.content_type == 'application/json'
    )


def _dispense_request_data(request):
    if request.content_type == 'application/json':
        data = json.loads(request.body)
    else:
        data = request.POST
    if not hasattr(data, 'get'):
        raise ValueError('Request data must be an object or form submission.')
    return data


def _respond_dispense_action(request, payload, status=200):
    if _dispense_wants_json(request):
        return JsonResponse(payload, status=status)
    message = payload.get('message') or payload.get('error')
    if message:
        if payload.get('success'):
            messages.success(request, message)
        else:
            messages.error(request, message)
    return redirect('fefo_dispense')


def _dispense_cart_payload(request):
    response = cart_get_contents(request)
    payload = json.loads(response.content.decode('utf-8'))
    if response.status_code != 200:
        raise ValueError(payload.get('error', 'Unable to load the updated cart.'))
    return payload


@require_permission('dispense_stock')
def cart_update_item(request):
    """Update an item from a form or JSON request and return/redirect with the cart."""
    if request.method != 'POST':
        return _respond_dispense_action(
            request,
            {'success': False, 'error': 'Invalid request method'},
            status=400,
        )

    try:
        data = _dispense_request_data(request)
        cart_key = str(
            data.get('cart_key')
            or data.get('item_id')
            or data.get('batch_id')
            or data.get('medication_id')
            or ''
        ).strip()
        if not cart_key:
            return _respond_dispense_action(
                request,
                {'success': False, 'error': 'Cart item is required.'},
                status=400,
            )
        pack_quantity = int(data.get('quantity', 0))

        if 'cart' not in request.session:
            return _respond_dispense_action(
                request,
                {'success': False, 'error': 'Cart is empty'},
                status=400,
            )

        cart = request.session['cart']
        if cart_key not in cart:
            return _respond_dispense_action(
                request,
                {'success': False, 'error': 'Item not in cart'},
                status=404,
            )

        buyer_type = _normalize_buyer_type(
            request.session.get('buyer_type') or cart[cart_key].get('buyer_type') or 'RETAIL'
        )
        if buyer_type is None:
            return _respond_dispense_action(
                request,
                {'success': False, 'error': 'Buyer type must be RETAIL or WHOLESALE.'},
                status=400,
            )

        if pack_quantity <= 0:
            del cart[cart_key]
            request.session['cart'] = cart
            request.session.modified = True
            payload = _dispense_cart_payload(request)
            payload.update({
                'success': True,
                'message': 'Item removed from cart',
                'cart_count': sum(int(item.get('base_units', item.get('quantity', 0))) for item in cart.values()),
                'unique_items': len(cart),
            })
            return _respond_dispense_action(request, payload)

        entry = cart[cart_key]
        medication = get_object_or_404(Medication, id=entry['medication_id'])
        _reprice_cart_item(medication, entry, buyer_type)
        multiplier = max(1, int(entry.get('multiplier', 1)))
        new_base_units = pack_quantity * multiplier

        today = timezone.now().date()
        available_stock = medication.batches.filter(quantity__gt=0, expiry_date__gt=today).aggregate(Sum('quantity'))['quantity__sum'] or 0

        other_units = sum(
            int(v.get('base_units', v.get('quantity', 0)))
            for k, v in cart.items()
            if k != cart_key and int(v.get('medication_id', 0)) == medication.id
        )
        if other_units + new_base_units > available_stock:
            return _respond_dispense_action(request, {
                'error': f'Cannot set {pack_quantity} pack(s) ({new_base_units} {medication.unit}). Only {available_stock} non-expired units available.',
                'available': available_stock
            }, status=400)

        entry['pack_quantity'] = pack_quantity
        entry['base_units'] = new_base_units
        entry['quantity'] = new_base_units
        _reprice_cart_item(medication, entry, buyer_type)
        request.session['buyer_type'] = buyer_type
        request.session['cart'] = cart
        request.session.modified = True

        payload = _dispense_cart_payload(request)
        payload.update({
            'success': True,
            'message': 'Cart updated successfully',
            'cart_count': sum(int(item.get('base_units', item.get('quantity', 0))) for item in cart.values()),
            'unique_items': len(cart),
        })
        return _respond_dispense_action(request, payload)

    except Exception as e:
        return _respond_dispense_action(
            request,
            {'success': False, 'error': str(e) or 'Unable to update cart item.'},
            status=400,
        )


@require_permission('dispense_stock')
def cart_remove_item(request):
    """Remove an item from a form or JSON request and return/redirect with the cart."""
    if request.method != 'POST':
        return _respond_dispense_action(
            request,
            {'success': False, 'error': 'Invalid request method'},
            status=400,
        )

    try:
        data = _dispense_request_data(request)
        cart_key = str(
            data.get('cart_key')
            or data.get('item_id')
            or data.get('batch_id')
            or data.get('medication_id')
            or ''
        ).strip()
        if not cart_key:
            return _respond_dispense_action(
                request,
                {'success': False, 'error': 'Cart item is required.'},
                status=400,
            )

        if 'cart' not in request.session:
            return _respond_dispense_action(
                request,
                {'success': False, 'error': 'Cart is empty'},
                status=400,
            )

        cart = request.session['cart']
        if cart_key not in cart:
            return _respond_dispense_action(
                request,
                {'success': False, 'error': 'Item not found in cart'},
                status=404,
            )

        med_name = cart[cart_key].get('name', 'Medication')
        del cart[cart_key]
        request.session['cart'] = cart
        request.session.modified = True

        payload = _dispense_cart_payload(request)
        payload.update({
            'success': True,
            'message': f'Removed {med_name} from cart',
            'cart_count': sum(int(item.get('base_units', item.get('quantity', 0))) for item in cart.values()),
            'unique_items': len(cart),
        })
        return _respond_dispense_action(request, payload)

    except Exception as e:
        return _respond_dispense_action(
            request,
            {'success': False, 'error': str(e) or 'Unable to remove cart item.'},
            status=400,
        )


@require_permission('dispense_stock')
def cart_get_contents(request):
    """Return tenant-scoped cart details with Decimal retail and discounted totals."""
    summary = _build_cart_summary(request)
    if 'error' in summary:
        return JsonResponse(summary, status=404)
    return JsonResponse(summary)


def _build_cart_summary(request):
    """Build the current cart's repriced item details and totals."""
    buyer_type = _normalize_buyer_type(request.session.get('buyer_type')) or 'RETAIL'
    cart = request.session.get('cart', {})
    if not cart:
        return {
            'items': [],
            'total_units': 0,
            'total_naira': '0.00',
            'retail_total_naira': '0.00',
            'discount_saved_naira': '0.00',
            'item_count': 0,
            'buyer_type': buyer_type,
            'has_restricted': False,
            'has_controlled': False,
        }

    items = []
    total_naira = Decimal('0.00')
    retail_total_naira = Decimal('0.00')
    discount_saved_naira = Decimal('0.00')
    total_units = 0
    today = timezone.now().date()

    for cart_key, item in cart.items():
        pack_qty = int(item.get('pack_quantity', item.get('quantity', 1)))
        med = Medication.objects.filter(id=item['medication_id']).first()
        if med is None:
            return {'error': 'A medication in this cart is no longer available.'}
        _reprice_cart_item(med, item, buyer_type)
        pack_tier = item['pack_tier']
        multiplier = int(item['multiplier'])
        base_units = pack_qty * multiplier
        pack_price = _money(item['pack_price'])
        retail_pack_price = _money(item['retail_pack_price'])
        discount_per_pack = _money(item['discount_per_pack'])
        subtotal = pack_price * pack_qty
        retail_subtotal = retail_pack_price * pack_qty
        discount_saved = discount_per_pack * pack_qty
        total_naira += subtotal
        retail_total_naira += retail_subtotal
        discount_saved_naira += discount_saved
        total_units += base_units

        available_stock = med.batches.filter(quantity__gt=0, expiry_date__gt=today).aggregate(Sum('quantity'))['quantity__sum'] or 0 if med else 0

        sched = med.drug_schedule if med else 'OTC'
        items.append({
            'cart_key': cart_key,
            'medication_id': item['medication_id'],
            'name': item['name'],
            'sku': item['sku'],
            'unit': item['unit'],
            'pack_tier': pack_tier,
            'tier_label': item.get('tier_label', f"{pack_tier.title()} ({multiplier} {item['unit']})"),
            'multiplier': multiplier,
            'pack_quantity': pack_qty,
            'pack_price': f'{pack_price:.2f}',
            'retail_pack_price': f'{retail_pack_price:.2f}',
            'retail_subtotal': f'{retail_subtotal:.2f}',
            'discount_saved': f'{discount_saved:.2f}',
            'base_units': base_units,
            'drug_schedule': sched,
            'is_restricted': sched in ('POM', 'CONTROLLED'),
            'quantity': pack_qty,
            'unit_price': item['unit_price'],
            'subtotal': f'{subtotal:.2f}',
            'available_stock': available_stock,
            'buyer_type': buyer_type,
        })

    request.session['buyer_type'] = buyer_type
    request.session['cart'] = cart
    request.session.modified = True
    has_restricted = any(it['is_restricted'] for it in items)
    has_controlled = any(it['drug_schedule'] == 'CONTROLLED' for it in items)
    return {
        'items': items,
        'total_units': total_units,
        'total_naira': f'{total_naira:.2f}',
        'retail_total_naira': f'{retail_total_naira:.2f}',
        'discount_saved_naira': f'{discount_saved_naira:.2f}',
        'item_count': len(items),
        'buyer_type': buyer_type,
        'has_restricted': has_restricted,
        'has_controlled': has_controlled,
    }


@require_permission('dispense_stock')
def cart_clear(request):
    """AJAX endpoint to clear entire cart."""
    if request.method != 'POST':
        return JsonResponse({'error': 'Invalid request method'}, status=400)

    request.session['cart'] = {}
    request.session.modified = True

    return JsonResponse({
        'success': True,
        'message': 'Cart cleared',
        'cart_count': 0,
        'unique_items': 0
    })


@require_permission('dispense_stock')
def checkout_and_dispense(request):
    """Finalize sale: create SalesTransaction, perform FEFO dispensing, update stock, log immutable audit trail."""
    active_pharmacy_id = getattr(request, 'pharmacy_id', None) or getattr(request.user, 'pharmacy_id', None)
    if not active_pharmacy_id:
        return _respond_dispense_action(
            request,
            {'success': False, 'error': 'No active pharmacy context found for this account.'},
            status=403,
        )
    if request.method != 'POST':
        return _respond_dispense_action(
            request,
            {'success': False, 'error': 'Invalid request method'},
            status=400,
        )

    try:
        data = _dispense_request_data(request)
        idempotency_key = str(data.get('client_idempotency_key') or '').strip()
        processed_checkouts = request.session.get('_dispense_checkout_results', {})
        if not isinstance(processed_checkouts, dict):
            processed_checkouts = {}
        if idempotency_key and idempotency_key in processed_checkouts:
            cached_payload = processed_checkouts[idempotency_key]
            if _dispense_wants_json(request):
                return JsonResponse(cached_payload)
            messages.success(request, cached_payload.get('message', 'Sale already completed.'))
            return redirect(
                'sales_receipt',
                transaction_ref=cached_payload['transaction_ref'],
            )
        cart = request.session.get('cart', {})
        if not cart:
            return _respond_dispense_action(
                request,
                {
                    'success': False,
                    'error': 'Cart is currently empty. Please add medications before checkout.',
                },
                status=400,
            )

        def text_value(key, default=''):
            value = data.get(key, default)
            return str(value if value is not None else '').strip()

        patient_info = text_value('patient_info') or text_value('customer_name')
        patient_id_or_phone = (
            text_value('patient_id_or_phone') or text_value('customer_phone')
        )
        prescriber_name = text_value('prescriber_name')
        prescriber_reg_no = text_value('prescriber_reg_no')
        health_facility = text_value('health_facility')
        payment_method = _normalize_payment_method(
            text_value('payment_method', 'CASH') or 'CASH'
        )
        if payment_method is None:
            return _respond_dispense_action(
                request,
                {'success': False, 'error': 'Select a valid payment method.'},
                status=400,
            )
        buyer_type = _normalize_buyer_type(
            text_value('buyer_type') or request.session.get('buyer_type') or 'RETAIL'
        )
        if buyer_type is None:
            return _respond_dispense_action(
                request,
                {'success': False, 'error': 'Buyer type must be RETAIL or WHOLESALE.'},
                status=400,
            )
        notes = text_value('notes')

        request.session['buyer_type'] = buyer_type
        today = timezone.now().date()

        med_ids = [int(item['medication_id']) for item in cart.values() if item.get('medication_id')]
        restricted_meds = list(Medication.objects.filter(id__in=med_ids, drug_schedule__in=['POM', 'CONTROLLED']))
        if restricted_meds:
            if not patient_info or not patient_id_or_phone:
                return _respond_dispense_action(
                    request,
                    {
                        'success': False,
                        'error': 'PCN Compliance Required: Patient Full Name and Phone/ID are mandatory when dispensing Prescription-Only or Controlled medications.',
                    },
                    status=400,
                )
            if not prescriber_name or not prescriber_reg_no:
                return _respond_dispense_action(
                    request,
                    {
                        'success': False,
                        'error': 'PCN Compliance Required: Prescriber Full Name and MDCN/PCN Registration Number are mandatory when dispensing Prescription-Only or Controlled medications.',
                    },
                    status=400,
                )

        ledger_entries = []
        with transaction.atomic():
            # Create sales transaction
            sales_tx = SalesTransaction.objects.create(
                pharmacist=request.user,
                patient_info=patient_info,
                patient_id_or_phone=patient_id_or_phone,
                prescriber_name=prescriber_name,
                prescriber_reg_no=prescriber_reg_no,
                health_facility=health_facility,
                payment_method=payment_method,
                buyer_type=buyer_type,
                notes=notes
            )

            total_amount = Decimal('0.00')
            total_discount = Decimal('0.00')
            dispensed_summary = []

            for cart_item in cart.values():
                medication_id = cart_item['medication_id']
                pack_tier = cart_item.get('pack_tier', 'UNIT')
                pack_quantity = int(cart_item.get('pack_quantity', cart_item.get('quantity', 1)))
                if pack_quantity <= 0:
                    raise ValueError(f"Invalid quantity for {cart_item.get('name', 'cart item')}.")

                medication = get_object_or_404(Medication, id=medication_id)
                tier, tier_label, multiplier, pack_price, unit_price = _resolve_tier_pricing(
                    medication, pack_tier, buyer_type
                )
                _, _, _, retail_pack_price, retail_unit_price = _resolve_tier_pricing(
                    medication, tier, 'RETAIL'
                )
                quantity_to_dispense = pack_quantity * multiplier
                discount_per_pack = max(retail_pack_price - pack_price, Decimal('0.00'))
                item_discount = discount_per_pack * pack_quantity

                # FEFO: Get active non-expired batches ordered by earliest expiry date first
                active_batches = list(
                    medication.batches.select_for_update().filter(
                        quantity__gt=0, expiry_date__gt=today
                    ).order_by('expiry_date', 'id')
                )

                total_available = sum(b.quantity for b in active_batches)
                if quantity_to_dispense > total_available:
                    raise ValueError(f"Insufficient stock for {medication.name}. Available non-expired: {total_available}, Requested: {quantity_to_dispense}")

                # Perform FEFO deduction
                remaining_needed = quantity_to_dispense
                batch_details = []
                before_stock = medication.current_stock

                for batch in active_batches:
                    if remaining_needed <= 0:
                        break

                    deduct = min(batch.quantity, remaining_needed)
                    batch.quantity -= deduct
                    batch.save()
                    remaining_needed -= deduct

                    batch_details.append({
                        'batch_number': batch.batch_number,
                        'expiry_date': str(batch.expiry_date),
                        'deducted_qty': deduct
                    })

                after_stock = medication.current_stock

                # Create sales transaction item
                subtotal = pack_price * pack_quantity
                total_amount += subtotal
                total_discount += item_discount

                SalesTransactionItem.objects.create(
                    sales_transaction=sales_tx,
                    medication=medication,
                    buyer_type=buyer_type,
                    pack_tier=tier,
                    pack_quantity=pack_quantity,
                    pack_price_naira=pack_price,
                    retail_unit_price_naira=retail_unit_price,
                    discount_amount_naira=item_discount,
                    quantity_sold=quantity_to_dispense,
                    unit_price_naira=unit_price,
                    subtotal_naira=subtotal
                )

                dispensed_summary.append({
                    'medication_id': medication.id,
                    'name': medication.name,
                    'sku': medication.sku,
                    'unit': medication.unit,
                    'pack_tier': tier,
                    'pack_quantity': pack_quantity,
                    'quantity': quantity_to_dispense,
                    'unit_price': str(unit_price),
                    'retail_price': str(retail_pack_price),
                    'discount_amount_naira': f'{item_discount:.2f}',
                    'subtotal': f'{subtotal:.2f}',
                    'tier_label': tier_label,
                    'batches': batch_details,
                    'before_stock': before_stock,
                    'remaining_stock': after_stock
                })

                # Log immutable StockAuditLedger entry
                batch_str_list = [f"Batch {b['batch_number']} (Exp: {b['expiry_date']}): -{b['deducted_qty']}" for b in batch_details]
                ledger_entry = log_audit_trail(
                    request,
                    'DISPENSE_FEFO',
                    'Medication',
                    medication.id,
                    {'stock': before_stock},
                    {
                        'stock': after_stock,
                        'dispensed_qty': quantity_to_dispense,
                        'batches': batch_str_list,
                        'buyer_type': buyer_type,
                        'retail_pack_price_naira': str(retail_pack_price),
                        'discount_amount_naira': str(item_discount),
                        'unit_price_naira': str(unit_price),
                        'subtotal_naira': str(subtotal),
                        'transaction_ref': sales_tx.transaction_ref
                    },
                    f"POS Sale #{sales_tx.transaction_ref}: Dispensed {quantity_to_dispense} {medication.unit} @ ₦{unit_price:,.2f} ({sales_tx.get_payment_method_display()})"
                )
                if ledger_entry:
                    ledger_entries.append({
                        'transaction_id': ledger_entry.transaction_id,
                        'action_type': ledger_entry.action_type,
                        'entity': ledger_entry.affected_entity,
                        'entity_pk': ledger_entry.entity_pk,
                        'current_hash': ledger_entry.current_hash,
                    })

                # Real-time alert notifications for low stock & ROP breach (non-blocking)
                try:
                    tenant_recipients = User.objects.filter(
                        pharmacy_id=medication.pharmacy_id,
                        is_active=True
                    )
                    if after_stock == 0:
                        NotificationService.send_bulk_notification(
                            recipients=tenant_recipients,
                            actor=request.user,
                            title="OUT OF STOCK ALERT",
                            message=f"Critical: {medication.name} is now completely out of stock!",
                            target_obj=medication,
                            category='out_of_stock'
                        )
                    elif after_stock <= medication.reorder_point:
                        NotificationService.send_bulk_notification(
                            recipients=tenant_recipients,
                            actor=request.user,
                            title="ROP BREACH ALERT",
                            message=f"Warning: {medication.name} stock ({after_stock}) has reached or dropped below ROP ({medication.reorder_point}).",
                            target_obj=medication,
                            category='rop_alert'
                        )
                except Exception:
                    pass

            # Update transaction total
            sales_tx.total_amount_naira = total_amount
            sales_tx.discount_amount_naira = total_discount
            sales_tx.save()

            # Clear cart session
            request.session['cart'] = {}
            request.session.modified = True

            pharmacy_obj = getattr(request, 'pharmacy', None) or getattr(request.user, 'pharmacy', None)
            dispenser_name = (request.user.get_full_name() or '').strip() or request.user.email
            local_created_at = timezone.localtime(sales_tx.created_at)

            checkout_payload = {
                'success': True,
                'transaction_ref': sales_tx.transaction_ref,
                'uuid': str(sales_tx.uuid),
                'buyer_type': buyer_type,
                'discount_amount_naira': f'{total_discount:.2f}',
                'total_amount_naira': f'{total_amount:.2f}',
                'payment_method': sales_tx.get_payment_method_display(),
                'patient_info': sales_tx.patient_info,
                'notes': sales_tx.notes,
                'pharmacist': dispenser_name,
                'created_at': local_created_at.strftime('%b %d, %Y • %I:%M %p'),
                'created_at_iso': local_created_at.isoformat(),
                'payment_method_code': sales_tx.payment_method,
                'branch': {
                    'shop_name': pharmacy_obj.shop_name if pharmacy_obj else 'PharmaAudit OS',
                    'branch_code': pharmacy_obj.branch_code if pharmacy_obj else '',
                    'physical_address': pharmacy_obj.address if pharmacy_obj else '',
                    'contact_phone': pharmacy_obj.contact_phone if pharmacy_obj else '',
                    'pcn_license_number': pharmacy_obj.pcn_license_number if pharmacy_obj else '',
                    'logo_data': pharmacy_obj.logo_data if pharmacy_obj else '',
                },
                'total_units': sum(s['quantity'] for s in dispensed_summary),
                'items_count': len(dispensed_summary),
                'dispensed_items': dispensed_summary,
                'ledger_entries': ledger_entries,
                'receipt_url': reverse(
                    'sales_receipt',
                    kwargs={'transaction_ref': sales_tx.transaction_ref},
                ),
                'message': f'Dispense and Sale completed successfully! Ref: {sales_tx.transaction_ref}',
            }

        checkout_payload['cart_contents'] = _dispense_cart_payload(request)
        if idempotency_key:
            processed_checkouts[idempotency_key] = checkout_payload
            request.session['_dispense_checkout_results'] = dict(
                list(processed_checkouts.items())[-32:]
            )
            request.session.modified = True
        if _dispense_wants_json(request):
            return JsonResponse(checkout_payload)
        messages.success(request, checkout_payload['message'])
        return redirect(
            'sales_receipt',
            transaction_ref=checkout_payload['transaction_ref'],
        )

    except ValueError as e:
        return _respond_dispense_action(
            request,
            {'success': False, 'error': str(e)},
            status=400,
        )
    except Exception as e:
        return _respond_dispense_action(
            request,
            {'success': False, 'error': f'Checkout error: {str(e)}'},
            status=500,
        )


@login_required
def sales_receipt_view(request, transaction_ref):
    """View / print / download a sales receipt."""
    sales_tx = get_object_or_404(
        SalesTransaction.objects.select_related('pharmacist', 'pharmacy').prefetch_related('items__medication'),
        transaction_ref=transaction_ref,
    )
    
    if request.headers.get('x-requested-with') == 'XMLHttpRequest' or request.GET.get('format') == 'json':
        items_data = [{
            'medication_name': item.medication.name if item.medication else 'Unknown Item',
            'sku': item.medication.sku if item.medication else 'N/A',
            'unit': item.medication.unit if item.medication else 'unit',
            'pack_tier': item.get_pack_tier_display() if hasattr(item, 'get_pack_tier_display') else 'Unit',
            'pack_quantity': getattr(item, 'pack_quantity', item.quantity_sold),
            'pack_price': float(getattr(item, 'pack_price_naira', 0) or item.unit_price_naira),
            'quantity': item.quantity_sold,
            'unit_price': float(item.unit_price_naira),
            'subtotal': float(item.subtotal_naira)
        } for item in sales_tx.items.all()]
        
        dispenser_name = (
            (sales_tx.pharmacist.get_full_name() or '').strip() or sales_tx.pharmacist.email
            if sales_tx.pharmacist else 'System'
        )
        return JsonResponse({
            'transaction_ref': sales_tx.transaction_ref,
            'uuid': str(sales_tx.uuid),
            'created_at': timezone.localtime(sales_tx.created_at).strftime('%b %d, %Y • %I:%M %p'),
            'pharmacist': dispenser_name,
            'patient_info': sales_tx.patient_info,
            'payment_method': sales_tx.get_payment_method_display(),
            'notes': sales_tx.notes,
            'total_amount_naira': float(sales_tx.total_amount_naira),
            'items': items_data
        })
        
    pharmacy = getattr(sales_tx, 'pharmacy', None) or getattr(request, 'pharmacy', None) or getattr(request.user, 'pharmacy', None)
    return render(request, 'inventory/sales_receipt.html', {
        'transaction': sales_tx,
        'pharmacy': pharmacy,
        'retail_subtotal_naira': (
            sales_tx.total_amount_naira + sales_tx.discount_amount_naira
            if sales_tx.buyer_type == 'WHOLESALE'
            else sales_tx.total_amount_naira
        ),
    })


@login_required
def sales_history_view(request):
    """Searchable, itemized sales audit sheet and receipt summary."""
    pharmacy = getattr(request, 'pharmacy', None) or getattr(request.user, 'pharmacy', None)
    qs = SalesTransaction.objects.select_related('pharmacist').prefetch_related('items__medication').order_by('-created_at')
    if pharmacy:
        qs = qs.filter(pharmacy=pharmacy)

    q = (request.GET.get('q') or '').strip()
    payment_method = (request.GET.get('payment_method') or '').strip().upper()
    if payment_method:
        payment_method = _normalize_payment_method(payment_method)
        if payment_method is None:
            return HttpResponseBadRequest('Invalid payment method filter.')
    buyer_type = (request.GET.get('buyer_type') or '').strip().upper()
    if buyer_type:
        buyer_type = _normalize_buyer_type(buyer_type)
        if buyer_type is None:
            return HttpResponseBadRequest('Invalid buyer type filter.')
    date_from = (request.GET.get('date_from') or '').strip()
    date_to = (request.GET.get('date_to') or '').strip()
    period = (request.GET.get('period') or ('all' if date_from or date_to else 'today')).strip().lower()
    sort = (request.GET.get('sort') or 'newest').strip().lower()
    view_mode = (request.GET.get('view') or 'sheet').strip().lower()
    if view_mode not in ('sheet', 'receipts'):
        view_mode = 'sheet'
    if sort not in ('newest', 'payment_mode', 'medication', 'highest'):
        sort = 'newest'

    today = timezone.localdate()
    period_days = {
        'today': 0, 'week': 6, '7d': 6, 'month': 29, '30d': 29,
        '6m': 182, 'annual': 364,
    }
    if period not in period_days and period != 'all':
        return HttpResponseBadRequest('Invalid audit period.')
    if period in period_days and not (date_from or date_to):
        qs = qs.filter(created_at__date__gte=today - timedelta(days=period_days[period]))

    try:
        parsed_date_from = date.fromisoformat(date_from) if date_from else None
        parsed_date_to = date.fromisoformat(date_to) if date_to else None
    except ValueError:
        return HttpResponseBadRequest('Dates must use YYYY-MM-DD format.')
    if parsed_date_from and parsed_date_to and parsed_date_from > parsed_date_to:
        return HttpResponseBadRequest('The start date must not be after the end date.')
    if parsed_date_from:
        qs = qs.filter(created_at__date__gte=parsed_date_from)
    if parsed_date_to:
        qs = qs.filter(created_at__date__lte=parsed_date_to)
    if payment_method:
        qs = qs.filter(payment_method=payment_method)
    if buyer_type:
        qs = qs.filter(buyer_type=buyer_type)
    if q:
        qs = qs.filter(
            Q(transaction_ref__icontains=q)
            | Q(patient_info__icontains=q)
            | Q(patient_id_or_phone__icontains=q)
            | Q(notes__icontains=q)
            | Q(pharmacist__first_name__icontains=q)
            | Q(pharmacist__last_name__icontains=q)
            | Q(pharmacist__email__icontains=q)
            | Q(items__medication__name__icontains=q)
            | Q(items__medication__sku__icontains=q)
        ).distinct()

    agg = qs.aggregate(
        total_revenue=Sum('total_amount_naira'),
        total_count=Count('id', distinct=True),
        cash_total=Sum('total_amount_naira', filter=Q(payment_method='CASH')),
        pos_total=Sum('total_amount_naira', filter=Q(payment_method='POS_CARD')),
        transfer_total=Sum('total_amount_naira', filter=Q(payment_method='BANK_TRANSFER')),
        ussd_total=Sum('total_amount_naira', filter=Q(payment_method='USSD')),
        retail_total=Sum('total_amount_naira', filter=Q(buyer_type='RETAIL')),
        wholesale_total=Sum('total_amount_naira', filter=Q(buyer_type='WHOLESALE')),
    )

    if sort == 'payment_mode':
        qs = qs.order_by('payment_method', '-created_at')
    elif sort == 'medication':
        qs = qs.annotate(first_medication=Min('items__medication__name')).order_by(
            'first_medication', '-created_at'
        )
    elif sort == 'highest':
        qs = qs.order_by('-total_amount_naira', '-created_at')
    else:
        qs = qs.order_by('-created_at')

    sheet_items = SalesTransactionItem.objects.filter(
        sales_transaction__in=qs
    ).select_related('sales_transaction', 'sales_transaction__pharmacist', 'medication')
    if q:
        sheet_items = sheet_items.filter(
            Q(medication__name__icontains=q)
            | Q(medication__sku__icontains=q)
            | Q(sales_transaction__transaction_ref__icontains=q)
            | Q(sales_transaction__patient_info__icontains=q)
            | Q(sales_transaction__patient_id_or_phone__icontains=q)
            | Q(sales_transaction__notes__icontains=q)
            | Q(sales_transaction__pharmacist__first_name__icontains=q)
            | Q(sales_transaction__pharmacist__last_name__icontains=q)
            | Q(sales_transaction__pharmacist__email__icontains=q)
        )
    if sort == 'payment_mode':
        sheet_items = sheet_items.order_by(
            'sales_transaction__payment_method', '-sales_transaction__created_at', 'medication__name'
        )
    elif sort == 'medication':
        sheet_items = sheet_items.order_by('medication__name', '-sales_transaction__created_at')
    elif sort == 'highest':
        sheet_items = sheet_items.order_by('-subtotal_naira', '-sales_transaction__created_at')
    else:
        sheet_items = sheet_items.order_by('-sales_transaction__created_at', 'medication__name')
    units_total = sheet_items.aggregate(total=Sum('quantity_sold'))['total'] or 0
    totals = {
        'total_revenue': agg['total_revenue'] or Decimal('0.00'),
        'total_count': agg['total_count'] or 0,
        'total_units_sold': units_total,
        'cash_total': agg['cash_total'] or Decimal('0.00'),
        'pos_total': agg['pos_total'] or Decimal('0.00'),
        'transfer_total': agg['transfer_total'] or Decimal('0.00'),
        'ussd_total': agg['ussd_total'] or Decimal('0.00'),
        'retail_total': agg['retail_total'] or Decimal('0.00'),
        'wholesale_total': agg['wholesale_total'] or Decimal('0.00'),
    }

    if request.GET.get('export') in ('csv', 'sheet_csv'):
        export_type = request.GET.get('export')
        response = HttpResponse(content_type='text/csv; charset=utf-8')
        response.write('\ufeff')
        response['Content-Disposition'] = f'attachment; filename="sales_audit_{today.isoformat()}.csv"'
        writer = csv.writer(response)
        if export_type == 'sheet_csv':
            writer.writerow([
                'Date & Time', 'Receipt Ref', 'Stock Name', 'SKU', 'Tier',
                'Pack Quantity', 'Base Units', 'Payment Method', 'Buyer Type',
                'Pharmacist', 'Line Total (NGN)',
            ])
            for item in sheet_items:
                sales_tx = item.sales_transaction
                pharmacist = sales_tx.pharmacist
                dispenser = (
                    (pharmacist.get_full_name() or '').strip() or pharmacist.email
                    if pharmacist else 'System'
                )
                writer.writerow([
                    timezone.localtime(sales_tx.created_at).strftime('%Y-%m-%d %H:%M'),
                    sales_tx.transaction_ref,
                    item.medication.name if item.medication else 'Deleted Item',
                    item.medication.sku if item.medication else 'N/A',
                    item.get_pack_tier_display(),
                    item.pack_quantity,
                    item.quantity_sold,
                    sales_tx.get_payment_method_display(),
                    sales_tx.get_buyer_type_display(),
                    dispenser,
                    f'{item.subtotal_naira:.2f}',
                ])
        else:
            writer.writerow([
                'Transaction Ref', 'Date & Time', 'Patient / Rx Ref',
                'Payment Method', 'Buyer Type', 'Items Dispensed',
                'Total Amount (NGN)', 'Dispensing Pharmacist', 'Notes',
            ])
            for sales_tx in qs:
                pharmacist = sales_tx.pharmacist
                dispenser = (
                    (pharmacist.get_full_name() or '').strip() or pharmacist.email
                    if pharmacist else 'System'
                )
                items_str = '; '.join(
                    f"{item.medication.name if item.medication else 'Item'} x{item.quantity_sold}"
                    for item in sales_tx.items.all()
                )
                writer.writerow([
                    sales_tx.transaction_ref,
                    timezone.localtime(sales_tx.created_at).strftime('%Y-%m-%d %H:%M'),
                    sales_tx.patient_info or 'Walk-in Patient',
                    sales_tx.get_payment_method_display(),
                    sales_tx.get_buyer_type_display(),
                    items_str,
                    f'{sales_tx.total_amount_naira:.2f}',
                    dispenser,
                    sales_tx.notes or '',
                ])
        writer.writerow([])
        writer.writerow(['Payment-Mode Reconciliation'])
        writer.writerow(['Total Revenue (NGN)', f"{totals['total_revenue']:.2f}"])
        writer.writerow(['Receipts', totals['total_count']])
        writer.writerow(['Units Sold', totals['total_units_sold']])
        writer.writerow(['Cash (NGN)', f"{totals['cash_total']:.2f}"])
        writer.writerow(['POS / Card (NGN)', f"{totals['pos_total']:.2f}"])
        writer.writerow(['Bank Transfer (NGN)', f"{totals['transfer_total']:.2f}"])
        writer.writerow(['USSD (NGN)', f"{totals['ussd_total']:.2f}"])
        writer.writerow(['Retail (NGN)', f"{totals['retail_total']:.2f}"])
        writer.writerow(['Wholesale (NGN)', f"{totals['wholesale_total']:.2f}"])
        return response

    period_labels = {
        'today': 'Today', 'week': 'Last 7 Days', '7d': 'Last 7 Days',
        'month': 'Last 30 Days', '30d': 'Last 30 Days', '6m': 'Last 6 Months',
        'annual': 'Last 12 Months', 'all': 'All Time',
    }
    return render(request, 'inventory/sales_history.html', {
        'pharmacy': pharmacy,
        'transactions': qs,
        'sheet_items': sheet_items,
        'view_mode': view_mode,
        'period_label': 'Custom Range' if date_from or date_to else period_labels.get(period, 'All Time'),
        **totals,
        'payment_choices': SalesTransaction.PAYMENT_METHODS,
        'filters': {
            'q': q,
            'payment_method': payment_method or '',
            'buyer_type': buyer_type or '',
            'period': period or 'all',
            'date_from': date_from,
            'date_to': date_to,
            'sort': sort,
        },
    })


@login_required


@require_POST
def medication_schedule_update_view(request, med_id):
    """Update PCN/NAFDAC regulatory drug schedule (OTC / POM / CONTROLLED) directly from catalog."""
    med = get_object_or_404(Medication, id=med_id)
    new_sched = (request.POST.get('drug_schedule') or '').strip()
    if new_sched in dict(Medication.DRUG_SCHEDULES):
        med.drug_schedule = new_sched
        med.save(update_fields=['drug_schedule', 'updated_at'])
        messages.success(request, f"Updated '{med.name}' schedule to {med.get_drug_schedule_display()}.")
    return redirect(request.META.get('HTTP_REFERER') or 'sections_list')


@login_required
def controlled_register_view(request):
    """PCN / NAFDAC Controlled Substances & Prescription-Only Dispensing Register."""
    import csv
    from django.core.paginator import Paginator
    from django.db.models import Q, Sum
    from django.http import HttpResponse

    pharmacy = getattr(request, 'pharmacy', None) or getattr(request.user, 'pharmacy', None)
    qs = SalesTransactionItem.objects.select_related(
        'sales_transaction',
        'sales_transaction__pharmacist',
        'medication',
    ).filter(
        medication__drug_schedule__in=['POM', 'CONTROLLED']
    ).order_by('-sales_transaction__created_at')

    if pharmacy:
        qs = qs.filter(sales_transaction__pharmacy=pharmacy)

    schedule = (request.GET.get('schedule') or '').strip()
    q = (request.GET.get('q') or '').strip()
    date_from = (request.GET.get('date_from') or '').strip()
    date_to = (request.GET.get('date_to') or '').strip()

    if schedule in ('POM', 'CONTROLLED'):
        qs = qs.filter(medication__drug_schedule=schedule)
    if date_from:
        qs = qs.filter(sales_transaction__created_at__date__gte=date_from)
    if date_to:
        qs = qs.filter(sales_transaction__created_at__date__lte=date_to)
    if q:
        qs = qs.filter(
            Q(sales_transaction__transaction_ref__icontains=q)
            | Q(sales_transaction__patient_info__icontains=q)
            | Q(sales_transaction__patient_id_or_phone__icontains=q)
            | Q(sales_transaction__prescriber_name__icontains=q)
            | Q(sales_transaction__prescriber_reg_no__icontains=q)
            | Q(medication__name__icontains=q)
            | Q(medication__sku__icontains=q)
        )

    controlled_units = qs.filter(medication__drug_schedule='CONTROLLED').aggregate(s=Sum('quantity_sold'))['s'] or 0
    pom_units = qs.filter(medication__drug_schedule='POM').aggregate(s=Sum('quantity_sold'))['s'] or 0
    total_entries = qs.count()

    if request.GET.get('export') == 'csv':
        response = HttpResponse(content_type='text/csv')
        response['Content-Disposition'] = f'attachment; filename="pcn_controlled_rx_register_{timezone.localdate().isoformat()}.csv"'
        writer = csv.writer(response)
        writer.writerow([
            'Date & Time', 'Receipt Ref', 'Schedule', 'Medication Name', 'SKU',
            'Qty Dispensed', 'Unit', 'Patient Name', 'Patient Phone/ID',
            'Prescriber Name', 'MDCN / PCN Reg No.', 'Hospital / Clinic', 'Dispensing Pharmacist'
        ])
        for item in qs:
            tx = item.sales_transaction
            dispenser = ((tx.pharmacist.get_full_name() or '').strip() or tx.pharmacist.email) if tx.pharmacist else 'System'
            writer.writerow([
                timezone.localtime(tx.created_at).strftime('%Y-%m-%d %H:%M'),
                tx.transaction_ref,
                item.medication.get_drug_schedule_display() if item.medication else '',
                item.medication.name if item.medication else '',
                item.medication.sku if item.medication else '',
                item.quantity_sold,
                item.medication.unit if item.medication else '',
                tx.patient_info,
                tx.patient_id_or_phone,
                tx.prescriber_name,
                tx.prescriber_reg_no,
                tx.health_facility,
                dispenser,
            ])
        return response

    paginator = Paginator(qs, 25)
    page_obj = paginator.get_page(request.GET.get('page'))

    return render(request, 'audit/controlled_register.html', {
        'pharmacy': pharmacy,
        'page_obj': page_obj,
        'entries': page_obj.object_list,
        'controlled_units': controlled_units,
        'pom_units': pom_units,
        'total_entries': total_entries,
        'filters': {
            'schedule': schedule,
            'q': q,
            'date_from': date_from,
            'date_to': date_to,
        },
    })


@login_required
@require_POST
def clear_sample_data(request):
    """Clear all sample data for a pharmacy, keeping only the pharmacy and user."""
    if not (request.user.is_superuser or getattr(request.user, 'role', '') == 'ADMIN'):
        messages.error(request, 'Only Branch Administrators can clear pharmacy data.')
        return redirect('dashboard')
    if not request.user.pharmacy:
        return redirect('dashboard')

    pharmacy = request.user.pharmacy
    with pharmacy_context(pharmacy.id):
        MedicationBatch.objects.all().delete()
        Medication.objects.all().delete()
        PharmacySection.objects.all().delete()
        Supplier.objects.all().delete()
        messages.success(request, 'Sample pharmacy data cleared successfully.')

    return redirect('dashboard')


from django.contrib.auth import views as auth_views

def password_reset_view(request):
    """Self-service password reset using tenant-aware form."""
    return auth_views.PasswordResetView.as_view(
        template_name='auth/password_reset.html',
        form_class=TenantAwarePasswordResetForm
    )(request)

def password_reset_done_view(request):
    """Password reset done view."""
    return auth_views.PasswordResetDoneView.as_view(
        template_name='auth/password_reset_done.html'
    )(request)

class TenantAwarePasswordResetConfirmView(auth_views.PasswordResetConfirmView):
    def form_valid(self, form):
        form.user._bypass_pharmacy_check = True
        return super().form_valid(form)

    """Bypass tenant-scoped default manager when validating reset links."""
    def get_user(self, uidb64):
        from django.contrib.auth import get_user_model
        from django.core.exceptions import ValidationError
        from django.utils.http import urlsafe_base64_decode
        UserModel = get_user_model()
        try:
            uid = urlsafe_base64_decode(uidb64).decode()
            return UserModel._base_manager.get(pk=uid)
        except (TypeError, ValueError, OverflowError, UserModel.DoesNotExist, ValidationError):
            return None


def password_reset_confirm_view(request, uidb64, token):
    """Password reset confirm view."""
    return TenantAwarePasswordResetConfirmView.as_view(
        template_name='auth/password_reset_confirm.html'
    )(request, uidb64=uidb64, token=token)

def password_reset_complete_view(request):
    """Password reset complete view."""
    return auth_views.PasswordResetCompleteView.as_view(
        template_name='auth/password_reset_complete.html'
    )(request)


def healthz_view(request):
    """Lightweight health check endpoint returning OK without hitting the database.
    Used by uptime pingers and client wake-up scripts.
    """
    return JsonResponse({"status": "ok"})


@login_required
@require_POST
@require_permission('dispense_stock')
def ai_cart_check_view(request):
    try:
        payload = json.loads(request.body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return JsonResponse({'error': 'Request body must be valid JSON.'}, status=400)
    medication_names = payload.get('medication_names') if isinstance(payload, dict) else None
    if not isinstance(medication_names, list) or any(
        not isinstance(name, str) for name in medication_names
    ):
        return JsonResponse(
            {'error': 'medication_names must be a list of strings.'},
            status=400,
        )
    if len(medication_names) > 20:
        return JsonResponse(
            {'error': 'At most 20 medications can be checked at once.'},
            status=400,
        )
    return JsonResponse(check_cart_interactions(medication_names))


@login_required
@require_POST
def ai_scan_invoice_view(request):
    image = request.FILES.get('image')
    if image is None:
        return JsonResponse({'error': 'Upload an invoice image using the image field.'}, status=400)
    if image.size > 2 * 1024 * 1024:
        return JsonResponse({'error': 'Invoice images must be 2 MB or smaller.'}, status=400)
    mime_type = image.content_type or ''
    if not mime_type.startswith('image/'):
        return JsonResponse({'error': 'The uploaded invoice must be an image.'}, status=400)
    return JsonResponse({
        'items': parse_supplier_invoice(image.read(), mime_type),
    })


def help_view(request):
    """Help & FAQ page for the application."""
    from .tenancy import get_current_pharmacy_id
    pharmacy_id = get_current_pharmacy_id()
    role_data = _get_role_sections(request.user) if request.user.is_authenticated else {'title': 'Help & FAQ', 'sections': []}
    sections = role_data.get('sections', [])
    all_items = [
        {**item, 'category': sec.get('category', '')}
        for sec in sections
        for item in sec.get('items', [])
    ]
    context = {
        'pharmacy_id': pharmacy_id,
        'faq_title': role_data.get('title', 'Help & FAQ'),
        'sections': sections,
        'all_items': all_items,
    }
    return render(request, 'help_faq.html', context)


def sw_js(request):
    """Serve the service worker JavaScript with correct content type."""
    response = HttpResponse(content_type='application/javascript')
    response['Service-Worker-Allowed'] = '/'
    # Read the sw.js file and serve it
    import os
    sw_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'static', 'sw.js')
    if os.path.exists(sw_path):
        with open(sw_path, 'rb') as f:
            response.content = f.read()
    else:
        response.content = b'# Pharmaudit OS Service Worker - fallback content'
    return response


def manifest_json(request):
    """Serve the web app manifest with correct content type."""
    response = HttpResponse(content_type='application/manifest+json')
    manifest_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'static', 'manifest.json')
    if os.path.exists(manifest_path):
        with open(manifest_path, 'rb') as f:
            response.content = f.read()
    else:
        response.content = b'# Pharmaudit OS Manifest - fallback content'
    return response


def offline_view(request):
    """Serve the offline fallback template for when network is unavailable."""
    from django.shortcuts import render
    return render(request, 'app/offline.html')


# --- Founder Portal (Item 6) ---

@login_required
def founder_dashboard_view(request):
    """Super-admin Regulatory & Compliance Command Center."""
    if not request.user.is_superuser:
        return redirect('dashboard')

    from app.models import Pharmacy, CustomUser

    if request.method == 'POST':
        pharmacy_id = request.POST.get('pharmacy_id')
        action = request.POST.get('action')

        if pharmacy_id and action:
            pharmacy = get_object_or_404(Pharmacy._base_manager, id=pharmacy_id)

            if action == 'approve_activation':
                with pharmacy_context(pharmacy.id):
                    SalesTransactionItem.objects.all().delete()
                    SalesTransaction.objects.all().delete()
                    StockAuditLedger.objects.all().delete()
                    PurchaseOrderItem.objects.all().delete()
                    PurchaseOrder.objects.all().delete()
                    MedicationBatch.objects.all().delete()
                    Medication.objects.all().delete()
                pharmacy.activation_status = 'ACTIVE'
                pharmacy.is_active = True
                pharmacy.activation_reviewed_at = timezone.now()
                pharmacy.rejection_reason = ''
                pharmacy.save()
                messages.success(request, f'"{pharmacy.shop_name}" verified & activated for live production! Demo sandbox data cleared.')
            elif action == 'reject_activation':
                reason = request.POST.get('rejection_reason', '').strip() or 'PCN license details could not be verified. Please update and resubmit.'
                pharmacy.activation_status = 'REJECTED'
                pharmacy.activation_reviewed_at = timezone.now()
                pharmacy.rejection_reason = reason
                pharmacy.save()
                messages.warning(request, f'Activation request for "{pharmacy.shop_name}" declined.')
            elif action == 'suspend':
                pharmacy.is_active = False
                pharmacy.save()
                messages.success(request, f'Pharmacy branch "{pharmacy.shop_name}" suspended.')
            elif action == 'activate':
                pharmacy.is_active = True
                pharmacy.activation_status = 'ACTIVE'
                pharmacy.save()
                messages.success(request, f'Pharmacy branch "{pharmacy.shop_name}" re-activated.')
            elif action == 'delete':
                from django.db import transaction
                with transaction.atomic():
                    with pharmacy_context(pharmacy.id):
                        SalesTransactionItem.objects.all().delete()
                        SalesTransaction.objects.all().delete()
                        StockAuditLedger.objects.all().delete()
                        PurchaseOrderItem.objects.all().delete()
                        PurchaseOrder.objects.all().delete()
                        MedicationBatch.objects.all().delete()
                        Medication.objects.all().delete()
                        PharmacySection.objects.all().delete()
                        Supplier.objects.all().delete()
                    CustomUser._base_manager.filter(pharmacy=pharmacy).delete()
                    pharmacy.delete()
                messages.success(request, f'Pharmacy branch "{pharmacy.shop_name}" permanently deleted.')
            return redirect('founder_dashboard')

        user_id = request.POST.get('user_id')
        user_action = request.POST.get('user_action')
        if user_id and user_action:
            target_user = get_object_or_404(CustomUser._base_manager, id=user_id)
            if target_user != request.user:
                target_user._bypass_pharmacy_check = True
                if user_action == 'suspend_toggle':
                    target_user.is_active = not target_user.is_active
                    target_user.save()
                    messages.success(request, f'Updated active status for {target_user.email}.')
                elif user_action == 'change_role':
                    new_role = request.POST.get('new_role')
                    if new_role in ('ADMIN', 'PHARMACIST', 'MANAGER'):
                        target_user.role = new_role
                        target_user.save()
                        messages.success(request, f'Updated role for {target_user.email} to {new_role}.')
                elif user_action == 'reset_password':
                    import secrets
                    temp_pw = secrets.token_urlsafe(10)
                    target_user.set_password(temp_pw)
                    target_user.save()
                    messages.success(request, f'Temporary password for {target_user.email}: {temp_pw}')
                elif user_action == 'delete':
                    target_user.delete()
                    messages.success(request, f'User {target_user.email} deleted.')
            return redirect('founder_dashboard')

    all_pharmacies = Pharmacy._base_manager.all().order_by('-created_at').annotate(
        user_count=Count('customuser_records')
    )
    demo_count = all_pharmacies.filter(activation_status='DEMO').count()
    pending_count = all_pharmacies.filter(activation_status='PENDING').count()
    active_live_count = all_pharmacies.filter(activation_status='ACTIVE', is_active=True).count()
    rejected_count = all_pharmacies.filter(activation_status='REJECTED').count()
    total_branches = all_pharmacies.count()

    activation_requests = all_pharmacies.filter(activation_status__in=['PENDING', 'REJECTED']).order_by('-activation_requested_at', '-created_at')

    search_query = request.GET.get('q', '').strip()
    pharmacies = all_pharmacies
    if search_query:
        pharmacies = pharmacies.filter(
            Q(shop_name__icontains=search_query) |
            Q(email__icontains=search_query) |
            Q(pcn_license_number__icontains=search_query)
        )

    users = CustomUser._base_manager.all().select_related('pharmacy').order_by('-date_joined')

    return render(request, 'founder_dashboard.html', {
        'total_branches': total_branches,
        'demo_count': demo_count,
        'pending_count': pending_count,
        'active_live_count': active_live_count,
        'rejected_count': rejected_count,
        'activation_requests': activation_requests,
        'pharmacies': pharmacies,
        'users': users,
        'total_users': users.count(),
        'total_superusers': users.filter(is_superuser=True).count(),
        'search_query': search_query,
    })

def faq_view(request):
    """FAQ page for the founder console."""
    return render(request, 'faq.html')

def _get_role_sections(user):
    """Return FAQ sections filtered by user role."""
    if user.is_superuser:
        return {
            'title': 'Superuser Help & FAQ',
            'sections': [
                {'category': 'Branch Management', 'items': [
                    {'q': 'How do I suspend a pharmacy branch?', 'a': 'Use the Founder Portal under /founder/ to suspend or reactivate a branch.'},
                    {'q': 'How do I activate a suspended branch?', 'a': 'In the Founder Portal, select the suspended branch and click Activate.'},
                    {'q': 'How do I delete a pharmacy branch?', 'a': 'In the Founder Portal, select the branch and confirm deletion.'},
                ]},
                {'category': 'System Configuration', 'items': [
                    {'q': 'How do I configure system settings?', 'a': 'Superusers can access system configuration via the admin interface.'},
                ]},
            ]
        }
    elif user.is_staff or user.role == 'ADMIN':
        return {
            'title': 'Admin Help & FAQ',
            'sections': [
                {'category': 'User Management', 'items': [
                    {'q': 'How do I manage user roles?', 'a': 'Use the admin console to assign or modify user roles and permissions.'},
                ]},
                {'category': 'Inventory', 'items': [
                    {'q': 'How do I perform stock counts?', 'a': 'Use the stock adjustment view to record physical inventory counts.'},
                    {'q': 'How do I set reorder points?', 'a': 'Configure reorder points per medication in the medication edit form.'},
                ]},
                {'category': 'Purchasing', 'items': [
                    {'q': 'How do I generate purchase orders?', 'a': 'Use the auto-draft PO feature when stock reaches reorder level.'},
                    {'q': 'How do I approve purchase orders?', 'a': 'Staff with approve_purchase_orders permission can approve draft POs.'},
                ]},
            ]
        }
    elif user.role == 'PHARMACIST':
        return {
            'title': 'Pharmacist Help & FAQ',
            'sections': [
                {'category': 'Dispensing', 'items': [
                    {'q': 'How do I dispense medication using FEFO?', 'a': 'Use the dispenser interface to select medication and batch; system enforces FEFO ordering.'},
                    {'q': 'How do I handle offline dispensing?', 'a': 'Work in offline mode; changes are synced when connectivity is restored.'},
                ]},
                {'category': 'Stock', 'items': [
                    {'q': 'How do I record a stock receipt?', 'a': 'Use the goods receipt intake to update medication stock levels.'},
                    {'q': 'How do I adjust stock quantities?', 'a': 'Use the stock adjustment view for discrepancies or wastage.'},
                ]},
                {'category': 'Security', 'items': [
                    {'q': 'What are the login rate limits?', 'a': 'Maximum 10 attempts per 5 minutes per IP/path; after that, HTTP 429 is returned.'},
                ]},
            ]
        }
    elif user.role == 'MANAGER':
        return {
            'title': 'Manager Help & FAQ',
            'sections': [
                {'category': 'Staff', 'items': [
                    {'q': 'How do I view staff performance?', 'a': 'Use the reports console for staff activity and audit logs.'},
                ]},
                {'category': 'Inventory', 'items': [
                    {'q': 'How do I manage batch inventory?', 'a': 'Use the batch management interface to track receipts, expiries, and quarantines.'},
                ]},
                {'category': 'Reporting', 'items': [
                    {'q': 'How do I generate reports?', 'a': 'Use the reports console with various report types (stock status, expiry alerts, audit logs).'},
                ]},
            ]
        }
    else:
        return {
            'title': 'Help & FAQ',
            'sections': [
                {'category': 'Getting Started', 'items': [
                    {'q': 'How do I log in?', 'a': 'Use your registered email and password to access the system.'},
                ]},
            ]
        }


@login_required
def founder_users_view(request):
    """Founder console: platform user management list."""
    if not request.user.is_superuser:
        return redirect('dashboard')
    
    from app.models import CustomUser
    
    # Use _base_manager to bypass tenant scoping for superuser global view
    users = CustomUser._base_manager.all().select_related('pharmacy').order_by('-date_joined')
    total_superusers = CustomUser._base_manager.filter(is_superuser=True).count()
    
    context = {
        'users': users,
        'total_superusers': total_superusers,
    }
    return render(request, 'founder_users.html', context)

# Role-filtered Help & FAQ page.
    user = request.user
    role_data = _get_role_sections(user)
    # Flatten FAQ items for search/filter
    all_items = []
    for section in role_data['sections']:
        for item in section['items']:
            item['category'] = section['category']
            all_items.append(item)
    context = {
        'faq_data': role_data,
        'all_items': all_items,
        'query': request.GET.get('q', ''),
    }
    return render(request, 'help_faq.html', context)


@login_required
def user_profile(request):
    user = request.user
    pharmacy = getattr(user, 'pharmacy', None)

    if request.method == 'POST':
        first_name = request.POST.get('first_name', '').strip()
        last_name = request.POST.get('last_name', '').strip()
        job_title = request.POST.get('job_title', '').strip()
        license_number = request.POST.get('license_number', '').strip()
        contact_phone = request.POST.get('contact_phone', '').strip()
        avatar_data = request.POST.get('avatar_data', '').strip()
        remove_avatar = request.POST.get('remove_avatar') == '1'

        if first_name:
            user.first_name = first_name
        if last_name:
            user.last_name = last_name
        user.job_title = job_title
        user.license_number = license_number
        user.contact_phone = contact_phone

        if remove_avatar:
            user.avatar_data = ''
        elif avatar_data.startswith('data:image/'):
            user.avatar_data = avatar_data

        user.save()
        messages.success(request, 'Profile & official ID card details updated.')
        return redirect('user_profile')

    return render(request, 'profile/edit_profile.html', {
        'profile_user': user,
        'pharmacy': pharmacy,
    })


@login_required
def staff_id_card(request):
    user = request.user
    pharmacy = getattr(user, 'pharmacy', None)
    return render(request, 'profile/id_card.html', {
        'profile_user': user,
        'pharmacy': pharmacy,
    })


@login_required
def branch_settings(request):
    user = request.user
    pharmacy = getattr(user, 'pharmacy', None)

    if not (user.is_superuser or getattr(user, 'role', '') == 'ADMIN'):
        messages.error(request, 'Only Branch Administrators or Founders can modify branch branding.')
        return redirect('dashboard')

    if not pharmacy:
        messages.warning(request, 'No pharmacy branch is assigned to this account.')
        return redirect('dashboard')

    if request.method == 'POST':
        shop_name = request.POST.get('shop_name', '').strip()
        contact_phone = request.POST.get('contact_phone', '').strip()
        pcn_license_number = request.POST.get('pcn_license_number', '').strip()
        address = request.POST.get('physical_address', '').strip()
        authenticity_statement = request.POST.get('authenticity_statement', '').strip()
        logo_data = request.POST.get('logo_data', '').strip()
        remove_logo = request.POST.get('remove_logo') == '1'

        if shop_name:
            pharmacy.shop_name = shop_name
        if address:
            pharmacy.address = address
        pharmacy.contact_phone = contact_phone
        pharmacy.pcn_license_number = pcn_license_number
        if authenticity_statement:
            pharmacy.authenticity_statement = authenticity_statement

        if remove_logo:
            pharmacy.logo_data = ''
        elif logo_data.startswith('data:image/'):
            pharmacy.logo_data = logo_data

        pharmacy.save()
        messages.success(request, 'Branch branding, logo & customer receipt assurance updated.')
        return redirect('branch_settings')

    return render(request, 'profile/branch_settings.html', {
        'pharmacy': pharmacy,
    })


def csrf_failure_view(request, reason=""):
    """Gracefully recover from stale/missing CSRF tokens instead of showing a raw 403 page."""
    from django.middleware.csrf import get_token
    get_token(request)
    messages.warning(request, "Your security session was refreshed. Please submit the form again.")
    referer = request.META.get("HTTP_REFERER")
    if referer and referer.startswith(request.build_absolute_uri("/")):
        return redirect(referer)
    return redirect("login")


def submit_feedback_view(request):
    """Receive user/admin feedback from the floating widget and email pharmaaudit.support@gmail.com."""
    import json
    from django.conf import settings
    from django.core.mail import send_mail
    from django.http import JsonResponse

    if request.method != "POST":
        return JsonResponse({"ok": False, "error": "POST required"}, status=405)

    try:
        payload = json.loads(request.body.decode("utf-8")) if request.body else request.POST
    except Exception:
        payload = request.POST

    category = (payload.get("category") or "General").strip()[:40]
    message = (payload.get("message") or "").strip()
    page_url = (payload.get("page_url") or request.META.get("HTTP_REFERER") or "").strip()[:300]

    if not message:
        return JsonResponse({"ok": False, "error": "Message cannot be empty."}, status=400)

    user = getattr(request, "user", None)
    if user and user.is_authenticated:
        sender_info = f"{user.get_full_name() or user.username} <{user.email or 'no-email'}> (Role: {getattr(user, 'role', 'N/A')})"
    else:
        sender_info = "Unauthenticated Visitor"

    pharmacy = getattr(request, "pharmacy", None) or getattr(user, "pharmacy", None)
    branch_info = f"{str(pharmacy)} (ID: {pharmacy.id})" if pharmacy else "None / Founder Console"

    subject = f"[PharmaAudit Feedback - {category}] from {sender_info.split('<')[0].strip()}"
    body = (
        f"Category: {category}\n"
        f"User: {sender_info}\n"
        f"Branch: {branch_info}\n"
        f"Page URL: {page_url}\n"
        f"----------------------------------------\n\n"
        f"{message}\n"
    )

    try:
        send_mail(
            subject=subject,
            message=body,
            from_email=getattr(settings, "DEFAULT_FROM_EMAIL", "no-reply@pharmaudit.example"),
            recipient_list=["pharmaaudit.support@gmail.com"],
            fail_silently=False,
        )
        return JsonResponse({"ok": True})
    except Exception as exc:
        logger.error("Feedback email failed: %s", exc)
        return JsonResponse({"ok": False, "error": "Email delivery failed."}, status=500)


@login_required
def medication_search_ajax(request):
    from django.db.models import Q
    q = request.GET.get('q', '').strip()
    if len(q) < 1:
        return JsonResponse({'results': []})
    starts_qs = list(
        Medication.objects.filter(
            Q(name__istartswith=q) | Q(sku__istartswith=q)
        ).select_related('section').order_by('name')[:25]
    )
    seen_ids = {m.id for m in starts_qs}
    contains_qs = list(
        Medication.objects.filter(
            Q(name__icontains=q) | Q(sku__icontains=q) | Q(section__name__icontains=q)
        ).exclude(id__in=seen_ids).select_related('section').order_by('name')[:15]
    )
    results = []
    for m in (starts_qs + contains_qs)[:25]:
        results.append({
            'id': m.id,
            'name': m.name,
            'sku': m.sku,
            'section': m.section.name if m.section else 'General',
            'unit': m.unit,
            'stock': int(m.current_stock),
            'unit_price': float(getattr(m, 'selling_price_per_unit', 0) or 0),
            'sachet_units': int(getattr(m, 'units_per_sachet', 1) or 1),
            'sachet_price': float(getattr(m, 'sachet_selling_price', 0) or 0),
            'carton_units': int(getattr(m, 'units_per_carton', 1) or 1),
            'carton_price': float(getattr(m, 'carton_selling_price', 0) or 0),
        })
    return JsonResponse({'results': results})
