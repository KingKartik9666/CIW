"""Entry point of the web process (TR-ARC-01)."""

import os

from django.core.wsgi import get_wsgi_application

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "campus.config.settings")

application = get_wsgi_application()
