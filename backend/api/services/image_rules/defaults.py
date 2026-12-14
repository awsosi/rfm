"""
Built-in image rules with their default values.

Plain data without imports: migration 024 seeds the first configuration
version from it, and "Przywróć domyślne" copies from it. Tag names were
confirmed with ``exiftool -G1 -n`` (13.25). Messages are shown to users as is.
"""

import copy

# Sorted, as engine.check_config stores them: no false changes in the history
_COMMON = ["jpg", "png", "tif"]
_ALL = ["bmp", "gif", "jpg", "png", "tif", "webp"]


def _rule(rule_id, name, message, params, *, formats=_COMMON, severity="block",
          on_missing="block", enabled=True):
    return {
        "id": rule_id,
        "kind": rule_id,
        "builtin": True,
        "name": name,
        "enabled": enabled,
        "severity": severity,
        "formats": list(formats),
        "scope": "both",
        "on_missing": on_missing,
        "message": message,
        "exceptions": [],
        "params": params,
    }


_BUILTIN_RULES = [
    _rule(
        "dimensions", "Wymiary",
        "{file}: wymiary {value} px, wymagane {expected}",
        {"width": 2000, "height": 3000, "mode": "exact", "tolerance": 0},
        formats=_ALL,
    ),
    _rule(
        "dpi", "Rozdzielczość (DPI)",
        "{file}: rozdzielczość {value} dpi, wymagane {expected}",
        # JPEGs saved without a JFIF header carry no container DPI, hence "warn"
        {"min": 70, "max": 72, "precision": 0, "source": "container"},
        on_missing="warn",
    ),
    _rule(
        "color_mode", "Tryb koloru",
        "{file}: tryb koloru {value}, wymagany {expected}",
        {"allowed_types": ["rgb"], "alpha_allowed": True, "allowed_bit_depths": [8]},
    ),
    _rule(
        "icc_profile", "Profil ICC",
        "{file}: profil ICC {value}, wymagany {expected}",
        {"descriptions": ["sRGB IEC61966-2.1"], "match": "exact", "require_rgb": True},
        on_missing="warn",
    ),
    _rule(
        "photoshop_mode", "Tryb koloru w Photoshopie",
        "{file}: tryb Photoshop {value}, wymagany {expected}",
        {"allowed": [3]},
        on_missing="skip",
    ),
    _rule(
        "desaturation", "Odbarwienie (Camera Raw)",
        "{file}: zdjęcie odbarwione w Camera Raw ({value})",
        {
            "saturation_threshold": -100,
            "check_grayscale": True,
            "vibrance_threshold": None,
            "hsl_threshold": None,
            "hsl_mode": "all",
        },
        on_missing="skip",
    ),
    _rule(
        "format_consistency", "Zgodność formatu",
        "{file}: rozszerzenie nie zgadza się z zawartością (plik to {value}, oczekiwano {expected})",
        {},
        formats=_ALL,
    ),
    _rule(
        "file_size", "Rozmiar pliku",
        "{file}: rozmiar {value} kB, wymagane {expected}",
        {"min_kb": None, "max_kb": None},
        formats=_ALL, severity="warn", on_missing="skip", enabled=False,
    ),
]


def builtin_rules() -> list:
    """Fresh copies of the built-in rules with default values."""
    return copy.deepcopy(_BUILTIN_RULES)


def default_config() -> dict:
    return {"rules": builtin_rules()}
