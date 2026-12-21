from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework import status, viewsets
from .models import AssessmentSession
from .serializers import AssessmentSessionSerializer
from apps.core.permissions import EnforcesManagerPermission
from apps.scheduling.permissions import IsGymStaffOrOwner as IsStaffUser, IsClient as IsClientUser
from apps.users.models import User


class AssessmentSessionAPIView(APIView):
    permission_app = 'client_assessments'
    permission_resource = 'assessments'
    permission_classes = [IsAuthenticated, IsStaffUser, EnforcesManagerPermission]

    def get(self, request):
        """
        Staff Can see all AssessmentSessions of one user
        List all assessment sessions of the logged-in user.
        """
        user = request.query_params.get('user')
        user = User.objects.filter(email=user).first()
        sessions = AssessmentSession.objects.filter(user=user).order_by('-created_at')
        serializer = AssessmentSessionSerializer(sessions, many=True, context={'request': request})
        return Response(serializer.data)

    def post(self, request):
        """
        Create a new assessment session with sub-assessments.
        """
        if not isinstance(request.data, dict):
            return Response({"detail": "Invalid payload."}, status=status.HTTP_400_BAD_REQUEST)
        data = request.data.copy()
        user_ref = data.get('user')
        user = User.objects.filter(email=user_ref).first() if user_ref else None
        if not user:
            return Response({"user": ["Valid user email is required."]}, status=status.HTTP_400_BAD_REQUEST)
        data['user'] = user.id
        serializer = AssessmentSessionSerializer(data=data, context={'request': request})
        if serializer.is_valid():
            session = serializer.save(user=user, assigned_by=request.user)

            # Emit Rewards Event
            try:
                from apps.rewards.events import RewardEvent
                from apps.rewards.services import RewardEngineService

                tenant_id = getattr(session, 'tenant_id', None) or getattr(user, 'tenant_id', None)
                if tenant_id:
                    RewardEngineService.handle_event(RewardEvent.create_assessment_completed(
                        tenant_id=tenant_id,
                        user_id=session.user_id,
                        assessment_session_id=session.id,
                        user_level=session.user_level or ""
                    ))
            except Exception:
                pass

            return Response(serializer.data, status=status.HTTP_201_CREATED)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


class AssessmentSessionDetailAPIView(APIView):
    permission_app = 'client_assessments'
    permission_resource = 'assessments'
    permission_classes = [IsAuthenticated, IsStaffUser, EnforcesManagerPermission]

    def get_object(self, pk):
        try:
            return AssessmentSession.objects.get(pk=pk)
        except AssessmentSession.DoesNotExist:
            return None

    def delete(self, request, pk):
        session = self.get_object(pk)
        if session is None:
            return Response({"detail": "Not found AssessmentSession."}, status=status.HTTP_404_NOT_FOUND)
        session.assessments.all().delete()
        session.delete()
        return Response({"detail": "Assessment session deleted."}, status=status.HTTP_204_NO_CONTENT)



class LatestAssessmentSessionViewSet(viewsets.ModelViewSet):
    """

        Client Can view Latest Assessment Sessions

    """
    serializer_class = AssessmentSessionSerializer
    permission_classes = [IsAuthenticated, IsClientUser]

    def get_queryset(self):
        latest_session = (
            AssessmentSession.objects
            .filter(user=self.request.user)
            .order_by('-created_at')
            .first()
        )

        if latest_session:
            return AssessmentSession.objects.filter(id=latest_session.id).prefetch_related('assessments')
        return AssessmentSession.objects.none()

    def perform_create(self, serializer):
        session = serializer.save(user=self.request.user)

        # Emit Rewards Event
        try:
            from apps.rewards.events import RewardEvent
            from apps.rewards.services import RewardEngineService

            tenant_id = getattr(session, 'tenant_id', None) or getattr(self.request.user, 'tenant_id', None)
            if tenant_id:
                RewardEngineService.handle_event(RewardEvent.create_assessment_completed(
                    tenant_id=tenant_id,
                    user_id=session.user_id,
                    assessment_session_id=session.id,
                    user_level=session.user_level or ""
                ))
        except Exception:
            pass
