import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('study', '0102_publish_ee3_model_updates'),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name='AccountAccess',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('ce', models.BooleanField(default=True)),
                ('co', models.BooleanField(default=True)),
                ('ee', models.BooleanField(default=True)),
                ('eo', models.BooleanField(default=True)),
                ('ee1', models.BooleanField(default=True)),
                ('ee2', models.BooleanField(default=True)),
                ('ee3', models.BooleanField(default=True)),
                ('eo1', models.BooleanField(default=True)),
                ('eo2', models.BooleanField(default=True)),
                ('eo3', models.BooleanField(default=True)),
                ('sim_ce', models.BooleanField(default=True)),
                ('sim_co', models.BooleanField(default=True)),
                ('sim_ee', models.BooleanField(default=True)),
                ('sim_eo', models.BooleanField(default=True)),
                ('sim_ee1', models.BooleanField(default=True)),
                ('sim_ee2', models.BooleanField(default=True)),
                ('sim_ee3', models.BooleanField(default=True)),
                ('sim_eo2', models.BooleanField(default=True)),
                ('sim_eo3', models.BooleanField(default=True)),
                ('user', models.OneToOneField(on_delete=django.db.models.deletion.CASCADE, related_name='feature_access', to=settings.AUTH_USER_MODEL)),
            ],
        ),
    ]
