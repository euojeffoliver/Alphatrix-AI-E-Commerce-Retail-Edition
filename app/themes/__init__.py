"""ALPHATRIX THEMES: presets visuais configuraveis para diferentes segmentos do varejo."""

from app.themes.presets import THEME_PRESETS, get_theme_preset, list_theme_presets
from app.themes.theme_service import apply_theme_preset

__all__ = ["THEME_PRESETS", "get_theme_preset", "list_theme_presets", "apply_theme_preset"]
