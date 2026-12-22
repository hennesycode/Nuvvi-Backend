from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("subscriptions", "0006_subscription_pending_plan_and_payment_plan_snapshot"),
    ]

    operations = [
        migrations.AddField(
            model_name="subscription",
            name="requires_electronic_invoice",
            field=models.BooleanField(
                default=True,
                help_text="Define si esta suscripción y sus cobros futuros generan factura electrónica DIAN.",
            ),
        ),
    ]
