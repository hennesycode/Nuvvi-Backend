from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):

    dependencies = [
        ("plans", "0009_restore_seeded_quote_unknowns"),
        ("subscriptions", "0005_subscription_matias_quota_sync"),
    ]

    operations = [
        migrations.AddField(
            model_name="subscription",
            name="pending_billing_cycle",
            field=models.CharField(blank=True, default="", max_length=10),
        ),
        migrations.AddField(
            model_name="subscription",
            name="pending_bundle",
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name="pending_subscriptions", to="plans.planbundle"),
        ),
        migrations.AddField(
            model_name="subscription",
            name="pending_plan",
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name="pending_subscriptions", to="plans.plan"),
        ),
        migrations.AddField(
            model_name="subscription",
            name="pending_plan_snapshot",
            field=models.JSONField(blank=True, default=dict),
        ),
        migrations.AddField(
            model_name="subscription",
            name="pending_price",
            field=models.DecimalField(blank=True, decimal_places=2, max_digits=12, null=True),
        ),
        migrations.AddField(
            model_name="subscriptionpayment",
            name="plan_name_snapshot",
            field=models.CharField(blank=True, default="", max_length=255),
        ),
    ]
