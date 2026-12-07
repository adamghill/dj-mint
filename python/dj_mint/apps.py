from django.apps import AppConfig


class DjMintConfig(AppConfig):
    name = "dj_mint"
    verbose_name = "dj_mint"

    def ready(self):
        from . import install

        install()
