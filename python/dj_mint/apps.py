from django.apps import AppConfig


class DjMintConfig(AppConfig):
    name = "dj_mint"
    verbose_name = "dj_mint"

    def ready(self):
        from django.conf import settings

        from . import install

        # DJ_MINT = {"ENABLED": False} turns the app into a no-op (a kill switch that needs no code
        # change); {"LAZY": False} keeps the Rust hydration and shape cache but not the lazy layer.
        options = getattr(settings, "DJ_MINT", {})

        if options.get("ENABLED", True):
            install(lazy=options.get("LAZY", True))
