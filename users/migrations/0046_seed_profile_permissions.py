from django.contrib.auth.management import create_permissions
from django.db import migrations


# ---------------------------------------------------------------
# Chhote helper: ek model ki 4 default chaabiyan
# full('project') -> add_project, change_project, delete_project, view_project
# ---------------------------------------------------------------
def full(model):
    return [f'add_{model}', f'change_{model}', f'delete_{model}', f'view_{model}']


# ---------------------------------------------------------------
# Har profile ke gucchhe me kaun si chaabiyan (purane 22 codes ka naya roop)
# Super Admin yahan nahi hai, use code me hamesha sab milta hai.
# ---------------------------------------------------------------
PROJECT_EXTRA = ['change_project_all', 'assign_team_leader', 'assign_developers',
                 'view_project_team', 'view_dashboard', 'view_inactive_records']

PROFILE_PERMISSIONS = {
    'admin': (full('user') + full('profile') + full('lookupvalue') + full('project') + PROJECT_EXTRA
              + full('projecttask') + full('subtask') + full('taskcomment') + ['moderate_taskcomment']),

    'manager': (['view_user', 'view_lookupvalue', 'view_project', 'change_project',
                 'assign_team_leader', 'assign_developers', 'view_project_team', 'view_inactive_records']
                + full('projecttask') + full('subtask') + full('taskcomment') + ['moderate_taskcomment']),

    'team leader': (['view_user', 'view_lookupvalue', 'view_project', 'assign_developers']
                    + full('projecttask') + full('subtask') + full('taskcomment') + ['moderate_taskcomment']),

    'developer': (['view_lookupvalue', 'view_project', 'view_projecttask', 'view_subtask']
                  + full('taskcomment')),

    'client': ['view_lookupvalue', 'view_project', 'view_projecttask', 'view_subtask'],

    'human resource': ['view_user', 'view_profile', 'view_lookupvalue'],
}


def seed_permissions(apps, schema_editor):
    # Django apni Permission rows "post_migrate" me banata hai, yani migration ke BAAD.
    # Hume wo abhi chahiye, isliye pehle khud bana lete hain.
    app_config = apps.get_app_config('users')
    old_value = getattr(app_config, 'models_module', None)
    app_config.models_module = True          # create_permissions isi flag ko dekhta hai
    try:
        create_permissions(app_config, apps=apps, verbosity=0)
    finally:
        app_config.models_module = old_value

    Permission = apps.get_model('auth', 'Permission')
    Profile = apps.get_model('users', 'Profile')

    for profile in Profile.objects.all():
        names = PROFILE_PERMISSIONS.get((profile.name or '').lower())
        if not names:
            continue                          # custom profile ya Super Admin: kuch nahi jodna
        found = list(Permission.objects.filter(content_type__app_label='users', codename__in=names))
        missing = set(names) - {p.codename for p in found}
        if missing:
            raise RuntimeError(f'Permission rows nahi mili: {sorted(missing)}')
        profile.permissions.add(*found)       # pehle se ho to dobara nahi judta


class Migration(migrations.Migration):

    dependencies = [
        ('users', '0045_alter_project_options_alter_taskcomment_options_and_more'),
        ('contenttypes', '0002_remove_content_type_name'),
        ('auth', '0012_alter_user_first_name_max_length'),
    ]

    operations = [
        migrations.RunPython(seed_permissions, migrations.RunPython.noop),
    ]