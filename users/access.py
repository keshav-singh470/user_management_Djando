"""
users/access.py  (POORI FILE REPLACE)

"Kiske data par" ka dayra (scope). Permission batati hai KYA kar sakta hai (rbac.py),
ye file batati hai KIS project / task par.

Naye rules:
  - Admin ka banaya project sirf wahi Admin dekhta hai. Dusra Admin tabhi jab Super Admin project-access de.
  - Super Admin ke banaye project par Admin pehle jaisa hi (limited).
  - Manager A ke tasks Manager B ko tab hi dikhenge jab Super Admin access de.
  - Access (share) ka din khatam / revoke hote hi band.
"""
from django.db.models import Q
from django.utils import timezone

from .models import Project, ProjectTask, SubTask, User, ProjectAccess, Issue, Profile, LookupValue
from .permissions import role_of
from .rbac import can

LEVELS = {'view': 1, 'edit': 2, 'full': 3}     # view < edit < full
QA_ROLE = 'QA Tester'      # profile ka naam yahi hona chahiye


def _other_qas(user):
    """Wo QA Testers jo main nahi hoon. Unke banaye records mujhse chhupenge."""
    return User.objects.filter(profiles__name=QA_ROLE).exclude(pk=user.pk)


# ---------------- project-access (share) ----------------

def active_shares(user):
    """Wo shares jo revoke nahi hue aur expire nahi hue (expiry request ke waqt check hoti hai)."""
    return ProjectAccess.objects.filter(user=user, revoked_at__isnull=True).filter(
        Q(expires_at__isnull=True) | Q(expires_at__gt=timezone.now()))


def shared_project_ids(user):
    return active_shares(user).values('project_id')


def shared_level(user, project):
    row = active_shares(user).filter(project=project).first()
    return row.level if row else None


def _higher(a, b):
    return a if LEVELS.get(a, 0) >= LEVELS.get(b, 0) else b


def project_level(user, project):
    """
    Is user ka is project par dayra: None (kuch nahi) / 'view' / 'edit' / 'full'.
      view = sirf dekh sakta hai
      edit = tasks, sub-tasks, comments, files + project ka status/description (Manager jaisa)
      full = project ke saare fields bhi (Admin jaisa)
    Asli power = dayra aur user ki apni permission me se jo kam ho (rbac.can).
    """
    role = role_of(user)
    if role == 'Super Admin':
        return 'full'
    base = None
    if role == 'Admin':
        creator = project.created_by
        creator_role = role_of(creator) if creator else None
        if creator and creator.pk != user.pk and creator_role == 'Admin':
            base = None                         # dusre Admin ka project: private
        elif creator_role == 'Super Admin':
            base = 'edit'                       # Super Admin ka project: limited (pehle jaisa)
        else:
            base = 'full'
    elif role == QA_ROLE:
        creator = project.created_by
        if creator and creator.pk != user.pk and role_of(creator) == QA_ROLE:
            base = None                          # dusre QA ka project: chhupa
        else:
            base = 'full'  
    elif role == 'Manager':
        base = 'edit' if project.assigned_manager_id == user.id else None
    elif role == 'Client':
        base = 'view' if project.client_id == user.id else None
    elif role == 'Team Leader':
        base = 'edit' if project.team_leader_assignments.filter(team_leader=user, is_active=True).exists() else None
    elif role == 'Developer':
        base = 'edit' if project.developer_assignments.filter(developer=user, is_active=True).exists() else None
    share = shared_level(user, project)
    if base is None and share is None:
        return None
    return _higher(base, share)


def can_write_project(user, project):
    """Project ke andar kaam (task, comment, file) karne ka dayra: view-only nahi."""
    return project_level(user, project) in ('edit', 'full')


# ---------------- visibility (kya dikhega) ----------------

def visible_users(user):
    """Users this viewer may see."""
    role = role_of(user)
    if role == 'Super Admin':
        return User.objects.all()
    hidden = ('Super Admin',) if role == 'Admin' else ('Super Admin', 'Admin')
    if role == QA_ROLE:
        return User.objects.exclude(profiles__name='Super Admin').exclude(created_by__in=_other_qas(user))
    return User.objects.exclude(profiles__name__in=hidden)


def visible_projects(user):
    """Projects this user may see."""
    role = role_of(user)
    shared = shared_project_ids(user)
    if role == 'Super Admin':
        return Project.objects.all()
    if role == QA_ROLE:
        return Project.objects.exclude(created_by__in=_other_qas(user))
    if role == 'Admin':
        # apna banaya + jo kisi aur Admin ne nahi banaya + jo Super Admin ne share kiya
        return Project.objects.filter(
            Q(created_by=user) | ~Q(created_by__profiles__name='Admin') | Q(pk__in=shared)).distinct()
    if role == 'Manager':
        base = Q(assigned_manager=user)
    elif role == 'Client':
        base = Q(client=user)
    elif role == 'Team Leader':
        base = Q(team_leader_assignments__team_leader=user, team_leader_assignments__is_active=True)
    elif role == 'Developer':
        base = Q(developer_assignments__developer=user, developer_assignments__is_active=True)
    else:
        return Project.objects.none()
    return Project.objects.filter(base | Q(pk__in=shared)).distinct()


def visible_tasks(user):
    """Tasks this user may see. Deleted project ke tasks nahi dikhenge."""
    role = role_of(user)
    shared = shared_project_ids(user)
    tasks = ProjectTask.objects.filter(project__is_active=True)
    if role == 'Super Admin':
        return tasks
    if role == QA_ROLE:
        return tasks.filter(project__in=visible_projects(user)).exclude(created_by__in=_other_qas(user))
    if role == 'Admin':
        return tasks.filter(project__in=visible_projects(user))
    if role == 'Manager':
        # owner_manager = jis Manager ne task banaya. Share mila to uske saare tasks dikhenge.
        return tasks.filter(project__in=visible_projects(user)).filter(
            Q(owner_manager__isnull=True) | Q(owner_manager=user) | Q(project__in=shared))
    if role == 'Client':
        return tasks.filter(project__in=visible_projects(user))
    if role == 'Team Leader':
        return tasks.filter(project__in=visible_projects(user)).filter(
            Q(team_leader=user) |
            Q(developer_assignments__developer=user, developer_assignments__is_active=True) |
            Q(project__in=shared)
        ).distinct()
    if role == 'Developer':
        return tasks.filter(
            Q(developer_assignments__developer=user, developer_assignments__is_active=True) |
            Q(project__in=shared)).distinct()
    return ProjectTask.objects.none()


def visible_subtasks(user):
    """SubTasks this user may see. Deleted task/project ke subtasks nahi dikhenge."""
    role = role_of(user)
    subtasks = SubTask.objects.filter(task__is_active=True, task__project__is_active=True)
    if role == 'Super Admin':
        return subtasks
    if role == QA_ROLE:
        return subtasks.filter(task__in=visible_tasks(user)).exclude(created_by__in=_other_qas(user))
    if role in ('Admin', 'Manager', 'Client', 'Team Leader'):
        return subtasks.filter(task__in=visible_tasks(user))
    if role == 'Developer':
        return subtasks.filter(
            Q(assigned_developer=user) | Q(task__project__in=shared_project_ids(user))).distinct()
    return SubTask.objects.none()


def visible_issues(user):
    """Issues jo is user ko dikh sakte hain. Hataye hue sub-task/task/project ke nahi."""
    role = role_of(user)
    issues = Issue.objects.filter(
        is_active=True, subtask__is_active=True,
        subtask__task__is_active=True, subtask__task__project__is_active=True)
    if role == 'Super Admin':
        return issues
    if role == 'Admin':
        return issues.filter(subtask__task__project__in=visible_projects(user))   # jo project dikhte hain unhi ke
    if role == 'Developer':
        return issues.filter(assigned_developer=user)        # sirf wahi jo mujhe mile
    if role == QA_ROLE:
        return issues.filter(subtask__in=visible_subtasks(user)).exclude(created_by__in=_other_qas(user))               # sirf wahi jo maine banaye
    if role in ('Manager', 'Team Leader'):
        return issues.filter(subtask__in=visible_subtasks(user))   # jo sub-task unhe dikhte hain
    return Issue.objects.none()


def can_see_inactive(user):
    """Soft-deleted records (?all=true / ?is_active=false): permission 'records.see_inactive'."""
    return can(user, 'records.see_inactive')


def visible_tl_assignments(project, user):
    """Project ke active TL. Manager ko purane Manager ke jode hue TL nahi dikhte."""
    links = project.team_leader_assignments.filter(is_active=True, team_leader__is_active=True)
    if role_of(user) == 'Manager':
        links = links.exclude(Q(created_by__profiles__name='Manager') & ~Q(created_by=user))
    return links.select_related('team_leader')

def visible_profiles(user):
    """Profiles jo is user ko dikhenge. QA ko dusre QA ke banaye profiles nahi dikhte."""
    if role_of(user) == QA_ROLE:
        return Profile.objects.exclude(created_by__in=_other_qas(user))
    return Profile.objects.all()


def visible_lookups(user):
    """Lookup values (project status/type, task status...) jo is user ko dikhenge."""
    if role_of(user) == QA_ROLE:
        return LookupValue.objects.exclude(created_by__in=_other_qas(user))
    return LookupValue.objects.all()