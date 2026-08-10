from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand

from bookings.models import LSAProfile, Parent, Skill

User = get_user_model()


class Command(BaseCommand):
    help = "Seeds the database with demo Parents, LSAs, and Skills for manual API testing."

    def handle(self, *args, **options):
        skill_names = ["Dyslexia Support", "ADHD Support", "Autism Support", "Speech Therapy"]
        skills = [Skill.objects.get_or_create(name=n)[0] for n in skill_names]

        if not Parent.objects.filter(user__username="demo_parent").exists():
            user = User.objects.create_user(username="demo_parent", password="demopass123")
            Parent.objects.create(
                user=user, full_name="Demo Parent", phone_number="+1-555-0100"
            )
            self.stdout.write(self.style.SUCCESS("Created demo_parent"))

        demo_lsas = [
            ("demo_lsa_1", "Priya Sharma", "35.00", [skills[0], skills[2]]),
            ("demo_lsa_2", "Marcus Lee", "42.00", [skills[1]]),
            ("demo_lsa_3", "Fatima Noor", "38.50", [skills[3], skills[0]]),
        ]
        for username, full_name, rate, lsa_skills in demo_lsas:
            if LSAProfile.objects.filter(user__username=username).exists():
                continue
            user = User.objects.create_user(username=username, password="demopass123")
            profile = LSAProfile.objects.create(
                user=user, full_name=full_name, hourly_rate=rate, is_active=True
            )
            profile.skills.set(lsa_skills)
            self.stdout.write(self.style.SUCCESS(f"Created {full_name}"))

        self.stdout.write(self.style.SUCCESS("Demo data seed complete."))
