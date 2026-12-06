from dotenv import load_dotenv
load_dotenv()
import os
from pathlib import Path
import dj_database_url
from django.core.exceptions import ImproperlyConfigured
import sys

# ═══════════════════════════════════════════════════════════
#  BASE PATHS
# ═══════════════════════════════════════════════════════════

BASE_DIR = Path(__file__).resolve().parent.parent


# ═══════════════════════════════════════════════════════════
#  ENVIRONMENT HELPERS
# ═══════════════════════════════════════════════════════════

def env_bool(name, default=False):
    """Read an environment variable as a boolean."""
    val = os.environ.get(name)
    if val is None:
        return default
    return val.strip().lower() in ('true', '1', 'yes', 'on')


def env_list(name, default=''):
    """Read an environment variable as a comma-separated list."""
    return [x.strip() for x in os.environ.get(name, default).split(',') if x.strip()]


# ═══════════════════════════════════════════════════════════
#  DEBUG — True locally, False in production
#  Production MUST set env var: DEBUG=False
# ═══════════════════════════════════════════════════════════

DEBUG = env_bool('DEBUG', default=False)
IS_PRODUCTION = not DEBUG


# ═══════════════════════════════════════════════════════════
#  SECRET KEY — env-var-only in production
# ═══════════════════════════════════════════════════════════

SECRET_KEY = os.environ.get('SECRET_KEY')
if not SECRET_KEY:
    if DEBUG:
        # Local dev fallback — never used in production (DEBUG=False raises below)
        SECRET_KEY = 'django-insecure-dev-only-key-not-for-production-use-1234567890'
    else:
        raise ImproperlyConfigured(
            "SECRET_KEY environment variable must be set in production.\n"
            "Generate one with:\n"
            "    python -c \"import secrets; print(secrets.token_urlsafe(64))\""
        )

# Safety net — refuse to boot if a dev key sneaks into production
if IS_PRODUCTION and SECRET_KEY.startswith('django-insecure'):
    raise ImproperlyConfigured(
        "FATAL: 'django-insecure' key detected in production. Generate a new one."
    )


# ═══════════════════════════════════════════════════════════
#  ALLOWED HOSTS & CSRF
# ═══════════════════════════════════════════════════════════

# Base hosts — from env var or safe local defaults
ALLOWED_HOSTS = env_list(
    'ALLOWED_HOSTS',
    '127.0.0.1,localhost'
)
if DEBUG:
    ALLOWED_HOSTS += ['0.0.0.0', '[::1]', '.localhost']

# ✅ Allow test client
if 'test' in sys.argv:
    ALLOWED_HOSTS.append('testserver')

# ✅ Auto-detect Render hostname (Render sets this automatically)
render_hostname = os.environ.get('RENDER_EXTERNAL_HOSTNAME')
if render_hostname and render_hostname not in ALLOWED_HOSTS:
    ALLOWED_HOSTS.append(render_hostname)

# ✅ Always allow the production Render URL (safety net)
RENDER_PRODUCTION_HOST = 'hrms-1udd.onrender.com'
if RENDER_PRODUCTION_HOST not in ALLOWED_HOSTS:
    ALLOWED_HOSTS.append(RENDER_PRODUCTION_HOST)

# ✅ Custom domain — nitohr.com
NITOHR_HOSTS = [
    'app.nitohr.com',
    'nitohr.com',
    'www.nitohr.com',
]
for _host in NITOHR_HOSTS:
    if _host not in ALLOWED_HOSTS:
        ALLOWED_HOSTS.append(_host)

# CSRF Trusted Origins — from env var or empty
CSRF_TRUSTED_ORIGINS = env_list(
    'CSRF_TRUSTED_ORIGINS',
    ''
)

# ✅ Auto-add Render origin for CSRF (from env var or fallback)
if render_hostname:
    render_origin = f'https://{render_hostname}'
    if render_origin not in CSRF_TRUSTED_ORIGINS:
        CSRF_TRUSTED_ORIGINS.append(render_origin)

RENDER_PRODUCTION_ORIGIN = f'https://{RENDER_PRODUCTION_HOST}'
if RENDER_PRODUCTION_ORIGIN not in CSRF_TRUSTED_ORIGINS:
    CSRF_TRUSTED_ORIGINS.append(RENDER_PRODUCTION_ORIGIN)

# ✅ Custom domain origins for CSRF
NITOHR_ORIGINS = [
    'https://app.nitohr.com',
    'https://nitohr.com',
    'https://www.nitohr.com',
]
for _origin in NITOHR_ORIGINS:
    if _origin not in CSRF_TRUSTED_ORIGINS:
        CSRF_TRUSTED_ORIGINS.append(_origin)


# ═══════════════════════════════════════════════════════════
#  LOGGING — console locally, console in prod (files don't survive ephemeral FS)
# ═══════════════════════════════════════════════════════════

LOG_DIR = BASE_DIR / 'logs'
if not IS_PRODUCTION:
    LOG_DIR.mkdir(parents=True, exist_ok=True)

_handlers = ['console'] if IS_PRODUCTION else ['console', 'file']

LOGGING = {
    'version': 1,
    'disable_existing_loggers': False,
    'formatters': {
        'verbose': {
            'format': '[{asctime}] {levelname} {name}: {message}',
            'style': '{',
        },
    },
    'handlers': {
        'console': {
            'class': 'logging.StreamHandler',
            'formatter': 'verbose',
        },
        'file': {
            'level': 'ERROR',
            'class': 'logging.FileHandler',
            'filename': str(LOG_DIR / 'error.log'),
            'formatter': 'verbose',
        },
    },
    'root': {
        'handlers': _handlers,
        'level': 'WARNING',
    },
    'loggers': {
        'django':  {'handlers': _handlers, 'level': 'ERROR', 'propagate': False},
        # WARNING (was ERROR): kiosk face-match scores/rejections are logged at WARNING
        # ([kiosk-verify] best=... / [kiosk] SECURITY ...). With ERROR they were hidden.
        'core':    {'handlers': _handlers, 'level': 'WARNING', 'propagate': False},
        # Silence bot probes with fake Host headers.
        # DisallowedHost is raised for requests outside ALLOWED_HOSTS.
        # They still return a clean 400 (handled by error_400 in views.py),
        # but we don't want ERROR-level noise in logs from every scan.
        # Nginx access logs still capture the bot IP + request for security auditing.
        'django.security.DisallowedHost': {
            'handlers': [],
            'level': 'CRITICAL',
            'propagate': False,
        },
    },
}


# ═══════════════════════════════════════════════════════════
#  APPLICATIONS
# ═══════════════════════════════════════════════════════════

INSTALLED_APPS = [
    'django.contrib.admin',
    'django.contrib.auth',
    'django.contrib.contenttypes',
    'django.contrib.sessions',
    'django.contrib.messages',
    'django.contrib.staticfiles',
    'csp',
    'core',
]


# ═══════════════════════════════════════════════════════════
#  MIDDLEWARE
# ═══════════════════════════════════════════════════════════

MIDDLEWARE = [
    'django.middleware.security.SecurityMiddleware',
    'csp.middleware.CSPMiddleware',
    'whitenoise.middleware.WhiteNoiseMiddleware',
    'django.contrib.sessions.middleware.SessionMiddleware',
    'core.middleware.ClientIPMiddleware',                 # ← ADD (before common)
    'django.middleware.common.CommonMiddleware',
    'django.middleware.csrf.CsrfViewMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    'core.middleware.CompanyMiddleware',                 # ← already there
    'core.middleware.URLGuardMiddleware',
    'django.contrib.messages.middleware.MessageMiddleware',
    'core.middleware.ApplyPendingShiftMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
    'core.middleware.PermissionsPolicyMiddleware',
]



# ═══════════════════════════════════════════════════════════
#  TEMPLATES
# ═══════════════════════════════════════════════════════════

ROOT_URLCONF = 'hrms.urls'

TEMPLATES = [
    {
        'BACKEND': 'django.template.backends.django.DjangoTemplates',
        'DIRS': [BASE_DIR / 'templates'],
        'APP_DIRS': True,
        'OPTIONS': {
            'context_processors': [
                'django.template.context_processors.debug',
                'django.template.context_processors.request',
                'django.contrib.auth.context_processors.auth',
                'django.contrib.messages.context_processors.messages',
                'core.context_processors.notification_context',
                'core.context_processors.company_context',
                'core.context_processors.late_rule_status',
                'core.context_processors.pending_device_count',
            ],
        },
    },
]

WSGI_APPLICATION = 'hrms.wsgi.application'


# ═══════════════════════════════════════════════════════════
#  DATABASE
# ═══════════════════════════════════════════════════════════
# Detect if using SQLite (local) vs PostgreSQL (production)
_db_url = os.environ.get('DATABASE_URL', 'sqlite:///db.sqlite3')
_is_sqlite = _db_url.startswith('sqlite')

DATABASES = {
    'default': dj_database_url.config(
        default='sqlite:///db.sqlite3',
        conn_max_age=600,
        ssl_require=IS_PRODUCTION and not _is_sqlite,   # ← SQLite pe SSL skip
    )
}


# ═══════════════════════════════════════════════════════════
#  CACHE — shared between all workers / the dev server's reloader
#  (default LocMemCache is per-process: the kiosk face cache and the
#   replay-protection keys would not be shared between gunicorn workers)
#  Add  django_cache/  to .gitignore
# ═══════════════════════════════════════════════════════════

CACHES = {
    'default': {
        'BACKEND': 'django.core.cache.backends.filebased.FileBasedCache',
        'LOCATION': str(BASE_DIR / 'django_cache'),
    }
}


# ═══════════════════════════════════════════════════════════
#  PASSWORD VALIDATION
# ═══════════════════════════════════════════════════════════

AUTH_PASSWORD_VALIDATORS = [
    {'NAME': 'django.contrib.auth.password_validation.UserAttributeSimilarityValidator'},
    {'NAME': 'django.contrib.auth.password_validation.MinimumLengthValidator',
     'OPTIONS': {'min_length': 8}},
    {'NAME': 'django.contrib.auth.password_validation.CommonPasswordValidator'},
    {'NAME': 'django.contrib.auth.password_validation.NumericPasswordValidator'},
]


# ═══════════════════════════════════════════════════════════
#  INTERNATIONALIZATION
# ═══════════════════════════════════════════════════════════

LANGUAGE_CODE = 'en-us'
TIME_ZONE = 'Asia/Kolkata'
USE_I18N = True
USE_TZ = True

TIME_FORMAT = 'h:i:s A'
DATE_FORMAT = 'd M Y'
DATETIME_FORMAT = 'd M Y h:i:s A'


# ═══════════════════════════════════════════════════════════
#  STATIC FILES
# ═══════════════════════════════════════════════════════════

STATIC_URL = '/static/'
STATICFILES_DIRS = [BASE_DIR / 'static']
STATIC_ROOT = BASE_DIR / 'staticfiles'
# STATICFILES_STORAGE = 'whitenoise.storage.CompressedManifestStaticFilesStorage'
# Use compressed + hashed names in production; simple storage in dev
if IS_PRODUCTION:
    STATICFILES_STORAGE = 'whitenoise.storage.CompressedManifestStaticFilesStorage'
else:
    STATICFILES_STORAGE = 'django.contrib.staticfiles.storage.StaticFilesStorage'


# ═══════════════════════════════════════════════════════════
#  DEFAULT PRIMARY KEY
# ═══════════════════════════════════════════════════════════

DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'


# ═══════════════════════════════════════════════════════════
#  AUTH
# ═══════════════════════════════════════════════════════════

LOGIN_URL = '/login/'
LOGIN_REDIRECT_URL = '/dashboard/'
LOGOUT_REDIRECT_URL = '/login/'


# ═══════════════════════════════════════════════════════════
#  SECURITY HEADERS
# ═══════════════════════════════════════════════════════════

SECURE_CONTENT_TYPE_NOSNIFF = True
SECURE_BROWSER_XSS_FILTER = True   # No-op on modern browsers, harmless
X_FRAME_OPTIONS = 'DENY'
SECURE_REFERRER_POLICY = 'strict-origin-when-cross-origin'

# HTTPS enforcement
SECURE_SSL_REDIRECT = env_bool('SECURE_SSL_REDIRECT', default=IS_PRODUCTION)
SECURE_PROXY_SSL_HEADER = ('HTTP_X_FORWARDED_PROTO', 'https')

# HSTS — tells browsers to only use HTTPS for 1 year
SECURE_HSTS_SECONDS = 31536000 if IS_PRODUCTION else 0
SECURE_HSTS_INCLUDE_SUBDOMAINS = IS_PRODUCTION
SECURE_HSTS_PRELOAD = IS_PRODUCTION


# ═══════════════════════════════════════════════════════════
#  SESSION SECURITY
# ═══════════════════════════════════════════════════════════

SESSION_COOKIE_SECURE = IS_PRODUCTION   # HTTPS-only cookie in prod
SESSION_COOKIE_HTTPONLY = True          # JS cannot read
SESSION_COOKIE_SAMESITE = 'Lax'         # CSRF defense
SESSION_EXPIRE_AT_BROWSER_CLOSE = False # Keep session for busy HR users
SESSION_COOKIE_AGE = 3600 * 8           # 8 hours (was 1 hour — too short for daily HR work)


# ═══════════════════════════════════════════════════════════
#  CSRF SECURITY
# ═══════════════════════════════════════════════════════════

CSRF_COOKIE_SECURE = IS_PRODUCTION   # HTTPS-only in prod
CSRF_COOKIE_HTTPONLY = False         # MUST be False — template JS needs to read CSRF token for AJAX
CSRF_COOKIE_SAMESITE = 'Lax'


# ═══════════════════════════════════════════════════════════
#  APPLICATION ROLES
# ═══════════════════════════════════════════════════════════

ADMIN_ROLES = [
    'HR Admin',
    'Manager',
    'Supervisor',
    'Team Lead',
    'Operations',
]


# ═══════════════════════════════════════════════════════════
#  MEDIA FILES (user uploads: profile pics, attachments)
# ═══════════════════════════════════════════════════════════

MEDIA_URL = '/media/'
MEDIA_ROOT = BASE_DIR / 'media'

# Ensure directory exists
MEDIA_ROOT.mkdir(parents=True, exist_ok=True)

# ═══════════════════════════════════════════════════════════
#  RATE LIMITING — client IP behind Render's proxy
# ═══════════════════════════════════════════════════════════

RATELIMIT_IP_META_KEY = 'HTTP_X_FORWARDED_FOR'
    


# ═══════════════════════════════════════════════════════════
#  FILE UPLOAD LIMITS (DoS prevention)
# ═══════════════════════════════════════════════════════════

# Files above this stream to disk (default: 2.5 MB)
FILE_UPLOAD_MAX_MEMORY_SIZE = 5 * 1024 * 1024        # 5 MB

# Max POST body size (non-file form data)
DATA_UPLOAD_MAX_MEMORY_SIZE = 10 * 1024 * 1024       # 10 MB

# Max number of fields in a POST (form field flood prevention)
DATA_UPLOAD_MAX_NUMBER_FIELDS = 1000

# Allowed image extensions (used by validators below)
ALLOWED_IMAGE_EXTENSIONS = ['jpg', 'jpeg', 'png', 'gif', 'webp']
MAX_IMAGE_SIZE_MB = 2

# Allowed attachment extensions
ALLOWED_ATTACHMENT_EXTENSIONS = ['pdf', 'jpg', 'jpeg', 'png', 'doc', 'docx']
MAX_ATTACHMENT_SIZE_MB = 5


# ═══════════════════════════════════════════════════════════════
# CONTENT SECURITY POLICY (CSP)
# ═══════════════════════════════════════════════════════════════

CONTENT_SECURITY_POLICY = {
    'DIRECTIVES': {
        'default-src': ("'self'",),
        'script-src': (
            "'self'",
            "'unsafe-inline'",           # needed for inline JS in templates
            'cdn.jsdelivr.net',
            'cdnjs.cloudflare.com',
        ),
        'style-src': (
            "'self'",
            "'unsafe-inline'",           # needed for inline <style>
            'cdn.jsdelivr.net',
            'cdnjs.cloudflare.com',
            'fonts.googleapis.com',
        ),
        'img-src': (
            "'self'",
            'data:',                     # base64 images
            'blob:',
        ),
        'font-src': (
            "'self'",
            'fonts.gstatic.com',
            'cdnjs.cloudflare.com',
        ),
        'connect-src': (
            "'self'",
            "data:",
        ),
        'frame-ancestors': ("'none'",),  # can't be iframed
        'base-uri': ("'self'",),         # prevents base tag hijack
        'form-action': ("'self'",),      # forms only submit to same origin
    }
}




# ═══════════════════════════════════════════════════════════════
# PERMISSIONS POLICY — restrict browser APIs
# ═══════════════════════════════════════════════════════════════

PERMISSIONS_POLICY = {
    'geolocation': ['self'],
    'camera': ['self'],
    'microphone': [],
    'payment': [],
    'usb': [],
}



# ═══════════════════════════════════════════════════════════════
# PERMISSIONS POLICY MIDDLEWARE
# Restricts browser APIs (geolocation, camera, mic, etc.)
# ═══════════════════════════════════════════════════════════════

class PermissionsPolicyMiddleware:
    """
    Adds Permissions-Policy header to every response.
    Restricts browser features to safe defaults.
    Geolocation is allowed for self (needed for GPS clock-in).
    """

    def __init__(self, get_response):
        self.get_response = get_response
        self.policy = (
            "geolocation=(self), "
            "camera=(self), "
            "microphone=(), "
            "payment=(), "
            "usb=()"
        )

    def __call__(self, request):
        response = self.get_response(request)
        response['Permissions-Policy'] = self.policy
        return response
    

# ═══════════════════════════════════════════════════════════
#  WebAuthn (Device Verification)
# ═══════════════════════════════════════════════════════════

WEBAUTHN_RP_ID = os.environ.get('WEBAUTHN_RP_ID', 'localhost')
WEBAUTHN_RP_NAME = os.environ.get('WEBAUTHN_RP_NAME', 'NitoHR')
WEBAUTHN_ORIGIN = os.environ.get('WEBAUTHN_ORIGIN', 'http://localhost:8000')


# ═══════════════════════════════════════════════════════════
#  KIOSK FACE RECOGNITION
#  KIOSK_FACE_SIM_MIN must equal SIM_MIN in static kiosk.js.
#  All are on Human's match.similarity scale (0..1).
#  Calibrate with:  python manage.py shell < calibrate_faces.py
#  Each can be overridden by an environment variable of the same name.
# ═══════════════════════════════════════════════════════════

KIOSK_FACE_SIM_MIN          = float(os.environ.get('KIOSK_FACE_SIM_MIN', '0.70'))          # live scan must reach this
KIOSK_FACE_SIM_MARGIN       = float(os.environ.get('KIOSK_FACE_SIM_MARGIN', '0.06'))       # best must beat 2nd employee by this
KIOSK_DUP_SIM               = float(os.environ.get('KIOSK_DUP_SIM', '0.85'))               # same face under 2 employees
KIOSK_TEMPLATE_CONSIST_MIN  = float(os.environ.get('KIOSK_TEMPLATE_CONSIST_MIN', '0.45'))  # 5 register samples = same person
KIOSK_DEBUG_SCORES          = env_bool('KIOSK_DEBUG_SCORES', default=True)                  # False after calibration
