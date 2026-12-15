"""
vault 専用 settings（documents/Specification.md §4・§14-13）。

market とは**別プロセス・別 DB・別鍵**。INSTALLED_APPS は vault だけで、
admin・auth・sessions を**入れない**（鍵のそばに認証主体とセッションを置かない）。

    開発:   runserver :8101 --settings=yp_marketplace_vault.settings
    migrate: manage.py migrate --settings=yp_marketplace_vault.settings

market の DB 設定（SQL_*）とは別の env（VAULT_SQL_*）を読む。取り違えると
鍵のテーブルが帳簿 DB に出来てしまうので、変数名を共有しない。
"""

import os
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
ENV_DIR = BASE_DIR.parent

load_dotenv(ENV_DIR / '.env')
load_dotenv(ENV_DIR / 'env.local', override=True)


def _env_bool(name: str, default: bool = False) -> bool:
    raw = (os.environ.get(name) or '').strip().lower()
    if raw == '':
        return default
    return raw in ('1', 'true', 'yes', 'on')


def _env_int(name: str, default: int) -> int:
    raw = (os.environ.get(name) or '').strip()
    try:
        return int(raw) if raw else default
    except ValueError:
        return default


SECRET_KEY = os.environ.get("VAULT_SECRET_KEY") or "dev-only-insecure-vault-key"
DEBUG = _env_bool("VAULT_DEBUG", False)

_allowed = os.environ.get("VAULT_ALLOWED_HOSTS", "").strip().split()
ALLOWED_HOSTS = _allowed if _allowed else ["127.0.0.1", "localhost"]

INSTALLED_APPS = [
    'rest_framework',
    'vault',
]

MIDDLEWARE = [
    'django.middleware.security.SecurityMiddleware',
    'django.middleware.common.CommonMiddleware',
]

ROOT_URLCONF = 'yp_marketplace_vault.urls'
WSGI_APPLICATION = 'yp_marketplace_vault.wsgi.application'

TEMPLATES = [
    {
        'BACKEND': 'django.template.backends.django.DjangoTemplates',
        'DIRS': [],
        'APP_DIRS': False,
        'OPTIONS': {'context_processors': []},
    },
]

# 鍵の DB（market の帳簿 DB とは別）。バックアップ優先度は market より高い（§14-13）
DATABASES = {
    "default": {
        "ENGINE": os.environ.get("VAULT_SQL_ENGINE", "django.db.backends.sqlite3"),
        "NAME": os.environ.get("VAULT_SQL_DATABASE", BASE_DIR / "vault.sqlite3"),
        "USER": os.environ.get("VAULT_SQL_USER", ""),
        "PASSWORD": os.environ.get("VAULT_SQL_PASSWORD", ""),
        "HOST": os.environ.get("VAULT_SQL_HOST", ""),
        "PORT": os.environ.get("VAULT_SQL_PORT", ""),
    }
}

REST_FRAMEWORK = {
    # market と同じエンベロープ（FE の unwrap() が両方で通る）
    'EXCEPTION_HANDLER': 'yp_marketplace.api.exception_handler.exception_handler',
    'DEFAULT_AUTHENTICATION_CLASSES': (),
    'DEFAULT_PERMISSION_CLASSES': ['rest_framework.permissions.IsAuthenticated'],
    # vault に `django.contrib.auth` は入っていない（INSTALLED_APPS は vault だけ）。
    # 既定の AnonymousUser を解決しようとすると contenttypes ごと引き込んで 500 に
    # なるので、**利用者という概念を持たない**ことを明示する。入口の守りは
    # サービストークン（vault/views.py）で、ここで「誰か」は決めない。
    'UNAUTHENTICATED_USER': None,
    'DEFAULT_RENDERER_CLASSES': ['rest_framework.renderers.JSONRenderer'],
    'DEFAULT_THROTTLE_RATES': {
        'vault_key': '30/min',
    },
}

# 所有権判定は BE の既存 read EP だけで済む（S009 §17.1。BE 変更なし）
BE_API_BASE_URL = (os.environ.get("BE_API_BASE_URL") or "").strip().rstrip('/')
BE_INTROSPECTION_CACHE_SECONDS = _env_int("BE_INTROSPECTION_CACHE_SECONDS", 60)

# CK を封じるマスター鍵は **env だけ**から。コードにも DB にも埋めない。
#
# 保管方式は **作品ごとの導出鍵**（S009 §17.4-b・`vault/keys.py`）。ここに置くのは
# その種（hex 32 バイト以上）で、作品ごとの秘密鍵は毎回ここから導出する。
# **秘密鍵は 1 本も保存しない代わり、この種を失うと全ての暗号化作品が永久に
# 復号不能**になる（暗号文はチェーン上に残るのに誰も読めない）。
VAULT_MASTER_KEY_ID = (os.environ.get("VAULT_MASTER_KEY_ID") or "").strip() or None
VAULT_MASTER_KEY = (os.environ.get("VAULT_MASTER_KEY") or "").strip() or None

# 退役した種（`id:hex id:hex …`）。入れ替えても**捨てない** — 古い封筒は古い種から
# 導出した鍵でしか開かない。ここから消した時点でその作品は読めなくなる。
VAULT_RETIRED_MASTER_KEYS = (os.environ.get("VAULT_RETIRED_MASTER_KEYS") or "").strip()

# 預かり口の境界（vault/views.py）。認証ではなく「market からしか叩けない」の担保。
# 未設定なら EP は全部 503 — 開いたまま動くことはない。
VAULT_API_TOKEN = (os.environ.get("VAULT_API_TOKEN") or "").strip()

LANGUAGE_CODE = "en-us"
TIME_ZONE = 'Asia/Tokyo'
USE_I18N = True
USE_TZ = True

STATIC_URL = '/vault-static/'

SECURE_PROXY_SSL_HEADER = ('HTTP_X_FORWARDED_PROTO', 'https')

LOGGING = {
    'version': 1,
    'disable_existing_loggers': False,
    'formatters': {
        'standard': {'format': '[{asctime}] {levelname} {name}: {message}', 'style': '{'},
    },
    'handlers': {
        'console': {'class': 'logging.StreamHandler', 'formatter': 'standard'},
    },
    'root': {'handlers': ['console'], 'level': os.environ.get("LOG_LEVEL", "INFO")},
    'loggers': {
        # 誰がいつどの作品を開いたか（§9.1）。KeyRelease と二重に残す
        'vault.audit': {'handlers': ['console'], 'level': 'INFO', 'propagate': False},
    },
}

DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'
