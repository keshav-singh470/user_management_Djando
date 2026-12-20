"""
users/permissions.py  (POORI FILE REPLACE)

Pehle yahan roles hardcode the (write_roles = ('Super Admin', 'Admin')).
Ab har class bas itna batati hai: "ye method chalane ke liye kaun si permission chahiye".
Permission rbac.py se aati hai (profile defaults + user extra).
"""
from rest_framework.permissions import BasePermission, SAFE_METHODS

from .rbac import can, role_of          # role_of yahin se milta rahe, taaki baaki files ke import na toote

NO_PERMISSION = "You don't have permission to perform this action."
CLIENT_ROLE = 'Client'


class IsNotClient(BasePermission):
    """Client ko is URL se door rakhta hai (jaise internal comments)."""
    message = NO_PERMISSION

    def has_permission(self, request, view):
        return role_of(request.user) != CLIENT_ROLE


class PermissionRequired(BasePermission):
    """
    Read (GET): koi bhi logged-in user. Client sirf wahan jahan client_can_read=True.
    Write: write_perms me us method ke liye likhi permissions me se koi ek honi chahiye.
    """
    message = NO_PERMISSION
    write_perms = {}            # {'POST': ('users.create',), 'PATCH': (...)}
    client_can_read = False

    def has_permission(self, request, view):
        user = request.user
        if not user or not user.is_authenticated:
            return False
        if request.method in SAFE_METHODS:
            return role_of(user) != CLIENT_ROLE or self.client_can_read
        return any(can(user, code) for code in self.write_perms.get(request.method, ()))


RoleWritePermission = PermissionRequired      # purana naam, agar kahin import ho


class PasswordResetPermission(PermissionRequired):
    write_perms = {'POST': ('users.reset_password',)}


class UserWritePermission(PermissionRequired):
    # PATCH me delete/restore (is_active) bhi aata hai, uska alag check view ke andar hai
    write_perms = {
        'POST': ('users.create',),
        'PATCH': ('users.update', 'users.delete'),
        'PUT': ('users.update', 'users.delete'),
        'DELETE': ('users.delete',),
    }


class ProfileWritePermission(PermissionRequired):      # profiles and lookups
    write_perms = {m: ('profiles.manage',) for m in ('POST', 'PATCH', 'PUT', 'DELETE')}


class ClientWritePermission(PermissionRequired):       # OLD: Client table, to be removed
    write_perms = {m: ('clients.manage',) for m in ('POST', 'PATCH', 'PUT', 'DELETE')}


class ProjectWritePermission(PermissionRequired):
    client_can_read = True
    write_perms = {
        'POST': ('projects.create',),
        'PATCH': ('projects.update_basic', 'projects.update_all'),
        'PUT': ('projects.update_basic', 'projects.update_all'),
        'DELETE': ('projects.delete',),
    }