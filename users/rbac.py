"""
users/rbac.py  (POORI FILE REPLACE)

"Kaun kya kar sakta hai" ka faisla yahin hota hai.

    asli permission = user ke PROFILE ke gucchhe (Profile.permissions) me Django Permission hai ya nahi
    Super Admin     = hamesha sab kuch

Locked cheezein (dusre ka password reset, secondary email, permission dena, project share, hard delete)
kisi profile ko di hi nahi ja sakti. Wo sirf Super Admin ke liye hain.

Views me abhi bhi can(user, 'tasks.create') likha hai. Wo purana naam hai, andar se
user.has_perm('users.add_projecttask') chalta hai.
"""
from django.contrib.auth.backends import BaseBackend
from django.contrib.auth.models import Permission

from .exceptions import APIError

SUPER_ADMIN = 'Super Admin'


def role_of(user):
    return user.profiles.name if getattr(user, 'profiles', None) else None


# ---------------------------------------------------------------
# Purana code -> naya Django permission.
# None = koi profile ko ye haq nahi milta, sirf Super Admin (locked).
# ---------------------------------------------------------------
OLD_TO_NEW = {
    'users.create': 'users.add_user',
    'users.update': 'users.change_user',
    'users.delete': 'users.delete_user',
    'users.reset_password': None,                 # sirf Super Admin
    'users.manage_secondary_email': None,         # sirf Super Admin
    'profiles.manage': 'users.change_profile',
    'clients.manage': 'users.change_client',                      # purani Client table hat gayi
    'projects.create': 'users.add_project',
    'projects.update_basic': 'users.change_project',
    'projects.update_all': 'users.change_project_all',
    'projects.delete': 'users.delete_project',
    'projects.assign_team_leader': 'users.assign_team_leader',
    'projects.assign_developers': 'users.assign_developers',
    'tasks.create': 'users.add_projecttask',
    'tasks.update': 'users.change_projecttask',
    'comments.create': 'users.add_taskcomment',
    'comments.moderate': 'users.moderate_taskcomment',
    'team.view': 'users.view_project_team',
    'dashboard.overview': 'users.view_dashboard',
    'records.see_inactive': 'users.view_inactive_records',
    'permissions.grant': None,                    # sirf Super Admin
    'projects.share': None,                       # sirf Super Admin
}


def can(user, code):
    """if can(request.user, 'tasks.create'): ...  (purana naam, andar naya Django permission)"""
    if not user or not getattr(user, 'is_authenticated', False):
        return False
    if role_of(user) == SUPER_ADMIN:
        return True                               # Super Admin: sab kuch, locked wale bhi
    new = OLD_TO_NEW.get(code)
    if new is None:
        return False                              # locked ya anjaan code: Super Admin ke alawa kisi ko nahi
    return user.has_perm(new)                     # Django ka asli sawal: "is user ke profile ke gucchhe me ye chaabi hai?"


def require(user, code, message=None):
    if not can(user, code):
        raise APIError(message or "You don't have permission to perform this action.", status_code=403)


# ---------------------------------------------------------------
# Chowkidaar: Django ko batata hai ki permission profile ke gucchhe se leni hai
# (settings.py me AUTHENTICATION_BACKENDS me 'users.rbac.ProfilePermissionBackend')
# ---------------------------------------------------------------
class ProfilePermissionBackend(BaseBackend):
    """User ke PROFILE ke gucchhe me chaabi hai ya nahi. Login / password yahan nahi, wo pehle jaisa chalega."""

    def get_all_permissions(self, user_obj, obj=None):
        # inactive ya anonymous ko kuch nahi
        if not getattr(user_obj, 'is_active', False) or not getattr(user_obj, 'is_authenticated', False):
            return set()

        # Ek request me ek hi baar DB jao: pehli baar nikalo, user object par yaad rakho
        cached = getattr(user_obj, '_profile_perm_cache', None)
        if cached is not None:
            return cached

        profile = getattr(user_obj, 'profiles', None)
        if profile is None:
            found = Permission.objects.none()           # profile hi nahi to kuch nahi
        elif profile.name == SUPER_ADMIN:
            found = Permission.objects.all()            # Super Admin: master key
        else:
            found = profile.permissions.all()           # baaki: apne profile ka gucchha

        # "users.add_project" jaisa text (app_label.codename), Django isi format me poochta hai
        perms = {f'{app}.{code}' for app, code in found.values_list('content_type__app_label', 'codename')}
        user_obj._profile_perm_cache = perms
        return perms

    def has_perm(self, user_obj, perm, obj=None):
        if not getattr(user_obj, 'is_active', False):
            return False
        if role_of(user_obj) == SUPER_ADMIN:
            return True                                  # Super Admin ke liye hamesha True
        return perm in self.get_all_permissions(user_obj)