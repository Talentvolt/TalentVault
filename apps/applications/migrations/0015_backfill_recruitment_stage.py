from django.db import migrations


# Mirrors apps.applications.models.LEGACY_STAGE_TO_RECRUITMENT_MAP. Inlined here
# so the migration stays self-contained and independent of future model changes.
LEGACY_STAGE_TO_RECRUITMENT_MAP = {
    "OPEN": ("SOURCED", "NEW"),
    "SYSTEM_SUBMITTED": ("SOURCED", "NEW"),
    "CLIENT_DUPLICATE": ("SOURCED", "DUPLICATE"),
    "SYSTEM_SELECTED": ("INTERNAL_SCREENING", "SUITABLE"),
    "AUTOMATION_SKIPPED": ("INTERNAL_SCREENING", "PENDING_REVIEW"),
    "SYSTEM_REJECTED": ("INTERNAL_SCREENING", "NOT_SUITABLE"),
    "HOLD": ("INTERNAL_SCREENING", "INTERNAL_ON_HOLD"),
    "SCREENING_FEEDBACK_PENDING": ("SHARED_WITH_CLIENT", "AWAITING_FEEDBACK"),
    "SCREENING_SELECT": ("CLIENT_SCREENING", "SHORTLISTED"),
    "SCREENING_REJECT": ("CLIENT_SCREENING", "CLIENT_REJECTED"),
    "INTERVIEW_SCHEDULE": ("INTERVIEW_PROCESS", "INTERVIEW_SCHEDULED"),
    "INTERVIEW_IN_PROCESS": ("INTERVIEW_PROCESS", "INTERVIEW_COMPLETED"),
    "INTERVIEW_SELECT": ("FINAL_DECISION", "FINAL_SELECTED"),
    "INTERVIEW_REJECT": ("INTERVIEW_PROCESS", "INTERVIEW_REJECTED"),
    "DOCUMENTATION_STAGE": ("OFFER_JOINING", "OFFER_RELEASED"),
    "NEGOTIATION_STAGE": ("OFFER_JOINING", "OFFER_PENDING"),
    "OFFER_STAGE": ("OFFER_JOINING", "OFFER_RELEASED"),
    "ACCEPTED": ("OFFER_JOINING", "OFFER_ACCEPTED"),
    "JOINING_CONFIRMATION_REQUESTED": ("JOINING_STATUS", "JOINING_DATE_PENDING"),
    "JOINING_CONFIRMATION_RECEIVED": ("JOINING_STATUS", "JOINING_DATE_CONFIRMED"),
    "JOINED": ("JOINING_STATUS", "JOINED"),
    "DROPOUT": ("JOINING_STATUS", "BACKED_OUT"),
    "RESIGNED": ("POST_JOINING", "REPLACEMENT_REQUIRED"),
    "RELIEVED": ("POST_JOINING", "SUCCESSFULLY_CLOSED"),
}


def backfill_recruitment_stage(apps, schema_editor):
    Application = apps.get_model('applications', 'Application')
    updates = []
    for app in Application.objects.all().iterator():
        recruitment_stage, sub_status = LEGACY_STAGE_TO_RECRUITMENT_MAP.get(
            app.stage, ("SOURCED", "NEW")
        )
        if app.recruitment_stage != recruitment_stage or app.sub_status != sub_status:
            app.recruitment_stage = recruitment_stage
            app.sub_status = sub_status
            updates.append(app)
        if len(updates) >= 500:
            Application.objects.bulk_update(updates, ['recruitment_stage', 'sub_status'])
            updates = []
    if updates:
        Application.objects.bulk_update(updates, ['recruitment_stage', 'sub_status'])


def reverse_backfill(apps, schema_editor):
    # Nothing to do: reverting the mapping is not meaningful for the legacy stage.
    pass


class Migration(migrations.Migration):

    dependencies = [
        ('applications', '0014_application_actual_joining_date_and_more'),
    ]

    operations = [
        migrations.RunPython(backfill_recruitment_stage, reverse_backfill),
    ]
