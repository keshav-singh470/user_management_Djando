import os

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from users.models import Profile, User, UserCommunication


def ensure_primary_contact(user):
    """User ka ek active primary contact row ho (email zaroori, phone optional). Pehle se hai to kuch nahi."""
    contacts = user.communications.filter(is_active=True)
    if contacts.filter(is_primary=True).exists():
        return

    row = contacts.filter(email__iexact=user.email).first()
    if row is None:
        # ye email kisi aur user ke active row me ho to naya row mat banao (unique rule tootega)
        if UserCommunication.objects.filter(email__iexact=user.email, is_active=True).exists():
            return
        phone = user.phone
        if phone and UserCommunication.objects.filter(phone=phone, is_active=True).exists():
            phone = None      # phone kisi aur ke paas hai to yahan khaali chhodo
        row = UserCommunication(user=user, email=user.email, phone=phone)
    row.is_primary = True
    row.save()


class Command(BaseCommand):
    help = "Create the first Super Admin from environment variables if none exists."

    @transaction.atomic
    def handle(self, *args, **options):
        # Do nothing if a Super Admin already exists
        if User.objects.filter(profiles__name='Super Admin').exists():
            self.stdout.write("Super Admin already exists. Nothing to do.")
            return

        email = os.getenv('SUPERADMIN_EMAIL')
        password = os.getenv('SUPERADMIN_PASSWORD')
        if not email or not password:
            raise CommandError("SUPERADMIN_EMAIL and SUPERADMIN_PASSWORD must be set.")

        profile = Profile.objects.filter(name='Super Admin').first()
        if not profile:
            raise CommandError("Profile 'Super Admin' not found. Run migrations first.")

        # A user with this email may already exist (for example created by
        # createsuperuser without a profile): promote it and reset its password.
        user = User.objects.filter(email__iexact=email).first()
        if user:
            user.profiles = profile
            user.is_staff = True
            user.is_superuser = True
            user.is_active = True
            user.set_password(password)
            user.save()
            ensure_primary_contact(user)
            self.stdout.write(self.style.SUCCESS(f"Existing user promoted to Super Admin: {email}"))
            return

        user = User.objects.create_superuser(
            username=email, email=email, password=password, profiles=profile
        )
        ensure_primary_contact(user)
        self.stdout.write(self.style.SUCCESS(f"Super Admin created: {email}"))