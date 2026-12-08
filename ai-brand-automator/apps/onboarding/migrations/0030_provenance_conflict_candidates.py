"""#725: store the competing values of an open CONFLICT.

The column also gets a database default, as 0029 did for ``origin``. Django
4.2's AddField fills existing rows and then drops the default, so a backend
instance still running the previous release during the rollout would fail
every provenance insert on NOT NULL.
"""

from django.db import migrations, models

TABLE = "onboarding_sessions_fieldprovenance"


class Migration(migrations.Migration):
    dependencies = [
        ("onboarding_sessions", "0029_provenance_origin_db_default"),
    ]

    operations = [
        migrations.AddField(
            model_name="fieldprovenance",
            name="conflict_candidates",
            field=models.JSONField(
                blank=True,
                default=list,
                help_text="Competing values for an open CONFLICT, newest last",
            ),
        ),
        migrations.RunSQL(
            f"ALTER TABLE {TABLE} "
            "ALTER COLUMN conflict_candidates SET DEFAULT '[]'::jsonb",
            f"ALTER TABLE {TABLE} ALTER COLUMN conflict_candidates DROP DEFAULT",
        ),
    ]
