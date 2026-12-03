from django.db import migrations


class Migration(migrations.Migration):

    dependencies = [
        ('poker', '0011_alter_recommendation_cost_usd'),
    ]

    operations = [
        migrations.DeleteModel(
            name='PlayerProfile',
        ),
    ]
