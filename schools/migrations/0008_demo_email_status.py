from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("schools", "0007_delete_commander_school_final")]
    operations = [
        migrations.AddField("demorequest", "email", models.EmailField(blank=True, default="")),
        migrations.AddField("demorequest", "email_status", models.CharField(blank=True, default="", max_length=255)),
        migrations.AddField("demorequest", "whatsapp_status", models.CharField(blank=True, default="", max_length=255)),
    ]
