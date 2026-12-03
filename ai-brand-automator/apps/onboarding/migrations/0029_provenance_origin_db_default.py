"""#709: give ``origin`` a database default.

Django 4.2's AddField fills existing rows from the model default and then
drops it, leaving a NOT NULL column with no default. Any writer that does
not know the column -- the backend already deployed against this database,
raw SQL, a data migration -- then fails every provenance insert. Every such
writer is writing an extracted row, so EXTRACTED is the right default.
"""

from django.db import migrations

TABLE = "onboarding_sessions_fieldprovenance"


class Migration(migrations.Migration):
    dependencies = [
        ("onboarding_sessions", "0028_provenance_origin"),
    ]

    operations = [
        migrations.RunSQL(
            f"ALTER TABLE {TABLE} ALTER COLUMN origin SET DEFAULT 'EXTRACTED'",
            f"ALTER TABLE {TABLE} ALTER COLUMN origin DROP DEFAULT",
        ),
    ]
