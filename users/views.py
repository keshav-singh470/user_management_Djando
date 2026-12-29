from rest_framework import status
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework_simplejwt.tokens import RefreshToken
import time
import json
from django.core.cache import cache
from django.db import transaction
from rest_framework_simplejwt.exceptions import TokenError
from rest_framework.pagination import PageNumberPagination
from django.utils import timezone
from django.db.models import Q, ProtectedError, Prefetch, Count

from .models import User, Client, Project, Profile, ProjectTask, TaskComment, LookupValue, ActivityLog, TaskAttachment, ProjectTeamLeaderAssignment, ProjectDeveloperAssignment, TaskDeveloperAssignment, SubTask, release_team_leader, Issue
from .serializers import *
from .utils import create_and_send_otp, send_welcome_email, verify_otp, send_project_created_emails, send_issue_emails
from .permissions import NO_PERMISSION
from .permissions import (UserWritePermission, ProfileWritePermission, PasswordResetPermission,
                          ClientWritePermission, ProjectWritePermission, role_of, IsNotClient, NO_PERMISSION)
from .rbac import can
from .access import (visible_projects, visible_tasks, can_see_inactive, visible_users, visible_subtasks,
                     visible_tl_assignments, project_level, shared_level, can_write_project, visible_issues, QA_ROLE, visible_profiles, visible_lookups)

from rest_framework.exceptions import (NotFound, PermissionDenied, AuthenticationFailed, Throttled,ValidationError as DRFValidationError)
from .exceptions import APIError
from drf_spectacular.utils import extend_schema

def fetch_active(model, pk, label, restore_hint=None):
    obj = model.objects.filter(pk=pk).first()
    if obj is None or not obj.is_active:
        raise APIError(f'{label} not found.', status_code=404)
    return obj

def fetch_visible(model, visible_qs, pk, label, restore_hint=None):
    """Pehle dekho ye record is user ko dikhna chahiye. Nahi to 404 (existence leak nahi hota)."""
    if not visible_qs.filter(pk=pk).exists():
        raise APIError(f'{label} not found.', status_code=404)
    return fetch_active(model, pk, label, restore_hint)


def apply_active_filter(request, queryset):
    """?all=true / ?is_active=false sirf Super Admin, Admin, Manager ke liye. Baaki ko sirf active records."""
    if not can_see_inactive(request.user):
        return queryset.filter(is_active=True)
    if request.query_params.get('all') == 'true':
        return queryset
    if request.query_params.get('is_active') == 'false':
        return queryset.filter(is_active=False)
    return queryset.filter(is_active=True)
  
TASK_PRIORITIES = ['Low', 'Medium', 'High'] 

HARD_DELETE_ROLES = ('Super Admin',)    # only these roles may permanently delete users and projects

# A profile in this list can be given, changed or removed only by the roles listed for it
PROTECTED_PROFILES = {
    'Super Admin': ('Super Admin',),
    'Admin': ('Super Admin', QA_ROLE),                      # QA bhi Admin bana sakta hai
    'QA Tester': ('Super Admin', 'Admin', QA_ROLE),
    'Human Resource': ('Super Admin', 'Admin', QA_ROLE),
    'Client': ('Super Admin', 'Admin', QA_ROLE),
}

SYSTEM_PROFILES = ('super admin', 'admin', 'human resource', 'manager', 'team leader', 'developer', 'client', 'qa tester')

class ProfileLookupAccess(ProfileWritePermission):
    """QA Tester ko profile aur lookup APIs me aane do. Baaki sab ke liye purana guard chalega."""
    def has_permission(self, request, view):
        user = request.user
        if user and user.is_authenticated and role_of(user) == QA_ROLE:
            return True
        return super().has_permission(request, view)

def profile_block_reason(user, profile):
    if (profile.name or '').lower() in SYSTEM_PROFILES:
        return 'System profile cannot be updated or deleted.'
    if profile.is_default and role_of(user) != 'Super Admin':
        return 'Only a Super Admin can update or delete this profile.'
    return None

def profile_in_use_message(profile):
    """Profile kahin use ho raha ho to message, warna None."""
    users = User.objects.filter(profiles=profile)
    user_count = users.count()
    if not user_count:
        return None
    live = users.filter(is_active=True)
    project_count = Project.objects.filter(is_active=True).filter(
        Q(assigned_manager__in=live) | Q(client__in=live) |
        Q(team_leader_assignments__team_leader__in=live, team_leader_assignments__is_active=True) |
        Q(developer_assignments__developer__in=live, developer_assignments__is_active=True)).distinct().count()
    text = f"Profile '{profile.name}' is used by {user_count} user(s)"
    if project_count:
        text += f' and is linked to {project_count} active project(s)'
    return text + '.'

def check_profile_assignable(request, new_profile):
    """Blocks e.g. HR from giving the Super Admin or Admin profile."""
    allowed = PROTECTED_PROFILES.get(new_profile.name) if new_profile else None
    if allowed and role_of(request.user) not in allowed:
        raise APIError(f"Only a {' or '.join(allowed)} can give the '{new_profile.name}' profile.",
                       status_code=403, hint='Ask a Super Admin to do this.')
def profile_empty_message(profile):
    """Profile ke gucchhe me koi chaabi nahi ho to message, warna None. Super Admin profile alag (use sab milta hai)."""
    if profile is None or (profile.name or '').lower() == 'super admin':
        return None
    if profile.permissions.exists():
        return None
    return (f"Profile '{profile.name}' has no permissions yet. "
            f"Add permissions first: PATCH /api/profiles/{profile.id}/permissions/")


def check_profile_has_permissions(profile):
    message = profile_empty_message(profile)
    if message:
        raise APIError(message, status_code=400)

def need_view(request, perm, what):
    """GET se pehle: is user ke profile ke gucchhe me 'dekhne ki chaabi' hai ya nahi."""
    if not request.user.has_perm(perm):
        raise APIError(f'You do not have permission to view {what}.', status_code=403)

def check_can_manage_user(request, target, action='change'):
    """Blocks e.g. HR from changing, deleting or restoring a Super Admin or Admin user."""
    allowed = PROTECTED_PROFILES.get(role_of(target))
    if allowed and role_of(request.user) not in allowed:
        raise APIError(f"Only a {' or '.join(allowed)} can {action} a user with the '{role_of(target)}' profile.",
                       status_code=403, hint='Ask a Super Admin to do this.')


def check_not_self(request, target, action):
    if target.pk == request.user.pk:
        raise APIError(f'You cannot {action} your own account.', status_code=403,
                       hint='Ask another Super Admin or Admin to do this.')

def query_int(request, param):
    value = request.query_params.get(param)
    if value in (None, ''):
        return None
    if not value.isdecimal():
        raise APIError(f"?{param} must be a whole number, for example ?{param}=7. You sent '{value}'.")
    return int(value)

def query_choice(request, param, allowed):
    value = request.query_params.get(param)
    if value and value.lower() not in [a.lower() for a in allowed]:
        raise APIError(f"'{value}' is not a valid value for ?{param}.",
                       hint=f"Allowed values: {', '.join(allowed)}.")
    return value

def query_lookup(request, param, category):
    """?status= / ?type= ko ID (22) ya naam ('Mobile Development') dono se check karta hai."""
    value = request.query_params.get(param)
    if not value:
        return None
    value = value.strip()
    qs = LookupValue.objects.filter(category=category)
    if value.isdecimal():
        obj = qs.filter(pk=int(value)).first()
    else:
        obj = qs.filter(name__iexact=value).first()
    if not obj:
        names = list(qs.values_list('name', flat=True))
        close = None if value.isdecimal() else suggest_value(value, names)
        msg = f"'{value}' is not a valid value for ?{param}."
        if close:
            msg += f" Did you mean '{close}'?"
        raise APIError(msg, hint=f"Allowed values: {', '.join(names) or 'none'} (or a valid id).")
    return obj.name

def wants_deactivate(request):
    """ If you want to Soft_delete from PATCH method? ({"is_active": false})"""
    return str(request.data.get('is_active')).lower() == 'false'

def query_bool(request, param):
    value = request.query_params.get(param)
    if value and value.lower() not in ('true', 'false'):
        raise APIError(f"?{param} must be true or false. You sent '{value}'.")
    return value.lower() if value else None

def apply_search(queryset, search, fields):
    """'john sharma' jaise multi-word search ko har word par fields mein dhundhta hai."""
    if not search:
        return queryset
    for term in search.split():
        q = Q()
        for field in fields:
            q |= Q(**{f'{field}__icontains': term})
        queryset = queryset.filter(q)
    return queryset

def check_put(request, fields):
    """PUT me saari fields honi chahiye."""
    missing = [f for f in fields if f not in request.data]
    if missing:
        raise APIError(f"PUT also needs: {', '.join(missing)}.")


def update_response(before, after):
    """Purana aur naya data milata hai, phir message deta hai."""
    old, new = dict(before), dict(after)
    for key in ('modified_at', 'modified_by', 'warnings'):   # inka badalna nahi ginte
        old.pop(key, None)
        new.pop(key, None)
    if old == new:
        transaction.set_rollback(True)                       # kuch save mat karo
        return Response({'message': 'No changes detected. Data is already up to date.', **before})
    return Response({'message': 'Updated successfully.', **after})


def fill_for_put(data):
    """User PUT: jo optional field nahi aayi, use khaali karo."""
    if not str(data.get('first_name') or '').strip():
        raise APIError('first_name is required for PUT.')
    data.setdefault('last_name', '')
    empty = '' if hasattr(data, 'getlist') else None         # form-data me '', JSON me null
    for field in ('date_of_birth', 'gender', 'nationality', 'blood_group', 'emergency_contact_name',
                  'emergency_contact_number', 'emergency_contact_relationship'):
        data.setdefault(field, empty)


def put_replace(user, saved, actor):
    """User PUT: jo phone/email/address payload me nahi, wo hat jata hai (soft delete)."""
    removed = {'is_active': False, 'is_primary': False,
               'deleted_at': timezone.now(), 'deleted_by': actor}

    rows = [r for r in saved.get('communications', []) if not r['remove']]
    if rows:                                                 # communications bheja ho tabhi replace
        ids = [r['id'] for r in rows if r['id']]
        emails = [r['email'] for r in rows if 'email' in r]
        user.communications.filter(is_active=True).exclude(
            Q(pk__in=ids) | Q(email__in=emails)).update(**removed)
        # PUT = full replace: jis row me phone nahi bheja, uska phone null
        for r in rows:
            if r['id'] and 'phone' not in r:
                user.communications.filter(pk=r['id'], is_active=True).update(phone=None)

    if 'addresses' in saved:                  # addresses bheje hon tabhi replace; nahi bheje to jaise hain waise rahenge
        keep = []
        for r in saved['addresses']:
            found = user.addresses.filter(is_active=True)
            if r['id']:
                found = found.filter(pk=r['id'])
            else:
                found = found.filter(address_line1=r['values'].get('address_line1'),
                                     zip_code=r['values'].get('zip_code'))
            keep += found.values_list('id', flat=True)
        user.addresses.filter(is_active=True).exclude(pk__in=keep).update(**removed)

    apply_communications(user, [], actor)                    # naya primary set karta hai
    apply_addresses(user, [], actor)

def row_touches_email(target, row):
    """Row kisi bhi email ko chhoo rahi hai? (naya row / remove / email badla / primary badla)"""
    old = target.communications.filter(pk=row['id']).first() if row['id'] else None
    if not old or row['remove']:
        return True
    if row.get('email', old.email) != old.email:
        return True
    return bool(row['is_primary'] and not old.is_primary)


def row_touches_primary(target, row):
    """Row primary email ko chhoo rahi hai? (kisi ko primary banana / primary ka email badalna / primary hatana)"""
    old = target.communications.filter(pk=row['id'], is_active=True).first() if row['id'] else None
    if row['is_primary'] and not (old and old.is_primary):
        return True                      # naya row primary ya secondary ko primary banana
    if old and old.is_primary:
        return bool(row['remove'] or row.get('email', old.email) != old.email)
    return False


def dropped_rows(target, rows, is_put):
    """PUT me jo email rows payload me nahi, wo hat jati hain. Unhe bhi 'remove' ginte hain."""
    if not is_put or not any(not r['remove'] for r in rows):
        return []
    keep = [r['id'] for r in rows if r['id'] and not r['remove']]
    return list(target.communications.filter(is_active=True).exclude(pk__in=keep))


def check_email_profile_rules(request, target, saved, is_put=False):
    """
    Super Admin: sab kuch.
    Admin: secondary email add/edit/delete, phone, label (Super Admin ke banaye user par email nahi).
    Baaki (HR etc.): sirf phone/label.
    Primary email aur profile sirf Super Admin badlega.
    """
    role = role_of(request.user)
    if role == 'Super Admin':
        return
    if 'profiles' in saved and saved['profiles'] != target.profiles:
        raise APIError('Only a Super Admin can change the profile.', status_code=403)

    rows = saved.get('communications', [])
    if not rows:
        return
    dropped = dropped_rows(target, rows, is_put)
    if any(row_touches_primary(target, r) for r in rows) or any(c.is_primary for c in dropped):
        raise APIError('Only a Super Admin can change the primary email.', status_code=403)

    touched = bool(dropped) or any(row_touches_email(target, r) for r in rows)
    if not touched:
        return                                       # sirf phone/label badla
    creator = target.created_by
    if creator and role_of(creator) == 'Super Admin':
        raise APIError("Only a Super Admin can change this user's email.", status_code=403)
    if not can(request.user, 'users.manage_secondary_email'):
        raise APIError('You do not have permission to update: email.', status_code=403)

# ==========================================
# USER VIEWS (APIView)
# ==========================================

class UserListCreateView(APIView):
    """
    GET  /api/users/           -> Active users list (Paginated)
    GET  /api/users/?status=inactive -> Inactive users list
    GET  /api/users/?status=all      -> All users list
    POST /api/users/           -> Register/Create new user
    """
    permission_classes = [UserWritePermission]

    def get(self, request):
        need_view(request, 'users.view_user', 'users')
        status_param = request.query_params.get('status')
        if status_param == 'inactive':
            users = visible_users(request.user).filter(status='Inactive').order_by('-id')
        elif status_param == 'all':
            users = visible_users(request.user).order_by('-id')
        else:
            users = visible_users(request.user).filter(status='Active').order_by('-id')

        users = apply_search(users, request.query_params.get('search'),
                             ['first_name', 'last_name', 'email', 'username', 'phone'])
        profile = request.query_params.get('profile')
        if profile:
            if profile.strip().isdecimal():
                users = users.filter(profiles__id=int(profile))
            else:
                users = users.filter(profiles__name__iexact=profile)
        nationality = request.query_params.get('nationality')
        if nationality:
            users = users.filter(nationality__iexact=nationality)
 
        paginator = PageNumberPagination()
        paginator.page_size = 10
        page = paginator.paginate_queryset(users, request)
        serializer = UserSerializer(page, many=True)
        return paginator.get_paginated_response(serializer.data)

    def post(self, request):
        serializer = UserCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        check_profile_assignable(request, serializer.validated_data.get('profiles'))
        check_profile_has_permissions(serializer.validated_data.get('profiles'))
        user = serializer.save(created_by=request.user)
        send_welcome_email(user)
        return Response(UserSerializer(user).data, status=status.HTTP_201_CREATED)


class UserDetailView(APIView):
    """
    GET    /api/users/<id>/ -> Retrieve single user
    PATCH  /api/users/<id>/ -> Partial update user
    PUT    /api/users/<id>/ -> Full update user
    DELETE /api/users/<id>/ -> Soft delete user (status = Inactive)
    DELETE /api/users/<id>/?hard=true -> Permanent delete
    """
    permission_classes = [UserWritePermission]

    def get_object(self, pk, allow_inactive=False):
        if not visible_users(self.request.user).filter(pk=pk).exists():
            raise APIError('User not found.', status_code=404)
        if allow_inactive:
            return User.objects.filter(pk=pk).first()
        return fetch_active(User, pk, 'User')

    def get(self, request, pk):
        need_view(request, 'users.view_user', 'users')
        user = self.get_object(pk)
        if not user:
            return Response({'error': 'User not found'}, status=status.HTTP_404_NOT_FOUND)
        return Response(UserSerializer(user).data)

    @transaction.atomic
    def patch(self, request, pk):
        user = self.get_object(pk, allow_inactive=True)
        check_can_manage_user(request, user)
        if user.pk == request.user.pk:
            raise APIError('Use /api/auth/me/ to update your own profile.', status_code=403)
        
        if 'password' in request.data:
            raise APIError('Password cannot be updated here.')
        before = dict(UserSerializer(user).data)
        current = user.is_active and user.status == 'Active'
        wanted = None
        if 'is_active' in request.data:
            wanted = _parse_bool(request.data.get('is_active'))
        if 'status' in request.data:
            value = str(request.data.get('status')).strip().lower()
            if value not in ('active', 'inactive'):
                raise APIError('Status must be Active or Inactive.')
            if wanted is not None and wanted != (value == 'active'):
                raise APIError('status and is_active do not match.')
            wanted = value == 'active'

        data = copy_data(request.data)
        data.pop('is_active', None)
        data.pop('status', None)
        # delete/restore ke liye users.delete, baaki fields ke liye users.update
        if wanted is not None and not can(request.user, 'users.delete'):
            raise APIError('You do not have permission to delete or restore users.', status_code=403)
        if (data or request.method == 'PUT') and not can(request.user, 'users.update'):
            raise APIError('You do not have permission to update users.', status_code=403)

        if not current and wanted is not True:
            if wanted is False:
                raise APIError('User is already deleted.')
            raise APIError('User not found.', status_code=404)

        if wanted is not None and wanted == current:
            if not data:
                raise APIError('User is already active.')
        elif wanted is not None:
            check_not_self(request, user, 'activate' if wanted else 'deactivate')
            if not wanted and data:
                raise APIError('Please delete the user without making any other changes.')
            user.is_active = wanted
            user.status = 'Active' if wanted else 'Inactive'
            if wanted:
                user.deleted_at = None
                user.deleted_by = None
                user.restored_at = timezone.now()
                user.restored_by = request.user
            else:
                user.deleted_at = timezone.now()
                user.deleted_by = request.user
            user.save()
            if not wanted:
                return Response({'message': 'User has been successfully deleted.'})

        if data or request.method == 'PUT':
            if request.method == 'PUT':
                fill_for_put(data)
            serializer = UserSerializer(user, data=data, partial=True)
            serializer.is_valid(raise_exception=True)
            check_profile_assignable(request, serializer.validated_data.get('profiles'))
            new_profile = serializer.validated_data.get('profiles')
            if new_profile and new_profile != user.profiles:      # profile badal raha hai tabhi check
                check_profile_has_permissions(new_profile)
            check_email_profile_rules(request, user, serializer.validated_data, request.method == 'PUT')
            serializer.save(modified_by=request.user)
            if request.method == 'PUT':
                put_replace(user, serializer.validated_data, request.user)

        return update_response(before, UserSerializer(user).data)

    def put(self, request, pk):
        return self.patch(request, pk)


class UserSetPasswordView(APIView):
    """
    POST /api/users/<id>/set-password/ {"new_password": "..."}
    Super Admin / Admin only (not include HR) — force-resets another
    user's password without needing the old one. Use when a user is locked
    out and cannot use the OTP forgot-password flow (e.g. no email access).
    To change YOUR OWN password, use POST /api/auth/change-password/ instead
    (that one checks your current password).
    
    """
    permission_classes = [PasswordResetPermission]

    def post(self, request, pk):
        user = fetch_visible(User, visible_users(request.user), pk, 'User')
        if not user:
            raise APIError('User not found.', status_code=404)
        check_not_self(request, user, 'reset the password of')
        check_can_manage_user(request, user, 'reset the password of')

        serializer = AdminSetPasswordSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        user.set_password(serializer.validated_data['new_password'])
        user.save()

        log_activity(request.user, 'reset password',
                     f'Reset the password for {user.email} ({role_of(user) or "no role"}).')
        return Response({'message': f'Password for {user.email} has been reset.'})

 
# ==========================================
# AUTH VIEWS (APIView)
# ==========================================

def get_active_user(email):
    return User.objects.filter(email=email, status='Active').first()


class LoginView(APIView):
    permission_classes = [AllowAny]

    def post(self, request):
        login_serializer = LoginSerializer(data=request.data)
        login_serializer.is_valid(raise_exception=True)
        email = login_serializer.validated_data['email'].lower().strip()
        password = login_serializer.validated_data['password']
        check_login_lock(email)

        user = get_active_user(email)
        if not user or not user.check_password(password):
            record_login_failure(email)
            raise AuthenticationFailed('Invalid email or password.')

        cache.delete(f'login_fail:{email}')
        refresh = RefreshToken.for_user(user)
        user.last_login = timezone.now()
        user.save(update_fields=['last_login'])
        return Response({
            'message': 'You have successfully logged in.',
            'access': str(refresh.access_token),
            'refresh': str(refresh),
            'user': {
                'id': user.id,
                'first_name': user.first_name,
                'last_name': user.last_name,
                'email': user.email,
                'role': role_of(user),
            },
        })
        

SELF_EDITABLE_FIELDS = {
    'first_name', 'last_name', 'date_of_birth', 'gender', 'nationality', 'image', 'blood_group',
    'emergency_contact_name', 'emergency_contact_number', 'emergency_contact_relationship',
    'communications', 'addresses',
}


class MeView(APIView):
    """
    GET   /api/auth/me/ -> apni details
    PATCH /api/auth/me/ -> apni profile (sirf safe fields)
    """
    permission_classes = [IsAuthenticated]

    def get(self, request):
        return Response(UserSerializer(request.user).data)

    @transaction.atomic
    def patch(self, request):
        data = copy_data(request.data)
        blocked = sorted(set(data.keys()) - SELF_EDITABLE_FIELDS)
        if blocked:
            names = ', '.join(f.replace('_', ' ') for f in blocked)
            raise APIError(f'You do not have permission to update: {names}.', status_code=403)
         
        if not data:
            raise APIError('Nothing to update.')
        before = dict(UserSerializer(request.user).data)
        if request.method == 'PUT':
            fill_for_put(data)
        serializer = UserSerializer(request.user, data=data, partial=True)
        serializer.is_valid(raise_exception=True)
        if role_of(request.user) != 'Super Admin':
            rows = serializer.validated_data.get('communications', [])
            dropped = dropped_rows(request.user, rows, request.method == 'PUT')
            # primary banana / primary ka email badalna / primary hatana = sirf Super Admin
            if any(row_touches_primary(request.user, r) for r in rows) or any(c.is_primary for c in dropped):
                raise APIError('Only a Super Admin can change the primary email.', status_code=403)
        user = serializer.save(modified_by=request.user)
        if request.method == 'PUT':
            put_replace(user, serializer.validated_data, request.user)
        return update_response(before, UserSerializer(user).data)

    def put(self, request):
        return self.patch(request)

class HealthView(APIView):
    """GET /api/health/ -> Server is running (used by Render / monitoring)."""
    permission_classes = [AllowAny]
    authentication_classes = []

    def get(self, request):
        return Response({'status': 'ok'})

# users/views.py

class SendOTPView(APIView):
    permission_classes = [AllowAny]

    def post(self, request):
        send_otp_serializer = SendOTPSerializer(data=request.data)
        # If the limit is exceeded, a ValidationError will be raised here
        send_otp_serializer.is_valid(raise_exception=True)
        
        user = get_active_user(send_otp_serializer.validated_data['email'])
        if user:
            # Increment the attempt count when the operation is successful.
            send_otp_serializer.record_attempt()
            create_and_send_otp(user, 'verify')
            
        return Response({'message': 'If the email exists, an OTP has been sent'})



class VerifyOTPView(APIView):
    permission_classes = [AllowAny]

    def post(self, request):
        verify_otp_serializer = VerifyOTPSerializer(data=request.data)
        verify_otp_serializer.is_valid(raise_exception=True)
        user = get_active_user(verify_otp_serializer.validated_data['email'])
        if not user or not verify_otp(user, verify_otp_serializer.validated_data['otp'], 'verify'):
            raise APIError('Invalid or expired OTP.',
               hint='An OTP is valid for 5 minutes and works only once. Request a new one and try again.')
        return Response({'message': 'OTP verified'})


class ForgotPasswordView(APIView):
    permission_classes = [AllowAny]

    def post(self, request):
        forgot_password_serializer = ForgotPasswordSerializer(data=request.data)
        forgot_password_serializer.is_valid(raise_exception=True)
        user = get_active_user(forgot_password_serializer.validated_data['email'])
        if user:
            forgot_password_serializer.record_attempt()  # <-- Attempt count is recorded.
            create_and_send_otp(user, 'reset')
        return Response({'message': 'If the email exists, a reset OTP has been sent'})


class ResetPasswordView(APIView):
    permission_classes = [AllowAny]

    def post(self, request):
        reset_password_serializer = ResetPasswordSerializer(data=request.data)
        reset_password_serializer.is_valid(raise_exception=True)
        user = get_active_user(reset_password_serializer.validated_data['email'])
        if not user or not verify_otp(user, reset_password_serializer.validated_data['otp'], 'reset'):
             raise APIError('Invalid or expired OTP.',
                           hint='An OTP is valid for 5 minutes and works only once. Request a new one and try again.')
        if user.check_password(reset_password_serializer.validated_data['new_password']):
            raise APIError('This is your previous password. Please choose a new password.', status_code=400)
        user.set_password(reset_password_serializer.validated_data['new_password'])
        user.save()
        return Response({'message': 'Password reset successful'})

class ChangePasswordView(APIView):
    """POST /api/auth/change-password/ {"old_password": "...", "new_password": "..."} — logged-in user only."""
    permission_classes = [IsAuthenticated]

    def post(self, request):
        serializer = ChangePasswordSerializer(data=request.data, context={'request': request})
        serializer.is_valid(raise_exception=True)
        request.user.set_password(serializer.validated_data['new_password'])
        request.user.save()
        return Response({'message': 'Password changed successfully.'})

# ==========================================
# PROFILE VIEWS (APIView)
# ==========================================

class ProfileListCreateView(APIView):
    """
    GET  /api/profiles/  -> List all profiles
    POST /api/profiles/  -> Create new profile
    """
    permission_classes = [ProfileLookupAccess]

    def get(self, request):
        profiles = visible_profiles(request.user).order_by('name')
        serializer = ProfileSerializer(profiles, many=True)
        return Response(serializer.data)

    def post(self, request):
        serializer = ProfileSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        profile = serializer.save(created_by=request.user,
                                  is_default=role_of(request.user) == 'Super Admin')
        return Response(ProfileSerializer(profile).data, status=status.HTTP_201_CREATED)


class ProfileDetailView(APIView):
    """
    GET    /api/profiles/<id>/ -> Single profile
    PATCH  /api/profiles/<id>/ -> Partial update
    PUT    /api/profiles/<id>/ -> Full update
    DELETE /api/profiles/<id>/ -> Hard delete
    """
    permission_classes = [ProfileLookupAccess]

    def get_object(self, pk):
        if pk < 1:
            raise APIError(f'Profile id {pk} is not valid. IDs start from 1.',
                           status_code=404, hint='Use GET /api/profiles/ to see valid ids.')
        obj = visible_profiles(self.request.user).filter(pk=pk).first()
        if obj is None:
            raise APIError(f'Profile with id {pk} is not available. It was never created, or it was permanently deleted.',
                           status_code=404, hint='Use GET /api/profiles/ to see valid ids.')
        return obj

    def get(self, request, pk):
        profile = self.get_object(pk)
        return Response(ProfileSerializer(profile).data)

    @transaction.atomic
    def patch(self, request, pk):
        profile = self.get_object(pk)
        reason = profile_block_reason(request.user, profile)    
        if reason:
            raise APIError(reason, status_code=403)
        before = dict(ProfileSerializer(profile).data)
        serializer = ProfileSerializer(profile, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        serializer.save(modified_by=request.user)
        return update_response(before, serializer.data)

    def put(self, request, pk):
        check_put(request, ['name'])
        return self.patch(request, pk)

    def delete(self, request, pk):
        profile = self.get_object(pk)
        # Har profile par rule check karo, sirf default par nahi
        reason = profile_block_reason(request.user, profile)
        if reason:
            raise APIError(reason, status_code=403)
        used = profile_in_use_message(profile)
        if used:
            raise APIError(used, status_code=409,
                           hint='Move those users to another profile first, then delete this profile.')
        profile.delete()
        return Response({'message': 'Profile deleted.'}, status=status.HTTP_200_OK)
# ==========================================
# CLIENT VIEWS (APIView)
# ==========================================

class ClientListCreateView(APIView):
    """
    GET  /api/clients/              -> Active clients list (Paginated)
    GET  /api/clients/?is_active=false -> Inactive clients list
    GET  /api/clients/?all=true     -> All clients list
    POST /api/clients/              -> Create new client
    """
    permission_classes = [ClientWritePermission]

    def get(self, request):
        if request.query_params.get('all') == 'true':
            clients = Client.objects.all().order_by('-id')
        elif request.query_params.get('is_active') == 'false':
            clients = Client.objects.filter(is_active=False).order_by('-id')
        else:
            clients = Client.objects.filter(is_active=True).order_by('-id')

        clients = apply_search(clients, request.query_params.get('search'),
                               ['first_name', 'last_name', 'email_id', 'contact_no', 'countries'])
        country = request.query_params.get('country')
        if country:
            clients = clients.filter(countries__iexact=country)

        paginator = PageNumberPagination()
        paginator.page_size = 10
        page = paginator.paginate_queryset(clients, request)
        serializer = ClientSerializer(page, many=True)
        return paginator.get_paginated_response(serializer.data)

    def post(self, request):
        serializer = ClientSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        client = serializer.save(created_by=request.user)   # it would be saved logged in user
        return Response(ClientSerializer(client).data, status=status.HTTP_201_CREATED)


class ClientDetailView(APIView):
    """
    GET    /api/clients/<id>/ -> Retrieve single client
    PATCH  /api/clients/<id>/ -> Partial update client
    PUT    /api/clients/<id>/ -> Full update client
    DELETE /api/clients/<id>/ -> Soft delete client (is_active = False)
    DELETE /api/clients/<id>/?hard=true -> Permanent delete
    """
    permission_classes = [ClientWritePermission]

    def get_object(self, pk):
        return fetch_active(Client, pk, 'Client', f'POST /api/clients/{pk}/restore/')

    def get(self, request, pk):
        client = self.get_object(pk)
        if not client:
            return Response({'error': 'Client not found'}, status=status.HTTP_404_NOT_FOUND)
        return Response(ClientSerializer(client).data)

    def patch(self, request, pk):
        if wants_deactivate(request) or str(request.data.get('status', '')).lower() == 'inactive':
            raise APIError('Client delete is not available yet.')
        client = self.get_object(pk)
        if not client:
            return Response({'error': 'Client not found'}, status=status.HTTP_404_NOT_FOUND)
        serializer = ClientSerializer(client, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        serializer.save(modified_by=request.user)            # Which user updated and saved it ?
        return Response(serializer.data)

    def put(self, request, pk):
        return self.patch(request, pk)

 
# ==========================================
# PROJECT VIEWS (APIView)
# ==========================================

class ProjectListCreateView(APIView):
    """
    GET  /api/projects/             -> Active projects list (Paginated)
    GET  /api/projects/?is_active=false -> Soft-deleted projects list
    GET  /api/projects/?all=true    -> All projects
    POST /api/projects/             -> Create new project (Authenticated)
    """
    permission_classes = [ProjectWritePermission]
    @extend_schema(responses=ProjectSerializer(many=True))
    def get(self, request):
        need_view(request, 'users.view_project', 'projects')
        projects = apply_active_filter(
            request, visible_projects(request.user).prefetch_related(
                'attachments', 'team_leader_assignments__team_leader__profiles').order_by('-id'))
        projects = apply_search(projects, request.query_params.get('search'),
                                ['title', 'type__name', 'description', 'client__first_name', 'client__last_name',
                                 'assigned_manager__first_name', 'assigned_manager__last_name'])
        status_value = query_lookup(request, 'status', 'project_status')
        if status_value:
            projects = projects.filter(status__name__iexact=status_value)
        type_value = query_lookup(request, 'type', 'project_type')
        if type_value:
            projects = projects.filter(type__name__iexact=type_value)

        client_id = query_int(request, 'client')
        if client_id:
            projects = projects.filter(client_id=client_id)
        manager_id = query_int(request, 'manager')
        if manager_id:
            projects = projects.filter(assigned_manager_id=manager_id)

        has_tasks = query_bool(request, 'has_tasks')
        if has_tasks == 'true':
            projects = projects.filter(tasks__is_active=True).distinct()
        elif has_tasks == 'false':
            projects = projects.exclude(tasks__is_active=True)

        task_user = query_int(request, 'task_assigned_to')
        if task_user:
            projects = projects.filter(
                tasks__developer_assignments__developer_id=task_user,
                tasks__developer_assignments__is_active=True,
                tasks__is_active=True).distinct()
        
        paginator = PageNumberPagination()
        paginator.page_size = 10
        page = paginator.paginate_queryset(projects, request)
        serializer = ProjectSerializer(page, many=True, context={'request': request})
        return paginator.get_paginated_response(serializer.data)
    
    @extend_schema(request=ProjectSerializer, responses=ProjectSerializer)
    def post(self, request):
        serializer = ProjectSerializer(data=request.data, context={'request': request})
        serializer.is_valid(raise_exception=True)
        project = serializer.save(created_by=request.user)
        log_activity(request.user, 'created', f'Created project "{project.title}"', project=project)
        send_project_created_emails(project)
        return Response(
            ProjectSerializer(project, context={'request': request, 'include_attachments': True}).data,
            status=status.HTTP_201_CREATED
        )

class ProjectDetailView(APIView):
    """
    GET    /api/projects/<id>/ -> Retrieve single project
    PATCH  /api/projects/<id>/ -> Update, delete or restore project
    PUT    /api/projects/<id>/ -> Same as PATCH
    DELETE /api/projects/<id>/ -> Soft delete
    DELETE /api/projects/<id>/?hard=true -> Permanent delete
    """
    permission_classes = [ProjectWritePermission]

    def get_object(self, pk, allow_inactive=False):
        if not visible_projects(self.request.user).filter(pk=pk).exists():
            raise APIError('Project not found.', status_code=404)
        if allow_inactive:
            return Project.objects.get(pk=pk)
        return fetch_active(Project, pk, 'Project')

    def get(self, request, pk):
        need_view(request, 'users.view_project', 'projects')
        project = self.get_object(pk)
        return Response(ProjectSerializer(
            project, context={'request': request, 'include_attachments': True}).data)

    def _soft_delete(self, request, project):
        project.is_active = False
        project.deleted_by = request.user
        project.deleted_at = timezone.now()
        project.save()
        log_activity(request.user, 'deleted', f'Deleted project "{project.title}"', project=project)
        return Response({'message': f'Project "{project.title}" has been successfully deleted.'})

    @extend_schema(request=ProjectSerializer, responses=ProjectSerializer)
    @transaction.atomic
    def patch(self, request, pk):
        project = self.get_object(pk, allow_inactive=True)
        power = project_power(request.user, project)
        if power is None:
            raise APIError('Project not found.', status_code=404)
        if power == 'view':
            raise APIError('You have view-only access to this project.', status_code=403)
        old_manager_id = project.assigned_manager_id       # manager badle to notice dikhane ke liye
        old_data = dict(ProjectSerializer(project, context={'request': request, 'include_attachments': True}).data)
        is_active = _parse_bool(request.data.get('is_active')) if 'is_active' in request.data else None
        if is_active is not None and not can(request.user, 'projects.delete'):
            raise APIError('You do not have permission to delete or restore projects.', status_code=403)

        if not project.is_active and is_active is not True:
            if is_active is False:
                raise APIError('Project is already deleted.')
            raise APIError('Project not found.', status_code=404)

        data = copy_data(request.data)
        data.pop('is_active', None)

        if power == 'limited':
            if is_active is not None:
                raise APIError('You do not have permission to delete or restore this project.',
                               status_code=403)
            blocked = sorted(set(data.keys()) - PROJECT_LIMITED_FIELDS)
            if blocked:
                names = ', '.join(f.replace('_', ' ') for f in blocked)
                raise APIError(f'You do not have permission to update: {names}.', status_code=403)
            remove_ids = data.getlist('remove_attachment_ids') if hasattr(data, 'getlist') \
                else data.get('remove_attachment_ids')
            if remove_ids:
                if not isinstance(remove_ids, list):
                    remove_ids = [remove_ids]
                remove_ids = [i for i in remove_ids if str(i).isdecimal()]
                if project.attachments.filter(id__in=remove_ids).exclude(uploaded_by=request.user).exists():
                    raise APIError('You can only remove attachments that you uploaded.', status_code=403)
        if 'assigned_manager' in data and project.assigned_manager_id and \
                data.get('assigned_manager') in (None, '', 'null'):
            raise APIError('A project manager cannot be removed, only replaced.')

        if is_active is not None:
            if is_active is False:
                if data:
                    raise APIError('Please delete the project without making any other changes.')
                return self._soft_delete(request, project)
            if project.is_active:
                raise APIError('Project is already active.')
            project.is_active = True
            project.deleted_at = None
            project.deleted_by = None
            project.restored_at = timezone.now()
            project.restored_by = request.user
            project.save()
            log_activity(request.user, 'restored', f'Restored project "{project.title}"', project=project)

        if data:
            before = project_snapshot(project)
            serializer = ProjectSerializer(project, data=data, partial=True, context={'request': request})
            serializer.is_valid(raise_exception=True)
            project = serializer.save(modified_by=request.user)
            changes = describe_changes(before, project_snapshot(project))
            if changes:
                log_activity(request.user, 'updated',
                             f'Updated project "{project.title}": ' + '; '.join(changes), project=project)

        after = ProjectSerializer(project, context={'request': request, 'include_attachments': True}).data
        response = update_response(old_data, after)
        new_manager = project.assigned_manager
        if new_manager and project.assigned_manager_id != old_manager_id and isinstance(response.data, dict):
            hidden = ProjectTask.objects.filter(project=project, is_active=True,
                                                owner_manager__isnull=False).exclude(owner_manager=new_manager).count()
            if hidden:
                response.data['notice'] = (f'{hidden} task(s) belong to the previous Manager and are hidden from the new '
                                           f'Manager. Give access: POST /api/projects/{project.id}/access/')
        return response
    def put(self, request, pk):
        check_put(request, ['title', 'type', 'status', 'client', 'assigned_manager',
                            'date_of_completion', 'description'])
        return self.patch(request, pk)

 

# ==========================================
# Ab roles hardcode nahi: permission = rbac.can(), dayra = access.project_level()
# ==========================================

PROJECT_LIMITED_FIELDS = {'status', 'description', 'uploaded_files', 'remove_attachment_ids'}


def project_power(user, project):
    """'full' = saare fields, 'limited' = status/description/files, 'view' = sirf dekhna, None = access nahi.
    Power = dayra (project_level) aur user ki apni permission me se jo kam ho."""
    level = project_level(user, project)
    if level is None:
        return None
    if level == 'full' and can(user, 'projects.update_all'):
        return 'full'
    if level in ('edit', 'full') and can(user, 'projects.update_basic'):
        return 'limited'
    return 'view'


def can_modify_task(user, task):
    """Task / sub-task ke saare fields badalne ka haq."""
    role = role_of(user)
    if role == 'Super Admin':
        return True
    if not can(user, 'tasks.update'):
        return False
    if shared_level(user, task.project) in ('edit', 'full'):
        return True     # Super Admin ne access diya hai
    if role == QA_ROLE:
        return project_level(user, task.project) in ('edit', 'full')     # dusre QA ke project par nahi
    if role == 'Admin':
        return project_level(user, task.project) in ('edit', 'full')
    if role == 'Manager':
        return task.project.assigned_manager_id == user.id and task.owner_manager_id == user.id
    if role == 'Team Leader':
        return task.team_leader_id == user.id
    # baaki (jaise Developer ko extra 'tasks.update' mili ho): sirf apne assigned task par
    return task.developer_assignments.filter(developer_id=user.id, is_active=True).exists()

def _parse_bool(value, field='is_active'):
    if isinstance(value, bool):
        return value
    if isinstance(value, str) and value.lower() in ('true', 'false'):
        return value.lower() == 'true'
    raise APIError(f'{field} must be true or false.', status_code=400)

def can_comment(user):
    return can(user, 'comments.create')


class ProjectTaskListCreateView(APIView):
    """
    GET  /api/projects/<project_id>/tasks/  -> Tasks of a project (?search=, ?status=, ?assigned_to=, ?is_active=false, ?all=true)
    POST /api/projects/<project_id>/tasks/  -> Create task (Manager / Team Leader only)
    """
    permission_classes = [IsAuthenticated]

    def get_project(self, project_id):
        return fetch_visible(Project, visible_projects(self.request.user), project_id, 'Project',
                             f'POST /api/projects/{project_id}/restore/')

    def get(self, request, project_id):
        need_view(request, 'users.view_projecttask', 'tasks')
        project = self.get_project(project_id)
        if not project:
            return Response({'error': 'Project not found'}, status=status.HTTP_404_NOT_FOUND)

        tasks = apply_active_filter(
            request,
            visible_tasks(request.user).filter(project=project).select_related('project')
            .prefetch_related('developer_assignments__developer__profiles').order_by('-id'))

        tasks = apply_search(tasks, request.query_params.get('search'),
             ['title', 'description', 'developer_assignments__developer__first_name',
                              'developer_assignments__developer__last_name']).distinct()
        status_value = query_lookup(request, 'status', 'task_status')
        if status_value:
            tasks = tasks.filter(status__name__iexact=status_value)
        priority = query_choice(request, 'priority', TASK_PRIORITIES)
        if priority:
            tasks = tasks.filter(priority__iexact=priority)
        team_leader_id = query_int(request, 'team_leader')
        if team_leader_id:
            tasks = tasks.filter(team_leader_id=team_leader_id)
        assigned = query_int(request, 'assigned_to')
        if assigned:
            tasks = tasks.filter(developer_assignments__developer_id=assigned,
                          developer_assignments__is_active=True)

        paginator = PageNumberPagination()
        paginator.page_size = 10
        page = paginator.paginate_queryset(tasks, request)
        serializer = ProjectTaskSerializer(page, many=True, context={'request': request})
        return paginator.get_paginated_response(serializer.data)

    def post(self, request, project_id):
        if not can(request.user, 'tasks.create'):
            raise APIError("You do not have permission to create a project task.", status_code=403)
        project = self.get_project(project_id)
        if not project:
            return Response({'error': 'Project not found'}, status=status.HTTP_404_NOT_FOUND)
        if not can_write_project(request.user, project):
            raise APIError('You have view-only access to this project.', status_code=403)

        serializer = ProjectTaskSerializer(data=request.data, context={'request': request, 'project': project})
        serializer.is_valid(raise_exception=True)
        extra = {}
        if role_of(request.user) == 'Team Leader':
            extra['team_leader'] = request.user
        if role_of(request.user) in ('Manager', 'Team Leader'):
            extra['owner_manager'] = project.assigned_manager
        task = serializer.save(project=project, created_by=request.user, **extra)
        assignees = [a.developer for a in task.developer_assignments.filter(is_active=True).select_related('developer')]
        who = f" for {', '.join(_person(u)['name'] for u in assignees)}" if assignees else ''
        log_activity(request.user, 'created', f'Created task "{task.title}"{who}', project=project, task=task)
        return Response(
            ProjectTaskSerializer(task, context={'request': request, 'include_comments': True}).data,
            status=status.HTTP_201_CREATED
        )


class TaskListView(APIView):
    """
    GET /api/tasks/ -> Tasks of all projects
        ?assigned_to=<id> or ?assigned_to=me, ?status=, ?priority=, ?project=<id>, ?search=, ?is_active=false, ?all=true
    Each role sees only the tasks allowed by users/access.py.
    """
    permission_classes = [IsAuthenticated]

    def get(self, request):
        need_view(request, 'users.view_projecttask', 'tasks')
        tasks = apply_active_filter(
            request, visible_tasks(request.user).select_related('project')
                        .prefetch_related('developer_assignments__developer__profiles').order_by('-id'))

        if role_of(request.user) in ('Super Admin', 'Admin', QA_ROLE, 'Manager', 'Team Leader'):
            assigned = request.query_params.get('assigned_to')
            if assigned == 'me':
                assigned = str(request.user.id)
            if assigned and assigned.isdecimal():
                tasks = tasks.filter(developer_assignments__developer_id=assigned,
                          developer_assignments__is_active=True)

        tasks = apply_search(tasks, request.query_params.get('search'),
                             ['title', 'description', 'project__title'])
         
        status_value = query_lookup(request, 'status', 'task_status')
        if status_value:
            tasks = tasks.filter(status__name__iexact=status_value)
        priority = query_choice(request, 'priority', TASK_PRIORITIES)
        if priority:
            tasks = tasks.filter(priority__iexact=priority)
        project_id = query_int(request, 'project')
        if project_id:
            tasks = tasks.filter(project_id=project_id)
            
         # New: Filter by Manager (when a TL works on projects belonging to multiple Managers).
        manager_id = query_int(request, 'manager')
        if manager_id:
            tasks = tasks.filter(project__assigned_manager_id=manager_id)

        # New: Filter by the Team Leader who created the task.
        team_leader_id = query_int(request, 'team_leader')
        if team_leader_id:
            tasks = tasks.filter(team_leader_id=team_leader_id)
        paginator = PageNumberPagination()
        paginator.page_size = 10
        page = paginator.paginate_queryset(tasks, request)
        return paginator.get_paginated_response(
            ProjectTaskSerializer(page, many=True, context={'request': request}).data)


class ProjectTaskDetailView(APIView):
    """
    GET    /api/tasks/<id>/                        -> Task with its comments
    GET    /api/projects/<project_id>/tasks/<id>/   -> same Task, uske Project ke context ke saath
    PATCH  /api/tasks/<id>/ -> Update (Manager/Team Leader: all fields, assigned user: status only)
    DELETE /api/tasks/<id>/ -> Soft delete (Manager / Team Leader only)
    """
    permission_classes = [IsAuthenticated]

    def get_object(self, pk, project_id=None, allow_inactive=False):
        if not visible_tasks(self.request.user).filter(pk=pk).exists():
            raise APIError('Task not found.', status_code=404)
        if allow_inactive:
            task = ProjectTask.objects.filter(pk=pk).first()
        else:
            task = fetch_active(ProjectTask, pk, 'Task', f'PUT /api/tasks/{pk}/activate/')
        # naya: agar URL mein project_id diya hai, check karo ye Task usi Project ka hai ya nahi
        if task and project_id and task.project_id != project_id:
            raise APIError(f'Task {pk} does not belong to Project {project_id}.', status_code=404,
                           hint=f'This Task actually belongs to Project {task.project_id}. Check the URL.')
        return task

    def get(self, request, pk, project_id=None):
        need_view(request, 'users.view_projecttask', 'tasks')
        task = self.get_object(pk, project_id)
        if not task:
            raise APIError('Task not found.', status_code=404)
        return Response(ProjectTaskSerializer(task, context={'request': request, 'include_comments': True}).data)

    @transaction.atomic
    def patch(self, request, pk, project_id=None):
        task = self.get_object(pk, project_id, allow_inactive=True)
        is_assignee = task.developer_assignments.filter(developer_id=request.user.id, is_active=True).exists()
        is_manager = can_modify_task(request.user, task)
        if not (is_assignee or is_manager):
            raise APIError('You are not allowed to update this task.', status_code=403)
        old_data = dict(ProjectTaskSerializer(task, context={'request': request, 'include_comments': True}).data)
        is_active = _parse_bool(request.data.get('is_active')) if 'is_active' in request.data else None
        data = request.data.copy()
        data = copy_data(request.data)

        if not task.project.is_active:
            raise APIError('Project not found. It may have been deleted.', status_code=404)
        if not task.is_active and is_active is not True:
            if is_active is False:
                raise APIError('Task is already deleted.')
            raise APIError('Task not found.', status_code=404)
        if not is_manager and (is_active is not None or set(data.keys()) - {'status'}):
            raise APIError('You can only update the status of your task.', status_code=403)

        if is_active is False:
            if data:
                raise APIError('Please delete the task without making any other changes.')
            task.is_active = False
            task.deleted_at = timezone.now()
            task.deleted_by = request.user
            task.save()
            log_activity(request.user, 'deleted', f'Deleted task "{task.title}"', project=task.project, task=task)
            return Response({'message': 'Task has been successfully deleted.'})

        if is_active is True:
            if task.is_active:
                raise APIError('Task is already active.')
            if ProjectTask.objects.filter(project=task.project, title__iexact=task.title, is_active=True).exists():
                raise APIError('A task with this title already exists in this project.')
            task.is_active = True
            task.deleted_at = None
            task.deleted_by = None
            task.modified_by = request.user
            task.save()
            log_activity(request.user, 'restored', f'Restored task "{task.title}"', project=task.project, task=task)

        if data:
            before = task_snapshot(task)
            serializer = ProjectTaskSerializer(task, data=data, partial=True, context={'request': request})
            serializer.is_valid(raise_exception=True)
            task = serializer.save(modified_by=request.user)
            changes = describe_changes(before, task_snapshot(task))
            if changes:
                log_activity(request.user, 'updated', f'Updated task "{task.title}": ' + '; '.join(changes),
                             project=task.project, task=task)

        after = ProjectTaskSerializer(task, context={'request': request, 'include_comments': True}).data
        return update_response(old_data, after)

    def put(self, request, pk, project_id=None):
        check_put(request, ['title', 'description', 'status', 'priority', 'start_date',
                            'deadline_date', 'estimated_hours'])
        return self.patch(request, pk, project_id)
     
# ==========================================
# TASK COMMENT VIEWS
# ==========================================

class TaskCommentListCreateView(APIView):
    """
    GET  /api/tasks/<task_id>/comments/ -> Comments of a task
    POST /api/tasks/<task_id>/comments/ -> Add comment ((Manager / Team Leader / Developer))
    """
    permission_classes = [IsAuthenticated, IsNotClient]

    def get_task(self, task_id):
        return fetch_visible(ProjectTask, visible_tasks(self.request.user), task_id, 'Task',
                             f'PUT /api/tasks/{task_id}/activate/')

    def get(self, request, task_id):
        need_view(request, 'users.view_taskcomment', 'comments')
        task = self.get_task(task_id)
        if not task:
            return Response({'error': 'Task not found'}, status=status.HTTP_404_NOT_FOUND)
        comments = task.comments.filter(is_active=True).select_related('user').order_by('-created_at')
        paginator = PageNumberPagination()
        paginator.page_size = 10
        page = paginator.paginate_queryset(comments, request)
        return paginator.get_paginated_response(TaskCommentSerializer(page, many=True).data)

    def post(self, request, task_id):
        task = self.get_task(task_id)
        if not task:
            return Response({'error': 'Task not found'}, status=status.HTTP_404_NOT_FOUND)
        # 'Only Manager, Team Leader and Developer can comment.
        if not can_comment(request.user):
            raise APIError('You are not allowed to comment on this task.', status_code=403)
        if not can_write_project(request.user, task.project):
            raise APIError('You have view-only access to this project.', status_code=403)
        serializer = TaskCommentSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        comment = serializer.save(task=task, user=request.user, created_by=request.user)
        log_activity(request.user, 'commented', f'Commented on task "{task.title}"', project=task.project, task=task)
        return Response(TaskCommentSerializer(comment).data, status=status.HTTP_201_CREATED)


class TaskCommentDetailView(APIView):
    """
    GET    /api/comments/<id>/ -> Single comment
    PATCH  /api/comments/<id>/ -> Edit (only the author)
    DELETE /api/comments/<id>/ -> Permanent delete (author, or anyone with comments.moderate)
    """
    permission_classes = [IsAuthenticated, IsNotClient]

    def get_object(self, pk):
        comments = TaskComment.objects.filter(task__in=visible_tasks(self.request.user), task__is_active=True)
        return fetch_visible(TaskComment, comments, pk, 'Comment')

    def get(self, request, pk):
        need_view(request, 'users.view_taskcomment', 'comments')
        comment = self.get_object(pk)
        if not comment:
            return Response({'error': 'Comment not found'}, status=status.HTTP_404_NOT_FOUND)
        return Response(TaskCommentSerializer(comment).data)

    @transaction.atomic
    def patch(self, request, pk):
        comment = self.get_object(pk)
        if not comment:
            return Response({'error': 'Comment not found'}, status=status.HTTP_404_NOT_FOUND)
        if comment.user_id != request.user.id:
            raise APIError('Only the author can edit this comment.', status_code=403)
        before = dict(TaskCommentSerializer(comment).data)
        serializer = TaskCommentSerializer(comment, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        serializer.save(modified_by=request.user)
        return update_response(before, serializer.data)

    def put(self, request, pk):
        check_put(request, ['comment'])
        return self.patch(request, pk)

    def delete(self, request, pk):
        comment = self.get_object(pk)
        if comment.user_id != request.user.id and not can(request.user, 'comments.moderate'):
            raise APIError('You are not allowed to delete this comment.', status_code=403)
        task = comment.task
        comment.delete()
        log_activity(request.user, 'deleted', f'Deleted a comment on task "{task.title}"',
                     project=task.project, task=task)
        return Response({'message': 'Comment deleted permanently.'})


# ==========================================
# LOOKUP VIEWS (project type, project status, task status)
# ==========================================

class LookupListCreateView(APIView):
    """
    GET  /api/lookups/                          -> all values (any logged-in user)
    GET  /api/lookups/?category=project_status  -> values of one category
    POST /api/lookups/                          -> add a value (Super Admin / Admin)
    """
    permission_classes = [ProfileLookupAccess]   # same roles as profiles

    def get(self, request):
        categories = [c for c, _ in LookupValue.CATEGORY_CHOICES]
        category = query_choice(request, 'category', categories)
        values = visible_lookups(request.user)
        if category:
            values = values.filter(category=category.lower())
        return Response(LookupValueSerializer(values, many=True).data)

    def post(self, request):
        serializer = LookupValueSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        value = serializer.save(created_by=request.user)
        return Response(LookupValueSerializer(value).data, status=status.HTTP_201_CREATED)


class LookupDetailView(APIView):
    """
    GET    /api/lookups/<id>/ -> single value
    PATCH  /api/lookups/<id>/ -> rename (not allowed for default values)
    DELETE /api/lookups/<id>/ -> delete (not allowed for default values or values in use)
    """
    permission_classes = [ProfileLookupAccess]

    def get_object(self, pk):
        obj = visible_lookups(self.request.user).filter(pk=pk).first()
        if obj is None:
            raise APIError(f'Value with id {pk} is not available.',
                           status_code=404, hint='Use GET /api/lookups/ to see valid ids.')
        return obj

    def get(self, request, pk):
        return Response(LookupValueSerializer(self.get_object(pk)).data)

    @transaction.atomic
    def patch(self, request, pk):
        value = self.get_object(pk)
        if value.is_default:
            raise APIError('Default value cannot be updated.', status_code=403,
                           hint='Only values you added yourself can be renamed or deleted.')
        before = dict(LookupValueSerializer(value).data)
        serializer = LookupValueSerializer(value, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        serializer.save(modified_by=request.user)
        return update_response(before, serializer.data)

    def put(self, request, pk):
        check_put(request, ['category', 'name'])
        return self.patch(request, pk)

    def delete(self, request, pk):
        value = self.get_object(pk)
        if value.is_default:
            raise APIError('Default value cannot be deleted.', status_code=403,
                           hint='Only values you added yourself can be renamed or deleted.')
        try:
            value.delete()
        except ProtectedError:
            raise APIError(f"'{value.name}' is in use by projects or tasks, so it cannot be deleted.",
                           hint='Change those records to another value first, then delete this one.')
        return Response({'message': 'Value deleted'}, status=status.HTTP_200_OK)


# ==========================================
# TEAM LEADERS, TEAM VIEWS AND "MY WORK"
# ==========================================
def _person(user):
    return {'id': user.id, 'name': f'{user.first_name} {user.last_name}'.strip() or user.email}

def _person_with_role(user):
    return {**_person(user), 'role': role_of(user)}


def _project_head(project):
    return {'id': project.id, 'title': project.title,
            'status': project.status.name if project.status else None,
            'created_by': _person_with_role(project.created_by) if project.created_by else None,
            'manager': _person(project.assigned_manager) if project.assigned_manager else None}


def _is_done(task):
    return 1 if (task.status and task.status.name == 'Completed') else 0


def _summary(tasks):
    done = sum(_is_done(t) for t in tasks)
    return {'tasks': len(tasks), 'completed': done,
            'progress_percent': round(sum(task_progress(t) for t in tasks) / len(tasks)) if tasks else 0}


def _team_tasks(queryset):
    return queryset.select_related('created_by', 'status').prefetch_related(
        'developer_assignments__developer__profiles',
        Prefetch('comments',
                 queryset=TaskComment.objects.filter(is_active=True).select_related('user').order_by('-created_at'),
                 to_attr='active_comments'))


def _task_row(task):
    last = task.active_comments[0] if task.active_comments else None
    return {
        'id': task.id, 'title': task.title,
        'status': task.status.name if task.status else None,
        'priority': task.priority, 'deadline_date': task.deadline_date,
        'comments_count': len(task.active_comments),
        'last_comment': ({'by': _person(last.user) if last.user else None, 'at': last.created_at}
                         if last else None),
    }


def _dev_entry(user, detailed):
    entry = {**_person(user), 'tasks': 0, 'by_status': {}}
    if detailed:
        entry['task_list'] = []
    return entry


def _add_task(entry, task):
    name = task.status.name if task.status else 'No status'
    entry['tasks'] += 1
    entry['by_status'][name] = entry['by_status'].get(name, 0) + 1
    if 'task_list' in entry:
        entry['task_list'].append(_task_row(task))


def build_team(project, tasks, detailed=True):
    """Team Leaders of a project, the Developers under each, and their tasks."""
    leaders = {a.team_leader_id: {**_person(a.team_leader), 'tasks': 0, 'completed': 0, 'developers': {}}
               for a in project.team_leader_assignments.filter(is_active=True).select_related('team_leader')}
    direct, counted, developer_ids = {}, [], set()
    for t in tasks:
        devs = [a.developer for a in t.developer_assignments.filter(is_active=True) if role_of(a.developer) == 'Developer']
        if not devs:
            continue
        owner = leaders.get(t.team_leader_id)
        counted.append(t)
        if owner:
            owner['tasks'] += 1
            owner['completed'] += _is_done(t)
        for dev in devs:
            bucket = owner['developers'] if owner else direct
            _add_task(bucket.setdefault(dev.id, _dev_entry(dev, detailed)), t)
            developer_ids.add(dev.id)

    return {
        'team_leaders': [{**l, 'developers': list(l['developers'].values())} for l in leaders.values()],
        'direct_developers': list(direct.values()),      # tasks created by an Admin, not by a Team Leader
        'summary': {'team_leaders': len(leaders), 'developers': len(developer_ids), **_summary(counted)},
    }


def build_work(target, viewer, project_id=None):
    """Work of a Team Leader or Developer, limited to what the viewer is allowed to see."""
    role = role_of(target)
    if role not in ('Team Leader', 'Developer'):
        raise APIError('The work view is available only for Team Leaders and Developers.')
    base = visible_tasks(viewer).filter(is_active=True)
    if project_id:
        base = base.filter(project_id=project_id)
    if role == 'Team Leader':
        projects = visible_projects(viewer).filter(
            is_active=True, team_leader_assignments__team_leader=target,
            team_leader_assignments__is_active=True)
        base = base.filter(project__in=projects, team_leader=target)
    else:
        base = base.filter(developer_assignments__developer=target, developer_assignments__is_active=True)
        projects = visible_projects(viewer).filter(is_active=True, pk__in=base.values('project_id'))
    if project_id:
        projects = projects.filter(pk=project_id)
    tasks = list(_team_tasks(base))
    grouped = {}
    for t in tasks:
        grouped.setdefault(t.project_id, []).append(t)

    rows = []
    for project in projects.select_related('assigned_manager', 'status'):
        project_tasks = grouped.get(project.id, [])
        item = {'project': _project_head(project), 'summary': _summary(project_tasks)}
        if role == 'Team Leader':
            devs = {}
            for t in project_tasks:                                        
                for a in t.developer_assignments.filter(is_active=True):
                    if role_of(a.developer) == 'Developer':
                        _add_task(devs.setdefault(a.developer.id, _dev_entry(a.developer, True)), t)
            item['developers'] = list(devs.values())
        else:
            item['tasks'] = [_task_row(t) for t in project_tasks]
        rows.append(item)
    return {'user': {**_person(target), 'role': role}, 'summary': _summary(tasks), 'projects': rows}


def check_team_access(request):
    if not can(request.user, 'team.view'):
        raise APIError('You do not have permission to view project teams.', status_code=403)

# ==========================================
# TEAM LEADER ASSIGNMENT HELPERS
# ==========================================
# Ek Team Leader multiple alag projects pe assign ho sakta hai — ye normal
# hai. Rok sirf isi baat pe hai ki EK hi project pe EK hi TL dobara assign
# na ho jaye (duplicate pair).

def assign_team_leader(project, team_leader, by_user):
    if ProjectTeamLeaderAssignment.objects.filter(
            project=project, team_leader=team_leader, is_active=True).exists():
        raise APIError("This Team Leader is already assigned to this project.", status_code=400)
    return ProjectTeamLeaderAssignment.objects.create(
        project=project, team_leader=team_leader, created_by=by_user)

def unassign_team_leader(project, team_leader, by_user):
    """Team Leader ko project se hatata hai — soft-delete (hard delete
    nahi), taaki baad me history dekhi ja sake ki kab/kisne hataya."""
    assignment = ProjectTeamLeaderAssignment.objects.filter(
        project=project, team_leader=team_leader, is_active=True).first()
    if not assignment:
        raise APIError(f"{team_leader.email} is not currently assigned to this project.", status_code=400)
    assignment.is_active = False
    assignment.deleted_by = by_user
    assignment.deleted_at = timezone.now()
    assignment.save()
    return assignment


class ProjectTeamLeaderView(APIView):
    """
    GET    /api/projects/<id>/team-leaders/            -> Team Leaders of the project
    POST   /api/projects/<id>/team-leaders/            -> add Team Leaders  {"team_leaders": [9, "neha@acme.com"]}
    DELETE /api/projects/<id>/team-leaders/<user_id>/  -> remove one Team Leader
    Allowed: Super Admin, Admin, and the Manager of that project.
    """
    permission_classes = [IsAuthenticated]

    def get_project(self, request, pk):
        if not can(request.user, 'projects.assign_team_leader'):
            raise APIError('You do not have permission to manage Team Leaders.', status_code=403)
        project = fetch_visible(Project, visible_projects(request.user), pk, 'Project',
                                f'POST /api/projects/{pk}/restore/')
        if request.method != 'GET' and not can_write_project(request.user, project):
            raise APIError('You have view-only access to this project.', status_code=403)
        return project

    def get(self, request, pk):
        project = self.get_project(request, pk)
        leaders = [a.team_leader for a in visible_tl_assignments(project, request.user)]
        return Response({'project': _project_head(project),
                         'team_leaders': [_person(u) for u in leaders]})

    def post(self, request, pk):
        project = self.get_project(request, pk)
        serializer = TeamLeaderAssignSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        assigned, errors = [], []
        for team_leader in serializer.validated_data['team_leaders']:
            try:
                assign_team_leader(project, team_leader, request.user)
                assigned.append(_person(team_leader)['name'])
            except APIError as e:
                errors.append(f"{team_leader.email}: {e.detail if hasattr(e, 'detail') else str(e)}")

        if assigned:
            log_activity(request.user, 'assigned', 'Assigned Team Leader(s): ' + ', '.join(assigned), project=project)

        if not assigned:
            return Response({
                'success': False,
                'status_code': 400,
                'message': 'No new Team Leader was assigned.',
                'errors': errors,
            }, status=status.HTTP_400_BAD_REQUEST)

        response = {'message': 'Team Leaders assigned.'}
         
        if errors:
            response['errors'] = errors

        current = visible_tl_assignments(project, request.user)
        response.update({
            'project': _project_head(project),
            'assigned_by': {**_person(request.user), 'role': role_of(request.user)},
            'team_leaders': [{'mapping_id': a.id, **_person(a.team_leader)} for a in current],
        })
        return Response(response)

    @transaction.atomic
    def delete(self, request, pk, user_id):
        project = self.get_project(request, pk)
        assignment = project.team_leader_assignments.filter(
            team_leader_id=user_id, is_active=True).select_related('team_leader').first()
        if assignment is None:
            raise APIError('This Team Leader is not assigned to the project.', status_code=404)
        leader = assignment.team_leader
        release_team_leader(leader, request.user, project)
        log_activity(request.user, 'updated', f"Removed Team Leader {_person(leader)['name']}", project=project)
        return Response({'message': 'Team Leader removed. Tasks are not deleted.'})

class ProjectTeamLeaderListView(ProjectTeamLeaderView):
    http_method_names = ['get', 'post', 'options']


class ProjectTeamLeaderRemoveView(ProjectTeamLeaderView):
    http_method_names = ['delete', 'options']

class ProjectDeveloperView(APIView):
    """
    GET   /api/projects/<id>/developers/  -> Developers of the project
    PATCH /api/projects/<id>/developers/  -> {"add": [9, "dev@acme.com"], "remove": [4]}
    Allowed: Super Admin, Admin, project Manager, project Team Leader.
    """
    permission_classes = [IsAuthenticated]

    def get_project(self, request, pk):
        project = fetch_visible(Project, visible_projects(request.user), pk, 'Project')
        if not can(request.user, 'projects.assign_developers'):
            raise APIError('You are not allowed to manage Developers on this project.', status_code=403)
        if request.method != 'GET' and not can_write_project(request.user, project):
            raise APIError('You have view-only access to this project.', status_code=403)
        return project

    def _rows(self, project):
        return project.developer_assignments.filter(
            is_active=True, developer__is_active=True).select_related('developer', 'created_by')

    def _payload(self, project):
        return [{'mapping_id': a.id, **_person(a.developer),
                 'assigned_by': _person_with_role(a.created_by) if a.created_by else None}
                for a in self._rows(project)]

    def get(self, request, pk):
        project = self.get_project(request, pk)
        return Response({'project': _project_head(project), 'developers': self._payload(project)})

    @transaction.atomic
    def patch(self, request, pk):
        project = self.get_project(request, pk)
        add = request.data.get('add') or []
        remove = request.data.get('remove') or []
        if not isinstance(add, list) or not isinstance(remove, list):
            raise APIError('add and remove must be lists.')
        if not add and not remove:
            raise APIError('Send "add" or "remove".')

        added, errors = [], []
        if add:
            serializer = DeveloperAssignSerializer(data={'developers': add})
            serializer.is_valid(raise_exception=True)
            for dev in serializer.validated_data['developers']:
                if project.developer_assignments.filter(developer=dev, is_active=True).exists():
                    errors.append(f"{_person(dev)['name']}: This Developer is already assigned to this project.")
                    continue
                ProjectDeveloperAssignment.objects.create(project=project, developer=dev,
                                                          created_by=request.user)
                added.append(_person(dev)['name'])

        removed = []
        for uid in remove:
            if not str(uid).isdecimal():
                errors.append(f'{uid}: Invalid id.')
                continue
            row = project.developer_assignments.filter(developer_id=int(uid), is_active=True).first()
            if row is None:
                errors.append(f'{uid}: This Developer is not assigned to this project.')
                continue
            if role_of(request.user) == 'Team Leader' and row.created_by_id != request.user.id:
                errors.append(f"{_person(row.developer)['name']}: You can only remove Developers you added.")
                continue
            if TaskDeveloperAssignment.objects.filter(developer_id=int(uid), is_active=True,
                                                      task__project=project, task__is_active=True).exists():
                errors.append(f"{_person(row.developer)['name']}: This Developer still has active tasks in this project.")
                continue
            row.is_active = False
            row.deleted_by = request.user
            row.deleted_at = timezone.now()
            row.save()
            removed.append(_person(row.developer)['name'])

        if added:
            log_activity(request.user, 'assigned', 'Added Developer(s) to project: ' + ', '.join(added), project=project)
        if removed:
            log_activity(request.user, 'updated', 'Removed Developer(s) from project: ' + ', '.join(removed), project=project)

        if not (added or removed):
            return Response({'success': False, 'status_code': 400,
                             'message': 'No change was made.', 'errors': errors},
                            status=status.HTTP_400_BAD_REQUEST)

        response = {'message': 'Project developers updated.'}
        if errors:
            response['errors'] = errors    # data se pehle dikhe
        response.update({'project': _project_head(project),
                         'modified_by': _person_with_role(request.user),
                         'developers': self._payload(project)})
        return Response(response)

# ==========================================
# TASK DEVELOPER ASSIGNMENT HELPERS
# ==========================================
# Ek Developer multiple tasks pe assign ho sakta hai — normal hai.
# Rok sirf isi baat pe hai ki EK hi task pe EK hi Developer dobara assign
# na ho jaye (duplicate pair) — jaisa TL ke saath hai.

def assign_developer(task, developer, by_user):
    if not task.project.developer_assignments.filter(developer=developer, is_active=True).exists():
        raise APIError("Add this Developer to the project first.", status_code=400)
    if TaskDeveloperAssignment.objects.filter(task=task, developer=developer, is_active=True).exists():
        raise APIError("This Developer is already assigned to this task.", status_code=400)
    return TaskDeveloperAssignment.objects.create(task=task, developer=developer, created_by=by_user)

def unassign_developer(task, developer, by_user):
    assignment = TaskDeveloperAssignment.objects.filter(task=task, developer=developer, is_active=True).first()
    if not assignment:
        raise APIError(f"{developer.email} is not currently assigned to this task.", status_code=400)
    assignment.is_active = False
    assignment.deleted_by = by_user
    assignment.deleted_at = timezone.now()
    assignment.save()
    return assignment


class TaskDeveloperAssignView(APIView):
    """
    GET    /api/tasks/<id>/developers/            -> Developers of the task
    POST   /api/tasks/<id>/developers/             -> add Developer(s)  {"developers": [9, "dev@acme.com"]}
    DELETE /api/tasks/<id>/developers/<user_id>/   -> remove one Developer
    Allowed: Super Admin, Admin, Manager, ya jisne task banaya (Team Leader).
    """
    permission_classes = [IsAuthenticated]

    def get_task(self, request, pk):
        task = fetch_visible(ProjectTask, visible_tasks(request.user), pk, 'Task',
                             f'PUT /api/tasks/{pk}/activate/')
        if not can_modify_task(request.user, task):
            raise APIError('You are not allowed to manage Developers on this task.', status_code=403)
        return task

    def get(self, request, pk):
        task = self.get_task(request, pk)
        devs = [a.developer for a in task.developer_assignments.filter(is_active=True).select_related('developer')]
        return Response({'task': {'id': task.id, 'title': task.title}, 'developers': [_person(u) for u in devs]})

    def post(self, request, pk):
        task = self.get_task(request, pk)
        serializer = DeveloperAssignSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        assigned, errors = [], []
        for developer in serializer.validated_data['developers']:
            try:
                assign_developer(task, developer, request.user)
                assigned.append(_person(developer)['name'])
            except APIError as e:
                errors.append(f"{developer.email}: {e.detail if hasattr(e, 'detail') else str(e)}")

        if assigned:
            log_activity(request.user, 'assigned', 'Assigned Developer(s): ' + ', '.join(assigned),
                         project=task.project, task=task)

        if not assigned:
            return Response({'success': False, 'status_code': 400,
                             'message': 'No new Developer was assigned.', 'errors': errors},
                            status=status.HTTP_400_BAD_REQUEST)

        current = [a.developer for a in task.developer_assignments.filter(is_active=True).select_related('developer')]
        response = {
            'message': 'Developer(s) assigned.' if assigned else 'No new Developer was assigned.',
            'task': {
                'id': task.id,
                'title': task.title,
                'project': {'id': task.project.id, 'title': task.project.title},    
            },
            'assigned_by': {**_person(request.user), 'role': role_of(request.user)},    
            'developers': [_person(u) for u in current],
        }
        if errors:
            response['errors'] = errors
        return Response(response)

    def delete(self, request, pk, user_id):
        task = self.get_task(request, pk)
        assignment = task.developer_assignments.filter(developer_id=user_id, is_active=True).select_related('developer').first()
        if assignment is None:
            raise APIError(f'User {user_id} is not assigned to this task.', status_code=404)
        developer = assignment.developer
        unassign_developer(task, developer, request.user)
        log_activity(request.user, 'updated', f"Removed Developer {_person(developer)['name']}",
                     project=task.project, task=task)
        return Response({'message': 'Developer removed.', 'id': user_id})

class TaskDeveloperListView(TaskDeveloperAssignView):
    http_method_names = ['get', 'post', 'options']


class TaskDeveloperRemoveView(TaskDeveloperAssignView):
    http_method_names = ['delete', 'options']

def can_modify_subtask(user, subtask):
    """Sub-task badalne ka haq = uske parent task ko badalne ka haq."""
    return can_modify_task(user, subtask.task)


class SubTaskListCreateView(APIView):
    """
    GET  /api/tasks/<task_id>/subtasks/  -> SubTasks of a task
    POST /api/tasks/<task_id>/subtasks/  -> Create (Manager / Team Leader / Admin / Super Admin only)
    """
    permission_classes = [IsAuthenticated]

    def get_task(self, task_id):
        return fetch_visible(ProjectTask, visible_tasks(self.request.user), task_id, 'Task',
                             f'PUT /api/tasks/{task_id}/activate/')

    def get(self, request, task_id):
        need_view(request, 'users.view_subtask', 'sub-tasks')
        task = self.get_task(task_id)
        subtasks = apply_active_filter(
            request, visible_subtasks(request.user).filter(task=task)
                     .select_related('assigned_developer').order_by('-id'))

        subtasks = apply_search(subtasks, request.query_params.get('search'),
                    ['title', 'description', 'assigned_developer__first_name', 'assigned_developer__last_name'])

        status_value = query_lookup(request, 'status', 'task_status')
        if status_value:
            subtasks = subtasks.filter(status__name__iexact=status_value)

        dev = request.query_params.get('assigned_developer')
        if dev == 'me':
            dev = str(request.user.id)
        if dev and dev.isdecimal():
            subtasks = subtasks.filter(assigned_developer_id=dev)

        paginator = PageNumberPagination()
        paginator.page_size = 10
        page = paginator.paginate_queryset(subtasks, request)
        return paginator.get_paginated_response(SubTaskSerializer(page, many=True).data)

    def post(self, request, task_id):
        task = self.get_task(task_id)
        if not can_modify_task(request.user, task):
            raise APIError(
                "Only the Team Leader who created this task (or the project's Manager/Admin) can create a sub-task for it.",
                status_code=403)
        serializer = SubTaskSerializer(data=request.data, context={'task': task})
        serializer.is_valid(raise_exception=True)
        subtask = serializer.save(task=task, created_by=request.user)
        log_activity(request.user, 'created', f'Created sub-task "{subtask.title}"',
                    project=task.project, task=task)
        return Response(SubTaskSerializer(subtask).data, status=status.HTTP_201_CREATED)


class SubTaskDetailView(APIView):
    """
    GET    /api/subtasks/<id>/                    -> single sub-task
    GET    /api/tasks/<task_id>/subtasks/<id>/     -> same sub-task, uske Task ke context ke saath
    PATCH  /api/subtasks/<id>/ -> Manager/TL: all fields; assigned Developer: status only
    DELETE /api/subtasks/<id>/ -> soft delete
    """
    permission_classes = [IsAuthenticated]

    def get_object(self, pk, task_id=None, allow_inactive=False):
        if not visible_subtasks(self.request.user).filter(pk=pk).exists():
            raise APIError('SubTask not found.', status_code=404)
        subtask = SubTask.objects.filter(pk=pk).first() if allow_inactive else fetch_active(SubTask, pk, 'SubTask')
        # naya: agar URL mein task_id diya hai, to check karo ye SubTask usi Task ka hai ya nahi
        if task_id and subtask.task_id != task_id:
            raise APIError(f'SubTask {pk} does not belong to Task {task_id}.', status_code=404,
                           hint=f'This SubTask actually belongs to Task {subtask.task_id}. Check the URL.')
        return subtask

    def get(self, request, pk, task_id=None):
        need_view(request, 'users.view_subtask', 'sub-tasks')
        return Response(SubTaskSerializer(self.get_object(pk, task_id)).data)

    @transaction.atomic
    def patch(self, request, pk, task_id=None):
        subtask = self.get_object(pk, task_id, allow_inactive=True)
        is_assignee = subtask.assigned_developer_id == request.user.id
        is_manager = can_modify_subtask(request.user, subtask)
        if not (is_assignee or is_manager):
            raise APIError('You are not allowed to update this sub-task.', status_code=403)
        before = dict(SubTaskSerializer(subtask).data)
        is_active = _parse_bool(request.data.get('is_active')) if 'is_active' in request.data else None
        data = copy_data(request.data)
        data.pop('is_active', None)

        if not subtask.task.is_active or not subtask.task.project.is_active:
            raise APIError('Task not found. It may have been deleted.', status_code=404)
        if not subtask.is_active and is_active is not True:
            if is_active is False:
                raise APIError('SubTask is already deleted.')
            raise APIError('SubTask not found.', status_code=404)
        if not is_manager and (is_active is not None or set(data.keys()) - {'status'}):
            raise APIError('You can only update the status of your sub-task.', status_code=403)

        if is_active is False:
            if data:
                raise APIError('Please delete the sub-task without making any other changes.')
            subtask.is_active = False
            subtask.deleted_at = timezone.now()
            subtask.deleted_by = request.user
            subtask.save()
            log_activity(request.user, 'deleted', f'Deleted sub-task "{subtask.title}"',
                         project=subtask.task.project, task=subtask.task)
            return Response({'message': 'SubTask has been successfully deleted.'})

        if is_active is True:
            if subtask.is_active:
                raise APIError('SubTask is already active.')
            if SubTask.objects.filter(task=subtask.task, title__iexact=subtask.title, is_active=True).exists():
                raise APIError('A sub-task with this title already exists in this task.')
            subtask.is_active = True
            subtask.deleted_at = None
            subtask.deleted_by = None
            subtask.modified_by = request.user
            subtask.save()
            log_activity(request.user, 'restored', f'Restored sub-task "{subtask.title}"',
                         project=subtask.task.project, task=subtask.task)

        if data:
            serializer = SubTaskSerializer(subtask, data=data, partial=True, context={'task': subtask.task})
            serializer.is_valid(raise_exception=True)
            subtask = serializer.save(modified_by=request.user)

        return update_response(before, SubTaskSerializer(subtask).data)
    
    def put(self, request, pk, task_id=None):
        check_put(request, ['title', 'description', 'status', 'assigned_developer', 'deadline_date'])
        return self.patch(request, pk, task_id)

class SubTaskListView(APIView):
    """
    GET /api/subtasks/ -> SubTasks across all visible tasks
        ?project=<id>, ?manager=<id>, ?task=<id>, ?team_leader=<id>,
        ?status=, ?assigned_developer=<id> or =me, ?search=, ?is_active=false, ?all=true
    """
    permission_classes = [IsAuthenticated]

    def get(self, request):
        need_view(request, 'users.view_subtask', 'sub-tasks')
        subtasks = apply_active_filter(
            request, visible_subtasks(request.user).select_related(
                'task', 'task__project', 'assigned_developer').order_by('-id'))
         

        subtasks = apply_search(subtasks, request.query_params.get('search'),
                    ['title', 'description', 'task__title', 'task__project__title'])

        status_value = query_lookup(request, 'status', 'task_status')
        if status_value:
            subtasks = subtasks.filter(status__name__iexact=status_value)

        task_id = query_int(request, 'task')
        if task_id:
            subtasks = subtasks.filter(task_id=task_id)

        project_id = query_int(request, 'project')
        if project_id:
            subtasks = subtasks.filter(task__project_id=project_id)

        manager_id = query_int(request, 'manager')
        if manager_id:
            subtasks = subtasks.filter(task__project__assigned_manager_id=manager_id)

        team_leader_id = query_int(request, 'team_leader')
        if team_leader_id:
            subtasks = subtasks.filter(task__team_leader_id=team_leader_id)

        dev = request.query_params.get('assigned_developer')
        if dev == 'me':
            dev = str(request.user.id)
        if dev and dev.isdecimal():
            subtasks = subtasks.filter(assigned_developer_id=dev)

        paginator = PageNumberPagination()
        paginator.page_size = 10
        page = paginator.paginate_queryset(subtasks, request)
        return paginator.get_paginated_response(SubTaskSerializer(page, many=True).data)

# ==========================================
# ISSUES (QA tester ke bug)
# ==========================================

class IssueListCreateView(APIView):
    """
    GET  /api/issues/  -> apne dikhne wale issues (?status=, ?priority=, ?project=, ?assigned_to=, ?search=)
    POST /api/issues/  -> naya issue (QA tester). Issue sub-task ke Developer ko apne aap assign hota hai.
    """
    permission_classes = [IsAuthenticated]

    def get(self, request):
        need_view(request, 'users.view_issue', 'issues')
        issues = apply_active_filter(
            request, visible_issues(request.user).select_related(
                'status', 'subtask', 'task', 'assigned_developer', 'subtask__task__project').order_by('-id'))

        issues = apply_search(issues, request.query_params.get('search'), ['title', 'description']).distinct()
        status_value = query_lookup(request, 'status', 'issue_status')
        if status_value:
            issues = issues.filter(status__name__iexact=status_value)
        priority = query_choice(request, 'priority', TASK_PRIORITIES)
        if priority:
            issues = issues.filter(priority__iexact=priority)
        project_id = query_int(request, 'project')
        if project_id:
            issues = issues.filter(subtask__task__project_id=project_id)
        assigned = query_int(request, 'assigned_to')
        if assigned:
            issues = issues.filter(assigned_developer_id=assigned)

        paginator = PageNumberPagination()
        paginator.page_size = 10
        page = paginator.paginate_queryset(issues, request)
        return paginator.get_paginated_response(IssueSerializer(page, many=True).data)

    @transaction.atomic
    def post(self, request):
        if not request.user.has_perm('users.add_issue'):
            raise APIError('You do not have permission to create an issue.', status_code=403)

        serializer = IssueSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        subtask = serializer.validated_data['subtask']

        # QA tester har sub-task par issue utha sakta hai. Baaki sirf jo sub-task unhe dikhte hain
        if role_of(request.user) != QA_ROLE and not visible_subtasks(request.user).filter(pk=subtask.pk).exists():
            raise APIError('Sub-task not found.', status_code=404)

        issue = serializer.save(created_by=request.user)
        log_activity(request.user, 'created', f'Raised issue "{issue.title}" on sub-task "{subtask.title}"',
                     project=subtask.task.project, task=subtask.task)
        transaction.on_commit(lambda: send_issue_emails(issue, 'created'))
        return Response(IssueSerializer(issue).data, status=status.HTTP_201_CREATED)


class IssueDetailView(APIView):
    """
    GET   /api/issues/<id>/ -> ek issue
    PATCH /api/issues/<id>/ -> QA tester ya Admin: saare fields. Assigned Developer: sirf status (In Progress / Resolved).
    """
    permission_classes = [IsAuthenticated]

    def get_issue(self, request, pk):
        return fetch_visible(Issue, visible_issues(request.user), pk, 'Issue')

    def get(self, request, pk):
        need_view(request, 'users.view_issue', 'issues')
        return Response(IssueSerializer(self.get_issue(request, pk)).data)

    @transaction.atomic
    def patch(self, request, pk):
        if not request.user.has_perm('users.change_issue'):
            raise APIError('You do not have permission to change an issue.', status_code=403)
        issue = self.get_issue(request, pk)

        is_admin = role_of(request.user) in ('Super Admin', 'Admin', QA_ROLE)
        is_creator = issue.created_by_id == request.user.id
        is_assignee = issue.assigned_developer_id == request.user.id
        if not (is_admin or is_creator or is_assignee):
            raise APIError('You are not allowed to change this issue.', status_code=403)

        only_status = is_assignee and not (is_admin or is_creator)      # sirf Developer
        data = copy_data(request.data)
        if only_status:
            blocked = sorted(set(data.keys()) - {'status'})
            if blocked:
                raise APIError('You can only change the status of an issue assigned to you.', status_code=403)

        serializer = IssueSerializer(issue, data=data, partial=True)
        serializer.is_valid(raise_exception=True)
        new_status = serializer.validated_data.get('status')
        if only_status and new_status and new_status.name == 'Open':
            raise APIError('Only the QA tester can reopen an issue.', status_code=403)

        old_status = issue.status.name if issue.status else None
        issue = serializer.save(modified_by=request.user)
        log_activity(request.user, 'updated',
                     f'Updated issue "{issue.title}" (status: {old_status} -> {issue.status.name if issue.status else None})',
                     project=issue.subtask.task.project, task=issue.subtask.task)
        new_status_name = issue.status.name if issue.status else None
        if new_status_name == 'Resolved' and old_status != 'Resolved':
            transaction.on_commit(lambda: send_issue_emails(issue, 'resolved'))
        return Response(IssueSerializer(issue).data)


class ProjectTeamView(APIView):
    """GET /api/projects/<id>/team/ -> Team Leaders, Developers, their tasks, status and last comment."""
    permission_classes = [IsAuthenticated]

    def get(self, request, pk):
        check_team_access(request)
        project = fetch_visible(Project, visible_projects(request.user), pk, 'Project',
                                f'POST /api/projects/{pk}/restore/')
        tasks = _team_tasks(ProjectTask.objects.filter(project=project, is_active=True))
        return Response({'project': _project_head(project), **build_team(project, tasks)})


class ProjectTeamOverviewView(APIView):
    """GET /api/projects/team-overview/ -> every visible project with a short team summary."""
    permission_classes = [IsAuthenticated]

    def get(self, request):
        check_team_access(request)
        projects = list(visible_projects(request.user).filter(is_active=True)
                        .select_related('assigned_manager', 'status').prefetch_related('team_leader_assignments__team_leader'))
        grouped = {}
        for t in _team_tasks(ProjectTask.objects.filter(project__in=projects, is_active=True)):
            grouped.setdefault(t.project_id, []).append(t)
        data = [{'project': _project_head(p), **build_team(p, grouped.get(p.id, []), detailed=False)}
                for p in projects]
        return Response({'count': len(data), 'projects': data})


class MyWorkView(APIView):
    """GET /api/me/work/ -> my own projects, developers (Team Leader) or tasks (Developer). Optional ?project=<id>."""
    permission_classes = [IsAuthenticated]

    def get(self, request):
        return Response(build_work(request.user, request.user, query_int(request, 'project')))

class UserWorkView(APIView):
    """GET /api/users/<id>/work/ -> work of a Team Leader or Developer. Optional ?project=<id>."""
    permission_classes = [IsAuthenticated]

    def get(self, request, pk):
        check_team_access(request)
        target = fetch_visible(User, visible_users(request.user), pk, 'User')
        return Response(build_work(target, request.user, query_int(request, 'project')))

# ==========================================
# LOGIN LIMIT, LOGOUT, ACTIVITY LOG, TASK ATTACHMENTS
# ==========================================

LOGIN_MAX_ATTEMPTS = 5                # wrong passwords allowed
LOGIN_LOCK_SECONDS = 15 * 60          # how long the email stays locked


def check_login_lock(email):
    """Raises 429 while this email is locked."""
    unlock_at = cache.get(f'login_lock:{email}')
    if unlock_at:
        wait = int(unlock_at - time.time())
        if wait > 0:
            raise Throttled(wait=wait)


def record_login_failure(email):
    fail_key = f'login_fail:{email}'
    fails = cache.get(fail_key, 0) + 1
    if fails >= LOGIN_MAX_ATTEMPTS:
        cache.set(f'login_lock:{email}', time.time() + LOGIN_LOCK_SECONDS, timeout=LOGIN_LOCK_SECONDS)
        cache.delete(fail_key)
    else:
        cache.set(fail_key, fails, timeout=LOGIN_LOCK_SECONDS)


class LogoutView(APIView):
    """POST /api/auth/logout/ {"refresh": "<token>"} -> the refresh token stops working."""
    permission_classes = [IsAuthenticated]

    def post(self, request):
        refresh = request.data.get('refresh')
        if not isinstance(refresh, str) or not refresh.strip():
            raise APIError('Send the refresh token, for example {"refresh": "<token>"}.')
        try:
            token = RefreshToken(refresh)
            if str(token['user_id']) != str(request.user.id):
                raise APIError('This refresh token does not belong to you.', status_code=403)
            token.blacklist()
        except TokenError:
            raise APIError('This refresh token is invalid, expired or already logged out.')
        return Response({'message': 'Logged out successfully.'})


# ---- activity log ----

def log_activity(user, action, description, project=None, task=None):
    ActivityLog.objects.create(user=user, action=action, description=description[:500],
                               project=project, task=task)


def task_snapshot(task):
    return {
        'title': task.title,
        'status': task.status.name if task.status else None,
        'assigned to': ', '.join(sorted(_person(a.developer)['name']
             for a in task.developer_assignments.filter(is_active=True))) or None,
        'priority': task.priority,
        'start date': str(task.start_date) if task.start_date else None,
        'deadline': str(task.deadline_date) if task.deadline_date else None,
    }


def project_snapshot(project):
    return {
        'title': project.title,
        'status': project.status.name if project.status else None,
        'manager': _person(project.assigned_manager)['name'] if project.assigned_manager else None,
        'client': _person(project.client)['name'] if project.client else None,
        'completion date': str(project.date_of_completion) if project.date_of_completion else None,
    }


def describe_changes(before, after):
    """['status: Pending -> Completed', ...] for every value that changed."""
    return [f'{field}: {before[field]} -> {after[field]}' for field in before if before[field] != after[field]]


def _activity_page(request, logs):
    paginator = PageNumberPagination()
    paginator.page_size = 20
    page = paginator.paginate_queryset(logs.select_related('user'), request)
    rows = [{'id': a.id, 'action': a.action, 'description': a.description,
             'by': _person(a.user) if a.user else None, 'at': a.created_at} for a in page]
    return paginator.get_paginated_response(rows)


class ProjectActivityView(APIView):
    """GET /api/projects/<id>/activity/ -> timeline of the project and all its tasks (Super Admin, Admin, Manager)."""
    permission_classes = [IsAuthenticated]

    def get(self, request, pk):
        check_team_access(request)
        project = fetch_visible(Project, visible_projects(request.user), pk, 'Project',
                                f'POST /api/projects/{pk}/restore/')
        return _activity_page(request, ActivityLog.objects.filter(project=project))


class TaskActivityView(APIView):
    """GET /api/tasks/<id>/activity/ -> timeline of one task (anyone who can see the task, except a Client)."""
    permission_classes = [IsAuthenticated, IsNotClient]

    def get(self, request, pk):
        task = fetch_visible(ProjectTask, visible_tasks(request.user), pk, 'Task',
                             f'PUT /api/tasks/{pk}/activate/')
        return _activity_page(request, ActivityLog.objects.filter(task=task))


# ---- task attachments ----

MAX_FILES_PER_UPLOAD = 5
MAX_FILES_PER_TASK = 20


class TaskAttachmentListCreateView(APIView):
    """
    GET  /api/tasks/<id>/attachments/ -> files of the task
    POST /api/tasks/<id>/attachments/ -> upload files (form-data, key "files", up to 5 at a time)
    """
    permission_classes = [IsAuthenticated, IsNotClient]

    def get_task(self, request, task_id):
        return fetch_visible(ProjectTask, visible_tasks(request.user), task_id, 'Task',
                             f'PUT /api/tasks/{task_id}/activate/')

    def get(self, request, task_id):
        task = self.get_task(request, task_id)
        if not request.user.has_perm('users.view_projecttask'):
            raise APIError('You do not have permission to view task files.', status_code=403)
        files = task.attachments.select_related('uploaded_by')
        return Response(TaskAttachmentSerializer(files, many=True, context={'request': request}).data)

    def post(self, request, task_id):
        task = self.get_task(request, task_id)
        if not can_write_project(request.user, task.project):
            raise APIError('You have view-only access to this project.', status_code=403)
        if not request.user.has_perm('users.view_projecttask'):
            raise APIError('You do not have permission to view task files.', status_code=403)
        files = request.FILES.getlist('files')
        if not files:
            raise APIError('Attach at least one file in the form-data field "files".',
                           hint='In Postman use Body > form-data, key "files", type File.')
        if len(files) > MAX_FILES_PER_UPLOAD:
            raise APIError(f'You can upload at most {MAX_FILES_PER_UPLOAD} files at a time.')
        if task.attachments.count() + len(files) > MAX_FILES_PER_TASK:
            raise APIError(f'A task can hold at most {MAX_FILES_PER_TASK} files.')
        for f in files:
            try:
                validate_single_file(f)             # size and extension rules, same as project files
            except DRFValidationError as exc:
                raise APIError(str(exc.detail[0]))
        created = [TaskAttachment.objects.create(task=task, file=f, file_name=f.name, uploaded_by=request.user)
                   for f in files]
        log_activity(request.user, 'attached', f'Attached {len(created)} file(s) to task "{task.title}"',
                     project=task.project, task=task)
        return Response({'message': f'{len(created)} file(s) uploaded.',
                         'attachments': TaskAttachmentSerializer(created, many=True,
                                                                 context={'request': request}).data},
                        status=status.HTTP_201_CREATED)


class TaskAttachmentDetailView(APIView):
    """DELETE /api/attachments/<id>/ -> permanently remove a file (uploader, Admin, or the Team Leader who created the task)."""
    permission_classes = [IsAuthenticated, IsNotClient]

    def delete(self, request, pk):
        attachment = (TaskAttachment.objects.filter(pk=pk, task__in=visible_tasks(request.user), task__is_active=True)
                      .select_related('task__project').first())
        if attachment is None:
            raise APIError(f'Attachment with id {pk} is not available, or you do not have access to it.',
                           status_code=404, )
        task = attachment.task
        if attachment.uploaded_by_id != request.user.id and not can_modify_task(request.user, task):
            raise APIError('You are not allowed to delete this file.', status_code=403,
                            )
        name = attachment.file_name
        attachment.file.delete(save=False)
        attachment.delete()
        log_activity(request.user, 'deleted', f'Deleted file "{name}" from task "{task.title}"',
                     project=task.project, task=task)
        return Response({'message': 'File deleted permanently.', 'id': pk})

# ==========================================
# DASHBOARD
# ==========================================

class DashboardView(APIView):
    """
    GET /api/dashboard/ -> summary counts, scoped to what this user can see.
    Admin/Super Admin: whole system. Manager: own projects. Team Leader/Developer: their own work.
    """
    permission_classes = [IsAuthenticated]

    def get(self, request):
        today = timezone.localdate()
        month_start = today.replace(day=1)

        projects = visible_projects(request.user).filter(is_active=True)
        tasks = visible_tasks(request.user).filter(is_active=True)

        project_status_counts = {}
        for row in projects.values('status__name').annotate(count=Count('id')):
            project_status_counts[row['status__name'] or 'No status'] = row['count']

        task_status_counts = {}
        for row in tasks.values('status__name').annotate(count=Count('id')):
            task_status_counts[row['status__name'] or 'No status'] = row['count']

        completed_this_month = tasks.filter(
            status__name='Completed', completion_date__gte=month_start, completion_date__lte=today
        ).count()
        overdue = tasks.filter(deadline_date__lt=today).exclude(status__name='Completed').count()

        return Response({
            'as_of': today,
            'projects': {'total': projects.count(), 'by_status': project_status_counts},
            'tasks': {
                'total': tasks.count(),
                'by_status': task_status_counts,
                'completed_this_month': completed_this_month,
                'overdue': overdue,
            },
        })

class ProjectOverviewView(APIView):
    """
    GET /api/dashboard/projects-overview/ -> Super Admin / Admin only.
    Filters: ?project=<id>, ?manager=<id>, ?team_leader=<id>, ?developer=<id>,
             ?task=<id> ( Overview of that project), ?status=, ?type=
    """
    permission_classes = [IsAuthenticated]

    def get(self, request):
        if not can(request.user, 'dashboard.overview'):
            raise APIError('You do not have permission to view this overview.', status_code=403)

        projects = visible_projects(request.user).filter(is_active=True).select_related(
            'assigned_manager', 'status').prefetch_related('tasks__status')

        # ----- Filters -----
        project_id = query_int(request, 'project')
        if project_id:
            projects = projects.filter(pk=project_id)

        task_id = query_int(request, 'task')
        if task_id:
            task = fetch_visible(ProjectTask, visible_tasks(request.user), task_id, 'Task')
            projects = projects.filter(pk=task.project_id)

        manager_id = query_int(request, 'manager')
        if manager_id:
            projects = projects.filter(assigned_manager_id=manager_id)

        team_leader_id = query_int(request, 'team_leader')
        if team_leader_id:
            projects = projects.filter(
                team_leader_assignments__team_leader_id=team_leader_id,
                team_leader_assignments__is_active=True)

        developer_id = query_int(request, 'developer')
        if developer_id:
            projects = projects.filter(
                tasks__developer_assignments__developer_id=developer_id,
                tasks__developer_assignments__is_active=True,
                tasks__is_active=True)

        status_value = query_lookup(request, 'status', 'project_status')
        if status_value:
            projects = projects.filter(status__name__iexact=status_value)

        type_value = query_lookup(request, 'type', 'project_type')
        if type_value:
            projects = projects.filter(type__name__iexact=type_value)

        projects = projects.distinct()

        total = projects.count()
        if total == 0:
            return Response({'total_projects': 0, 'overall_progress_percent': 0,
                            'by_status': {}, 'by_manager': []})

        by_status = {}
        by_manager = {}
        progress_sum = 0

        for project in projects:
            tasks = [t for t in project.tasks.all() if t.is_active]
            pct = round(sum(task_progress(t) for t in tasks) / len(tasks)) if tasks else 0
            progress_sum += pct

            status_name = project.status.name if project.status else 'Unknown'
            by_status[status_name] = by_status.get(status_name, 0) + 1

            manager = project.assigned_manager
            key = manager.id if manager else 'unassigned'
            if key not in by_manager:
                by_manager[key] = {'manager': _person(manager) if manager else None,
                                   'project_count': 0, 'progress_total': 0}
            by_manager[key]['project_count'] += 1
            by_manager[key]['progress_total'] += pct

        manager_list = [{
            'manager': entry['manager'],
            'project_count': entry['project_count'],
            'avg_progress_percent': round(entry['progress_total'] / entry['project_count']),
        } for entry in by_manager.values()]
        manager_list.sort(key=lambda m: -m['project_count'])

        return Response({
            'total_projects': total,
            'overall_progress_percent': round(progress_sum / total),
            'by_status': by_status,
            'by_manager': manager_list,
        })


# ==========================================
# BULK UPDATE / DELETE
# ==========================================

BULK_MODELS_MAP = {
    'Profile': Profile,
    'LookupValue': LookupValue,
    'User': User,
    'Project': Project,
    'ProjectTask': ProjectTask,
    'SubTask': SubTask,
}
BULK_SERIALIZERS = {
    'Profile': ProfileSerializer,
    'LookupValue': LookupValueSerializer,
    'User': UserSerializer,
    'Project': ProjectSerializer,
    'ProjectTask': ProjectTaskSerializer,
    'SubTask': SubTaskSerializer,
}
HARD_DELETE_ONLY_MODELS = ('Profile', 'LookupValue')   # ye hamesha hard delete hote hain (no soft-delete fields)
MANAGER_PROJECT_FIELDS = {'status', 'description'}


DEVELOPER_TASK_FIELDS = {'status'}   # Developer sirf apne task/subtask ka status hi bulk mein update kar sakta hai

def bulk_permission_scope(user, model_name, instance):
    """
    Return value:
      None            -> permission hi nahi hai
      'all'           -> sabhi fields update/delete kar sakta hai
      ek set()        -> sirf in fields ko update kar sakta hai (delete allowed nahi is case mein)
    """
    role = role_of(user)

    if model_name in ('Profile', 'LookupValue'):
        return 'all' if can(user, 'profiles.manage') else None

    if model_name == 'User':
        if not can(user, 'users.update'):
            return None
        if instance.pk == user.pk:
            return None
        allowed = PROTECTED_PROFILES.get(role_of(instance))
        if allowed and role not in allowed:
            return None
        return 'all'

    if model_name == 'Project':
        power = project_power(user, instance)
        if power == 'full':
            return 'all'
        if power == 'limited':
            return MANAGER_PROJECT_FIELDS
        return None

    if model_name == 'ProjectTask':
        if can_modify_task(user, instance):
            return 'all'
        # naya: assigned Developer bulk mein bhi sirf status update kar sakta hai
        if instance.developer_assignments.filter(developer_id=user.id, is_active=True).exists():
            return DEVELOPER_TASK_FIELDS
        return None

    if model_name == 'SubTask':
        if can_modify_subtask(user, instance):
            return 'all'
        if instance.assigned_developer_id == user.id:
            return DEVELOPER_TASK_FIELDS
        return None

    return None
def log_bulk(user, action, model_name, obj_id, instance=None, fields=()):
    project = task = None
    if instance is not None:
        if model_name == 'Project':
            project = instance
        elif model_name == 'ProjectTask':
            project, task = instance.project, instance
        elif model_name == 'SubTask':
            project, task = instance.task.project, instance.task
    text = f'Bulk {action} {model_name} (id {obj_id})'
    if fields:
        text += f": {', '.join(fields)}"
    log_activity(user, action, text, project=project, task=task)

BULK_BLOCKED_FIELDS = {
    'User': {'email', 'phone', 'username', 'password', 'status', 'communications', 'addresses'},
    'Project': {'title'},
    'ProjectTask': {'title', 'assigned_to'},
    'SubTask': {'title'},
}

def is_deleted(instance):
    if not getattr(instance, 'is_active', True):
        return True
    if isinstance(instance, ProjectTask):
        return not instance.project.is_active
    if isinstance(instance, SubTask):
        return not instance.task.is_active or not instance.task.project.is_active
    return False

# Bulk update se assign hone wale fields
BULK_ASSIGN_FIELDS = {
    'Project': {'team_leaders', 'developers'},
    'ProjectTask': {'assigned_to'},
}


def bulk_assign(user, model_name, instance, data):
    role = role_of(user)
    if set(data) - BULK_ASSIGN_FIELDS[model_name]:
        return [], ['Send assignment fields separately from other fields.']

    if 'team_leaders' in data and not can(user, 'projects.assign_team_leader'):
        return [], ['You do not have permission to assign Team Leaders.']
    if 'developers' in data and not can(user, 'projects.assign_developers'):
        return [], ['You are not allowed to manage Developers on this project.']
    if model_name == 'Project' and not can_write_project(user, instance):
        return [], ['You do not have write access to this project.']
    if model_name == 'Project':
        if role == 'Manager' and instance.assigned_manager_id != user.id:
            return [], ['You are not the Manager of this project.']
        if role == 'Team Leader' and not instance.team_leader_assignments.filter(
                team_leader=user, is_active=True).exists():
            return [], ['You are not assigned to this project as Team Leader.']
    elif not can_modify_task(user, instance):
        return [], ['You are not allowed to manage Developers on this task.']

    visible = visible_projects(user) if model_name == 'Project' else visible_tasks(user)
    if not visible.filter(pk=instance.pk).exists():
        return [], [f'{model_name} not found.']
    if is_deleted(instance):
        return [], [f'{model_name} is not available. It has been deleted.']

    done, problems = [], []
    for field, value in data.items():
        serializer_class = TeamLeaderAssignSerializer if field == 'team_leaders' else DeveloperAssignSerializer
        key = 'team_leaders' if field == 'team_leaders' else 'developers'
        serializer = serializer_class(data={key: value})
        if not serializer.is_valid():
            error = serializer.errors[key]
            while isinstance(error, (list, dict)):      # andar wala pehla message nikalo
                error = next(iter(error.values())) if isinstance(error, dict) else error[0]
            problems.append(str(error))
            continue

        added = []
        for person in serializer.validated_data[key]:
            try:
                if field == 'team_leaders':
                    assign_team_leader(instance, person, user)
                elif field == 'assigned_to':
                    assign_developer(instance, person, user)
                elif instance.developer_assignments.filter(developer=person, is_active=True).exists():
                    raise APIError('This Developer is already assigned to this project.')
                else:
                    ProjectDeveloperAssignment.objects.create(project=instance, developer=person, created_by=user)
                added.append(_person(person)['name'])
            except APIError as e:
                detail = getattr(e, 'detail', str(e))       # sirf message dikhao
                if isinstance(detail, dict):
                    detail = detail.get('error', detail)
                problems.append(f"{person.email}: {detail}")

        if added:
            project = instance if model_name == 'Project' else instance.project
            label = 'Team Leader(s)' if field == 'team_leaders' else 'Developer(s)'
            log_activity(user, 'assigned', f"Bulk assigned {label}: {', '.join(added)}",
                         project=project, task=instance if model_name == 'ProjectTask' else None)
            done.extend(added)
    return done, problems

def check_ids(ids):
    """Id sirf poora number hona chahiye (27 ya "27"). Galat ho to poori request 400."""
    bad = [i for i in ids if not str(i).isdecimal() or int(i) > 2147483647]
    if bad:
        raise APIError(f'ids must be whole numbers, for example [1, 2, 3]. Invalid: {bad}.')

class BulkUpdateView(APIView):
    """
    POST /api/bulk/update/
    Same data:  {"model": "Project", "ids": [1, 2], "data": {"status": "Completed"}}
    Alag data:  {"model": "User", "items": [{"id": 27, "data": {"phone": "9876543210"}}]}
    """
    permission_classes = [IsAuthenticated]

    def post(self, request):
        model_name = request.data.get('model')
        if not isinstance(model_name, str) or model_name not in BULK_MODELS_MAP:
            raise APIError('model must be text, for example "User", "Project" or "ProjectTask".')

        items = request.data.get('items')
        if items is not None:
            if not isinstance(items, list) or not items:
                raise APIError('items must be a non-empty list.')
            pairs = []
            for entry in items:
                if (not isinstance(entry, dict) or 'id' not in entry
                        or not isinstance(entry.get('data'), dict) or not entry['data']):
                    raise APIError('Each item must have an id and data.')
                pairs.append((entry['id'], entry['data']))
        else:
            ids = request.data.get('ids')
            data = request.data.get('data')
            if not isinstance(ids, list) or not ids:
                raise APIError('ids must be a non-empty list.')
            if not isinstance(data, dict) or not data:
                raise APIError('data must be a non-empty object.')
            pairs = [(obj_id, data) for obj_id in ids]

        check_ids([obj_id for obj_id, _ in pairs])
        model = BULK_MODELS_MAP[model_name]
        serializer_class = BULK_SERIALIZERS[model_name]
        role = role_of(request.user)
        updated, unchanged, errors = [], [], []

        for obj_id, item_data in pairs:
            instance = model.objects.filter(pk=obj_id).first() if str(obj_id).isdecimal() else None
            if not instance:
                errors.append({'id': obj_id, 'error': f'{model_name} not found.'})
                continue
            if set(item_data) & BULK_ASSIGN_FIELDS.get(model_name, set()):
                done, problems = bulk_assign(request.user, model_name, instance, item_data)
                if done:
                    updated.append(obj_id)
                errors.extend({'id': obj_id, 'error': problem} for problem in problems)
                continue

            scope = bulk_permission_scope(request.user, model_name, instance)
            if scope is None:
                errors.append({'id': obj_id, 'error': "You don't have permission to update this record."})
                continue

            # Default Profile / status change nahi hoga
            if model_name == 'Profile':
                reason = profile_block_reason(request.user, instance)
                if reason:
                    errors.append({'id': obj_id, 'error': reason})
                    continue
            elif getattr(instance, 'is_default', False):
                errors.append({'id': obj_id, 'error': 'Default records cannot be updated.'})
                continue

            if 'is_active' in item_data:
                errors.append({'id': obj_id, 'error': 'is_active cannot be changed using bulk update.'})
                continue

            if is_deleted(instance):
                errors.append({'id': obj_id, 'error': f'{model_name} is not available. It has been deleted.'})
                continue

            blocked = set(item_data) & BULK_BLOCKED_FIELDS.get(model_name, set())
            if blocked:
                errors.append({'id': obj_id,
                               'error': f"You cannot change {', '.join(sorted(blocked))} using bulk update."})
                continue

            if scope != 'all' and set(item_data.keys()) - scope:
                blocked_now = sorted(set(item_data.keys()) - scope)
                errors.append({'id': obj_id,
                               'error': f"You do not have permission to update: {', '.join(blocked_now)}."})
                continue

            serializer = serializer_class(instance, data=item_data, partial=True, context={'request': request})
            if not serializer.is_valid():
                first = next(iter(serializer.errors.values()))
                msg = first[0] if isinstance(first, list) else str(first)
                errors.append({'id': obj_id, 'error': str(msg)})
                continue

            changes = serializer.validated_data
            if not changes:
                errors.append({'id': obj_id, 'error': 'No valid field to update.'})
                continue
            if all(getattr(instance, field, None) == value for field, value in changes.items()):
                unchanged.append(obj_id)
                continue

            extra = {'modified_by': request.user}
            if model_name == 'User':
                # Profile badalna sirf Super Admin kar sakta hai
                new_profile = serializer.validated_data.get('profiles')
                if new_profile and new_profile != instance.profiles and role != 'Super Admin':
                    errors.append({'id': obj_id, 'error': "Only a Super Admin can change the profile."})
                    continue
                if new_profile and new_profile != instance.profiles and profile_empty_message(new_profile):
                    errors.append({'id': obj_id, 'error': profile_empty_message(new_profile)})
                    continue
                
            serializer.save(**extra)
            log_bulk(request.user, 'updated', model_name, obj_id, instance, item_data.keys())
            updated.append(obj_id)

        if not updated and not unchanged and errors and all(
                e['error'] == f'{model_name} not found.' for e in errors):
            raise APIError(f'{model_name} not found.', status_code=404)
        if updated:
            message = f'{len(updated)} {model_name} record(s) updated.'
        elif unchanged and not errors:
            message = 'No changes found. Data is already up to date.'
        else:
            message = 'No record was updated.'

        return Response({
            'message': message,
            'updated_ids': updated,
            'unchanged_ids': unchanged,
            'errors': errors,
        })

class BulkDeleteView(APIView):
    """
    POST /api/bulk/delete/
    Body (soft-delete models): {"model": "Project", "ids": [1, 2]}
    Body (hard-delete):         {"model": "LookupValue", "ids": [3, 5, 9]}
    """
    permission_classes = [IsAuthenticated]

    def post(self, request):
        model_name = request.data.get('model')
        ids = request.data.get('ids')
        hard = _parse_bool(request.data.get('hard', False), 'hard')

        if not isinstance(model_name, str) or model_name not in BULK_MODELS_MAP:
            raise APIError('model must be text, for example "User", "Project" or "ProjectTask".')
        if not isinstance(ids, list) or not ids:
            raise APIError('ids must be a non-empty list, for example [1, 2, 3].')
        check_ids(ids)

        model = BULK_MODELS_MAP[model_name]
        deleted, errors = [], []

        for obj_id in ids:
            instance = model.objects.filter(pk=obj_id).first() if str(obj_id).isdecimal() else None
            if not instance:
                errors.append({'id': obj_id, 'error': f'{model_name} not found.'})
                continue

            scope = bulk_permission_scope(request.user, model_name, instance)
            if scope is None:
                errors.append({'id': obj_id, 'error': f'{model_name} not found.'})
                continue
            if scope != 'all':
                errors.append({'id': obj_id, 'error': "You don't have permission to delete this record."})
                continue
            if model_name == 'User' and not can(request.user, 'users.delete'):
                errors.append({'id': obj_id, 'error': "You don't have permission to delete this record."})
                continue
            if model_name == 'Project' and not can(request.user, 'projects.delete'):
                errors.append({'id': obj_id, 'error': "You don't have permission to delete this record."})
                continue
            if model_name in HARD_DELETE_ONLY_MODELS or hard:
                if hard and role_of(request.user) not in HARD_DELETE_ROLES:
                    errors.append({'id': obj_id, 'error': 'Only a Super Admin can permanently delete this record.'})
                    continue
                if model_name == 'Profile':
                    reason = profile_block_reason(request.user, instance)
                    if reason:
                        errors.append({'id': obj_id, 'error': reason})
                        continue
                used = profile_in_use_message(instance)
                if used:
                    errors.append({'id': obj_id, 'error': used})
                    continue
                if model_name == 'LookupValue' and instance.is_default:
                    errors.append({'id': obj_id, 'error': 'Default records cannot be deleted.'})
                    continue
                try:
                    instance.delete()
                except ProtectedError:
                    errors.append({'id': obj_id, 'error': 'This record is in use, so it cannot be deleted.'})
                    continue
            else:
                if is_deleted(instance):
                    errors.append({'id': obj_id, 'error': f'{model_name} not found.'})
                    continue
                instance.is_active = False
                instance.deleted_at = timezone.now()
                instance.deleted_by = request.user
                if model_name == 'User':
                    instance.status = 'Inactive'
                instance.save()

            permanent = hard or model_name in HARD_DELETE_ONLY_MODELS
            log_bulk(request.user, 'deleted', model_name, obj_id, None if permanent else instance)
            deleted.append(obj_id)

        if not deleted and errors and all(e['error'] == f'{model_name} not found.' for e in errors):
            raise APIError(f'{model_name} not found.', status_code=404)

        return Response({
            'message': (f'{len(deleted)} {model_name} record(s) deleted.' if deleted
                        else 'No record was deleted.'),
            'deleted_ids': deleted,
            'errors': errors,
        })

# =====================================================================
# METADATA API - dropdown data + usage counts (ek hi API me)
#   GET /api/metadata/                       -> saare groups
#   GET /api/metadata/?group=project_status  -> sirf ek group
#   GET /api/metadata/?used=true             -> sirf wo values jo use ho rahi hain
# Counts: sirf active records, aur wahi jitne viewer ko dikhte hain.
# =====================================================================

# (key, dikhane wala naam, endpoint jahan se manage hota hai)
METADATA_GROUPS = [
    ('profiles',       'Profiles',       'profiles'),
    ('project_type',   'Project Type',   'lookups?category=project_type'),
    ('project_status', 'Project Status', 'lookups?category=project_status'),
    ('task_status',    'Task Status',    'lookups?category=task_status'),
]


def _meta_counts(queryset, fk_field):
    """{fk_id: count} - ek hi query me. distinct=True kyunki visible_* me joins hote hain."""
    rows = queryset.values(fk_field).annotate(c=Count('pk', distinct=True))
    return {row[fk_field]: row['c'] for row in rows if row[fk_field] is not None}


def _meta_profiles(user, role, used_only):
    # Jo profile viewer ke liye hidden hai wo list me nahi aayegi
    hidden = []
    if role != 'Super Admin':
        hidden.append('Super Admin')
    if role not in ('Super Admin', 'Admin', QA_ROLE):
        hidden.append('Admin')

    counts = _meta_counts(visible_users(user).filter(is_active=True), 'profiles')
    items = []
    for p in Profile.objects.exclude(name__in=hidden).order_by('id'):
        n = counts.get(p.id, 0)
        if used_only and n == 0:
            continue
        items.append({'id': p.id, 'name': p.name, 'is_default': p.is_default, 'users_count': n})
    return items


def _meta_lookup(user, category, used_only):
    projects = visible_projects(user).filter(is_active=True)
    tasks = visible_tasks(user).filter(is_active=True)
    subtasks = visible_subtasks(user).filter(is_active=True)

    if category in ('project_type', 'project_status'):
        field = 'type' if category == 'project_type' else 'status'
        counts = _meta_counts(projects, field)
    else:
        task_counts = _meta_counts(tasks, 'status')
        sub_counts = _meta_counts(subtasks, 'status')

    items = []
    for v in LookupValue.objects.filter(category=category).order_by('id'):
        if category == 'task_status':
            t, s = task_counts.get(v.id, 0), sub_counts.get(v.id, 0)
            used = (t + s) > 0
            row = {'id': v.id, 'name': v.name, 'is_default': v.is_default,
                   'tasks_count': t, 'subtasks_count': s}
        else:
            n = counts.get(v.id, 0)
            used = n > 0
            row = {'id': v.id, 'name': v.name, 'is_default': v.is_default, 'projects_count': n}
        if used_only and not used:
            continue
        items.append(row)
    return items


class MetadataView(APIView):
    """Dropdown data + usage counts. Koi bhi logged-in user padh sakta hai (sirf GET)."""
    permission_classes = [IsAuthenticated]

    def get(self, request):
        user = request.user
        role = role_of(user)

        keys = [k for k, _, _ in METADATA_GROUPS]
        group = (request.query_params.get('group') or '').strip().lower()
        if group and group not in keys:
            raise APIError(f"Invalid group '{group}'. Valid groups: {', '.join(keys)}.",
                           status_code=400)

        # Client ko profiles nahi dikhte (company ke internal roles hain)
        if group == 'profiles' and role == 'Client':
            raise APIError('You do not have permission to view profiles.', status_code=403)

        used_only = (request.query_params.get('used') or '').strip().lower() in ('1', 'true', 'yes')

        result = []
        for key, name, endpoint in METADATA_GROUPS:
            if group and key != group:
                continue
            if key == 'profiles' and role == 'Client':
                continue
            items = (_meta_profiles(user, role, used_only) if key == 'profiles'
                     else _meta_lookup(user, key, used_only))
            result.append({'key': key, 'name': name, 'endpoint': endpoint,
                           'total_count': len(items), 'items': items})

        return Response({'groups': result})