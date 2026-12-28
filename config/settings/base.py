from pathlib import Path
import os
from dotenv import load_dotenv

# Build paths inside the project like this: BASE_DIR / 'subdir'.
# Adjusted for moving settings one level deeper: config/settings/base.py -> config/settings/ -> config/ -> root
BASE_DIR = Path(__file__).resolve().parent.parent.parent
load_dotenv(BASE_DIR / '.env', override=True)

# Application definition
DJANGO_APPS = [
    'django.contrib.admin',
    'django.contrib.auth',
    'django.contrib.contenttypes',
    'django.contrib.sessions',
    'django.contrib.messages',
    'django.contrib.staticfiles',
]

THIRD_PARTY_APPS = [
    'rest_framework',
    'django_filters',
    'rest_framework_simplejwt.token_blacklist',
    'corsheaders',
]

LOCAL_APPS = [
    'apps.core',
    'apps.core.tenants',
    'apps.users',
    "apps.scheduling",
    'apps.reflection_logger',
    'apps.nutritionX',
    'apps.food_logger',
    'apps.support',
    'apps.inventory',
    'apps.socialnetwork',
    'apps.payments',
    'apps.notifications',
    'apps.workout',
    'apps.client_assements',
    'apps.rewards',
    'apps.retention',
    'apps.crm',
    'apps.ghl',
    'apps.localization',
]

INSTALLED_APPS = DJANGO_APPS + THIRD_PARTY_APPS + LOCAL_APPS

# Stripe Configuration
STRIPE_SECRET_KEY = os.environ.get('STRIPE_SECRET_KEY', 'sk_test_mock')
STRIPE_WEBHOOK_SECRET = os.environ.get('STRIPE_WEBHOOK_SECRET', 'whsec_mock')
STRIPE_PUBLIC_KEY = os.environ.get('STRIPE_PUBLIC_KEY', 'pk_test_mock')

# GoHighLevel (GHL) Configuration
GHL_CLIENT_ID = os.environ.get('GHL_CLIENT_ID', '')
GHL_CLIENT_SECRET = os.environ.get('GHL_CLIENT_SECRET', '')
GHL_REDIRECT_URI = os.environ.get('GHL_REDIRECT_URI', '')
GHL_API_BASE_URL = os.environ.get('GHL_API_BASE_URL', 'https://services.leadconnectorhq.com')
GHL_AUTH_BASE_URL = os.environ.get('GHL_AUTH_BASE_URL', 'https://marketplace.gohighlevel.com/oauth/chooselocation')

MIDDLEWARE = [
    'django.middleware.security.SecurityMiddleware',
    'django.contrib.sessions.middleware.SessionMiddleware',
    'corsheaders.middleware.CorsMiddleware',
    'django.middleware.common.CommonMiddleware',
    'apps.core.middleware.csrf_exempt.DisableCSRFOnAPI',
    'django.middleware.csrf.CsrfViewMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    'django.contrib.messages.middleware.MessageMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
    'apps.core.middleware.tenant_middleware.TenantMiddleware',  # Tenant resolution
    'apps.localization.middleware.LocalizationMiddleware',  # Language resolution & gettext activation
    'apps.core.middleware.subscription_middleware.SubscriptionEnforcementMiddleware',  # Subscription renewal enforcement
    'apps.core.middleware.logging_middleware.RequestResponseLoggingMiddleware',  # Request/Response Logging
]

ROOT_URLCONF = 'config.urls'
AUTH_USER_MODEL = 'users.User'
CORS_ALLOW_ALL_ORIGINS = True
from corsheaders.defaults import default_headers
CORS_ALLOW_HEADERS = list(default_headers) + [
    'x-checkout-token',
    'x-tenant-id',
    'accept-language',
]
FRONTEND_CHECKOUT_URL = os.environ.get('FRONTEND_CHECKOUT_URL', '')
_raw_checkout_origins = os.environ.get('CHECKOUT_ALLOWED_ORIGINS', '')
CHECKOUT_ALLOWED_ORIGINS = [
    origin.strip().rstrip('/')
    for origin in _raw_checkout_origins.split(',')
    if origin.strip()
]
if FRONTEND_CHECKOUT_URL and FRONTEND_CHECKOUT_URL.rstrip('/') not in CHECKOUT_ALLOWED_ORIGINS:
    CHECKOUT_ALLOWED_ORIGINS.append(FRONTEND_CHECKOUT_URL.rstrip('/'))

TEMPLATES = [
    {
        'BACKEND': 'django.template.backends.django.DjangoTemplates',
        'DIRS': [],
        'APP_DIRS': True,
        'OPTIONS': {
            'context_processors': [
                'django.template.context_processors.request',
                'django.contrib.auth.context_processors.auth',
                'django.contrib.messages.context_processors.messages',
            ],
        },
    },
]

WSGI_APPLICATION = 'config.wsgi.application'

# Password validation
AUTH_PASSWORD_VALIDATORS = [
    {
        'NAME': 'django.contrib.auth.password_validation.UserAttributeSimilarityValidator',
    },
    {
        'NAME': 'django.contrib.auth.password_validation.MinimumLengthValidator',
    },
    {
        'NAME': 'django.contrib.auth.password_validation.CommonPasswordValidator',
    },
    {
        'NAME': 'django.contrib.auth.password_validation.NumericPasswordValidator',
    },
]

# Internationalization
LANGUAGE_CODE = 'en-us'
TIME_ZONE = 'UTC'
USE_I18N = True
USE_TZ = True
LOCALE_PATHS = [
    BASE_DIR / 'locale',
]

# Multilingual / Localization Infrastructure Configuration
LOCALIZATION_ENABLED = os.environ.get('LOCALIZATION_ENABLED', 'true').lower() in ('1', 'true', 'yes')
LOCALIZATION_AUTO_TRANSLATE = os.environ.get('LOCALIZATION_AUTO_TRANSLATE', 'true').lower() in ('1', 'true', 'yes')
LOCALIZATION_DEFAULT_LANGUAGE = os.environ.get('LOCALIZATION_DEFAULT_LANGUAGE', 'en')
LOCALIZATION_PROVIDER = os.environ.get('LOCALIZATION_PROVIDER', 'google_cloud_v3')
LOCALIZATION_CACHE_TTL = int(os.environ.get('LOCALIZATION_CACHE_TTL', '3600'))
LOCALIZATION_BATCH_SIZE = int(os.environ.get('LOCALIZATION_BATCH_SIZE', '50'))
LOCALIZATION_MAX_RETRIES = int(os.environ.get('LOCALIZATION_MAX_RETRIES', '5'))
LOCALIZATION_PROVIDER_TIMEOUT_SECONDS = int(os.environ.get('LOCALIZATION_PROVIDER_TIMEOUT_SECONDS', '15'))
LOCALIZATION_RATE_LIMIT_PER_MINUTE = int(os.environ.get('LOCALIZATION_RATE_LIMIT_PER_MINUTE', '300'))
LOCALIZATION_COST_PER_MILLION_CHARS_USD = os.environ.get('LOCALIZATION_COST_PER_MILLION_CHARS_USD', '20.00')
LOCALIZATION_AUTO_BACKFILL_ON_ACTIVATE = os.environ.get('LOCALIZATION_AUTO_BACKFILL_ON_ACTIVATE', 'true').lower() in ('1', 'true', 'yes')

# Google Cloud Translation Advanced (v3) Configuration
GOOGLE_CLOUD_PROJECT_ID = os.environ.get('GOOGLE_CLOUD_PROJECT_ID', '')
GOOGLE_CLOUD_TRANSLATE_LOCATION = os.environ.get('GOOGLE_CLOUD_TRANSLATE_LOCATION', 'global')
GOOGLE_CLOUD_TRANSLATE_CREDENTIALS_FILE = os.environ.get('GOOGLE_CLOUD_TRANSLATE_CREDENTIALS_FILE', '')
GOOGLE_CLOUD_TRANSLATE_CREDENTIALS_JSON = os.environ.get('GOOGLE_CLOUD_TRANSLATE_CREDENTIALS_JSON', '')

# Static files (CSS, JavaScript, Images)
STATIC_URL = 'static/'
STATIC_ROOT = BASE_DIR / 'staticfiles'
STATICFILES_DIRS = [BASE_DIR / 'static']


# Media files (Stored locally on server filesystem)
MEDIA_URL = '/media/'
MEDIA_ROOT = BASE_DIR / 'mediafiles'
BASE_URL = os.environ.get('BASE_URL', 'https://api.fitverx.com')

# Ensure local media directories exist
os.makedirs(MEDIA_ROOT, exist_ok=True)
for _sub_dir in ['meal_scans', 'recipe_images', 'beverage_images', 'profile_images', 'tenant_logos', 'badges', 'catalog', 'photos', 'videos', 'pending_uploads']:
    os.makedirs(MEDIA_ROOT / _sub_dir, exist_ok=True)


# Default primary key field type
DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'

# Celery Configuration Options
CELERY_TIMEZONE = "UTC"
CELERY_TASK_TRACK_STARTED = True
CELERY_TASK_TIME_LIMIT = 30 * 60

from celery.schedules import crontab

CELERY_BEAT_SCHEDULE = {
    'process-scheduled-campaigns': {
        'task': 'notifications.process_scheduled_campaigns',
        'schedule': crontab(minute='*'),  # Every minute
    },
    'process-time-based-automations': {
        'task': 'notifications.process_time_based_automations',
        'schedule': crontab(minute='*/5'),  # Every 5 minutes
    },
    'run-no-show-marking-job': {
        'task': 'scheduling.run_no_show_marking_job',
        'schedule': crontab(minute='*/15'),
    },
    'recalculate-retention-metrics-daily': {
        'task': 'retention.recalculate_all_tenants_metrics',
        'schedule': crontab(hour=2, minute=0),
    },
    'evaluate-retention-triggers-hourly': {
        'task': 'retention.evaluate_all_retention_triggers',
        'schedule': crontab(minute=0),  # Every hour
    },
    'generate-weekly-business-insights': {
        'task': 'retention.generate_all_weekly_insights',
        'schedule': crontab(day_of_week=1, hour=4, minute=0),  # Every Monday at 04:00 UTC
    },
    'run-weekly-gym-backups': {
        'task': 'core.run_weekly_gym_backups',
        'schedule': crontab(day_of_week=0, hour=3, minute=0),
    },
    'process-data-retention-hourly': {
        'task': 'core.process_data_retention_reminders_and_deletions',
        'schedule': crontab(minute=15),
    },
    'sweep-translation-outbox': {
        'task': 'localization.sweep_pending_outbox',
        'schedule': crontab(minute='*/2'),  # Every 2 minutes safety net for transactional outbox
    },
}

# Session Configuration
# Use Redis for sessions to offload the database
SESSION_ENGINE = "django.contrib.sessions.backends.cache"
SESSION_CACHE_ALIAS = "default"  # Uses the 'default' Redis cache defined in CACHES
SESSION_COOKIE_SECURE = True     # Always use HTTPS
SESSION_COOKIE_HTTPONLY = True   # Prevent JS access to session cookie
SESSION_COOKIE_SAMESITE = 'Lax'  # Mitigate CSRF attacks

# Redis Cache Configuration
CACHES = {
    "default": {
        "BACKEND": "django_redis.cache.RedisCache",
        "LOCATION": "redis://localhost:6379/1",  # Override in dev/prod settings
        "OPTIONS": {
            "CLIENT_CLASS": "django_redis.client.DefaultClient",
        },
        "TIMEOUT": 300,  # 5 minutes default
    }
}

REST_FRAMEWORK = {
    'DEFAULT_AUTHENTICATION_CLASSES': (
        # Use JWT for APIs
        'rest_framework_simplejwt.authentication.JWTAuthentication',
    ),
    'DEFAULT_PERMISSION_CLASSES': (
        # Default all endpoints to secure/authenticated
        'rest_framework.permissions.IsAuthenticated',
    ),
    # Optional: Better error formatting
    'EXCEPTION_HANDLER': 'rest_framework.views.exception_handler',

    'DEFAULT_FILTER_BACKENDS': [
        'django_filters.rest_framework.DjangoFilterBackend',
    ],
}

from datetime import timedelta

SIMPLE_JWT = {
    'ACCESS_TOKEN_LIFETIME': timedelta(minutes=60),
    'REFRESH_TOKEN_LIFETIME': timedelta(days=1),
    'ROTATE_REFRESH_TOKENS': True,
    'BLACKLIST_AFTER_ROTATION': True,
    'AUTH_HEADER_TYPES': ('Bearer',),
}

# LOGGING CONFIGURATION
LOGS_DIR = BASE_DIR / 'logs'
os.makedirs(LOGS_DIR, exist_ok=True)

LOGGING = {
    'version': 1,
    'disable_existing_loggers': False,
    'formatters': {
        'verbose': {
            'format': '[{asctime}] {levelname} [{name}:{lineno}] - {message}',
            'style': '{',
        },
    },
    'handlers': {
        'console': {
            'level': 'INFO',
            'class': 'logging.StreamHandler',
            'formatter': 'verbose',
        },
        'file_general': {
            'level': 'INFO',
            'class': 'logging.handlers.RotatingFileHandler',
            'filename': str(LOGS_DIR / 'django.log'),
            'maxBytes': 1024 * 1024 * 10,  # 10 MB
            'backupCount': 5,
            'formatter': 'verbose',
        },
        'file_error': {
            'level': 'ERROR',
            'class': 'logging.handlers.RotatingFileHandler',
            'filename': str(LOGS_DIR / 'django_errors.log'),
            'maxBytes': 1024 * 1024 * 10,  # 10 MB
            'backupCount': 5,
            'formatter': 'verbose',
        },
        'file_api_requests': {
            'level': 'INFO',
            'class': 'logging.handlers.RotatingFileHandler',
            'filename': str(LOGS_DIR / 'api_requests.log'),
            'maxBytes': 1024 * 1024 * 10,  # 10 MB
            'backupCount': 5,
            'formatter': 'verbose',
        },
    },
    'loggers': {
        'django': {
            'handlers': ['console', 'file_general', 'file_error'],
            'level': 'INFO',
            'propagate': False,
        },
        'apps.request_logger': {
            'handlers': ['file_api_requests'],
            'level': 'INFO',
            'propagate': False,
        },
        '': {
            'handlers': ['console', 'file_general', 'file_error'],
            'level': 'INFO',
        },
    },
}

# STRIPE CONFIGURATION
STRIPE_PUBLISHABLE_KEY = os.environ.get("STRIPE_PUBLISHABLE_KEY")
STRIPE_SECRET_KEY = os.environ.get("STRIPE_SECRET_KEY")
STRIPE_WEBHOOK_SECRET = os.environ.get("STRIPE_WEBHOOK_SECRET")
STRIPE_CHECKOUT_WEBHOOK_SECRET = os.environ.get("STRIPE_CHECKOUT_WEBHOOK_SECRET")
FRONTEND_URL = os.environ.get("FRONTEND_URL", "http://localhost:3000")

# PLATFORM SETTINGS
PLATFORM_FEE_PERCENTAGE = 10.0

# KIMI / MOONSHOT AI CONFIGURATION
KIMI_API_KEY = os.environ.get("KIMI_API_KEY", os.environ.get("MOONSHOT_API_KEY", ""))
KIMI_BASE_URL = os.environ.get("KIMI_BASE_URL", os.environ.get("MOONSHOT_BASE_URL", "https://api.moonshot.cn/v1"))
KIMI_MODEL = os.environ.get("KIMI_MODEL", "moonshot-v1-8k-vision-preview")

# MOBILE APPLICATION & APP STORE SETTINGS
PLATFORM_NAME = os.environ.get("PLATFORM_NAME", "Fitworks")
DEEPLINK_SCHEME = os.environ.get("DEEPLINK_SCHEME", "fitworks")
DEEPLINK_FALLBACK_SCHEME = os.environ.get("DEEPLINK_FALLBACK_SCHEME", "fitverx")
GOOGLE_PLAY_STORE_PACKAGE = os.environ.get("GOOGLE_PLAY_STORE_PACKAGE", "com.fitworks.client")
GOOGLE_PLAY_STORE_URL = os.environ.get(
    "GOOGLE_PLAY_STORE_URL",
    f"https://play.google.com/store/apps/details?id={GOOGLE_PLAY_STORE_PACKAGE}"
)
APPLE_APP_STORE_URL = os.environ.get("APPLE_APP_STORE_URL", "")

