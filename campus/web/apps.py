from django.apps import AppConfig


class WebConfig(AppConfig):
    """The website: pages that call the API from the browser (REQ-GEN-14, campus/web/CLAUDE.md).
    No models."""

    name = "campus.web"
    label = "web"
    verbose_name = "Website"
