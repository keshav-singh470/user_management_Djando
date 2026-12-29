"""
users/migrations/0050_seed_issue_status.py  (NAYI FILE)

Issue ke teen default status LookupValue me daalti hai: Open, In Progress, Resolved.
is_default=True hone se ye API se update ya delete nahi ho sakte.
Dobara chalane par duplicate nahi banta (pehle dekhti hai, phir banati hai).
"""
from django.db import migrations

CATEGORY = 'issue_status'
STATUSES = ['Open', 'In Progress', 'Resolved']


def seed_issue_status(apps, schema_editor):
    LookupValue = apps.get_model('users', 'LookupValue')
    for name in STATUSES:
        # naam ki spelling/case se fark nahi, isliye iexact
        row = LookupValue.objects.filter(category=CATEGORY, name__iexact=name).first()
        if row is None:
            LookupValue.objects.create(category=CATEGORY, name=name, is_default=True)
        elif not row.is_default:
            row.is_default = True              # pehle se bana tha to bhi system value bana do
            row.save(update_fields=['is_default'])


class Migration(migrations.Migration):

    dependencies = [
        ('users', '0049_alter_lookupvalue_category'),
    ]

    operations = [
        # wapas (reverse) par kuch nahi: Issue in status ko PROTECT se pakde ho sakte hain
        migrations.RunPython(seed_issue_status, migrations.RunPython.noop),
    ]