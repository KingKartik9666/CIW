"""campus.config as an installed app (decision note 003).

It has no models. It is installed only so that `manage.py` finds its command `seed_demo`
(campus/config/management/commands/seed_demo.py).
"""

from django.apps import AppConfig


class ConfigConfig(AppConfig):
    name = "campus.config"
    label = "config"
