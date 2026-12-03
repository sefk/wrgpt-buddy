from django.db import migrations


def drop_lookaheads(apps, schema_editor):
    # Look-ahead analyses were advice for a turn not yet taken; nothing shows them now.
    apps.get_model("poker", "Recommendation").objects.filter(point="lookahead").delete()


class Migration(migrations.Migration):

    dependencies = [
        ('poker', '0012_remove_playerprofile'),
    ]

    operations = [
        migrations.RunPython(drop_lookaheads, migrations.RunPython.noop),
        migrations.RemoveField(
            model_name='recommendation',
            name='revealed_at',
        ),
    ]
