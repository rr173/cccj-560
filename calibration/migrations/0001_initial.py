from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):

    initial = True

    dependencies = [
        ("reversion", "0001_squashed_0004_auto_20160611_1202"),
    ]

    operations = [
        migrations.CreateModel(
            name="StationSequence",
            fields=[
                ("station", models.CharField(max_length=64, primary_key=True, serialize=False)),
                ("next_number", models.BigIntegerField(default=1)),
            ],
        ),
        migrations.CreateModel(
            name="StationRevision",
            fields=[
                ("id", models.AutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("station", models.CharField(db_index=True, max_length=64)),
                ("number", models.BigIntegerField()),
                ("created_at", models.DateTimeField(db_index=True)),
                ("revision", models.OneToOneField(
                    on_delete=django.db.models.deletion.CASCADE,
                    related_name="calibration_station_revision",
                    to="reversion.revision",
                )),
            ],
            options={
                "ordering": ("station", "number"),
            },
        ),
        migrations.AddConstraint(
            model_name="stationrevision",
            constraint=models.UniqueConstraint(
                fields=("station", "number"),
                name="calibration_stationrevision_station_number_uniq",
            ),
        ),
        migrations.CreateModel(
            name="Device",
            fields=[
                ("id", models.AutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("station", models.CharField(db_index=True, max_length=64)),
                ("number", models.BigIntegerField()),
                ("key", models.CharField(editable=False, max_length=191, unique=True)),
                ("value", models.BigIntegerField()),
                ("current_revision", models.ForeignKey(
                    blank=True,
                    null=True,
                    on_delete=django.db.models.deletion.SET_NULL,
                    related_name="current_devices",
                    to="calibration.stationrevision",
                )),
            ],
            options={
                "ordering": ("station", "number"),
            },
        ),
        migrations.AddConstraint(
            model_name="device",
            constraint=models.UniqueConstraint(
                fields=("station", "number"),
                name="calibration_device_station_number_uniq",
            ),
        ),
        migrations.AddIndex(
            model_name="device",
            index=models.Index(fields=["station", "number"], name="calibration_device_lookup"),
        ),
        migrations.CreateModel(
            name="StationRoute",
            fields=[
                ("station", models.CharField(max_length=64, primary_key=True, serialize=False)),
                ("db_alias", models.CharField(max_length=64)),
                ("source_alias", models.CharField(blank=True, default="", max_length=64)),
                ("state", models.CharField(db_index=True, default="normal", max_length=32)),
                ("safe_to_shutdown", models.BooleanField(default=False)),
                ("started_at", models.DateTimeField(blank=True, null=True)),
                ("cutover_at", models.DateTimeField(blank=True, null=True)),
                ("safe_to_shutdown_at", models.DateTimeField(blank=True, null=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
            ],
        ),
    ]
