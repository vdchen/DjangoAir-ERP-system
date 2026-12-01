from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("integrations", "0002_idempotencyrecord_outboxevent"),
    ]

    operations = [
        migrations.AddField(
            model_name="outboxevent",
            name="next_retry_at",
            field=models.DateTimeField(blank=True, db_index=True, null=True),
        ),
    ]
