from rest_framework.permissions import BasePermission, SAFE_METHODS

NO_PERMISSION = "You don't have permission to perform this action."
CLIENT_ROLE = 'Client'


def role_of(user):
    return user.profiles.name if getattr(user, 'profiles', None) else None


class IsNotClient(BasePermission):
    """Client ko is URL se door rakhta hai (jaise internal comments)."""
    message = NO_PERMISSION

    def has_permission(self, request, view):
        return role_of(request.user) != CLIENT_ROLE


class RoleWritePermission(BasePermission):
    """Read (GET): any logged-in user. Client sirf wahan jahan client_can_read=True. Write: sirf write_roles."""
    message = NO_PERMISSION
    write_roles = ()
    client_can_read = False

    def has_permission(self, request, view):
        user = request.user
        if not user or not user.is_authenticated:
            return False
        role = role_of(user)
        if role == CLIENT_ROLE:
            return request.method in SAFE_METHODS and self.client_can_read
        if request.method in SAFE_METHODS:
            return True
        return role in self.write_roles

class PasswordResetPermission(RoleWritePermission):
    # HR abhi exclude hai — Manager se confirm hone ke baad 'Human Resource' add kar dena.
    write_roles = ('Super Admin', 'Admin')


class UserWritePermission(RoleWritePermission):
    write_roles = ('Super Admin', 'Admin', 'Human Resource')


class ProfileWritePermission(RoleWritePermission):      # profiles and lookups
    write_roles = ('Super Admin', 'Admin')


class ClientWritePermission(RoleWritePermission):       # OLD: Client table, to be removed
    write_roles = ('Super Admin', 'Admin', 'Manager')


class ProjectWritePermission(RoleWritePermission):
    write_roles = ('Super Admin', 'Admin', 'Manager')
    client_can_read = True

    def has_permission(self, request, view):
        if not super().has_permission(request, view):
            return False
        # Manager can edit (PATCH/PUT) but cannot create or delete a project
        if role_of(request.user) == 'Manager' and request.method in ('POST', 'DELETE'):
            return False
        return True