import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("integrations", "0003_outboxevent_next_retry_at"),
    ]

    operations = [
        migrations.AddField(
            model_name="webhookdelivery",
            name="outbox_event",
            field=models.ForeignKey(
                blank=True,
                db_index=False,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="deliveries",
                to="integrations.outboxevent",
            ),
        ),
        migrations.AddField(
            model_name="idempotencyrecord",
            name="actor_scope",
            field=models.CharField(default="anon:legacy", max_length=80),
        ),
        migrations.AddField(
            model_name="idempotencyrecord",
            name="status",
            field=models.CharField(
                choices=[("IN_PROGRESS", "In Progress"), ("COMPLETED", "Completed")],
                default="COMPLETED",
                max_length=16,
            ),
        ),
        migrations.AddField(
            model_name="idempotencyrecord",
            name="locked_until",
            field=models.DateTimeField(blank=True, null=True),
        ),
        # safe-migration: default-only change on existing non-null column (no table scan/rewrite)
        migrations.AlterField(
            model_name="idempotencyrecord",
            name="response_status",
            field=models.PositiveIntegerField(default=0),
        ),
        # safe-migration: default-only change on existing non-null column (no table scan/rewrite)
        migrations.AlterField(
            model_name="idempotencyrecord",
            name="response_body",
            field=models.JSONField(default=dict),
        ),
    ]
