from django.db import migrations, models

from apps.integrations.migration_helpers import create_index_concurrently


class Migration(migrations.Migration):
    atomic = False

    dependencies = [
        ("notifications", "0001_initial"),
    ]

    operations = [
        migrations.SeparateDatabaseAndState(
            database_operations=[
                migrations.RunPython(
                    *create_index_concurrently(
                        index_name="idx_emaillog_recip_tpl_sent",
                        table_name="notifications_emaillog",
                        columns_sql='"recipient", "template_type", "sent_at"',
                    )
                ),
            ],
            state_operations=[
                migrations.AddIndex(
                    model_name="emaillog",
                    index=models.Index(
                        fields=["recipient", "template_type", "sent_at"],
                        name="idx_emaillog_recip_tpl_sent",
                    ),
                ),
            ],
        ),
    ]
