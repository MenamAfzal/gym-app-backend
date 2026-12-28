"""
Central registry of translatable Django models and their human-readable fields.

Design:
- Explicitly opt-in per model & field so structured values, identifiers, prices,
  emails, phone numbers, URLs, and PII are NEVER sent to translation providers.
- Works seamlessly with existing production models (zero table schema changes) and
  optionally integrates with django-parler models for greenfield features.
"""
from dataclasses import dataclass, field
import logging
from django.apps import apps as django_apps

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class TranslatableModelConfig:
    model_label: str  # e.g. 'scheduling.ClassTemplate'
    fields: tuple[str, ...]
    html_fields: tuple[str, ...] = field(default_factory=tuple)
    tenant_field: str | None = 'tenant'
    source_language_field: str | None = None

    def get_model(self):
        try:
            return django_apps.get_model(self.model_label)
        except LookupError:
            return None

    def get_valid_fields(self) -> tuple[str, ...]:
        model = self.get_model()
        if model is None:
            return ()
        existing = {f.name for f in model._meta.get_fields()}
        return tuple(f for f in self.fields if f in existing)


class TranslatableModelRegistry:
    """Singleton registry mapping model classes / labels to TranslatableModelConfig."""

    def __init__(self):
        self._configs: dict[str, TranslatableModelConfig] = {}

    def register(
        self,
        model_label: str,
        fields: tuple[str, ...] | list[str],
        *,
        html_fields: tuple[str, ...] | list[str] = (),
        tenant_field: str | None = 'tenant',
        source_language_field: str | None = None,
    ) -> TranslatableModelConfig:
        config = TranslatableModelConfig(
            model_label=model_label,
            fields=tuple(fields),
            html_fields=tuple(html_fields),
            tenant_field=tenant_field,
            source_language_field=source_language_field,
        )
        self._configs[model_label.lower()] = config
        return config

    def unregister(self, model_label: str) -> None:
        self._configs.pop(model_label.lower(), None)

    def get_config(self, model_or_label) -> TranslatableModelConfig | None:
        if isinstance(model_or_label, str):
            return self._configs.get(model_or_label.lower())
        if hasattr(model_or_label, '_meta'):
            return self._configs.get(model_or_label._meta.label.lower())
        return None

    def is_registered(self, model_or_label) -> bool:
        return self.get_config(model_or_label) is not None

    def all_configs(self) -> list[TranslatableModelConfig]:
        return list(self._configs.values())

    def all_models(self) -> list[tuple[type, TranslatableModelConfig]]:
        result = []
        for cfg in self._configs.values():
            model = cfg.get_model()
            if model is not None and cfg.get_valid_fields():
                result.append((model, cfg))
        return result

    def resolve_tenant(self, instance, config: TranslatableModelConfig | None = None):
        cfg = config or self.get_config(instance.__class__)
        if not cfg or not cfg.tenant_field:
            return None
        try:
            return getattr(instance, cfg.tenant_field, None)
        except Exception:
            return None

    def resolve_source_language(self, instance, config: TranslatableModelConfig | None = None) -> str:
        from apps.localization.context import normalize_language_code
        from apps.localization.models import Language

        cfg = config or self.get_config(instance.__class__)
        if cfg and cfg.source_language_field:
            val = normalize_language_code(getattr(instance, cfg.source_language_field, ''))
            if val:
                return val

        tenant = self.resolve_tenant(instance, cfg)
        if tenant is not None:
            tenant_lang = normalize_language_code(getattr(tenant, 'default_language', ''))
            if tenant_lang:
                return tenant_lang

        return Language.get_default_code()


registry = TranslatableModelRegistry()


# Curated list of human-readable domain fields across the FitVerx backend.
# Deliberately excludes emails, phone numbers, addresses, prices, slugs, IDs, and PII.
DEFAULT_TRANSLATABLE_MODELS: list[dict] = [
    # Scheduling & Catalog
    {'model_label': 'scheduling.Location', 'fields': ('name',)},
    {'model_label': 'scheduling.Room', 'fields': ('name', 'description')},
    {'model_label': 'scheduling.SpotType', 'fields': ('name', 'description')},
    {'model_label': 'scheduling.ClassSubtype', 'fields': ('name', 'description')},
    {'model_label': 'scheduling.ClassTemplate', 'fields': ('name', 'description')},
    {'model_label': 'scheduling.PackageType', 'fields': ('name', 'description')},
    {'model_label': 'scheduling.Modality', 'fields': ('name', 'description')},
    {'model_label': 'scheduling.Event', 'fields': ('title', 'name', 'description')},
    {'model_label': 'scheduling.EventSession', 'fields': ('title', 'description', 'notes')},
    # Rewards & Gamification
    {'model_label': 'rewards.RewardProgram', 'fields': ('name', 'description')},
    {'model_label': 'rewards.RewardRule', 'fields': ('name', 'description')},
    {'model_label': 'rewards.Badge', 'fields': ('name', 'description')},
    {'model_label': 'rewards.RewardTier', 'fields': ('name', 'description')},
    {'model_label': 'rewards.RewardCatalogItem', 'fields': ('name', 'description')},
    # Platform Plans & Features (global, non-tenant)
    {'model_label': 'tenants.Plan', 'fields': ('name', 'description'), 'tenant_field': None},
    {'model_label': 'tenants.Feature', 'fields': ('name', 'description'), 'tenant_field': None},
    # Notifications & Retention Templates
    {
        'model_label': 'notifications.NotificationTemplate',
        'fields': ('name', 'title_template', 'body_template'),
        'html_fields': ('body_template',),
    },
    # Workouts & Exercises
    {'model_label': 'workout.Workout', 'fields': ('name', 'title', 'description')},
    {'model_label': 'workout.Exercise', 'fields': ('name', 'description', 'instructions')},
]


def register_default_models() -> None:
    """Register all curated default translatable models (idempotent)."""
    for spec in DEFAULT_TRANSLATABLE_MODELS:
        registry.register(
            spec['model_label'],
            spec['fields'],
            html_fields=spec.get('html_fields', ()),
            tenant_field=spec.get('tenant_field', 'tenant'),
            source_language_field=spec.get('source_language_field'),
        )
