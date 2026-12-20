from decimal import Decimal
from pathlib import Path

import environ
from django.core.exceptions import ImproperlyConfigured

from config.gstin import clean_gstin

BASE_DIR = Path(__file__).resolve().parent.parent


env = environ.Env(DEBUG=(bool, False))
environ.Env.read_env(BASE_DIR / ".env")

SECRET_KEY = env("SECRET_KEY")
DEBUG = env("DEBUG")
UPI_VPA = env("UPI_VPA", default="").strip()
UPI_PAYEE_NAME = env("UPI_PAYEE_NAME", default="Dharti Agri Rentals")

# Printed on bill PDFs. Anything empty is left off the bill.
BUSINESS_NAME = env("BUSINESS_NAME", default="").strip() or UPI_PAYEE_NAME
BUSINESS_ADDRESS = env("BUSINESS_ADDRESS", default="").replace("\\n", "\n").strip()
BUSINESS_PHONE = env("BUSINESS_PHONE", default="").strip()
BUSINESS_GSTIN = clean_gstin(env("BUSINESS_GSTIN", default=""))
BUSINESS_STATE = env("BUSINESS_STATE", default="Madhya Pradesh").strip()
BUSINESS_STATE_CODE = env("BUSINESS_STATE_CODE", default="23").strip()

NOTIFY_CHANNEL = env("NOTIFY_CHANNEL", default="telegram")
if NOTIFY_CHANNEL not in {"telegram", "whatsapp"}:
    raise ImproperlyConfigured("NOTIFY_CHANNEL must be telegram or whatsapp")

TELEGRAM_BOT_TOKEN = env("TELEGRAM_BOT_TOKEN", default="").strip()
# Bot username without the @, for the landing page's "Book on Telegram" link (t.me/<name>). Empty hides the button.
TELEGRAM_BOT_USERNAME = env("TELEGRAM_BOT_USERNAME", default="").strip().lstrip("@")
BOT_CONVERSATION_TIMEOUT_MINUTES = env.int("BOT_CONVERSATION_TIMEOUT_MINUTES", default=10)
TOOL_REMINDER_PERIOD_DAYS = env.int("TOOL_REMINDER_PERIOD_DAYS", default=1)
SERVICE_REMINDER_PERIOD_DAYS = env.int("SERVICE_REMINDER_PERIOD_DAYS", default=1)
STAFF_ALERT_EMAILS = env.list("STAFF_ALERT_EMAILS", default=[])
EMAIL_HOST = env("EMAIL_HOST", default="").strip()
EMAIL_PORT = env.int("EMAIL_PORT", default=587)
EMAIL_HOST_USER = env("EMAIL_HOST_USER", default="").strip()
EMAIL_HOST_PASSWORD = env("EMAIL_HOST_PASSWORD", default="")
EMAIL_USE_TLS = env.bool("EMAIL_USE_TLS", default=True)
DEFAULT_FROM_EMAIL = env("DEFAULT_FROM_EMAIL", default="khetsaathi@localhost").strip()
if BOT_CONVERSATION_TIMEOUT_MINUTES <= 0:
    raise ImproperlyConfigured("BOT_CONVERSATION_TIMEOUT_MINUTES must be greater than zero")
WHATSAPP_TOKEN = env("WHATSAPP_TOKEN", default="").strip()
WHATSAPP_PHONE_NUMBER_ID = env("WHATSAPP_PHONE_NUMBER_ID", default="").strip()
WHATSAPP_TEMPLATES = env.dict("WHATSAPP_TEMPLATES", default={})
# Road travel times for the assign page. Empty disables OSRM and keeps the straight-line estimate.
# Shared secret for the missed-call webhook (/calls/missed/). Empty means the endpoint answers 503.
MISSED_CALL_TOKEN = env("MISSED_CALL_TOKEN", default="").strip()

OSRM_URL = env("OSRM_URL", default="https://router.project-osrm.org").strip()

# Diesel-loss check: litres allowed for work = norm x engine hours x this factor (1.30 = 30% headroom).
DIESEL_TOLERANCE = Decimal(env("DIESEL_TOLERANCE", default="1.30").strip())

# Extra host names (e.g. a tunnel or the deployed domain). Empty keeps Django's DEBUG default of localhost only.
ALLOWED_HOSTS = env.list("ALLOWED_HOSTS", default=[])
# Full origins allowed to POST forms, e.g. https://*.ngrok-free.app for a demo tunnel.
CSRF_TRUSTED_ORIGINS = env.list("CSRF_TRUSTED_ORIGINS", default=[])
# Behind an https proxy or tunnel that sets X-Forwarded-Proto, so absolute links (queue QR, share links) use https.
if env.bool("BEHIND_HTTPS_PROXY", default=False):
    SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")


# Application definition

INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "django.contrib.postgres",
    "core",
    "bookings",
    "operations",
    "billing",
    "notifications",
    "bot",
    "ai",
    "dashboard",
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.locale.LocaleMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

ROOT_URLCONF = "config.urls"
LOGIN_URL = "login"
LOGIN_REDIRECT_URL = "home"
LOGOUT_REDIRECT_URL = "login"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
                "core.roles.role_context",
            ],
        },
    },
]

WSGI_APPLICATION = "config.wsgi.application"


DATABASES = {"default": env.db()}


# Password validation
# https://docs.djangoproject.com/en/6.1/ref/settings/#auth-password-validators

AUTH_PASSWORD_VALIDATORS = [
    {
        "NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator",
    },
    {
        "NAME": "django.contrib.auth.password_validation.MinimumLengthValidator",
    },
    {
        "NAME": "django.contrib.auth.password_validation.CommonPasswordValidator",
    },
    {
        "NAME": "django.contrib.auth.password_validation.NumericPasswordValidator",
    },
]


# Internationalization
# https://docs.djangoproject.com/en/6.1/topics/i18n/

LANGUAGE_CODE = "en"
LANGUAGES = [("en", "English"), ("hi", "Hindi")]

TIME_ZONE = "Asia/Kolkata"

USE_I18N = True

USE_TZ = True


# Static files (CSS, JavaScript, Images)
# https://docs.djangoproject.com/en/6.1/howto/static-files/

STATIC_URL = "static/"
STATICFILES_DIRS = [BASE_DIR / "static"]
STATIC_ROOT = BASE_DIR / "staticfiles"
MEDIA_ROOT = BASE_DIR / "media"
MEDIA_URL = "/media/"
