import os
import secrets
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent

SECRET_KEY = os.environ.get("WUECHT_SECRET_KEY") or secrets.token_urlsafe(50)
DEBUG = False
ALLOWED_HOSTS = ["localhost", "127.0.0.1", "[::1]"]

INSTALLED_APPS = ["release_checks"]
MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]
ROOT_URLCONF = "wuecht.urls"
WSGI_APPLICATION = "wuecht.wsgi.application"
TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "APP_DIRS": True,
    }
]

DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.sqlite3",
        "NAME": os.environ.get("WUECHT_DB_PATH") or BASE_DIR / "db.sqlite3",
    }
}
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"
LANGUAGE_CODE = "en-gb"
TIME_ZONE = "UTC"
USE_TZ = True

ORBIRIG_BASE_URL = os.environ.get(
    "WUECHT_ORBIRIG_BASE_URL", "https://orbirig-evidence-inspector.onrender.com"
)
ORBIRIG_TIMEOUT_SECONDS = os.environ.get("WUECHT_ORBIRIG_TIMEOUT_SECONDS", "60")
WUECHT_REVISION = os.environ.get("WUECHT_REVISION") or None
TARGET_RELEASE_LABEL = os.environ.get("WUECHT_TARGET_RELEASE_LABEL") or None
