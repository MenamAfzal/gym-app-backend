from django.apps import AppConfig
from django.utils.translation import gettext_lazy as _


class LocalizationConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'apps.localization'
    label = 'localization'
    verbose_name = _('Localization & Multilingual Infrastructure')

    def ready(self):
        from apps.localization.registry import register_default_models
        from apps.localization.signals import connect_translatable_signals

        register_default_models()
        connect_translatable_signals()
