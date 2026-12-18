import logging
from rest_framework import viewsets, permissions, status, filters
from rest_framework.decorators import action
from rest_framework.response import Response
from django_filters.rest_framework import DjangoFilterBackend
from django.shortcuts import get_object_or_404
from apps.applications.models import Application, ApplicationStatusHistory, InterviewRound
from .serializers import (
    ApplicationSerializer, 
    ApplicationApplySerializer, 
    ApplicationTransitionSerializer,
    ApplicationStatusUpdateSerializer,
    InterviewRoundSerializer,
)
from services.application_service import ApplicationService
from permissions.roles import IsRecruiter, IsCandidate
from utils.pagination import StandardResultsSetPagination
from utils.tenant import get_tenant_applications_qs

logger = logging.getLogger(__name__)

class ApplicationViewSet(viewsets.ModelViewSet):
    """
    Applicant Tracking System (ATS) Endpoints.
    """
    queryset = Application.objects.all()
    serializer_class = ApplicationSerializer
    pagination_class = StandardResultsSetPagination
    filter_backends = [DjangoFilterBackend, filters.SearchFilter, filters.OrderingFilter]
    
    filterset_fields = ['job', 'stage', 'is_active']
    search_fields = ['candidate__user__email', 'job__title']
    ordering_fields = ['match_score', 'created_at']
    ordering = ['-match_score']

    def get_permissions(self):
        if self.action == 'apply':
            permission_classes = [IsCandidate]
        elif self.action in ['transition_stage', 'shortlist', 'reject', 'update_status', 'interview_round']:
            permission_classes = [IsRecruiter]
        else:
            permission_classes = [permissions.IsAuthenticated]
        return [permission() for permission in permission_classes]

    def get_queryset(self):
        return get_tenant_applications_qs(self.request.user)

    @action(detail=False, methods=['post'], serializer_class=ApplicationApplySerializer)
    def apply(self, request):
        """Candidate applies for a job."""
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        
        candidate = getattr(request.user, 'candidate_profile', None)
        if not candidate:
            return Response({"error": "Candidate profile not found."}, status=status.HTTP_400_BAD_REQUEST)

        if not candidate.resume or not candidate.resume.name:
            return Response({"error": "Please upload your resume in your Profile before applying."}, status=status.HTTP_400_BAD_REQUEST)
        
        try:
            # Pass all validated data to the service
            application = ApplicationService.apply_for_job(
                job_id=serializer.validated_data['job_id'],
                candidate_id=candidate.id,
                mobile_number=serializer.validated_data['mobile_number'],
                current_ctc=serializer.validated_data['current_ctc'],
                expected_ctc=serializer.validated_data['expected_ctc'],
                notice_period=serializer.validated_data['notice_period'],
                current_location=serializer.validated_data['current_location'],
                preferred_locations=serializer.validated_data['preferred_locations'],
                key_skills=serializer.validated_data['key_skills'],
                date_of_birth=serializer.validated_data['date_of_birth'],
                note_to_recruiter=serializer.validated_data.get('note_to_recruiter'),
                cover_letter=serializer.validated_data.get('cover_letter', ''),
                screening_answers=serializer.validated_data.get('screening_answers', [])
            )
            return Response(ApplicationSerializer(application).data, status=status.HTTP_201_CREATED)
        except Exception as e:
            import logging, traceback
            logger = logging.getLogger(__name__)
            logger.error(f"[JOB_APPLICATION_ERROR] Application submission failed: {str(e)}\n{traceback.format_exc()}")
            return Response({"error": str(e)}, status=status.HTTP_400_BAD_REQUEST)

    @action(detail=True, methods=['post'], serializer_class=ApplicationTransitionSerializer)
    def transition_stage(self, request, pk=None):
        """Recruiter moves candidate to a different ATS stage."""
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        
        try:
            application = ApplicationService.transition_stage(
                application_id=pk,
                to_stage=serializer.validated_data['to_stage'],
                notes=serializer.validated_data.get('notes', ''),
                user=request.user
            )
            return Response(ApplicationSerializer(application).data)
        except Exception as e:
            return Response({"error": str(e)}, status=status.HTTP_400_BAD_REQUEST)

    @action(detail=True, methods=['post'])
    def reject(self, request, pk=None):
        """Quick action to reject a candidate."""
        notes = request.data.get('notes', 'Candidate rejected after review.')
        application = ApplicationService.transition_stage(pk, Application.ApplicationStage.SYSTEM_REJECTED, notes, request.user)
        application.is_active = False
        application.rejection_reason = notes
        application.save()
        return Response({'status': 'Candidate rejected'})

    @action(detail=True, methods=['post'], serializer_class=ApplicationStatusUpdateSerializer)
    def update_status(self, request, pk=None):
        """
        Update the standardized recruitment stage / sub-status and tracking
        fields on an application, logging an ApplicationStatusHistory record.
        """
        application = self.get_object()
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        previous_stage = application.recruitment_stage
        previous_sub_status = application.sub_status

        if 'stage' in data:
            application.recruitment_stage = data['stage']
        if 'sub_status' in data:
            application.sub_status = data['sub_status']
        if 'reason' in data:
            application.reason = data['reason']
        if 'follow_up_date' in data:
            application.follow_up_date = data['follow_up_date']

        for field in (
            'offered_ctc', 'offer_release_date', 'expected_joining_date',
            'actual_joining_date', 'replacement_expiry_date',
        ):
            if field in data:
                setattr(application, field, data[field])

        application.save()

        # Persist the rejection / on-hold / backout reason into the history
        # remarks so it is permanently visible in the timeline.
        remarks = data.get('remarks', '') or data.get('reason', '')

        ApplicationStatusHistory.objects.create(
            application=application,
            previous_stage=previous_stage,
            previous_sub_status=previous_sub_status,
            new_stage=application.recruitment_stage,
            new_sub_status=application.sub_status,
            remarks=remarks,
            follow_up_date=application.follow_up_date,
            created_by=request.user,
            updated_by=request.user,
        )

        return Response(ApplicationSerializer(application).data)

    @action(detail=True, methods=['post'], serializer_class=InterviewRoundSerializer)
    def interview_round(self, request, pk=None):
        """Add a new interview round, or update an existing one for an application."""
        application = self.get_object()
        interview_round_id = request.data.get('interview_round_id')

        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        if interview_round_id:
            interview_round = get_object_or_404(
                InterviewRound.objects.filter(application=application),
                id=interview_round_id,
            )
            for field, value in data.items():
                setattr(interview_round, field, value)
            interview_round.updated_by = request.user
            interview_round.save()
            response_status = status.HTTP_200_OK
        else:
            interview_round = InterviewRound.objects.create(
                application=application,
                created_by=request.user,
                updated_by=request.user,
                **data,
            )
            response_status = status.HTTP_201_CREATED

        return Response(InterviewRoundSerializer(interview_round).data, status=response_status)
