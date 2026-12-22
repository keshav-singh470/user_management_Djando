"""
users/permission_views.py  (NAYI FILE)

Permissions aur project-access dene / lene ke APIs.

  GET   /api/permissions/                         -> saari permissions ki list
  GET   /api/auth/permissions/                    -> meri asli permissions + mere project-access
  GET/PATCH/PUT /api/profiles/<id>/permissions/   -> profile ke default permissions (sirf Super Admin)
  GET/PATCH     /api/users/<id>/permissions/      -> ek user ki extra permissions
  GET/POST      /api/projects/<id>/access/        -> project-access dekhna / dena
  DELETE        /api/projects/<id>/access/<user_id>/ -> project-access wapas lena
"""
from datetime import timedelta

from django.db import transaction
from django.utils import timezone
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework import status

from .access import LEVELS, active_shares, project_level, visible_projects, visible_users
from .exceptions import APIError
from .models import Profile, Project, ProfilePermission, ProjectAccess, User, UserPermission
from .permissions import NO_PERMISSION
from .rbac import (DEFAULTS, NEVER_DELEGATE, PERMISSIONS, SUPER_ADMIN, can, effective_permissions,
                   grantable_by, profile_codes, role_of)
from .views import log_activity
from django.contrib.auth.models import Permission


# ---------------- chhote helpers ----------------

def _who(user):
    if not user:
        return None
    return {'id': user.id, 'name': f'{user.first_name} {user.last_name}'.strip() or user.email,
            'role': role_of(user)}


def _codes(value, field):
    """['users.update', ...] ko check karta hai. Galat code par saaf message."""
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(c, str) for c in value):
        raise APIError(f'{field} must be a list of permission codes, for example ["users.update"].')
    bad = [c for c in value if c not in PERMISSIONS]
    if bad:
        raise APIError(f"Unknown permission: {', '.join(bad)}.", hint='See all codes: GET /api/permissions/')
    return list(dict.fromkeys(value))


def _expiry(data):
    """days nahi diya to None = 'jab tak Super Admin wapas na le'."""
    days = data.get('days')
    if days in (None, ''):
        return None
    if isinstance(days, bool) or not str(days).isdecimal() or not 1 <= int(days) <= 365:
        raise APIError('days must be a whole number from 1 to 365. Leave it out to keep it until you remove it.')
    return timezone.now() + timedelta(days=int(days))


def _is_super_admin(user):
    return role_of(user) == SUPER_ADMIN


# ---------------- 1. catalog aur meri permissions ----------------

# Catalog me sirf kaam ke models dikhte hain (Django ke andar ke models nahi)
CATALOG_MODELS = ['user', 'profile', 'lookupvalue', 'project', 'projecttask', 'subtask', 'taskcomment']


class PermissionCatalogView(APIView):
    """GET /api/permissions/ -> model wise saari chaabiyan (id ke saath) aur wo kin profiles me hain. Sirf Super Admin."""
    permission_classes = [IsAuthenticated]

    def get(self, request):
        if not _is_super_admin(request.user):
            raise APIError(NO_PERMISSION, status_code=403)

        perms = (Permission.objects
                 .filter(content_type__app_label='users', content_type__model__in=CATALOG_MODELS)
                 .select_related('content_type')
                 .prefetch_related('profiles')          # ek hi extra query me saare profiles
                 .order_by('id'))

        grouped = {model: [] for model in CATALOG_MODELS}   # model ke hisaab se dabbe
        for p in perms:
            grouped[p.content_type.model].append({
                'id': p.id,
                'codename': p.codename,
                'name': p.name,
                'profiles': sorted(x.name for x in p.profiles.all() if x.name),   # ye chaabi kin kin ke gucchhe me hai
            })
        return Response({'models': [{'model': model, 'permissions': rows} for model, rows in grouped.items()]})


class MyPermissionView(APIView):
    """GET /api/auth/permissions/ -> frontend isse button dikhata / chhupata hai."""
    permission_classes = [IsAuthenticated]

    def get(self, request):
        shares = active_shares(request.user).select_related('project')
        return Response({
            'role': role_of(request.user),
            'permissions': sorted(effective_permissions(request.user)),
            'project_access': [{'project': {'id': s.project_id, 'title': s.project.title},
                                'level': s.level, 'expires_at': s.expires_at} for s in shares],
        })


# ---------------- 2. profile ke default permissions (sirf Super Admin) ----------------

class ProfilePermissionView(APIView):
    """
    GET   /api/profiles/<id>/permissions/ -> is profile ke default permissions
    PATCH {"add": ["users.update"], "remove": ["tasks.create"]}
    PUT   {"permissions": ["users.update", ...]}   (poori list replace; system profile par khaali list = code defaults)
    """
    permission_classes = [IsAuthenticated]

    def _profile(self, request, pk):
        if not _is_super_admin(request.user):
            raise APIError('Only a Super Admin can see or change profile permissions.', status_code=403)
        profile = Profile.objects.filter(pk=pk).first()
        if profile is None:
            raise APIError(f'Profile with id {pk} is not available.', status_code=404,
                           hint='Use GET /api/profiles/ to see valid ids.')
        if (profile.name or '').lower() == 'super admin':
            raise APIError('Super Admin always has every permission.')
        return profile

    def _payload(self, profile):
        saved = ProfilePermission.objects.filter(profile=profile).exists()
        return {'profile': {'id': profile.id, 'name': profile.name},
                'permissions': sorted(profile_codes(profile)),
                'using_code_defaults': not saved and (profile.name or '').lower() in DEFAULTS}

    @transaction.atomic
    def _save(self, request, profile, codes):
        before = profile_codes(profile)
        ProfilePermission.objects.filter(profile=profile).delete()
        ProfilePermission.objects.bulk_create([ProfilePermission(profile=profile, code=c) for c in sorted(codes)])
        after = profile_codes(profile)
        if before == after:
            return Response({'message': 'No changes detected. Data is already up to date.', **self._payload(profile)})
        added, removed = sorted(after - before), sorted(before - after)
        log_activity(request.user, 'updated',
                     f'Changed default permissions of profile "{profile.name}": '
                     f'+[{", ".join(added)}] -[{", ".join(removed)}]')
        return Response({'message': 'Profile permissions updated.', **self._payload(profile)})

    def get(self, request, pk):
        return Response(self._payload(self._profile(request, pk)))

    def patch(self, request, pk):
        profile = self._profile(request, pk)
        add, remove = _codes(request.data.get('add'), 'add'), _codes(request.data.get('remove'), 'remove')
        if not add and not remove:
            raise APIError('Send "add" or "remove", for example {"add": ["users.update"]}.')
        if set(add) & set(remove):
            raise APIError('The same permission is in both add and remove.')
        return self._save(request, profile, (profile_codes(profile) | set(add)) - set(remove))

    def put(self, request, pk):
        profile = self._profile(request, pk)
        if 'permissions' not in request.data:
            raise APIError('PUT also needs: permissions.')
        return self._save(request, profile, set(_codes(request.data.get('permissions'), 'permissions')))


# ---------------- 3. ek user ki extra permissions ----------------

class UserPermissionView(APIView):
    """
    GET   /api/users/<id>/permissions/
    PATCH {"grant": ["users.update"], "deny": ["users.delete"], "clear": ["tasks.create"],
           "days": 7, "reason": "HR cover"}
      grant = extra dena, deny = profile se milti permission cheenna, clear = exception hatana
      days nahi diya to jab tak hatao nahi.
    """
    permission_classes = [IsAuthenticated]

    def _target(self, request, pk):
        actor = request.user
        if not (_is_super_admin(actor) or can(actor, 'permissions.grant')):
            raise APIError('You do not have permission to manage user permissions.', status_code=403)
        if not visible_users(actor).filter(pk=pk, is_active=True).exists():
            raise APIError('User not found.', status_code=404)
        target = User.objects.get(pk=pk)
        if role_of(target) == SUPER_ADMIN:
            raise APIError('Super Admin always has every permission.')
        if not _is_super_admin(actor):
            if target.pk == actor.pk:
                raise APIError('You cannot change your own permissions.', status_code=403)
            if role_of(target) == 'Admin':
                raise APIError("Only a Super Admin can change an Admin's permissions.", status_code=403)
        return target

    def _payload(self, target):
        now = timezone.now()
        target._perm_cache = None                      # taaza hisaab
        rows = target.extra_permissions.select_related('granted_by').order_by('code')
        return {
            'user': _who(target),
            'profile_defaults': sorted(profile_codes(target.profiles)),
            'exceptions': [{'code': r.code, 'effect': r.effect, 'expires_at': r.expires_at,
                            'expired': bool(r.expires_at and r.expires_at <= now),
                            'reason': r.reason or None, 'granted_by': _who(r.granted_by)} for r in rows],
            'effective': sorted(effective_permissions(target)),
        }

    def get(self, request, pk):
        return Response(self._payload(self._target(request, pk)))

    @transaction.atomic
    def patch(self, request, pk):
        target = self._target(request, pk)
        data = request.data
        grant, deny, clear = (_codes(data.get(k), k) for k in ('grant', 'deny', 'clear'))
        if not (grant or deny or clear):
            raise APIError('Send at least one of: grant, deny, clear.')
        if len(grant) + len(deny) + len(clear) != len(set(grant) | set(deny) | set(clear)):
            raise APIError('The same permission is listed more than once.')
        if not _is_super_admin(request.user):
            not_allowed = sorted((set(grant) | set(deny) | set(clear)) - grantable_by(request.user))
            if not_allowed:
                raise APIError('You can only manage permissions that you have yourself. '
                               f"Not allowed: {', '.join(not_allowed)}.", status_code=403)
        expires = _expiry(data)
        reason = str(data.get('reason') or '').strip()[:200]
        for effect, codes in (('allow', grant), ('deny', deny)):
            for code in codes:
                UserPermission.objects.update_or_create(
                    user=target, code=code,
                    defaults={'effect': effect, 'expires_at': expires, 'reason': reason,
                              'granted_by': request.user})
        if clear:
            UserPermission.objects.filter(user=target, code__in=clear).delete()
        until = expires.strftime('%Y-%m-%d') if expires else 'until removed'
        log_activity(request.user, 'granted',
                     f'Permissions of {target.email}: give [{", ".join(grant)}], deny [{", ".join(deny)}], '
                     f'clear [{", ".join(clear)}] ({until})')
        return Response({'message': 'Permissions updated.', **self._payload(target)})


# ---------------- 4. project-access (share) ----------------

def _can_share(actor):
    return _is_super_admin(actor) or can(actor, 'projects.share')


def _find_user(value):
    """id (12) ya email dono chalte hain."""
    if isinstance(value, bool) or value in (None, ''):
        raise APIError('user is required, for example {"user": 12} or {"user": "manager@example.com"}.')
    if isinstance(value, int) or (isinstance(value, str) and value.strip().isdecimal()):
        user = User.objects.filter(pk=int(value)).first()
    elif isinstance(value, str):
        user = User.objects.filter(email__iexact=value.strip()).first()
    else:
        raise APIError('user must be a user id or an email.')
    if user is None:
        raise APIError('User not found.', status_code=404)
    return user


def _share_row(row):
    now = timezone.now()
    return {'user': _who(row.user), 'level': row.level, 'expires_at': row.expires_at,
            'expired': bool(row.expires_at and row.expires_at <= now), 'note': row.note or None,
            'granted_by': _who(row.granted_by), 'given_at': row.created_at}


class ProjectAccessView(APIView):
    """
    GET  /api/projects/<id>/access/ -> is project par kis kis ko access mila hai
    POST /api/projects/<id>/access/ {"user": 12, "level": "full", "days": 7, "note": "A on leave"}
         level: view = sirf dekhna | edit = kaam (tasks, comments, files, status) | full = project ke saare fields bhi
    """
    permission_classes = [IsAuthenticated]

    def _project(self, request, pk):
        actor = request.user
        if not _can_share(actor):
            raise APIError('Only a Super Admin (or a user the Super Admin has allowed) can manage project access.',
                           status_code=403)
        project = Project.objects.filter(pk=pk, is_active=True).first()
        if project is None or (not _is_super_admin(actor) and not visible_projects(actor).filter(pk=pk).exists()):
            raise APIError('Project not found.', status_code=404)
        return project

    def get(self, request, pk):
        project = self._project(request, pk)
        rows = project.shares.filter(revoked_at__isnull=True).select_related('user', 'granted_by').order_by('-id')
        return Response({'project': {'id': project.id, 'title': project.title},
                         'access': [_share_row(r) for r in rows]})

    @transaction.atomic
    def post(self, request, pk):
        project = self._project(request, pk)
        data = request.data
        level = str(data.get('level') or '').strip().lower()
        if level not in LEVELS:
            raise APIError('level must be view, edit or full.')
        target = _find_user(data.get('user'))
        if not target.is_active or target.status != 'Active':
            raise APIError('This user is inactive.')
        role = role_of(target)
        if role is None:
            raise APIError('This user has no profile.')
        if role == SUPER_ADMIN:
            raise APIError('Super Admin already has full access.')
        if role == 'Client':
            raise APIError('A Client cannot be given project access this way.')
        if target.pk == request.user.pk:
            raise APIError('You cannot give access to yourself.', status_code=403)
        if not _is_super_admin(request.user) and LEVELS.get(project_level(request.user, project), 0) < LEVELS[level]:
            raise APIError(f'You cannot give more access than you have on this project ({level} is too high).',
                           status_code=403)

        expires = _expiry(data)
        note = str(data.get('note') or '').strip()[:200]
        row = ProjectAccess.objects.filter(project=project, user=target, revoked_at__isnull=True).first()
        created = row is None
        if created:
            row = ProjectAccess(project=project, user=target)
        row.level, row.expires_at, row.note, row.granted_by = level, expires, note, request.user
        row.save()
        until = expires.strftime('%Y-%m-%d') if expires else 'until removed'
        log_activity(request.user, 'granted',
                     f'Gave {target.email} {level} access to project "{project.title}" ({until})', project=project)
        return Response({'message': 'Access given.' if created else 'Access updated.',
                         'project': {'id': project.id, 'title': project.title}, **_share_row(row)},
                        status=status.HTTP_201_CREATED if created else status.HTTP_200_OK)


class ProjectAccessRemoveView(ProjectAccessView):
    """DELETE /api/projects/<id>/access/<user_id>/ -> access wapas (turant band)."""
    http_method_names = ['delete', 'options']

    @transaction.atomic
    def delete(self, request, pk, user_id):
        project = self._project(request, pk)
        row = project.shares.filter(user_id=user_id, revoked_at__isnull=True).select_related('user').first()
        if row is None:
            raise APIError('This user has no access on this project.', status_code=404)
        row.revoked_at, row.revoked_by = timezone.now(), request.user
        row.save()
        log_activity(request.user, 'revoked', f'Took back project access of {row.user.email}', project=project)
        return Response({'message': 'Access removed.', 'user_id': user_id})