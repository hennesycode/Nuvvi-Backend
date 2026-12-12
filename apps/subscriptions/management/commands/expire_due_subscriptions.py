from django.core.management.base import BaseCommand

from apps.subscriptions.services import expire_due_subscriptions


class Command(BaseCommand):
    help = "Transition expired subscriptions after the five-day grace period."

    def handle(self, *args, **options):
        expired_ids = expire_due_subscriptions()
        self.stdout.write(self.style.SUCCESS(f"Expired {len(expired_ids)} subscription(s)."))
