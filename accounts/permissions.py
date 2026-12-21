from rest_framework.permissions import BasePermission


class IsAdminUser(BasePermission):

    message = "You are not authorized to access the admin panel."

    def has_permission(self, request, view):

        return bool(
            request.user
            and request.user.is_authenticated
            and request.user.is_active
            and request.user.is_admin
        )