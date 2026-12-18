from django.contrib import admin
from .models import Application, ApplicationStatusHistory, InterviewRound


@admin.register(Application)
class ApplicationAdmin(admin.ModelAdmin):
    list_display = ('candidate', 'job', 'stage', 'recruitment_stage', 'sub_status', 'created_at')
    list_filter = ('stage', 'recruitment_stage', 'sub_status', 'created_at')
    search_fields = ('candidate__full_name', 'candidate__user__email', 'job__title')


@admin.register(ApplicationStatusHistory)
class ApplicationStatusHistoryAdmin(admin.ModelAdmin):
    list_display = (
        'application', 'previous_stage', 'previous_sub_status',
        'new_stage', 'new_sub_status', 'updated_by', 'created_at',
    )
    list_filter = ('new_stage', 'new_sub_status', 'created_at')
    search_fields = (
        'application__candidate__full_name',
        'application__candidate__user__email',
        'application__job__title',
    )
    readonly_fields = ('created_at', 'updated_at')


@admin.register(InterviewRound)
class InterviewRoundAdmin(admin.ModelAdmin):
    list_display = (
        'application', 'round_name', 'interview_type', 'interview_date',
        'mode', 'status', 'result', 'created_at',
    )
    list_filter = ('status', 'result', 'mode', 'created_at')
    search_fields = (
        'application__candidate__full_name',
        'application__candidate__user__email',
        'application__job__title',
        'round_name',
    )
    readonly_fields = ('created_at', 'updated_at')
