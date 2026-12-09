from django.db.models import Q

from .models import Project, ProjectTask, SubTask
from .permissions import role_of
from .models import User

FULL_ACCESS_ROLES = ('Super Admin', 'Admin')

def visible_users(user):
    """Users this viewer may see."""
    role = role_of(user)
    if role == 'Super Admin':
        return User.objects.all()
    hidden = ('Super Admin',) if role == 'Admin' else ('Super Admin', 'Admin')
    return User.objects.exclude(profiles__name__in=hidden)


def visible_projects(user):
    """Projects this user may see. Every list and detail view starts from this."""
    role = role_of(user)
    if role in FULL_ACCESS_ROLES:
        return Project.objects.all()
    if role == 'Manager':
        return Project.objects.filter(assigned_manager=user)          # only an Admin creates projects
    if role == 'Client':
        return Project.objects.filter(client=user)
    if role == 'Team Leader':
        # naye mapping model se: project tabhi dikhega jab active assignment ho
        return Project.objects.filter(
            team_leader_assignments__team_leader=user,
            team_leader_assignments__is_active=True).distinct()
    if role == 'Developer':
        return Project.objects.filter(
            tasks__developer_assignments__developer=user,
            tasks__developer_assignments__is_active=True,
            tasks__is_active=True).distinct()
    return Project.objects.none()


def visible_tasks(user):
    """Tasks this user may see."""
    role = role_of(user)
    tasks = ProjectTask.objects.filter(project__is_active=True)
    if role in FULL_ACCESS_ROLES:
        return tasks
    if role in ('Manager', 'Client'):
        return tasks.filter(project__in=visible_projects(user))
    if role == 'Team Leader':
        return tasks.filter(project__in=visible_projects(user)).filter(
            Q(created_by=user) |
            Q(developer_assignments__developer=user, developer_assignments__is_active=True)
        ).distinct()
    if role == 'Developer':
        return tasks.filter(
            developer_assignments__developer=user,
            developer_assignments__is_active=True).distinct()
    return ProjectTask.objects.none()


def visible_subtasks(user):
    """SubTasks this user may see."""
    role = role_of(user)
    subtasks = SubTask.objects.filter(task__is_active=True, task__project__is_active=True)
    if role in FULL_ACCESS_ROLES:
        return subtasks
    if role in ('Manager', 'Client', 'Team Leader'):
        return subtasks.filter(task__in=visible_tasks(user))
    if role == 'Developer':
        return subtasks.filter(assigned_developer=user)
    return SubTask.objects.none()