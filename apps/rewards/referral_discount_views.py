from rest_framework import serializers, status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.core.permissions import HasAppPermission
from apps.rewards.models import TenantReferralDiscountConfig
from apps.rewards.referral_discount_service import ReferralDiscountService
from apps.scheduling.permissions import IsGymStaffOrOwner, IsOwnerOrManager
from apps.users.models import User, UserRole


class TenantReferralDiscountConfigSerializer(serializers.ModelSerializer):
    class Meta:
        model = TenantReferralDiscountConfig
        fields = [
            'id', 'is_enabled', 'discount_amount_per_referral',
            'currency', 'max_discount_amount', 'updated_at',
        ]
        read_only_fields = ['id', 'updated_at']


class ReferralDiscountConfigView(APIView):
    permission_app = 'rewards'
    permission_resource = 'referrals'
    permission_classes = [IsAuthenticated, HasAppPermission]

    def get(self, request):
        tenant = getattr(request, 'tenant', None) or getattr(request.user, 'tenant', None)
        config = ReferralDiscountService.get_or_create_config(tenant)
        return Response(TenantReferralDiscountConfigSerializer(config).data, status=status.HTTP_200_OK)

    def patch(self, request):
        tenant = getattr(request, 'tenant', None) or getattr(request.user, 'tenant', None)
        config = ReferralDiscountService.get_or_create_config(tenant)
        serializer = TenantReferralDiscountConfigSerializer(config, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(serializer.data, status=status.HTTP_200_OK)


class AssignReferrerView(APIView):
    """
    Staff links a referring member to a new member's account and recalculates
    the referring member's automatic stacked monthly discount.
    """
    permission_classes = [IsAuthenticated, IsGymStaffOrOwner]

    def post(self, request):
        tenant = getattr(request, 'tenant', None) or getattr(request.user, 'tenant', None)
        member_id = request.data.get('member_id') or request.data.get('client_id') or request.data.get('referee_id')
        referrer_id = request.data.get('referrer_id') or request.data.get('referring_member_id')
        referral_code = request.data.get('referral_code')

        if not member_id:
            return Response({'detail': 'member_id is required.'}, status=status.HTTP_400_BAD_REQUEST)
        if not referrer_id and not referral_code:
            return Response({'detail': 'referrer_id or referral_code is required.'}, status=status.HTTP_400_BAD_REQUEST)

        member = User.objects.filter(id=member_id, tenant=tenant).first()
        if not member:
            return Response({'detail': 'Member not found.'}, status=status.HTTP_404_NOT_FOUND)

        try:
            result = ReferralDiscountService.assign_referrer_to_member(
                tenant=tenant,
                member=member,
                referrer_id=referrer_id,
                referral_code=referral_code,
            )
            return Response(result, status=status.HTTP_200_OK)
        except ValueError as exc:
            return Response({'detail': str(exc)}, status=status.HTTP_400_BAD_REQUEST)


class ReferralDiscountStatusView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        tenant = getattr(request, 'tenant', None) or getattr(request.user, 'tenant', None)
        member_id = request.query_params.get('member_id') or request.query_params.get('client_id')
        if member_id and request.user.role != UserRole.CLIENT:
            target = User.objects.filter(id=member_id, tenant=tenant).first()
            if not target:
                return Response({'detail': 'Member not found.'}, status=status.HTTP_404_NOT_FOUND)
        else:
            target = request.user
        data = ReferralDiscountService.get_member_discount_status(target)
        return Response(data, status=status.HTTP_200_OK)
