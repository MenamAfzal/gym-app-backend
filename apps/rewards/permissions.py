"""
Reward Engine Permissions
"""
from rest_framework import permissions
from apps.users.models import UserRole


class IsRewardAdminOrManager(permissions.BasePermission):
    """
    Allows access to Platform Admins, Gym Owners, Gym Managers, and superusers.
    """
    def has_permission(self, request, view):
        if not request.user or not request.user.is_authenticated:
            return False
        if request.user.is_superuser or getattr(request.user, 'is_staff', False):
            return True
        user_role = getattr(request.user, 'role', '')
        if user_role == UserRole.GYM_MANAGER:
            resource = getattr(view, 'permission_resource', None)
            if not resource:
                view_name = view.__class__.__name__.lower()
                if 'rule' in view_name:
                    resource = 'rules'
                elif 'catalog' in view_name or 'store' in view_name:
                    resource = 'store_items'
                elif 'wallet' in view_name or 'transaction' in view_name or 'point' in view_name:
                    resource = 'points'
                elif 'redemption' in view_name:
                    resource = 'redemptions'
                elif 'badge' in view_name:
                    resource = 'badges'
                elif 'tier' in view_name:
                    resource = 'tiers'
                elif 'analytics' in view_name:
                    resource = 'analytics'
                elif 'referral' in view_name:
                    resource = 'referrals'
                else:
                    resource = 'programs'

            if request.method in permissions.SAFE_METHODS:
                action = 'view'
            elif resource == 'points':
                action = 'grant_points'
            elif resource == 'redemptions':
                action = 'fulfill' if request.method == 'POST' else 'edit'
            elif request.method in ['PUT', 'PATCH']:
                action = 'edit'
            elif request.method == 'DELETE':
                action = 'delete'
            else:
                action = 'create'

            from apps.users.permission_service import PermissionService
            return PermissionService.has_permission(request.user, 'rewards', resource, action)

        return user_role in [
            UserRole.PLATFORM_ADMIN,
            UserRole.GYM_OWNER,
            'gym_admin',
            'admin',
            'owner'
        ]


class IsRewardStaffOrAdmin(permissions.BasePermission):
    """
    Allows access to Platform Admins, Gym Owners, Gym Managers (subject to ManagerPermissionPolicy),
    Front Desk Staff, and superusers/staff.
    """
    def has_permission(self, request, view):
        if not request.user or not request.user.is_authenticated:
            return False
        if request.user.is_superuser or getattr(request.user, 'is_staff', False):
            return True
        user_role = getattr(request.user, 'role', '')
        if user_role == UserRole.GYM_MANAGER:
            return IsRewardAdminOrManager().has_permission(request, view)
        return user_role in [
            UserRole.PLATFORM_ADMIN,
            UserRole.GYM_OWNER,
            UserRole.FRONT_DESK,
            'gym_admin',
            'admin',
            'owner',
            'front_desk_manager'
        ]


class IsRewardClient(permissions.BasePermission):
    """
    Allows access to authenticated clients within their tenant context.
    """
    def has_permission(self, request, view):
        return bool(request.user and request.user.is_authenticated)
