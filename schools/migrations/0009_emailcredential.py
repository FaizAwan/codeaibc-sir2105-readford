from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("schools", "0008_demo_email_status")]
    operations = [
        migrations.CreateModel(
            name="EmailCredential",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("username", models.EmailField(max_length=254)),
                ("password", models.CharField(max_length=255)),
                ("updated_at", models.DateTimeField(auto_now=True)),
            ],
        ),
    ]
