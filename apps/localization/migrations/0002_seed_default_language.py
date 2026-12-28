from django.db import migrations


def seed_default_language(apps, schema_editor):
    Language = apps.get_model('localization', 'Language')
    Language.objects.get_or_create(
        code='en',
        defaults={
            'name': 'English',
            'native_name': 'English',
            'direction': 'ltr',
            'is_active': True,
            'is_default': True,
            'provider_code': 'en',
            'is_provider_supported': True,
            'translation_available': True,
            'sort_order': 1,
        },
    )


def reverse_seed(apps, schema_editor):
    # Preserve production data on reverse migration
    pass


class Migration(migrations.Migration):
    dependencies = [
        ('localization', '0001_initial'),
    ]

    operations = [
        migrations.RunPython(seed_default_language, reverse_seed),
    ]
