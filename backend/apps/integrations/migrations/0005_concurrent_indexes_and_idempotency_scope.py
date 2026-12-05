from django.db import migrations, models

from apps.integrations.migration_helpers import create_index_concurrently


class Migration(migrations.Migration):
    atomic = False

    dependencies = [
        ("integrations", "0004_idempotency_and_outbox_fields"),
    ]

    operations = [
        migrations.SeparateDatabaseAndState(
            database_operations=[
                migrations.RunPython(
                    *create_index_concurrently(
                        index_name="uq_idempotency_actor_scope_key",
                        table_name="integrations_idempotencyrecord",
                        columns_sql='"actor_scope", "key"',
                        unique=True,
                    )
                ),
                migrations.RunPython(
                    *create_index_concurrently(
                        index_name="idx_outbox_status_retry",
                        table_name="integrations_outboxevent",
                        columns_sql='"status", "next_retry_at"',
                    )
                ),
                migrations.RunPython(
                    *create_index_concurrently(
                        index_name="idx_wh_delivery_outbox",
                        table_name="integrations_webhookdelivery",
                        columns_sql='"outbox_event_id"',
                    )
                ),
            ],
            state_operations=[
                migrations.AddConstraint(
                    model_name="idempotencyrecord",
                    constraint=models.UniqueConstraint(
                        fields=("actor_scope", "key"),
                        name="uq_idempotency_actor_scope_key",
                    ),
                ),
                migrations.AddIndex(
                    model_name="outboxevent",
                    index=models.Index(
                        fields=["status", "next_retry_at"],
                        name="idx_outbox_status_retry",
                    ),
                ),
                migrations.AddIndex(
                    model_name="webhookdelivery",
                    index=models.Index(
                        fields=["outbox_event"],
                        name="idx_wh_delivery_outbox",
                    ),
                ),
            ],
        ),
        # safe-migration: drops legacy single-column unique constraint after composite (actor_scope, key) unique index is live
        migrations.AlterField(
            model_name="idempotencyrecord",
            name="key",
            field=models.CharField(max_length=128),
        ),
    ]
