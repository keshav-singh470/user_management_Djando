from django.contrib.auth.password_validation import validate_password
from rest_framework import serializers
from .models import User, Client, Profile, Project, ProjectAttachment, ProjectTask, TaskComment, LookupValue, TaskAttachment, TaskDeveloperAssignment, SubTask
from django.core.cache import cache
from django.db.models import Q

import os
from django.db import transaction
from django.utils import timezone

import re
from django.core.exceptions import ValidationError as DjangoValidationError
import difflib
from .permissions import role_of
from django.http import QueryDict


def copy_data(data):
    """File ke saath bhi safe copy."""
    if hasattr(data, 'lists'):
        new = QueryDict(mutable=True)
        for key, values in data.lists():
            new.setlist(key, list(values))
        return new
    return dict(data)

def validate_password_complexity(value):
    if not re.search(r'[A-Z]', value):
        raise DjangoValidationError(
            'Password must contain at least one uppercase letter.', code='password_no_upper')
    if not re.search(r'\d', value):
        raise DjangoValidationError(
            'Password must contain at least one digit.', code='password_no_digit')
    if not re.search(r'[^A-Za-z0-9]', value):
        raise DjangoValidationError(
            'Password must contain at least one special character (e.g. @, #, !).', code='password_no_special')

# ==========================================
# GENERIC TEXT VALIDATORS — sab jagah reuse hote hai jaha bhi free-text
# field accept hota hai (User, Project, Task...). Isse har endpoint same
# tarike se behave karta hai: kabhi crash nahi, hamesha ek clean message.
# ==========================================
NAME_ONLY_PATTERN = re.compile(r"^[A-Za-z][A-Za-z .'-]*$")
GENERAL_TEXT_PATTERN = re.compile(r"^(?=.*[A-Za-z])[A-Za-z0-9 _&.,'/()-]+$")

def validate_letters_only(value, label, required=False):
    """Pure name/place fields: first_name, last_name, nationality, city, emergency contact..."""
    value = (value or '').strip()
    if not value:
        if required:
            raise serializers.ValidationError(f'{label} is required.')
        return value
    if not NAME_ONLY_PATTERN.fullmatch(value):
        raise serializers.ValidationError(f'{label} must contain only letters.')
  
    return value

def validate_general_text(value, label, min_len=2, max_len=255, required=False):
    """Mixed letters+numbers fields: title, company_name..."""
    value = (value or '').strip()
    if not value:
        if required:
            raise serializers.ValidationError(f'{label} is required.')
        return value
    if len(value) < min_len:
        raise serializers.ValidationError(f'{label} must be at least {min_len} characters.')
    if len(value) > max_len:
        raise serializers.ValidationError(f'{label} cannot be more than {max_len} characters.')
    if not GENERAL_TEXT_PATTERN.fullmatch(value):
        raise serializers.ValidationError(f'{label} must contain at least one letter and only valid characters.')
    return value

def validate_description_text(value):
    value = (value or '').strip()
    if not value:
        return value
    if len(value) < 5 or len(value) > 2000:
        raise serializers.ValidationError('Description must be between 5 and 2000 characters.')
    if not any(ch.isalpha() for ch in value):
        raise serializers.ValidationError('Description must contain at least one letter.')
    return value

def validate_digits_only(value, label, exact_len=None, min_len=None, max_len=None, required=False):
    """Pure numeric fields: zip code, phone, emergency contact number..."""
    value = (value or '').strip()
    if not value:
        if required:
            raise serializers.ValidationError(f'{label} is required.')
        return value
    if not value.isdigit():
        raise serializers.ValidationError(f'{label} must contain only digits.')
    if exact_len and len(value) != exact_len:
        raise serializers.ValidationError(f'{label} must be exactly {exact_len} digits.')
    if min_len and len(value) < min_len:
        raise serializers.ValidationError(f'{label} must be at least {min_len} digits.')
    if max_len and len(value) > max_len:
        raise serializers.ValidationError(f'{label} cannot be more than {max_len} digits.')
    return value

PROFILE_NAME_PATTERN = re.compile(r'^(?=.*[A-Za-z])[A-Za-z0-9 _&.+/()-]+$')
def clean_profile_name(value):
    value = ' '.join(str(value).split())
    if not value:
        raise serializers.ValidationError('Profile name cannot be blank.')
    if len(value) < 2:
        raise serializers.ValidationError('Profile name must be at least 2 characters long.')
    if len(value) > 50:
        raise serializers.ValidationError('Profile name cannot be more than 50 characters.')
    if not PROFILE_NAME_PATTERN.match(value):
        raise serializers.ValidationError(
            "Profile name must contain at least one letter and can use only letters, numbers, "
            "spaces and these symbols: - _ & . + / ( ). Example: 'Team Leader'."
        )
    return value

class SuggestFieldsMixin:
    """Galat field naam par error nahi, 'Did you mean ...' warning deta hai."""

    def to_internal_value(self, data):
        self._warnings = []
        if hasattr(data, 'keys'):
            for key in data.keys():
                if key not in self.fields:
                    close = difflib.get_close_matches(key, list(self.fields), n=1, cutoff=0.6)
                    msg = f"Unknown field '{key}' was ignored."
                    msg += f" Did you mean '{close[0]}'?" if close else " This endpoint does not accept it."
                    self._warnings.append(msg)
        return super().to_internal_value(data)

    def save(self, **kwargs):
        instance = super().save(**kwargs)
        instance._warnings = getattr(self, '_warnings', [])
        return instance

    def to_representation(self, instance):
        ret = super().to_representation(instance)
        warnings = getattr(instance, '_warnings', None)
        if warnings:
            ret['warnings'] = warnings
        return ret


class DynamicProfileField(serializers.SlugRelatedField):
    def to_internal_value(self, data):
        if isinstance(data, bool) or not isinstance(data, (str, int, float)):
            raise serializers.ValidationError('Profile must be a profile id or a profile name.')

        if isinstance(data, int) or (isinstance(data, str) and data.strip().isdigit()):
            profile = Profile.objects.filter(pk=int(data)).first()
            if not profile:
                raise serializers.ValidationError(
                    f"Profile with id {data} is not available. You have to create this profile first, then you can use it.")
            return profile

        if not str(data).strip():
            raise serializers.ValidationError('Profile is required.')
        profile_name = clean_profile_name(data)
        profile = Profile.objects.filter(name__iexact=profile_name).first()
        if not profile:
            raise serializers.ValidationError(
                f"Profile '{profile_name}' is not available. You have to create this profile first, then you can use it.")
        return profile

def suggest_value(value, options):
    """Closest match (case-insensitive) ya None."""
    lowered = {str(o).lower(): o for o in options}
    close = difflib.get_close_matches(str(value).lower(), list(lowered), n=1, cutoff=0.6)
    return lowered[close[0]] if close else None


LOOKUP_LABELS = {'project_type': 'project type', 'project_status': 'project status',
                 'task_status': 'task status'}


class LookupField(serializers.SlugRelatedField):
    """Value ko naam se dhundhta hai (case-insensitive). Galat naam par 'Did you mean...' dikhata hai."""

    def __init__(self, category, **kwargs):
        self.category = category
        kwargs['slug_field'] = 'name'
        kwargs['queryset'] = LookupValue.objects.filter(category=category)
        super().__init__(**kwargs)

    def to_internal_value(self, data):
        if isinstance(data, bool):
            raise serializers.ValidationError('Value must be text or a lookup id, for example "In Progress" or 3.')

        if isinstance(data, int) or (isinstance(data, str) and data.strip().isdigit()):
            obj = self.get_queryset().filter(pk=int(data)).first()
            if not obj:
                raise serializers.ValidationError(
                    f"No {LOOKUP_LABELS.get(self.category, 'value')} found with id {data} in this category.")
            return obj

        if isinstance(data, float):
            raise serializers.ValidationError(
                f'{data} is not a valid id — decimal numbers are not allowed. '
                f'Use a whole number id (for example 3) or the name as text (for example "In Progress").')

        if not isinstance(data, str):
            raise serializers.ValidationError('Value must be text, for example "In Progress".')
        name = ' '.join(data.split())
        if not name:
            raise serializers.ValidationError('This field cannot be blank.')
        obj = self.get_queryset().filter(name__iexact=name).first()
        if not obj:
            names = list(self.get_queryset().values_list('name', flat=True))
            close = suggest_value(name, names)
             
            msg = f"'{name}' is not a valid {LOOKUP_LABELS.get(self.category, 'value')}."
            if close:
                msg += f" Did you mean '{close}'?"
            msg += f" See all available options: GET /api/lookups/?category={self.category}"
            raise serializers.ValidationError(msg)
        return obj


def default_lookup(category, name='Pending'):
    """Request mein status na ho to ye default value lagegi."""
    return LookupValue.objects.filter(category=category, name=name).first()


class LookupValueSerializer(SuggestFieldsMixin, serializers.ModelSerializer):
    class Meta:
        model = LookupValue
        fields = ['id', 'category', 'name', 'is_default', 'created_at']
        read_only_fields = ['id', 'is_default', 'created_at']
        extra_kwargs = {
            'category': {'required': True, 'error_messages': {'required': 'Category is required.'}},
            'name': {'required': True, 'allow_blank': False,
                     'error_messages': {'required': 'Name is required.'}},
        }

    def validate_category(self, value):
        if self.instance and value != self.instance.category:
            raise serializers.ValidationError('Category cannot be changed.')
        return value

    def validate_name(self, value):
        value = ' '.join(value.split())
        if len(value) < 2 or len(value) > 100:
            raise serializers.ValidationError('Name must be between 2 and 100 characters.')
        if not re.search(r'[A-Za-z]', value):
            raise serializers.ValidationError('Name must contain at least one letter.')
        return value

    def validate(self, attrs):
        category = attrs.get('category', self.instance.category if self.instance else None)
        name = attrs.get('name', self.instance.name if self.instance else None)
        if category and name:
            qs = LookupValue.objects.filter(category=category, name__iexact=name)
            if self.instance:
                qs = qs.exclude(pk=self.instance.pk)
            if qs.exists():
                raise serializers.ValidationError({'name': f"'{name}' already exists in this category."})
        return attrs

class UserSerializer(SuggestFieldsMixin, serializers.ModelSerializer):
    profiles = DynamicProfileField(
        slug_field='name',
        queryset=Profile.objects.all(),
        required=False,
        allow_null=True
    )
    created_by = serializers.SerializerMethodField()
    modified_by = serializers.SerializerMethodField()
    deleted_by = serializers.SerializerMethodField()
    restored_by = serializers.SerializerMethodField()

    def get_created_by(self, obj):
        return _user_summary(obj.created_by)

    def get_modified_by(self, obj):
        return _user_summary(obj.modified_by)

    def get_deleted_by(self, obj):
        return _user_summary(obj.deleted_by)

    def get_restored_by(self, obj):
        return _user_summary(obj.restored_by)

    def validate_first_name(self, value):
        return validate_letters_only(value, 'First name')

    def validate_last_name(self, value):
        return validate_letters_only(value, 'Last name')

    def validate_nationality(self, value):
        return validate_letters_only(value, 'Nationality')

    def validate_emergency_contact_name(self, value):
        return validate_letters_only(value, 'Emergency contact name')

    def validate_emergency_contact_relationship(self, value):
        return validate_letters_only(value, 'Emergency contact relationship')

    def validate_company_name(self, value):
        return validate_general_text(value, 'Company name')

    def validate_permanent_city(self, value):
        return validate_letters_only(value, 'Permanent city')

    def validate_permanent_state(self, value):
        return validate_letters_only(value, 'Permanent state')

    def validate_permanent_country(self, value):
        return validate_letters_only(value, 'Permanent country')

    def validate_current_city(self, value):
        return validate_letters_only(value, 'Current city')

    def validate_current_state(self, value):
        return validate_letters_only(value, 'Current state')

    def validate_current_country(self, value):
        return validate_letters_only(value, 'Current country')

    def validate_permanent_zip_code(self, value):
        return validate_digits_only(value, 'Permanent zip code', exact_len=6)   # India PIN = 6 digits

    def validate_current_zip_code(self, value):
        return validate_digits_only(value, 'Current zip code', exact_len=6)

    def validate_phone(self, value):
        return validate_digits_only(value, 'Phone number', exact_len=10)        # India mobile = 10 digits

    def validate_emergency_contact_number(self, value):
        return validate_digits_only(value, 'Emergency contact number', exact_len=10)
 
    class Meta:
        model = User
        fields = [
            'id', 'first_name', 'last_name', 'email', 'username', 'profiles',
            'date_of_birth', 'gender', 'nationality', 'image', 'blood_group',
            'phone', 'permanent_address', 'permanent_address_2', 'permanent_city', 
            'permanent_state', 'permanent_country', 'permanent_zip_code','current_address',
            'current_address_2', 'current_city', 'current_state', 'current_country', 'current_zip_code',
            'emergency_contact_name', 'emergency_contact_number',
            'emergency_contact_relationship', 'status','company_name',
            'created_at', 'created_by', 'modified_at', 'modified_by',
            'deleted_at', 'deleted_by', 'restored_at', 'restored_by',
        ]
        read_only_fields = ['id', 'created_at', 'modified_at', 'deleted_at', 'restored_at']
        # We will handle the required validation here instead of in the model.
        extra_kwargs = {
            'email': {
                'required': True, 'allow_null': False, 'allow_blank': False,
                'error_messages': {
                'required': 'Email is required.',
                'blank': 'Email is required.',
                'null': 'Email is required.',
                'invalid': 'Email is wrong. Enter a valid email address.',
                }
            },
            'username': {
                'required': False, 
                'allow_blank': True,
                 
            },
            'first_name': {
                'required': False, 
                'allow_blank': True,
                 
            },
        }
   
    def validate(self, attrs):
        if self.instance:
            profile = attrs.get('profiles', self.instance.profiles)
            company = attrs.get('company_name', self.instance.company_name)
            if profile and profile.name.lower() == 'client' and not (company or '').strip():
                raise serializers.ValidationError({'company_name': 'Company name is required for a Client.'})
        return attrs
        
    def validate_email(self, value):       #Duplicate email check
        value = value.strip()
        qs = User.objects.filter(email__iexact=value)
        if self.instance:
            qs = qs.exclude(pk=self.instance.pk)
        if qs.exists():
            raise serializers.ValidationError("A user with this email already exists.")
        return value

    def to_representation(self, instance):
        ret = super().to_representation(instance)
        profile = instance.profiles
        ret['profiles'] = {"id": profile.id, "name": profile.name} if profile else None
        for field in ('deleted_at', 'deleted_by', 'restored_at', 'restored_by', 'modified_by'):
            if ret.get(field) is None:
                ret.pop(field, None)
        if not instance.modified_by:
            ret.pop('modified_at', None)      # not modified yet, so do not show it
        return ret

    def to_internal_value(self, data):
        if not hasattr(data, 'keys'):
            raise serializers.ValidationError(
                {'non_field_errors': ['Send a JSON object, for example {"email": "user@example.com"}.']})
        # 1. We create a copy of the request data so that we can modify it without affecting the original data
        data = copy_data(data)
        # 2. Remove unnecessary spaces from the beginning and end of string fields using .strip()
        for key in data:
            if isinstance(data[key], str):
                data[key] = data[key].strip()

        # 3. Always convert the email and username to lowercase
        if 'email' in data and isinstance(data['email'], str):
            data['email'] = data['email'].lower()
        if 'username' in data and isinstance(data['username'], str):
            data['username'] = data['username'].lower()

        # 4. Handle gender case-insensitively ('male', 'MALE' → 'Male').
        if 'gender' in data and isinstance(data['gender'], str):
            g = data['gender'].lower()
            gender_map = {'male': 'Male', 'female': 'Female', 'other': 'Other'}
            if g in gender_map:
                data['gender'] = gender_map[g]

        # 5. Handle the status case-insensitively ('active', 'ACTIVE' → 'Active')
        if 'status' in data and isinstance(data['status'], str):
            s = data['status'].lower()
            status_map = {'active': 'Active', 'inactive': 'Inactive'}
            if s in status_map:
                data['status'] = status_map[s]

        # 6. Blood Group ('o+', 'ab+' -> 'O+', 'AB+')
        if 'blood_group' in data and isinstance(data['blood_group'], str):
            data['blood_group'] = data['blood_group'].upper()


        # 8. Capitalize the first letter of the first name and last name.
        if 'first_name' in data and isinstance(data['first_name'], str):
            data['first_name'] = data['first_name'].capitalize()
        if 'last_name' in data and isinstance(data['last_name'], str):
            data['last_name'] = data['last_name'].capitalize()

        return super().to_internal_value(data)


class UserCreateSerializer(UserSerializer):
    profiles = DynamicProfileField(
        slug_field='name',
        queryset=Profile.objects.all(),
        required=True,
        allow_null=False,
        error_messages={'required': 'Profile is required.',
                'null': 'Profile is required.',
                'blank': 'Profile is required.'}
    )
    password = serializers.CharField(
        write_only=True,
        required=False,        # No need to send request password
        allow_blank=True,
    )

    class Meta(UserSerializer.Meta):
        fields = UserSerializer.Meta.fields + ['password']

    def validate_password(self, value):
        if not value:
            return value   # blank chhoda to create() khud default password bana dega
        validate_password(value)
        validate_password_complexity(value)
        return value

    def validate(self, attrs):                       #username (ya email se banne wala username) duplicate to nahi
        email = attrs.get('email', '')
        username = attrs.get('username') or email
        if User.objects.filter(username__iexact=username).exists():
            field = 'username' if attrs.get('username') else 'email'
            raise serializers.ValidationError(
                {field: "A user with this username already exists."}
            )
        profile = attrs.get('profiles')
        if profile and profile.name.lower() == 'client' and not (attrs.get('company_name') or '').strip():
            raise serializers.ValidationError({'company_name': 'Company name is required for a Client.'})
        return attrs

    def validate_username(self, value):
        if not value:
            return value
        qs = User.objects.filter(username__iexact=value)
        if self.instance:
            qs = qs.exclude(pk=self.instance.pk)
        if qs.exists():
            raise serializers.ValidationError("A user with this username already exists.")
        return value

    def create(self, validated_data):
        email = validated_data.get('email', '')
        prefix = email.split('@')[0] if '@' in email else email
        dynamic_default_password = f"{prefix}@123"

        password = validated_data.pop('password', None) or dynamic_default_password

        if not validated_data.get('username'):
            validated_data['username'] = email

        return User.objects.create_user(password=password, **validated_data)



class LoginSerializer(serializers.Serializer):
    email = serializers.EmailField(error_messages={
        'required': 'Email is missing.',
        'blank': 'Email is missing.',
        'null': 'Email is missing.',
        'invalid': 'Email is wrong. Enter a valid email address.',
    })
    password = serializers.CharField(write_only=True, error_messages={
        'required': 'Password is missing.',
        'blank': 'Password is missing.',
        'null': 'Password is missing.',
    })


# ==========================================
# OTP RATE LIMIT HELPERS
# ==========================================
def check_otp_limit(email):
    cache_key = f"otp_request_count:{email}"
    attempts = cache.get(cache_key, 0)
    if attempts >= 3:
        raise serializers.ValidationError(
            "You have exceeded the maximum number of OTP requests. Please try again after 12 hours."
        )

def record_otp_attempt(email):
    cache_key = f"otp_request_count:{email}"
    TWELVE_HOURS = 12 * 60 * 60  # 43200 seconds (12 hours)
    attempts = cache.get(cache_key, 0)
    if attempts == 0:
        cache.set(cache_key, 1, timeout=TWELVE_HOURS)
    else:
        try:
            cache.incr(cache_key)
        except ValueError:
            cache.set(cache_key, attempts + 1, timeout=TWELVE_HOURS)


# ==========================================
# OTP & AUTH SERIALIZERS
# ==========================================
class SendOTPSerializer(serializers.Serializer):
    email = serializers.EmailField()

    def validate_email(self, value):
        email = value.lower().strip()
        check_otp_limit(email)  # <-- If it happens more than three times, it will be stopped here.
        return email

    def record_attempt(self):
        email = self.validated_data['email'].lower().strip()
        record_otp_attempt(email)  # <-- attempt count +1 karega


class VerifyOTPSerializer(serializers.Serializer):
    email = serializers.EmailField()
    otp = serializers.CharField(max_length=6, min_length=6)


class ForgotPasswordSerializer(serializers.Serializer):
    email = serializers.EmailField()

    def validate_email(self, value):
        email = value.lower().strip()
        check_otp_limit(email)  # <-- The same three-attempt limit will also be applied to the forgot password process.
        return email

    def record_attempt(self):
        email = self.validated_data['email'].lower().strip()
        record_otp_attempt(email)  # <-- attempt would be count +1


class ResetPasswordSerializer(serializers.Serializer):
    email = serializers.EmailField()
    otp = serializers.CharField(max_length=6, min_length=6)
    new_password = serializers.CharField(write_only=True, validators=[validate_password, validate_password_complexity])

class ChangePasswordSerializer(serializers.Serializer):
    """Logged-in user changes their own password: must know the current one."""
    old_password = serializers.CharField(write_only=True)
    new_password = serializers.CharField(write_only=True, validators=[validate_password, validate_password_complexity])

    def validate(self, data):
        user = self.context['request'].user
        if not user.check_password(data['old_password']):
            raise serializers.ValidationError({'old_password': 'Your current password is incorrect.'})
        if user.check_password(data['new_password']):
            raise serializers.ValidationError(
                {'new_password': 'This is your previous password. Please choose a new password.'})
        return data

class AdminSetPasswordSerializer(serializers.Serializer):
    """Super Admin / Admin / HR force-sets another user's password — no old password needed."""
    new_password = serializers.CharField(write_only=True, validators=[validate_password, validate_password_complexity])
# ==========================================
# PROFILE SERIALIZER
# ==========================================
class ProfileSerializer(SuggestFieldsMixin, serializers.ModelSerializer):
    class Meta:
        model = Profile
        fields = ['id', 'name', 'is_default', 'created_at']
        read_only_fields = ['id', 'is_default', 'created_at']
        extra_kwargs = {
            'name': {
                'required': True,
                'allow_blank': False,
                'allow_null': False,
                'error_messages': {'required': 'Profile name is required.'}
            }
        }

    def validate_name(self, value):
        value = clean_profile_name(value)
        qs = Profile.objects.filter(name__iexact=value)
        if self.instance:
            qs = qs.exclude(pk=self.instance.pk)
        if qs.exists():
            raise serializers.ValidationError('Profile with this name already exists.')
        return value

class ClientSerializer(SuggestFieldsMixin, serializers.ModelSerializer):
    created_by = serializers.SerializerMethodField()
    modified_by = serializers.SerializerMethodField()
    deleted_by = serializers.SerializerMethodField()
    restored_by = serializers.SerializerMethodField()
    class Meta:
        model = Client
        fields = '__all__'
        read_only_fields = ['id', 'created_at', 'modified_at', 'deleted_at', 'created_by', 'modified_by', 'deleted_by', 'restored_at', 'restored_by', 'is_active']
        # Client-required fields
        extra_kwargs = {
            'first_name': {
                'required': True, 
                'allow_null': False, 
                'allow_blank': False,
                'error_messages': {'required': 'First name is required.'}
            },
            'email_id': {
                'required': True, 
                'allow_null': False, 
                'allow_blank': False,
                'error_messages': {'required': 'Client email ID is required.'}
            },
        }

    def _format_user(self, user):
        return _user_summary(user)

    def get_created_by(self, obj):
        return self._format_user(obj.created_by)

    def get_modified_by(self, obj):
        return self._format_user(obj.modified_by)

    def get_deleted_by(self, obj):
        return self._format_user(obj.deleted_by)

    def get_restored_by(self, obj):                   #restore
        return self._format_user(obj.restored_by)

    def to_representation(self, instance):
        ret = super().to_representation(instance)
        # 1. Remove the fields that have null values from the response.
        for field in ['deleted_at', 'deleted_by', 'modified_by', 'restored_at', 'restored_by']:
            if ret.get(field) is None:
                ret.pop(field, None)
        
        # If the record has not been updated yet, do not display modified_at
        if not instance.modified_by:
            ret.pop('modified_at', None)

        return ret


# Project Serializer

class ManagerRelatedField(serializers.PrimaryKeyRelatedField):
    """Accepts only a unique value: user ID (24) or email (manager@example.com)."""
    def to_internal_value(self, data):
        if isinstance(data, int) or (isinstance(data, str) and data.isdigit()):
            try:
                return self.get_queryset().get(pk=int(data))
            except User.DoesNotExist:
                raise serializers.ValidationError(f"User with ID {data} does not exist.")

        if isinstance(data, str):
            user = self.get_queryset().filter(email__iexact=data.strip()).first()
            if user:
                return user
            raise serializers.ValidationError(f"No user found with email '{data}'.")

        self.fail('incorrect_type', data_type=type(data).__name__)

class ClientRelatedField(serializers.PrimaryKeyRelatedField):          # old client class 
    """Accepts only a unique value: client ID (7) or client email (client@example.com)."""
    def to_internal_value(self, data):
        if isinstance(data, int) or (isinstance(data, str) and data.isdigit()):
            try:
                return self.get_queryset().get(pk=int(data))
            except Client.DoesNotExist:
                raise serializers.ValidationError(f"Client with ID {data} does not exist.")

        if isinstance(data, str):
            client = self.get_queryset().filter(email_id__iexact=data.strip()).first()
            if client:
                return client
            raise serializers.ValidationError(f"No client found with email '{data}'.")

        self.fail('incorrect_type', data_type=type(data).__name__)


class ProjectSerializer(SuggestFieldsMixin, serializers.ModelSerializer):
    created_by = serializers.SerializerMethodField()
    modified_by = serializers.SerializerMethodField()
    deleted_by = serializers.SerializerMethodField()
    restored_by = serializers.SerializerMethodField()
    attachments = serializers.SerializerMethodField()
    attachments_count = serializers.SerializerMethodField()
    tasks_count = serializers.SerializerMethodField()
    progress_percent = serializers.SerializerMethodField()

    uploaded_files = serializers.ListField(
        child=serializers.FileField(),
        write_only=True,
        required=False,
        allow_empty=True,
    )
    remove_attachment_ids = serializers.ListField(
        child=serializers.IntegerField(),
        write_only=True,
        required=False,
        allow_empty=True,
    )

    # Here, assign a custom field to the `assigned_manager` field.
    assigned_manager = ManagerRelatedField(
        queryset=User.objects.all(), 
        required=False, 
        allow_null=True
    )
    team_leaders = serializers.SerializerMethodField()      # read-only, assigned through its own endpoint
    client = ManagerRelatedField(queryset=User.objects.all(), required=False, allow_null=True)
    
    type = LookupField(category='project_type', required=True, allow_null=False,
                       error_messages={'required': 'Project type is required.'})
    status = LookupField(category='project_status', required=False)

    class Meta:
        model = Project
        fields = '__all__'
        read_only_fields = ['id', 'is_active', 'created_at', 'modified_at', 'deleted_at', 'created_by', 'modified_by', 'deleted_by', 'restored_at', 'restored_by']
        extra_kwargs = {
            'title': {'required': True, 'allow_blank': False, 'allow_null': False,
                        'error_messages': {'required': 'Project title is required.'}},
        }

    def _format_user(self, user):
        return _user_summary(user)

     # Helper method for formatting client data in response
    def _format_client(self, client):
        if not client:
            return None
        return {
            "id": client.id,
            "first_name": client.first_name,
            "last_name": client.last_name,
            "email": client.email,
            "company_name": client.company_name,
            "phone": client.phone,
        }

    def get_created_by(self, obj):
        return self._format_user(obj.created_by)

    def get_restored_by(self, obj):
        return self._format_user(obj.restored_by)

    def get_modified_by(self, obj):
        return self._format_user(obj.modified_by)

    def get_deleted_by(self, obj):
        return self._format_user(obj.deleted_by)

    def get_team_leaders(self, obj):
        return [_user_summary(a.team_leader) for a in
                obj.team_leader_assignments.filter(is_active=True).select_related('team_leader')]

    def get_attachments(self, obj):                   # Project_Attachment 
        request = self.context.get('request')
        return ProjectAttachmentSerializer(
            obj.attachments.all(), many=True, context={'request': request}
        ).data

    def get_attachments_count(self, obj):        #Attachmnet_count
        return obj.attachments.count()

    def get_tasks_count(self, obj):              # Task_count        
        return obj.tasks.filter(is_active=True).count()

    def get_progress_percent(self, obj):                     
        tasks = list(obj.tasks.filter(is_active=True))
        if not tasks:
            return 0
        done = sum(1 for t in tasks if t.status and t.status.name == 'Completed')
        return round(done * 100 / len(tasks))

    def validate(self, attrs):
        # New: A Project cannot be marked as Completed until all its Tasks are Completed.
        new_status = attrs.get('status')
        if self.instance and new_status and new_status.name == 'Completed':
            old_name = self.instance.status.name if self.instance.status else None
            if old_name != 'Completed':
                pending = self.instance.tasks.filter(is_active=True).exclude(status__name='Completed')
                if pending.exists():
                    names = ', '.join(f"'{t.title}' ({t.status.name if t.status else 'No status'})" for t in pending)
                    raise serializers.ValidationError({
                        'status': f"Cannot mark this Project as Completed — {pending.count()} Task(s) are still not completed: {names}."
                    })
        return attrs
        
    def validate_uploaded_files(self, files):
        for f in files:
            validate_single_file(f)
        return files

    def validate_assigned_manager(self, user):
        if user is None:
            return user
        if self.instance and self.instance.assigned_manager_id == user.id:
            raise serializers.ValidationError(
                f"This project is already assigned to {user.email}.")
        if not user.is_active or user.status != 'Active':
            raise serializers.ValidationError(
                f"User {user.id} ({user.email}) is inactive (deleted). Restore the user with "
                f"PUT /api/users/{user.id}/restore/ or choose another active Manager.")
        role = user.profiles.name if user.profiles else None
        if role != 'Manager':
            raise serializers.ValidationError(
                f"User {user.id} ({user.email}) has the profile '{role or 'none'}'. "
                f"Only a user with the 'Manager' profile can be assigned to a project.")
        return user

    def validate_client(self, user):
        if user is None:
            return user
        if not user.is_active or user.status != 'Active':
            raise serializers.ValidationError(
                f"User {user.id} ({user.email}) is inactive (deleted). Restore the user with "
                f"PUT /api/users/{user.id}/restore/ or choose another client.")
        role = user.profiles.name if user.profiles else None
        if role != 'Client':
            raise serializers.ValidationError(
                f"User {user.id} ({user.email}) has the profile '{role or 'none'}'. "
                f"Only a user with the 'Client' profile can be set as the project client.")
        return user

    def validate_title(self, value):
        value = validate_general_text(value, 'Project title', min_len=3, required=True)
        qs = Project.objects.filter(title__iexact=value)
        if self.instance:
            qs = qs.exclude(pk=self.instance.pk)
        if qs.exists():
            raise serializers.ValidationError("A project with this title already exists.")
        return value

    def validate_description(self, value):
        return validate_description_text(value)

    def validate_date_of_completion(self, value):
        if value and not self.instance and value < timezone.localdate():
            raise serializers.ValidationError("Completion date cannot be in the past for a new project.")
        return value


    def _save_files(self, project, files):
        request = self.context.get('request')
        uploader = request.user if request else None
        for f in files:
            ProjectAttachment.objects.create(project=project, file=f, file_name=f.name, uploaded_by=uploader)

    @transaction.atomic
    def create(self, validated_data):
        files = validated_data.pop('uploaded_files', [])
        validated_data.pop('remove_attachment_ids', None)
        if validated_data.get('status') is None:
            validated_data['status'] = default_lookup('project_status')   # default: Pending
        project = super().create(validated_data)
        self._save_files(project, files)
        return project

    @transaction.atomic
    def update(self, instance, validated_data):
        files = validated_data.pop('uploaded_files', [])
        remove_ids = validated_data.pop('remove_attachment_ids', [])
        project = super().update(instance, validated_data)

        to_remove = {a.id: a for a in project.attachments.filter(id__in=remove_ids)}
        project._removed = [{'id': a.id, 'file_name': a.file_name} for a in to_remove.values()]
        for att in to_remove.values():
            att.file.delete(save=False)
            att.delete()

        self._save_files(project, files)
        project._added = [f.name for f in files]

        missing = [i for i in remove_ids if i not in to_remove]
        if missing:
            current = list(project.attachments.values_list('id', flat=True))
            self._warnings.append(
                f"Attachment id(s) {missing} not found in this project. The file may already "
                f"have been removed, or the id is wrong. Current attachment ids: {current or 'none'}."
            )
        return project

    


    LIST_FIELDS = ('id', 'title', 'type', 'status', 'client', 'assigned_manager', 'team_leaders',
                   'date_of_completion', 'tasks_count', 'attachments_count', 'progress_percent')

    def to_representation(self, instance):
        ret = super().to_representation(instance)
        ret['client'] = self._format_client(instance.client)
        ret['assigned_manager'] = self._format_user(instance.assigned_manager)
        ret['type'] = {'id': instance.type_id, 'name': instance.type.name} if instance.type else None
        ret['status'] = {'id': instance.status_id, 'name': instance.status.name} if instance.status else None
        if _is_client(self):
            for field in ('created_by', 'modified_by', 'deleted_by', 'restored_by', 'team_leaders'):
                ret.pop(field, None)
        # Do not include null audit fields in the response.
        for field in ['deleted_at', 'deleted_by', 'modified_by', 'restored_at', 'restored_by']:
            if ret.get(field) is None:
                ret.pop(field, None)
        if not instance.modified_by:
            ret.pop('modified_at', None)
        if not self.context.get('include_attachments'):          # list view: short version
            for key in ('client', 'assigned_manager'):
                person = ret.get(key)
                if person:
                    ret[key] = {'id': person['id'],
                                'name': f"{person['first_name']} {person['last_name']}".strip()}
            if 'team_leaders' in ret:
                ret['team_leaders'] = [{'id': p['id'], 'name': f"{p['first_name']} {p['last_name']}".strip()}
                                       for p in ret['team_leaders']]
            ret = {k: ret[k] for k in self.LIST_FIELDS if k in ret}
        if getattr(instance, '_removed', None):
            ret['removed_attachments'] = instance._removed
            ret['note'] = 'Removed attachments are permanently deleted and cannot be restored.'
        if getattr(instance, '_added', None):
            ret['added_files'] = instance._added
        return ret


class TeamLeaderAssignSerializer(serializers.Serializer):
    team_leaders = serializers.ListField(
        child=ManagerRelatedField(queryset=User.objects.all()),
        allow_empty=False,
        error_messages={'required': 'team_leaders is required, for example {"team_leaders": [9]}.',
                        'empty': 'Send at least one Team Leader id or email.'})

    def validate_team_leaders(self, users):
        for user in users:
            if not user.is_active or user.status != 'Active':
                raise serializers.ValidationError(f"User {user.id} ({user.email}) is inactive.")
            role = user.profiles.name if user.profiles else None
            if role != 'Team Leader':
                raise serializers.ValidationError(
                    f"User {user.id} ({user.email}) has the profile '{role or 'none'}'. "
                    f"Only a 'Team Leader' can be assigned to a project.")
        return list(dict.fromkeys(users))      # remove duplicates, keep the order

class DeveloperAssignSerializer(serializers.Serializer):
    developers = serializers.ListField(
        child=ManagerRelatedField(queryset=User.objects.all()),
        allow_empty=False,
        error_messages={'required': 'developers is required, for example {"developers": [9]}.',
                        'empty': 'Send at least one Developer id or email.'})

    def validate_developers(self, users):
        for user in users:
            if not user.is_active or user.status != 'Active':
                raise serializers.ValidationError(f"User {user.id} ({user.email}) is inactive.")
            role = user.profiles.name if user.profiles else None
            if role != 'Developer':
                raise serializers.ValidationError(
                    f"User {user.id} ({user.email}) has the profile '{role or 'none'}'. "
                    f"Only a 'Developer' can be assigned to a task.")
        return list(dict.fromkeys(users))       # remove duplicates, keep the order

# ==========================================
# PROJECT ATTACHMENT SERIALIZER
# ==========================================

ALLOWED_EXTENSIONS = ['.pdf', '.png', '.jpg', '.jpeg', '.doc', '.docx', '.xlsx', '.txt']
MAX_FILE_SIZE = 10 * 1024 * 1024  # 10MB

def validate_single_file(f):
    if f.size > MAX_FILE_SIZE:
        raise serializers.ValidationError(f"'{f.name}' exceeds 10MB.")
    ext = os.path.splitext(f.name)[1].lower()
    if ext not in ALLOWED_EXTENSIONS:
        raise serializers.ValidationError(f"File type '{ext}' is not allowed.")
    return f

class ProjectAttachmentSerializer(serializers.ModelSerializer):
    uploaded_by = serializers.SerializerMethodField()
     

    class Meta:
        model = ProjectAttachment
        fields = ['id', 'file', 'file_name', 'uploaded_by', 'uploaded_at']
        read_only_fields = fields

    def get_uploaded_by(self, obj):
        return _user_summary(obj.uploaded_by)
        
class TaskAttachmentSerializer(serializers.ModelSerializer):
    uploaded_by = serializers.SerializerMethodField()

    class Meta:
        model = TaskAttachment
        fields = ['id', 'file', 'file_name', 'uploaded_by', 'uploaded_at']
        read_only_fields = fields

    def get_uploaded_by(self, obj):
        user = obj.uploaded_by
        if not user:
            return None
        return {'id': user.id, 'name': f'{user.first_name} {user.last_name}'.strip() or user.email}

    
# ==========================================
# PROJECT TASK + COMMENT SERIALIZERS
# ==========================================

def _is_client(serializer):
    request = serializer.context.get('request')
    return bool(request and role_of(request.user) == 'Client')

def _user_summary(user):
    if not user:
        return None
    return {
        "id": user.id,
        "first_name": user.first_name,
        "last_name": user.last_name,
        "email": user.email,
        "role": user.profiles.name if user.profiles else None,
    }


class TaskCommentSerializer(SuggestFieldsMixin, serializers.ModelSerializer):
    class Meta:
        model = TaskComment
        fields = ['id', 'task', 'user', 'comment', 'hours_spent', 'created_at', 'modified_at']
        read_only_fields = ['id', 'task', 'user', 'created_at', 'modified_at']
        extra_kwargs = {'comment': {'required': True, 'allow_blank': False, 'allow_null': False,
                            'error_messages': {'required': 'Comment is required.'}}}

    def validate_hours_spent(self, value):
        if value is not None and value <= 0:
            raise serializers.ValidationError("Hours spent must be greater than 0.")
        return value

    def to_representation(self, instance):
        ret = super().to_representation(instance)
        ret['user'] = _user_summary(instance.user)
        if not instance.modified_at or (instance.modified_at - instance.created_at).total_seconds() < 1:
            ret.pop('modified_at', None)
        return ret


class ProjectTaskSerializer(SuggestFieldsMixin, serializers.ModelSerializer):
    created_by = serializers.SerializerMethodField()
    modified_by = serializers.SerializerMethodField()
    comments = serializers.SerializerMethodField()
    comments_count = serializers.SerializerMethodField()
    attachments_count = serializers.SerializerMethodField()

    # id ya email se user assign hoga (ManagerRelatedField ki tarah)
    assigned_to = ManagerRelatedField(queryset=User.objects.all(), many=True, required=False, write_only=True)
    status = LookupField(category='task_status', required=False)

    class Meta:
        model = ProjectTask
        fields = '__all__'
        read_only_fields = ['id', 'project', 'is_active', 'completion_date', 'created_at', 'modified_at',
                    'created_by', 'modified_by','deleted_at', 'deleted_by']
        extra_kwargs = {
            'title': {'required': True, 'allow_blank': False, 'allow_null': False,
                              'error_messages': {'required': 'Task title is required.'}},
            'start_date': {'required': True, 'allow_null': False,
                              'error_messages': {'required': 'Start date is required.'}},
            'deadline_date': {'required': True, 'allow_null': False,
                              'error_messages': {'required': 'Deadline date is required.'}},
        }

    def get_created_by(self, obj):
        return _user_summary(obj.created_by)

    def get_modified_by(self, obj):
        return _user_summary(obj.modified_by)

    def get_comments(self, obj):
        return TaskCommentSerializer(obj.comments.filter(is_active=True), many=True).data

    def get_comments_count(self, obj):
        return obj.comments.filter(is_active=True).count()

    def get_attachments_count(self, obj):
        return obj.attachments.count()

    def validate_assigned_to(self, users):
        for user in users:
            if not user.is_active or user.status != 'Active':
                raise serializers.ValidationError(
                    f"User {user.id} ({user.email}) is inactive (deleted). Restore the user with "
                    f"PUT /api/users/{user.id}/restore/ or choose another active user.")
            role = user.profiles.name if user.profiles else None
            if role != 'Developer':
                raise serializers.ValidationError(
                    f"User {user.id} ({user.email}) has the profile '{role or 'none'}'. "
                    f"Only a 'Developer' can be assigned to a task.")
        return users

    def validate_title(self, value):
        value = validate_general_text(value, 'Task title', min_len=3, required=True)
        project = self.context.get('project') or (self.instance.project if self.instance else None)
        qs = ProjectTask.objects.filter(project=project, title__iexact=value, is_active=True)
        if self.instance:
            qs = qs.exclude(pk=self.instance.pk)
        if qs.exists():
            raise serializers.ValidationError("A task with this title already exists in this project.")
        return value

    def validate_start_date(self, value):
        if value and not self.instance and value < timezone.localdate():
            raise serializers.ValidationError("Start date cannot be in the past for a new task.")
        return value

    def validate_deadline_date(self, value):
        if value and not self.instance and value < timezone.localdate():
            raise serializers.ValidationError("Deadline date cannot be in the past for a new task.")
        return value

    def validate_description(self, value):
        return validate_description_text(value)

    def validate_estimated_hours(self, value):
        if value is not None and value <= 0:
            raise serializers.ValidationError("Estimated hours must be greater than 0.")
        return value

    def validate(self, attrs):
        project = self.context.get('project') or (self.instance.project if self.instance else None)
        start = attrs.get('start_date', self.instance.start_date if self.instance else None)
        deadline = attrs.get('deadline_date', self.instance.deadline_date if self.instance else None)
        if start and deadline and deadline < start:
            raise serializers.ValidationError({'deadline_date': "Deadline date cannot be before the start date."})
        if project and project.date_of_completion and deadline and deadline > project.date_of_completion:
            raise serializers.ValidationError({
                'deadline_date': f"Deadline date cannot be after the project's completion date ({project.date_of_completion})."
            })

         
        new_status = attrs.get('status')
        if self.instance and new_status and new_status.name == 'Completed':
            old_name = self.instance.status.name if self.instance.status else None
            if old_name != 'Completed':
                pending = self.instance.subtasks.filter(is_active=True).exclude(status__name='Completed')
                if pending.exists():
                    names = ', '.join(f"'{s.title}' ({s.status.name if s.status else 'No status'})" for s in pending)
                    raise serializers.ValidationError({
                        'status': f"Cannot mark this Task as Completed — {pending.count()} SubTask(s) are still not completed: {names}."
                    })
        return attrs

    def create(self, validated_data):
        assignees = validated_data.pop('assigned_to', [])     # <-- naya: pehle nikal lo
        validated_data['status'] = default_lookup('task_status')
        task = super().create(validated_data)

        request = self.context.get('request')
        by_user = request.user if request else None
        for dev in assignees:
            TaskDeveloperAssignment.objects.create(task=task, developer=dev, created_by=by_user)
        return task

    def update(self, instance, validated_data):
        validated_data.pop('assigned_to', None)   # <-- Developer assignment ab alag dedicated endpoint se hogi, yaha ignore karo
        old_name = instance.status.name if instance.status else None
        new_obj = validated_data.get('status', instance.status)
        new_name = new_obj.name if new_obj else None
        if new_name == 'Completed' and old_name != 'Completed':
            validated_data['completion_date'] = timezone.localdate()
        elif new_name != 'Completed' and old_name == 'Completed':
            validated_data['completion_date'] = None
        return super().update(instance, validated_data)

    def to_representation(self, instance):
        ret = super().to_representation(instance)
        ret['project'] = {"id": instance.project.id, "title": instance.project.title}
        ret['status'] = {'id': instance.status_id, 'name': instance.status.name} if instance.status else None
        ret['assigned_to'] = [_user_summary(a.developer) for a in
                              instance.developer_assignments.filter(is_active=True).select_related('developer')]
        if _is_client(self):
            for field in ('comments', 'comments_count','attachments_count', 'estimated_hours', 'created_by', 'modified_by'):
                ret.pop(field, None)
            if ret.get('assigned_to'):
                ret['assigned_to'] = [{k: u[k] for k in ('id', 'first_name', 'last_name')} for u in ret['assigned_to']]
        for field in ['deleted_at', 'deleted_by', 'modified_by']:
            if ret.get(field) is None:
                ret.pop(field, None)
        if not instance.modified_by:
            ret.pop('modified_at', None)
        if not self.context.get('include_comments'):
            ret.pop('comments', None)
        return ret

class SubTaskSerializer(SuggestFieldsMixin, serializers.ModelSerializer):
    created_by = serializers.SerializerMethodField()
    modified_by = serializers.SerializerMethodField()
    assigned_developer = ManagerRelatedField(queryset=User.objects.all(), required=False, allow_null=True)
    status = LookupField(category='task_status', required=False)

    class Meta:
        model = SubTask
        fields = '__all__'
        read_only_fields = ['id', 'task', 'is_active', 'completion_date', 'created_at', 'modified_at',
                            'created_by', 'modified_by', 'deleted_at', 'deleted_by']
        extra_kwargs = {
            'title': {'required': True, 'allow_blank': False, 'allow_null': False,
                      'error_messages': {'required': 'SubTask title is required.'}},
        }

    def get_created_by(self, obj):
        return _user_summary(obj.created_by)

    def get_modified_by(self, obj):
        return _user_summary(obj.modified_by)

    def validate_assigned_developer(self, user):
        if user is None:
            return user
        if not user.is_active or user.status != 'Active':
            raise serializers.ValidationError(
                f"User {user.id} ({user.email}) is inactive (deleted). Choose another active Developer.")
        role = user.profiles.name if user.profiles else None
        if role != 'Developer':
            raise serializers.ValidationError(
                f"User {user.id} ({user.email}) has the profile '{role or 'none'}'. "
                f"Only a 'Developer' can be assigned to a SubTask.")
        return user

    def validate_title(self, value):
        value = validate_general_text(value, 'SubTask title', min_len=3, required=True)
        task = self.context.get('task') or (self.instance.task if self.instance else None)
        qs = SubTask.objects.filter(task=task, title__iexact=value, is_active=True)
        if self.instance:
            qs = qs.exclude(pk=self.instance.pk)
        if qs.exists():
            raise serializers.ValidationError("A SubTask with this title already exists in this task.")
        return value

    def validate_deadline_date(self, value):
        if value and not self.instance and value < timezone.localdate():
            raise serializers.ValidationError("Deadline date cannot be in the past for a new SubTask.")
        return value

    def validate_description(self, value):
        return validate_description_text(value)

    def validate(self, attrs):
        task = self.context.get('task') or (self.instance.task if self.instance else None)
        deadline = attrs.get('deadline_date', self.instance.deadline_date if self.instance else None)
        if task and task.deadline_date and deadline and deadline > task.deadline_date:
            raise serializers.ValidationError({
                'deadline_date': f"Deadline cannot be after the parent task's deadline ({task.deadline_date})."})
        return attrs

    def create(self, validated_data):
        validated_data['status'] = default_lookup('task_status')
        return super().create(validated_data)

    def update(self, instance, validated_data):
        old_name = instance.status.name if instance.status else None
        new_name = (validated_data.get('status', instance.status) or instance.status)
        new_name = new_name.name if new_name else None
        if new_name == 'Completed' and old_name != 'Completed':
            validated_data['completion_date'] = timezone.localdate()
        elif new_name != 'Completed' and old_name == 'Completed':
            validated_data['completion_date'] = None
        return super().update(instance, validated_data)

    def to_representation(self, instance):
        ret = super().to_representation(instance)
        task = instance.task
        project = task.project
        ret['task'] = {
            'id': task.id,
            'title': task.title,
            'team_leader': _user_summary(task.created_by),               
            'project': {
                'id': project.id,
                'title': project.title,
                'manager': _user_summary(project.assigned_manager),       
            },
        }
        ret['status'] = {'id': instance.status_id, 'name': instance.status.name} if instance.status else None
        ret['assigned_developer'] = _user_summary(instance.assigned_developer)
        for field in ['deleted_at', 'deleted_by', 'modified_by']:
            if ret.get(field) is None:
                ret.pop(field, None)
        if not instance.modified_by:
            ret.pop('modified_at', None)
        return ret