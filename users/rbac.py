"""
users/rbac.py  (NAYI FILE)

"Kaun kya kar sakta hai" ka faisla sirf yahin hota hai.

    asli permission = profile ke defaults + user ki extra (allow) - user ki deny
    Super Admin     = hamesha sab kuch

Locked cheezein (email badalna, profile badalna, hard delete, Admin/Super Admin par password reset)
yahan permission-code hi nahi hain, isliye koi unhe de bhi nahi sakta. Wo role-check se hi chalti hain.
"""
from django.db.models import Q
from django.utils import timezone

from .exceptions import APIError

SUPER_ADMIN = 'Super Admin'


def role_of(user):
    return user.profiles.name if getattr(user, 'profiles', None) else None


# ---------------------------------------------------------------
# Saari permissions (code: dikhane ka naam). Naya kaam aaye to yahan ek line jodo.
# ---------------------------------------------------------------
PERMISSIONS = {
    'users.create': 'Create users',
    'users.update': 'Update users (email and profile are always Super Admin only)',
    'users.delete': 'Delete / restore users',
    'users.reset_password': "Reset another user's password",
    'users.manage_secondary_email': 'Add, edit or remove secondary emails',
    'profiles.manage': 'Manage profiles and lookup values',
    'clients.manage': 'Create / update clients (old Client table)',
    'projects.create': 'Create projects',
    'projects.update_basic': 'Update project status, description and files',
    'projects.update_all': 'Update every project field',
    'projects.delete': 'Delete / restore projects',
    'projects.assign_team_leader': 'Assign Team Leaders',
    'projects.assign_developers': 'Assign Developers to a project',
    'tasks.create': 'Create tasks and sub-tasks',
    'tasks.update': 'Update every task / sub-task field',
    'comments.create': 'Comment on tasks',
    'comments.moderate': "Delete other people's comments",
    'team.view': 'View project teams and project activity',
    'dashboard.overview': 'View the projects overview dashboard',
    'records.see_inactive': 'See soft-deleted records (?all=true)',
    'permissions.grant': 'Give / take away user permissions (Super Admin can allow this)',
    'projects.share': 'Give / take away project access (Super Admin can allow this)',
}

# Ye do kisi aur ko aage dene ka haq nahi de sakte (sirf Super Admin deta hai)
NEVER_DELEGATE = {'permissions.grant', 'projects.share'}

# ---------------------------------------------------------------
# Profile ke default permissions = aaj ke rules (HR ko chhodkar: HR ab default me kuch nahi)
# Key profile ka naam lowercase me. Custom profile ke liye shuru me kuch nahi.
# ---------------------------------------------------------------
DEFAULTS = {
    'super admin': [],      # Super Admin ko list nahi chahiye, use sab milta hai
    'admin': [
        'users.create', 'users.update', 'users.delete', 'users.reset_password',
        'users.manage_secondary_email', 'profiles.manage', 'clients.manage',
        'projects.create', 'projects.update_basic', 'projects.update_all', 'projects.delete',
        'projects.assign_team_leader', 'projects.assign_developers',
        'tasks.create', 'tasks.update', 'comments.create', 'comments.moderate',
        'team.view', 'dashboard.overview', 'records.see_inactive',
    ],
    'human resource': [],
    'manager': [
        'clients.manage', 'projects.update_basic',
        'projects.assign_team_leader', 'projects.assign_developers',
        'tasks.create', 'tasks.update', 'comments.create', 'comments.moderate',
        'team.view', 'records.see_inactive',
    ],
    'team leader': [
        'projects.assign_developers', 'tasks.create', 'tasks.update',
        'comments.create', 'comments.moderate',
    ],
    'developer': ['comments.create'],
    'client': [],
}


def profile_codes(profile):
    """Ek profile ke default permissions.
    DB me rows hain to wahi; system profile ke rows nahi hain to upar wale DEFAULTS."""
    if profile is None:
        return set()
    from .models import ProfilePermission
    codes = set(ProfilePermission.objects.filter(profile=profile).values_list('code', flat=True))
    if not codes:
        codes = set(DEFAULTS.get((profile.name or '').lower(), ()))
    return codes & set(PERMISSIONS)


def effective_permissions(user):
    """User ki asli permissions. Ek request me ek hi baar DB jaata hai (user par cache)."""
    cached = getattr(user, '_perm_cache', None)
    if cached is not None:
        return cached
    if role_of(user) == SUPER_ADMIN:
        codes = set(PERMISSIONS)
    else:
        from .models import UserPermission
        codes = profile_codes(getattr(user, 'profiles', None))
        live = UserPermission.objects.filter(user=user).filter(
            Q(expires_at__isnull=True) | Q(expires_at__gt=timezone.now()))
        for row in live:
            if row.effect == 'allow':
                codes.add(row.code)
            else:
                codes.discard(row.code)
        codes &= set(PERMISSIONS)
    user._perm_cache = codes
    return codes


def can(user, code):
    """if can(request.user, 'tasks.create'): ..."""
    if not user or not getattr(user, 'is_authenticated', False):
        return False
    return code in effective_permissions(user)


def require(user, code, message=None):
    if not can(user, code):
        raise APIError(message or "You don't have permission to perform this action.", status_code=403)


def grantable_by(actor):
    """Actor kaun si permissions aage de/le sakta hai. Super Admin: sab. Delegate: jo khud ke paas hain (NEVER_DELEGATE chhodkar)."""
    if role_of(actor) == SUPER_ADMIN:
        return set(PERMISSIONS)
    return set(effective_permissions(actor)) - NEVER_DELEGATE