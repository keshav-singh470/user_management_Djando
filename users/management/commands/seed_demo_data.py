"""
users/management/commands/seed_demo_data.py   (NAYI FILE)

Chalane ka tareeka:   python manage.py seed_demo_data

Ye command demo ke liye har role ke users, projects, tasks, sub-tasks, comments aur issues bana deti hai.
  - Dobara chalane par duplicate nahi banata (email / project title / issue title dekh kar skip karta hai).
  - Koi email nahi bhejta.
  - Har user ka password:  <email ka @ se pehle wala hissa>@123
    Jaise admin1.demo@example.com ka password  admin1.demo@123
"""
from datetime import timedelta

from django.contrib.auth.models import Permission
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from users.models import (
    Profile, User, UserCommunication, LookupValue, Project, ProjectTask, SubTask,
    ProjectTeamLeaderAssignment, ProjectDeveloperAssignment, TaskDeveloperAssignment,
    TaskComment, Issue,
)

DOMAIN = 'example.com'

# (key, first, last, profile, phone, company)
PEOPLE = [
    ('admin1',   'Aarav',  'Mehta',   'Admin',          '9300000001', None),
    ('admin2',   'Isha',   'Kapoor',  'Admin',          '9300000002', None),
    ('manager1', 'Rohit',  'Sharma',  'Manager',        '9300000003', None),
    ('hr1',      'Neha',   'Verma',   'Human Resource', '9300000004', None),
    ('client1',  'Karan',  'Malhotra', 'Client',        '9300000005', 'Malhotra Retail Pvt Ltd'),
    ('client2',  'Sana',   'Khan',    'Client',         '9300000006', 'Khan Finance Ltd'),
    ('tl1',      'Vikram', 'Singh',   'Team Leader',    '9300000011', None),
    ('tl2',      'Pooja',  'Nair',    'Team Leader',    '9300000012', None),
    ('tl3',      'Amit',   'Joshi',   'Team Leader',    '9300000013', None),
    ('tl4',      'Riya',   'Das',     'Team Leader',    '9300000014', None),
    ('tl5',      'Manoj',  'Rao',     'Team Leader',    '9300000015', None),
    ('dev1',     'Arjun',  'Patel',   'Developer',      '9300000021', None),
    ('dev2',     'Sneha',  'Iyer',    'Developer',      '9300000022', None),
    ('dev3',     'Rahul',  'Gupta',   'Developer',      '9300000023', None),
    ('dev4',     'Priya',  'Menon',   'Developer',      '9300000024', None),
    ('dev5',     'Deepak', 'Yadav',   'Developer',      '9300000025', None),
    ('dev6',     'Anjali', 'Bose',    'Developer',      '9300000026', None),
    ('dev7',     'Sahil',  'Chopra',  'Developer',      '9300000027', None),
    ('qa1',      'Tanya',  'Bhatt',   'QA Tester',      '9300000031', None),
    ('qa2',      'Nikhil', 'Pandey',  'QA Tester',      '9300000032', None),
]

# Project: kaun banata hai (by), client, manager, TLs, Developers
PROJECTS = [
    dict(title='E-Commerce Portal', type='Web App', status='In Progress', by='admin1',
         client='client1', manager='manager1', tls=['tl1', 'tl2'], devs=['dev1', 'dev2', 'dev3']),
    dict(title='Mobile Banking App', type='Mobile App', status='In Progress', by='admin2',
         client='client2', manager='manager1', tls=['tl3', 'tl4'], devs=['dev4', 'dev5']),
    dict(title='HR Management Portal', type='Web App', status='Pending', by='superadmin',
         client='client1', manager='manager1', tls=['tl5'], devs=['dev6', 'dev7']),
    # QA(1) aur QA(2) ke apne projects: ek dusre ko nahi dikhne chahiye
    dict(title='QA1 Internal Tool', type='Web App', status='In Progress', by='qa1',
         client='client1', manager='manager1', tls=['tl5'], devs=['dev1']),
    dict(title='QA2 Internal Tool', type='Web App', status='In Progress', by='qa2',
         client='client2', manager='manager1', tls=['tl4'], devs=['dev2']),
]

# Har project me 2 task, har task me 2 sub-task
TASKS = [
    ('Login and Signup', 'High',   ['UI design', 'API integration']),
    ('Dashboard',        'Medium', ['Charts', 'Testing']),
]
SUBTASK_STATUS = ['Completed', 'In Progress', 'Pending', 'In Progress']

# (project, sub-task number (0 se), QA, title, priority, status)
ISSUES = [
    ('E-Commerce Portal',   0, 'qa1', 'Signup form accepts empty email',   'High',   'Open'),
    ('E-Commerce Portal',   3, 'qa1', 'Chart not loading on mobile',       'Medium', 'In Progress'),
    ('QA1 Internal Tool',   0, 'qa1', 'Export button does nothing',        'Low',    'Resolved'),
    ('Mobile Banking App',  1, 'qa2', 'OTP screen crashes',                'High',   'Open'),
    ('QA2 Internal Tool',   0, 'qa2', 'Wrong date format in report',       'Medium', 'Resolved'),
    ('QA2 Internal Tool',   2, 'qa2', 'Login timeout is too short',        'Low',    'Open'),
]


def lookup(category, name):
    """Lookup value dhoondho, na mile to bana do (system value jaisa)."""
    obj = LookupValue.objects.filter(category=category, name__iexact=name).first()
    if obj is None:
        obj = LookupValue.objects.create(category=category, name=name, is_default=True)
    return obj


def make_client_profile():
    """Client profile na ho (jaise local DB me) to bana do: system profile + sirf 4 'dekhne' ki chaabiyan."""
    profile = Profile.objects.create(name='Client', is_default=True)
    codes = ['view_project', 'view_projecttask', 'view_subtask', 'view_taskcomment']
    perms = Permission.objects.filter(content_type__app_label='users', codename__in=codes)
    if perms.count() != len(codes):
        raise CommandError('Client ki chaabiyan nahi mili. Pehle migrate chalao.')
    profile.permissions.set(perms)
    return profile


class Command(BaseCommand):
    help = 'Demo data: har role ke users, projects, tasks, sub-tasks, comments aur issues.'

    @transaction.atomic
    def handle(self, *args, **options):
        superadmin = User.objects.filter(profiles__name='Super Admin').first()
        if superadmin is None:
            raise CommandError('Pehle Super Admin banao: python manage.py ensure_super_admin')

        users = {'superadmin': superadmin}
        credentials = []

        # ---------- 1. users ----------
        for key, first, last, profile_name, phone, company in PEOPLE:
            profile = Profile.objects.filter(name=profile_name).first()
            if profile is None and profile_name == 'Client':
                profile = make_client_profile()
            if profile is None:
                raise CommandError(f"Profile '{profile_name}' nahi mili. Pehle migrate chalao.")
            email = f'{key}.demo@{DOMAIN}'
            user = User.objects.filter(email__iexact=email).first()
            created = user is None
            if created:
                prefix = email.split('@')[0]
                user = User.objects.create_user(
                    username=email, email=email, password=f'{prefix}@123',
                    first_name=first, last_name=last, profiles=profile, phone=phone,
                    company_name=company, status='Active', created_by=superadmin)
                UserCommunication.objects.create(
                    user=user, email=email, phone=phone, is_primary=True, label='Work', created_by=superadmin)
            users[key] = user
            credentials.append((profile_name, email, f"{email.split('@')[0]}@123", 'new' if created else 'already there'))

        # ---------- 2. projects, tasks, sub-tasks ----------
        today = timezone.localdate()
        projects = {}
        for spec in PROJECTS:
            project = Project.objects.filter(title=spec['title'], is_active=True).first()
            projects[spec['title']] = project
            if project is not None:
                continue                                  # pehle se hai, dobara nahi banayenge

            by = users[spec['by']]
            manager = users[spec['manager']]
            # task/sub-task wahi banata hai jo project ka maalik hai (QA/Super Admin) warna Manager
            maker = by if spec['by'].startswith(('qa', 'superadmin')) else manager

            project = Project.objects.create(
                title=spec['title'],
                type=lookup('project_type', spec['type']),
                status=lookup('project_status', spec['status']),
                description=f"Demo project: {spec['title']}",
                date_of_completion=today + timedelta(days=90),
                client=users[spec['client']], assigned_manager=manager, created_by=by)
            projects[spec['title']] = project

            tls = [users[k] for k in spec['tls']]
            devs = [users[k] for k in spec['devs']]
            for tl in tls:
                ProjectTeamLeaderAssignment.objects.create(project=project, team_leader=tl, created_by=maker)
            for dev in devs:
                ProjectDeveloperAssignment.objects.create(project=project, developer=dev, created_by=maker)

            sub_no = 0
            for t_no, (task_title, priority, sub_titles) in enumerate(TASKS):
                task = ProjectTask.objects.create(
                    project=project, title=task_title, description=f'{task_title} module',
                    status=lookup('task_status', 'In Progress' if t_no == 0 else 'Pending'),
                    priority=priority, start_date=today, deadline_date=today + timedelta(days=30 * (t_no + 1)),
                    estimated_hours=40, team_leader=tls[t_no % len(tls)], owner_manager=manager, created_by=maker)
                task_devs = set()
                for s_title in sub_titles:
                    dev = devs[sub_no % len(devs)]
                    s_status = SUBTASK_STATUS[sub_no % len(SUBTASK_STATUS)]
                    SubTask.objects.create(
                        task=task, title=s_title, description=f'{s_title} for {task_title}',
                        status=lookup('task_status', s_status), assigned_developer=dev,
                        deadline_date=today + timedelta(days=15),
                        completion_date=today if s_status == 'Completed' else None, created_by=maker)
                    task_devs.add(dev)
                    sub_no += 1
                for dev in task_devs:
                    TaskDeveloperAssignment.objects.create(task=task, developer=dev, created_by=maker)
                TaskComment.objects.create(
                    task=task, user=tls[t_no % len(tls)], comment='Kaam shuru ho gaya hai.',
                    hours_spent=2, created_by=tls[t_no % len(tls)])

        # ---------- 3. issues ----------
        issue_count = 0
        for p_title, sub_index, qa_key, title, priority, status_name in ISSUES:
            if Issue.objects.filter(title=title).exists():
                continue
            project = projects.get(p_title)
            subtasks = list(SubTask.objects.filter(task__project=project).order_by('id')) if project else []
            if sub_index >= len(subtasks):
                continue
            subtask = subtasks[sub_index]
            Issue.objects.create(
                title=title, description=f'{title}. Steps: app kholo, ye kaam karke dekho.',
                status=lookup('issue_status', status_name), priority=priority,
                subtask=subtask, task=subtask.task, assigned_developer=subtask.assigned_developer,
                resolved_at=timezone.now() if status_name == 'Resolved' else None,
                email_notification=True, created_by=users[qa_key])
            issue_count += 1

        # ---------- 4. natija ----------
        self.stdout.write(self.style.SUCCESS('Demo data ready.'))
        self.stdout.write(f'{len(PEOPLE)} users, {len(PROJECTS)} projects, naye issues: {issue_count}\n')
        self.stdout.write(f"{'PROFILE':<16}{'EMAIL':<34}{'PASSWORD':<22}")
        for profile_name, email, password, note in credentials:
            self.stdout.write(f'{profile_name:<16}{email:<34}{password:<22}{note}')