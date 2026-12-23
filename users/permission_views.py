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

from .access import LEVELS, active_shares, project_level, visible_projects
from .exceptions import APIError
from .models import Profile, Project, ProjectAccess, User
from .permissions import NO_PERMISSION
from .rbac import SUPER_ADMIN, can, role_of
from .views import log_activity
from django.contrib.auth.models import Permission


# ---------------- chhote helpers ----------------

def _who(user):
    if not user:
        return None
    return {'id': user.id, 'name': f'{user.first_name} {user.last_name}'.strip() or user.email,
            'role': role_of(user)}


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

        # ---- filter 1: ?model=project  ya  ?model=project,subtask ----
        models = CATALOG_MODELS
        model_q = request.query_params.get('model')
        if model_q:
            wanted = [m.strip().lower() for m in model_q.split(',') if m.strip()]
            bad = [m for m in wanted if m not in CATALOG_MODELS]
            if bad:
                raise APIError(f"Unknown model: {', '.join(bad)}. Valid: {', '.join(CATALOG_MODELS)}.")
            models = wanted

        perms = (Permission.objects
                 .filter(content_type__app_label='users', content_type__model__in=models)
                 .select_related('content_type')
                 .prefetch_related('profiles')
                 .order_by('id'))

        # ---- filter 2: ?profile=9  ya  ?profile=Developer ----
        profile_q = request.query_params.get('profile')
        profile = None
        if profile_q:
            if profile_q.isdecimal():
                profile = Profile.objects.filter(pk=int(profile_q)).first()
            else:
                profile = Profile.objects.filter(name__iexact=profile_q.strip()).first()
            if profile is None:
                raise APIError('Profile not found.', status_code=404)
            if (profile.name or '').lower() != 'super admin':
                perms = perms.filter(profiles=profile)       # sirf is profile ke gucchhe ki chaabiyan

        grouped = {model: [] for model in models}            # model ke hisaab se dabbe
        for p in perms:
            grouped[p.content_type.model].append({
                'id': p.id,
                'codename': p.codename,
                'name': p.name,
                'profiles': sorted(x.name for x in p.profiles.all() if x.name),
            })

        rows = [{'model': m, 'permissions': r} for m, r in grouped.items()]
        if profile:
            rows = [x for x in rows if x['permissions']]     # profile filter me khali model chhupa do
        return Response({'models': rows})


class MyPermissionView(APIView):
    """GET /api/auth/permissions/ -> frontend isse button dikhata / chhupata hai (model wise)."""
    permission_classes = [IsAuthenticated]

    def get(self, request):
        user = request.user
        everything = _is_super_admin(user)
        if everything:
            perms = Permission.objects.filter(content_type__app_label='users',
                                              content_type__model__in=CATALOG_MODELS)
        elif user.profiles_id:
            perms = user.profiles.permissions.filter(content_type__app_label='users',
                                                     content_type__model__in=CATALOG_MODELS)
        else:
            perms = Permission.objects.none()

        models = {}                                   # {"project": ["add_project", "view_project"], ...}
        for p in perms.select_related('content_type').order_by('id'):
            models.setdefault(p.content_type.model, []).append(p.codename)

        shares = active_shares(user).select_related('project')
        return Response({
            'role': role_of(user),
            'all_permissions': everything,            # True = Super Admin, sab kuch
            'permissions': models,
            'project_access': [{'project': {'id': s.project_id, 'title': s.project.title},
                                'level': s.level, 'expires_at': s.expires_at} for s in shares],
        })


# ---------------- 2. profile ke gucchhe me chaabi jodna / hatana (sirf Super Admin) ----------------

def _perm_ids(values, field):
    """[12, "view_project", "users.add_subtask"] ko chaabiyon ki id ke set me badalta hai.
    id ya codename dono chalte hain. Catalog me jo nahi, wo galat maani jayegi."""
    if values is None:
        return set()
    if not isinstance(values, list):
        raise APIError(f'{field} must be a list of permission ids or names, for example [12, "view_project"].')
    catalog = Permission.objects.filter(content_type__app_label='users', content_type__model__in=CATALOG_MODELS)
    by_id = {p.id: p for p in catalog}
    by_code = {p.codename: p for p in catalog}

    found, bad = set(), []
    for item in values:
        perm = None
        if isinstance(item, int) and not isinstance(item, bool):
            perm = by_id.get(item)
        elif isinstance(item, str):
            text = item.strip()
            if text.startswith('users.'):
                text = text[len('users.'):]                 # "users.add_project" bhi chalega
            perm = by_id.get(int(text)) if text.isdecimal() else by_code.get(text)
        if perm is None:
            bad.append(item)
        else:
            found.add(perm.id)
    if bad:
        raise APIError(f"Unknown permission: {', '.join(str(b) for b in bad)}.")
    return found


class ProfilePermissionView(APIView):
    """
    GET   /api/profiles/<id>/permissions/ -> is profile ke gucchhe me kaun si chaabiyan (model wise)
    PATCH {"add": [12, "view_project"], "remove": ["delete_project"]}
    PUT   {"permissions": [12, "view_project", ...]}   (poora gucchha replace)
    """
    permission_classes = [IsAuthenticated]

    def _profile(self, request, pk):
        if not _is_super_admin(request.user):
            raise APIError('Only a Super Admin can see or change profile permissions.', status_code=403)
        profile = Profile.objects.filter(pk=pk).first()
        if profile is None:
            raise APIError(f'Profile with id {pk} is not available.', status_code=404,
                           hint='Use GET /api/profiles/ to see valid ids.')
        return profile

    def _block_super_admin(self, profile):
        if (profile.name or '').lower() == 'super admin':
            raise APIError('Super Admin always has every permission.')

    def _payload(self, profile):
        if (profile.name or '').lower() == 'super admin':
            return {'profile': {'id': profile.id, 'name': profile.name}, 'all_permissions': True}
        perms = list(profile.permissions.filter(content_type__app_label='users',
                                                content_type__model__in=CATALOG_MODELS)
                     .select_related('content_type').order_by('id'))
        grouped = {}
        for p in perms:
            grouped.setdefault(p.content_type.model, []).append(
                {'id': p.id, 'codename': p.codename, 'name': p.name})
        return {'profile': {'id': profile.id, 'name': profile.name},
                'total': len(perms),
                'models': [{'model': m, 'permissions': rows} for m, rows in grouped.items()]}

    @transaction.atomic
    def _save(self, request, profile, new_ids):
        before = set(profile.permissions.values_list('id', flat=True))
        if before == new_ids:
            return Response({'message': 'No changes detected. Data is already up to date.', **self._payload(profile)})
        profile.permissions.set(new_ids)                    # gucchha naye hisaab se
        names = lambda ids: ', '.join(sorted(Permission.objects.filter(id__in=ids).values_list('codename', flat=True)))
        log_activity(request.user, 'updated',
                     f'Changed permissions of profile "{profile.name}": '
                     f'+[{names(new_ids - before)}] -[{names(before - new_ids)}]')
        return Response({'message': 'Profile permissions updated.', **self._payload(profile)})

    def get(self, request, pk):
        return Response(self._payload(self._profile(request, pk)))

    def patch(self, request, pk):
        profile = self._profile(request, pk)
        self._block_super_admin(profile)
        add, remove = _perm_ids(request.data.get('add'), 'add'), _perm_ids(request.data.get('remove'), 'remove')
        if not add and not remove:
            raise APIError('Send "add" or "remove", for example {"add": ["view_project"]}.')
        if add & remove:
            raise APIError('The same permission is in both add and remove.')
        current = set(profile.permissions.values_list('id', flat=True))
        return self._save(request, profile, (current | add) - remove)

    def put(self, request, pk):
        profile = self._profile(request, pk)
        self._block_super_admin(profile)
        if 'permissions' not in request.data:
            raise APIError('PUT also needs: permissions.')
        return self._save(request, profile, _perm_ids(request.data.get('permissions'), 'permissions'))



# ---------------- 3. project-access (share) ----------------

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