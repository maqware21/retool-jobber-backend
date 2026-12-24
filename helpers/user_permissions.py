from rest_framework.permissions import BasePermission

from helpers.constants import USER_PERMISSIONS

# USER_PERMISSIONS index map:
#   0 → 'admin'
#   1 → 'customer'


class AdminPermission(BasePermission):
    """Grants access to admin-role users AND superadmins."""
    def has_permission(self, request, view):
        if not request.user or not request.user.is_authenticated:
            return False
        if request.user.is_superuser:
            return True
        return request.user.has_perm('users.' + USER_PERMISSIONS[0][0])


class CustomerPermission(BasePermission):
    """
    Grants access to customer-role users only, and refuses (HTTP 402) a
    customer whose tenant's subscription has no access when
    BILLING_ENFORCEMENT is 'on'.

    The subscription check applies only to a non-superuser, non-admin user
    who has a tenant, and is skipped for a view that sets
    `billing_lock_exempt = True`. In 'log' mode it only logs; in 'off' mode
    it does nothing and queries nothing.
    """
    def has_permission(self, request, view):
        user = request.user
        if not user or not user.is_authenticated:
            return False
        if not user.has_perm('users.' + USER_PERMISSIONS[1][0]):
            return False
        self._check_subscription(request, view, user)
        return True

    @staticmethod
    def _check_subscription(request, view, user):
        if getattr(view, 'billing_lock_exempt', False):
            return
        if user.is_superuser or user.has_perm('users.' + USER_PERMISSIONS[0][0]):
            return
        if user.tenant_id is None:
            return
        # Imported here: the billing app imports helpers at load time.
        from apps.billing.services.enforcement import enforce_for_request
        from helpers.billing_enforcement import MODE_OFF, get_enforcement_mode
        if get_enforcement_mode() == MODE_OFF:
            return
        enforce_for_request(request, user)


class AdminOrCustomerPermission(BasePermission):
    """Grants access to any authenticated role (admin, customer, or superadmin)."""
    def has_permission(self, request, view):
        if not request.user or not request.user.is_authenticated:
            return False
        if request.user.is_superuser:
            return True
        return (
            request.user.has_perm('users.' + USER_PERMISSIONS[0][0]) or
            request.user.has_perm('users.' + USER_PERMISSIONS[1][0])
        )


class SuperAdminPermission(BasePermission):
    def has_permission(self, request, view):
        return bool(request.user and request.user.is_superuser)


def method_permission_classes(permissions):
    """
    Decorator to override permission_classes on a per-method basis inside a view.

    Usage:
        @method_permission_classes([AdminPermission])
        def post(self, request):
            ...
    """
    def decorator(func):
        def _decorated(self, *args, **kwargs):
            self.permission_classes = permissions
            self.check_permissions(self.request)
            return func(self, *args, **kwargs)
        return _decorated
    return decorator
