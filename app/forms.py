from django import forms
from django.contrib.auth.forms import PasswordResetForm
from django.contrib.auth import get_user_model
from django.utils import timezone
from .models import PharmacySection, Medication, MedicationBatch, Supplier, PurchaseOrder

User = get_user_model()

INPUT_CLASS = 'w-full px-3.5 py-2.5 bg-white border border-slate-300 rounded-xl text-slate-900 text-sm focus:outline-none focus:ring-2 focus:ring-slate-400 focus:border-slate-400 transition-all duration-200'
SELECT_CLASS = 'w-full px-3.5 py-2.5 bg-white border border-slate-300 rounded-xl text-slate-900 text-sm font-medium focus:outline-none focus:ring-2 focus:ring-slate-400 focus:border-slate-400 transition-all duration-200'

UNIT_OF_MEASURE_CHOICES = [
    ('Tablets', 'Tablets (tab)'),
    ('Capsules', 'Capsules (cap)'),
    ('Vials', 'Vials (vial)'),
    ('Ampoules', 'Ampoules (amp)'),
    ('Bottles', 'Bottles (bctl)'),
    ('Blisters', 'Blisters (blist)'),
    ('Syringes', 'Syringes (syr)'),
    ('Sachets', 'Sachets (sach)'),
    ('Boxes', 'Boxes (box)'),
    ('Tubes', 'Tubes (tb)'),
    ('Packs', 'Packs (pack)'),
    ('Drops', 'Drops (drp)'),
    ('Inhalers', 'Inhalers (inh)'),
    ('Suppositories', 'Suppositories (supp)'),
    ('Ointments', 'Ointment / Cream (g)'),
    ('Suspension', 'Suspension (mL)'),
    ('Solution', 'Solution (mL)'),
    ('IV Bags', 'IV Bags (bag)'),
]


class RegisterForm(forms.ModelForm):
    shop_name = forms.CharField(
        required=False,
        widget=forms.TextInput(attrs={'class': INPUT_CLASS, 'placeholder': 'Pharmacy Shop Name'})
    )
    phone_number = forms.CharField(
        required=False,
        widget=forms.TextInput(attrs={'class': INPUT_CLASS, 'placeholder': 'Phone Number'})
    )
    address = forms.CharField(
        required=False,
        widget=forms.Textarea(attrs={'class': INPUT_CLASS, 'placeholder': 'Pharmacy Address', 'rows': 3})
    )
    full_name = forms.CharField(
        required=False,
        widget=forms.TextInput(attrs={'class': INPUT_CLASS, 'placeholder': 'Owner Full Name'})
    )
    role = forms.ChoiceField(
        choices=User.ROLE_CHOICES,
        initial='ADMIN',
        required=False,
        widget=forms.Select(attrs={'class': SELECT_CLASS})
    )
    contact_phone = forms.CharField(
        max_length=30,
        required=False,
        widget=forms.TextInput(attrs={'class': INPUT_CLASS, 'placeholder': '+234 800 000 0000'})
    )
    physical_address = forms.CharField(
        max_length=255,
        required=False,
        widget=forms.TextInput(attrs={'class': INPUT_CLASS, 'placeholder': 'Street address, city, state'})
    )
    password = forms.CharField(
        widget=forms.PasswordInput(attrs={'class': INPUT_CLASS, 'placeholder': 'Enter password', 'id': 'registerPassword'})
    )
    confirm_password = forms.CharField(
        widget=forms.PasswordInput(attrs={'class': INPUT_CLASS, 'placeholder': 'Confirm password', 'id': 'registerConfirmPassword'})
    )
    _idempotency_key = forms.CharField(
        widget=forms.HiddenInput(attrs={'id': '_idempotency_key'}),
        required=False,
    )

    class Meta:
        model = User
        fields = ['first_name', 'last_name', 'email', 'role']
        widgets = {
            'first_name': forms.TextInput(attrs={'class': INPUT_CLASS, 'placeholder': 'First Name'}),
            'last_name': forms.TextInput(attrs={'class': INPUT_CLASS, 'placeholder': 'Last Name'}),
            'email': forms.EmailInput(attrs={'class': INPUT_CLASS, 'placeholder': 'owner@pharmacy.example'}),
        }

    def clean(self):
        cleaned_data = super().clean()
        pwd = cleaned_data.get('password')
        cpwd = cleaned_data.get('confirm_password')
        if pwd and cpwd and pwd != cpwd:
            self.add_error('confirm_password', 'Passwords do not match.')
        if 'first_name' not in self.data:
            if not cleaned_data.get('shop_name'):
                self.add_error('shop_name', 'Pharmacy shop name is required.')
            if not cleaned_data.get('full_name'):
                self.add_error('full_name', 'Owner full name is required.')
            if not cleaned_data.get('contact_phone'):
                self.add_error('contact_phone', 'Contact phone number is required.')
            if not cleaned_data.get('physical_address'):
                self.add_error('physical_address', 'Physical address is required.')
        return cleaned_data

    def clean_email(self):
        email = self.cleaned_data['email']
        if User.all_objects.filter(email__iexact=email).exists():
            raise forms.ValidationError('A user with this email address already exists.')
        from app.models import Pharmacy
        if Pharmacy.objects.filter(email__iexact=email).exists():
            raise forms.ValidationError('A pharmacy with this email address already exists.')
        return email


class LoginForm(forms.Form):
    identifier = forms.CharField(
        widget=forms.TextInput(attrs={'class': INPUT_CLASS, 'placeholder': 'Email or PHA.OS/ ID'}),
        label=''
    )
    password = forms.CharField(
        widget=forms.PasswordInput(attrs={'class': INPUT_CLASS, 'placeholder': '••••••••••••', 'id': 'loginPassword'})
    )
    _idempotency_key = forms.CharField(
        widget=forms.HiddenInput(attrs={'id': '_idempotency_key'}),
        required=False,
    )


class PharmacySectionForm(forms.ModelForm):
    class Meta:
        model = PharmacySection
        fields = ['name', 'code', 'description']
        widgets = {
            'name': forms.TextInput(attrs={'class': INPUT_CLASS, 'placeholder': 'e.g. Outpatient Pharmacy'}),
            'code': forms.TextInput(attrs={'class': INPUT_CLASS, 'placeholder': 'e.g. SEC-OUTP'}),
            'description': forms.Textarea(attrs={'class': INPUT_CLASS, 'rows': 2, 'placeholder': 'Section notes and location details'}),
        }


class SupplierForm(forms.ModelForm):
    class Meta:
        model = Supplier
        fields = ['name', 'contact_person', 'email', 'phone', 'address']
        widgets = {
            'name': forms.TextInput(attrs={'class': INPUT_CLASS, 'placeholder': 'e.g. Fidson Healthcare Plc'}),
            'contact_person': forms.TextInput(attrs={'class': INPUT_CLASS, 'placeholder': 'e.g. Dr. Alabi Williams'}),
            'email': forms.EmailInput(attrs={'class': INPUT_CLASS, 'placeholder': 'info@fidson.com'}),
            'phone': forms.TextInput(attrs={'class': INPUT_CLASS, 'placeholder': '+234-803-000-1122'}),
            'address': forms.Textarea(attrs={'class': INPUT_CLASS, 'rows': 2, 'placeholder': 'Physical company address'}),
        }


class MedicationForm(forms.ModelForm):
    unit = forms.ChoiceField(
        choices=UNIT_OF_MEASURE_CHOICES,
        widget=forms.Select(attrs={'class': SELECT_CLASS})
    )

    def __init__(self, *args, **kwargs):
        pharmacy = kwargs.pop('pharmacy', None)
        super().__init__(*args, **kwargs)
        if pharmacy is not None:
            sup_qs = Supplier.all_objects.filter(pharmacy=pharmacy).order_by('name')
            sec_qs = PharmacySection.all_objects.filter(pharmacy=pharmacy).order_by('name')
            if not sup_qs.exists():
                sup_qs = Supplier.all_objects.all().order_by('name')
            if not sec_qs.exists():
                sec_qs = PharmacySection.all_objects.all().order_by('name')
        else:
            sup_qs = Supplier.all_objects.all().order_by('name')
            sec_qs = PharmacySection.all_objects.all().order_by('name')
        self.fields['supplier'].queryset = sup_qs
        self.fields['section'].queryset = sec_qs
        self.fields['supplier'].required = False
        self.fields['section'].required = False
        self.fields['wholesale_sachet_price_naira'].required = False

    class Meta:
        model = Medication
        fields = [
            'name', 'sku', 'section', 'supplier', 'unit', 'unit_cost', 'carton_cost', 'selling_price_per_unit', 'carton_selling_price', 'wholesale_unit_price_naira', 'wholesale_carton_price_naira', 'wholesale_discount_percent', 'wholesale_sachet_price_naira', 'units_per_sachet', 'sachet_selling_price', 'units_per_carton',
            'annual_demand', 'ordering_cost', 'holding_cost',
            'daily_consumption', 'lead_time_days', 'safety_stock', 'max_level'
        ]
        widgets = {
            'name': forms.TextInput(attrs={'class': INPUT_CLASS, 'placeholder': 'e.g. Amoxicillin 500mg'}),
            'sku': forms.TextInput(attrs={'class': INPUT_CLASS, 'placeholder': 'e.g. SKU-AMX-500'}),
            'section': forms.Select(attrs={'class': SELECT_CLASS}),
            'supplier': forms.Select(attrs={'class': SELECT_CLASS}),
            'unit_cost': forms.NumberInput(attrs={'class': INPUT_CLASS, 'step': '0.01', 'placeholder': '100.00', 'min': '10'}),
            'carton_cost': forms.NumberInput(attrs={'class': INPUT_CLASS, 'step': '0.01', 'placeholder': '0.00', 'min': '0'}),
            'wholesale_unit_price_naira': forms.NumberInput(attrs={'class': INPUT_CLASS, 'step': '0.01', 'placeholder': '0.00', 'min': '0'}),
            'wholesale_sachet_price_naira': forms.NumberInput(attrs={'class': INPUT_CLASS, 'step': '0.01', 'placeholder': '0.00', 'min': '0'}),
            'wholesale_carton_price_naira': forms.NumberInput(attrs={'class': INPUT_CLASS, 'step': '0.01', 'placeholder': '0.00', 'min': '0'}),
            'wholesale_discount_percent': forms.NumberInput(attrs={'class': INPUT_CLASS, 'step': '0.01', 'placeholder': '0.00', 'min': '0', 'max': '100'}),
            'units_per_sachet': forms.NumberInput(attrs={'class': INPUT_CLASS, 'min': '1', 'placeholder': '10'}),
            'sachet_selling_price': forms.NumberInput(attrs={'class': INPUT_CLASS, 'step': '0.01', 'placeholder': '1800.00'}),
            'units_per_carton': forms.NumberInput(attrs={'class': INPUT_CLASS, 'min': '1', 'placeholder': '100'}),
            'carton_selling_price': forms.NumberInput(attrs={'class': INPUT_CLASS, 'step': '0.01', 'placeholder': '16000.00'}),
            'selling_price_per_unit': forms.NumberInput(attrs={'class': INPUT_CLASS, 'step': '0.01', 'placeholder': '200.00', 'min': '50'}),
            'annual_demand': forms.NumberInput(attrs={'class': INPUT_CLASS, 'placeholder': '3600'}),
            'ordering_cost': forms.NumberInput(attrs={'class': INPUT_CLASS, 'step': '0.01', 'placeholder': '500.00'}),
            'holding_cost': forms.NumberInput(attrs={'class': INPUT_CLASS, 'step': '0.01', 'placeholder': '20.00'}),
            'daily_consumption': forms.NumberInput(attrs={'class': INPUT_CLASS, 'placeholder': '10'}),
            'lead_time_days': forms.NumberInput(attrs={'class': INPUT_CLASS, 'placeholder': '7'}),
            'safety_stock': forms.NumberInput(attrs={'class': INPUT_CLASS, 'placeholder': '50'}),
            'max_level': forms.NumberInput(attrs={'class': INPUT_CLASS, 'placeholder': '500'}),
        }
        help_texts = {
            'selling_price_per_unit': 'Price in Nigerian Naira (₦). Standard prices: ₦50, ₦100, ₦200, ₦500, etc.',
            'carton_selling_price': 'Retail / end-user selling price per carton (₦).',
            'wholesale_unit_price_naira': 'Wholesale unit selling price (₦). Default 0 means fallback to retail price.',
            'wholesale_sachet_price_naira': 'Wholesale sachet price (₦). Default 0 means fallback to retail price.',
            'wholesale_carton_price_naira': 'Wholesale carton selling price (₦). Default 0 means fallback to retail price.',
            'wholesale_discount_percent': 'Discount from retail price used to calculate wholesale unit and carton prices.'
        }


class GoodsReceiptForm(forms.ModelForm):
    unit_cost = forms.DecimalField(required=False, min_value=0, max_digits=10, decimal_places=2)
    carton_cost = forms.DecimalField(required=False, min_value=0, max_digits=10, decimal_places=2)
    selling_price_per_unit = forms.DecimalField(required=False, min_value=0, max_digits=10, decimal_places=2)
    carton_selling_price = forms.DecimalField(required=False, min_value=0, max_digits=10, decimal_places=2)
    wholesale_discount_percent = forms.DecimalField(
        required=False, min_value=0, max_value=100, max_digits=5, decimal_places=2
    )

    class Meta:
        model = MedicationBatch
        fields = [
            'medication', 'supplier', 'batch_number', 'initial_quantity',
            'manufacture_date', 'expiry_date', 'wholesale_unit_price_naira',
            'wholesale_sachet_price_naira', 'wholesale_carton_price_naira',
            'unit_cost', 'carton_cost', 'selling_price_per_unit',
            'carton_selling_price', 'wholesale_discount_percent',
        ]
        widgets = {
            'medication': forms.Select(attrs={'class': SELECT_CLASS}),
            'supplier': forms.Select(attrs={'class': SELECT_CLASS}),
            'batch_number': forms.TextInput(attrs={'class': INPUT_CLASS, 'placeholder': 'e.g. BAT-2026-X9'}),
            'initial_quantity': forms.NumberInput(attrs={'class': INPUT_CLASS, 'placeholder': 'e.g. 500'}),
            'manufacture_date': forms.DateInput(attrs={'class': INPUT_CLASS, 'type': 'date'}),
            'expiry_date': forms.DateInput(attrs={'class': INPUT_CLASS, 'type': 'date'}),
            'wholesale_unit_price_naira': forms.NumberInput(attrs={'class': INPUT_CLASS, 'step': '0.01', 'placeholder': '0.00', 'min': '0'}),
            'wholesale_sachet_price_naira': forms.NumberInput(attrs={'class': INPUT_CLASS, 'step': '0.01', 'placeholder': '0.00', 'min': '0'}),
            'wholesale_carton_price_naira': forms.NumberInput(attrs={'class': INPUT_CLASS, 'step': '0.01', 'placeholder': '0.00', 'min': '0'}),
            'unit_cost': forms.NumberInput(attrs={'class': INPUT_CLASS, 'step': '0.01', 'placeholder': '0.00', 'min': '0'}),
            'carton_cost': forms.NumberInput(attrs={'class': INPUT_CLASS, 'step': '0.01', 'placeholder': '0.00', 'min': '0'}),
            'selling_price_per_unit': forms.NumberInput(attrs={'class': INPUT_CLASS, 'step': '0.01', 'placeholder': '0.00', 'min': '0'}),
            'carton_selling_price': forms.NumberInput(attrs={'class': INPUT_CLASS, 'step': '0.01', 'placeholder': '0.00', 'min': '0'}),
            'wholesale_discount_percent': forms.NumberInput(attrs={'class': INPUT_CLASS, 'step': '0.01', 'placeholder': '0.00', 'min': '0', 'max': '100'}),
        }

    def clean(self):
        cleaned = super().clean()
        mfg = cleaned.get('manufacture_date')
        exp = cleaned.get('expiry_date')
        if mfg and exp and exp <= mfg:
            self.add_error('expiry_date', 'Expiry date must be after manufacture date.')
        return cleaned


class FEFODispenseForm(forms.Form):
    medication = forms.ModelChoiceField(
        queryset=Medication.objects.all(),
        widget=forms.Select(attrs={'class': SELECT_CLASS})
    )
    quantity = forms.IntegerField(
        min_value=1,
        widget=forms.NumberInput(attrs={'class': INPUT_CLASS, 'placeholder': 'e.g. 30'})
    )
    reason = forms.CharField(
        required=False,
        widget=forms.TextInput(attrs={'class': INPUT_CLASS, 'placeholder': 'Prescription ID / Dispense rationale'})
    )
    buyer_type = forms.ChoiceField(
        choices=[('RETAIL', 'Retail / End User'), ('WHOLESALE', 'Wholesale / Reseller')],
        initial='RETAIL',
        widget=forms.Select(attrs={'class': SELECT_CLASS})
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['medication'].queryset = Medication.objects.all()


class StockAdjustmentForm(forms.Form):
    medication = forms.ModelChoiceField(
        queryset=Medication.objects.all(),
        widget=forms.Select(attrs={'class': SELECT_CLASS})
    )
    actual_physical_count = forms.IntegerField(
        min_value=0,
        widget=forms.NumberInput(attrs={'class': INPUT_CLASS})
    )
    reason = forms.CharField(
        widget=forms.Textarea(attrs={'class': INPUT_CLASS, 'rows': 2, 'placeholder': 'Discrepancy audit justification'})
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['medication'].queryset = Medication.objects.all()


class PurchaseOrderForm(forms.Form):
    supplier = forms.ModelChoiceField(
        queryset=Supplier.objects.all(),
        widget=forms.Select(attrs={'class': SELECT_CLASS})
    )
    medication = forms.ModelChoiceField(
        queryset=Medication.objects.all(),
        widget=forms.Select(attrs={'class': SELECT_CLASS})
    )
    quantity = forms.IntegerField(
        min_value=1,
        widget=forms.NumberInput(attrs={'class': INPUT_CLASS})
    )
    notes = forms.CharField(
        required=False,
        widget=forms.TextInput(attrs={'class': INPUT_CLASS})
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['supplier'].queryset = Supplier.objects.all()
        self.fields['medication'].queryset = Medication.objects.all()

from django.contrib.auth.forms import PasswordResetForm

User = get_user_model()

class TenantAwarePasswordResetForm(PasswordResetForm):
    """A password reset form that queries users via _base_manager to work
    across all pharmacy tenants when no tenant context is available.

    Standard PasswordResetForm can fail for unauthenticated users because
    CustomUser.objects is scoped to the active pharmacy tenant via
    PharmacyContextMiddleware. Using _base_manager ensures we search
    all tenant databases.
    """

    _idempotency_key = forms.CharField(
        widget=forms.HiddenInput(attrs={'id': '_idempotency_key'}),
        required=False,
    )

    def get_users(self, email):
        """Query users using _base_manager to bypass tenant scoping."""
        return User._base_manager.filter(email__iexact=(email or '').strip(), is_active=True)

    def send_mail(self, subject_template_name, email_template_name,
                  context, from_email=None, to_email=None, html_email_template_name=None):
        """Send password reset email using custom user query."""
        users = self.get_users(context.get('email', ''))
        if users.exists():
            context['user'] = users.first()
        super().send_mail(
            subject_template_name, email_template_name,
            context, from_email, to_email, html_email_template_name
        )
