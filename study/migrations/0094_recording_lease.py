from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('study', '0093_clean_listening_catalogue'),
    ]

    operations = [
        migrations.AddField(
            model_name='frenchnarration',
            name='lease_until',
            field=models.DateTimeField(blank=True, null=True),
        ),
    ]
