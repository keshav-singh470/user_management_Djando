"""
users/migrations/0051_seed_issue_permissions.py  (NAYI FILE)

1. 'QA Tester' profile banati hai (is_default=True: system profile, API se edit/delete nahi).
2. Issue ki chaabiyan profiles ke gucchhe me baanti hai:
     Admin          : add, change, delete, view
     Manager        : view
     Team Leader    : view
     Developer      : view, change      (change se wo apne issue ka status badal sakta hai)
     QA Tester      : user, profile, lookup, project, task, sub-task, comment, issue, client ki saari chaabiyan
Dobara chalane par duplicate nahi banta. Custom profiles aur Super Admin ko haath nahi lagati.
"""
from django.contrib.auth.management import create_permissions
from django.db import migrations

QA_PROFILE = 'QA Tester'

PROFILE_PERMISSIONS = {
    'admin': ['add_issue', 'change_issue', 'delete_issue', 'view_issue'],
    'manager': ['view_issue'],
    'team leader': ['view_issue'],
    'developer': ['view_issue', 'change_issue'],
}

# QA Tester ko in models ki SAARI chaabiyan (add / change / delete / view + custom wali)
QA_MODELS = ['user', 'profile', 'lookupvalue', 'project', 'projecttask',
             'subtask', 'taskcomment', 'issue', 'client']


def seed_issue_permissions(apps, schema_editor):
    Profile = apps.get_model('users', 'Profile')
    Permission = apps.get_model('auth', 'Permission')

    # Naye model (Issue) ki chaabiyan abhi tak bani na ho (khali database) to pehle bana lo
    app_config = apps.get_app_config('users')
    old_value = getattr(app_config, 'models_module', None)
    app_config.models_module = True
    try:
        create_permissions(app_config, apps=apps, verbosity=0)
    finally:
        app_config.models_module = old_value

    # QA Tester profile (pehle se ho to wahi use hoga)
    Profile.objects.get_or_create(name=QA_PROFILE, defaults={'is_default': True})

    for profile in Profile.objects.all():
        if (profile.name or '').lower() == 'qa tester':
            qa_perms = list(Permission.objects.filter(
                content_type__app_label='users', content_type__model__in=QA_MODELS))
            profile.permissions.add(*qa_perms)
            continue
        names = PROFILE_PERMISSIONS.get((profile.name or '').lower())
        if not names:
            continue                                  # Super Admin, HR, Client, Standard, custom: koi badlaav nahi
        found = list(Permission.objects.filter(content_type__app_label='users', codename__in=names))
        missing = set(names) - {p.codename for p in found}
        if missing:
            raise RuntimeError(f'Permission rows missing: {sorted(missing)}')
        profile.permissions.add(*found)               # add() duplicate nahi banata


class Migration(migrations.Migration):

    dependencies = [
        ('users', '0050_seed_issue_status'),
        ('contenttypes', '0002_remove_content_type_name'),
        ('auth', '0012_alter_user_first_name_max_length'),
    ]

    operations = [
        migrations.RunPython(seed_issue_permissions, migrations.RunPython.noop),
    ]