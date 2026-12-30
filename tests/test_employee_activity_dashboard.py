import pytest
from datetime import timedelta
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.applications.models import Application, ApplicationStatusHistory
from apps.candidates.models import CandidateProfile
from apps.companies.models import Company, CompanyMember
from apps.jobs.models import Job


@pytest.fixture
def ea_setup(db):
    admin = User.objects.create_superuser(email='ea_admin@example.com', role=User.Role.SUPER_ADMIN)
    company = Company.objects.create(name='EA Co', slug='ea-co')
    CompanyMember.objects.create(user=admin, company=company, designation='Admin')

    garima = User.objects.create_user(
        email='garima@example.com',
        role=User.Role.RECRUITER,
        first_name='Garima',
        last_name='Sharma',
        recruiter_status=User.RecruiterStatus.ACTIVE,
    )
    CompanyMember.objects.create(user=garima, company=company, designation='Recruiter')

    rahul = User.objects.create_user(
        email='rahul@example.com',
        role=User.Role.RECRUITER,
        first_name='Rahul',
        last_name='Verma',
        recruiter_status=User.RecruiterStatus.ACTIVE,
    )

    job = Job.objects.create(company=company, created_by=garima, title='Engineer', status='ACTIVE')

    return {'admin': admin, 'garima': garima, 'rahul': rahul, 'job': job}


def _add_history(owner, job, days_ago, sub_status, stage, counter):
    cand_user = User.objects.create_user(
        email=f'cand_{counter}@example.com', role=User.Role.CANDIDATE
    )
    cand = CandidateProfile.objects.create(
        user=cand_user,
        full_name=cand_user.email,
        location='Test',
        uploaded_by=owner,
        created_by=owner,
    )
    CandidateProfile.objects.filter(pk=cand.pk).update(created_at=timezone.now() - timedelta(days=days_ago))
    app = Application.objects.create(job=job, candidate=cand)
    history = ApplicationStatusHistory.objects.create(
        application=app,
        previous_stage='SOURCED',
        new_stage=stage,
        new_sub_status=sub_status,
        updated_by=owner,
        created_by=owner,
    )
    ApplicationStatusHistory.objects.filter(pk=history.pk).update(
        created_at=timezone.now() - timedelta(days=days_ago)
    )
    return app


def _custom_url(start_iso, end_iso):
    return reverse('frontend:employee_activity_dashboard') + f'?range=custom&start_date={start_iso}&end_date={end_iso}'


@pytest.mark.django_db
def test_custom_date_range_filters_summary_and_log(ea_setup):
    admin = ea_setup['admin']
    garima = ea_setup['garima']
    job = ea_setup['job']

    SUB = Application.RecruitmentSubStatus
    STAGE = Application.RecruitmentStage

    _add_history(garima, job, 2, SUB.SHORTLISTED.value, STAGE.CLIENT_SCREENING.value, 1)
    _add_history(garima, job, 1, SUB.INTERVIEW_SCHEDULED.value, STAGE.INTERVIEW_PROCESS.value, 2)
    _add_history(garima, job, 10, SUB.JOINED.value, STAGE.JOINING_STATUS.value, 3)

    client = Client()
    client.force_login(admin)

    today = timezone.localtime(timezone.now()).date()
    start = (today - timedelta(days=3)).isoformat()
    end = today.isoformat()

    response = client.get(
        reverse('frontend:employee_activity_dashboard'),
        {'range': 'custom', 'start_date': start, 'end_date': end},
    )
    assert response.status_code == 200

    summary = {r['name']: r for r in response.context['summary_rows']}
    garima_row = summary['Garima Sharma']
    assert garima_row['total_actions'] == 2
    assert garima_row['shortlisted'] == 1
    assert garima_row['interview_scheduled'] == 1
    assert garima_row['joined'] == 0
    assert garima_row['cvs_added'] == 2

    log = response.context['activity_log']
    assert len(log) == 2
    assert all(row['employee_name'] == 'Garima Sharma' for row in log)


@pytest.mark.django_db
def test_custom_date_range_is_inclusive_of_end_date(ea_setup):
    admin = ea_setup['admin']
    garima = ea_setup['garima']
    job = ea_setup['job']

    SUB = Application.RecruitmentSubStatus
    STAGE = Application.RecruitmentStage

    _add_history(garima, job, 0, SUB.SHORTLISTED.value, STAGE.CLIENT_SCREENING.value, 1)

    client = Client()
    client.force_login(admin)

    today = timezone.localtime(timezone.now()).date()
    response = client.get(
        reverse('frontend:employee_activity_dashboard'),
        {'range': 'custom', 'start_date': today.isoformat(), 'end_date': today.isoformat()},
    )
    assert response.status_code == 200

    summary = {r['name']: r for r in response.context['summary_rows']}
    assert summary['Garima Sharma']['total_actions'] == 1


@pytest.mark.django_db
def test_custom_date_range_swaps_inverted_bounds(ea_setup):
    admin = ea_setup['admin']
    garima = ea_setup['garima']
    job = ea_setup['job']

    SUB = Application.RecruitmentSubStatus
    STAGE = Application.RecruitmentStage

    _add_history(garima, job, 2, SUB.SHORTLISTED.value, STAGE.CLIENT_SCREENING.value, 1)
    _add_history(garima, job, 1, SUB.INTERVIEW_SCHEDULED.value, STAGE.INTERVIEW_PROCESS.value, 2)

    client = Client()
    client.force_login(admin)

    today = timezone.localtime(timezone.now()).date()
    start = (today - timedelta(days=3)).isoformat()
    end = today.isoformat()

    response = client.get(
        reverse('frontend:employee_activity_dashboard'),
        {'range': 'custom', 'start_date': end, 'end_date': start},
    )
    assert response.status_code == 200

    summary = {r['name']: r for r in response.context['summary_rows']}
    assert summary['Garima Sharma']['total_actions'] == 2


@pytest.mark.django_db
def test_employee_filter_returns_only_that_employees_log(ea_setup):
    admin = ea_setup['admin']
    garima = ea_setup['garima']
    rahul = ea_setup['rahul']
    job = ea_setup['job']

    SUB = Application.RecruitmentSubStatus
    STAGE = Application.RecruitmentStage

    _add_history(garima, job, 1, SUB.SHORTLISTED.value, STAGE.CLIENT_SCREENING.value, 1)
    _add_history(rahul, job, 1, SUB.SHORTLISTED.value, STAGE.CLIENT_SCREENING.value, 2)

    client = Client()
    client.force_login(admin)

    response = client.get(
        reverse('frontend:employee_activity_dashboard'),
        {'employee': str(garima.id)},
    )
    assert response.status_code == 200

    log = response.context['activity_log']
    assert len(log) == 1
    assert log[0]['employee_name'] == 'Garima Sharma'


@pytest.mark.django_db
def test_single_click_json_endpoint(ea_setup):
    admin = ea_setup['admin']
    garima = ea_setup['garima']
    rahul = ea_setup['rahul']
    job = ea_setup['job']

    SUB = Application.RecruitmentSubStatus
    STAGE = Application.RecruitmentStage

    _add_history(garima, job, 1, SUB.SHORTLISTED.value, STAGE.CLIENT_SCREENING.value, 1)
    _add_history(rahul, job, 1, SUB.INTERVIEW_SCHEDULED.value, STAGE.INTERVIEW_PROCESS.value, 2)

    client = Client()
    client.force_login(admin)

    response = client.get(
        reverse('frontend:employee_activity_dashboard'),
        {'employee': str(garima.id), 'format': 'json'},
    )
    assert response.status_code == 200
    data = response.json()
    assert data['employee_id'] == str(garima.id)
    assert data['employee_name'] == 'Garima Sharma'
    assert len(data['rows']) == 1
    assert data['rows'][0]['employee_name'] == 'Garima Sharma'
    assert data['rows'][0]['candidate_url']


@pytest.mark.django_db
def test_dashboard_html_exposes_single_click_hooks(ea_setup):
    admin = ea_setup['admin']

    client = Client()
    client.force_login(admin)

    response = client.get(reverse('frontend:employee_activity_dashboard'))
    assert response.status_code == 200

    html = response.content.decode('utf-8')
    assert 'value="custom"' in html
    assert 'id="activity-log-body"' in html
    assert 'ea-summary-row' in html
    assert 'data-employee-id' in html
