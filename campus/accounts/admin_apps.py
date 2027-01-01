"""Django's admin app, using the project's admin site (L-01 demo surface; TR-SEC-01).

settings.INSTALLED_APPS lists this class instead of "django.contrib.admin". Django then
builds `django.contrib.admin.site` from CampusAdminSite, so every `admin.site.register(...)`
and the "admin/" URL use it. This is Django's documented way to override the default
admin site. The module imports no models: Django loads it before the apps are ready.
"""

from django.contrib.admin.apps import AdminConfig


class CampusAdminConfig(AdminConfig):
    default_site = "campus.accounts.admin_site.CampusAdminSite"
