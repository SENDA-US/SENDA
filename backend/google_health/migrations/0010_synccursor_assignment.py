from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):

    dependencies = [
        ('google_health', '0009_physiologicaldata_idx_physio_time_and_more'),
    ]

    operations = [
        migrations.AddField(
            model_name='synccursor',
            name='assignment',
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name='sync_cursors',
                to='google_health.assignment',
            ),
        ),
    ]
