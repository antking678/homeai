"""UI language. English is the source language; other languages are catalogs in i18n/<lang>.json
(key = the English text, value = the translation). Missing entries fall back to English.

- `tr("Text {n}", n=3)` in Python, `{{ _("Text {n}", n=3) }}` in templates.
- `N_("Text")` only marks a string for translation (for labels kept in module-level tables); translate it
  where it is shown, e.g. `{{ _(f.label) }}`.
- One language for the whole household, stored in settings.ui_lang (pushes and the morning brief use it too).
  The installer default comes from HOMEAI_LANG (en if unset).
Check for untranslated strings with: python scripts/i18n_check.py
"""
import json
import os
from pathlib import Path

LANGS = {"en": "English", "zh": "中文"}
DEFAULT = os.environ.get("HOMEAI_LANG", "en") if os.environ.get("HOMEAI_LANG", "en") in LANGS else "en"
_DIR = Path(__file__).parent / "i18n"
_catalogs: dict[str, dict[str, str]] = {}
_current = DEFAULT


def _catalog(lang: str) -> dict:
    if lang not in _catalogs:
        p = _DIR / f"{lang}.json"
        _catalogs[lang] = json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}
    return _catalogs[lang]


def lang() -> str:
    return _current


def load():
    """Read the saved language (called at startup)."""
    global _current
    try:
        from .tasks import setting
        v = setting("ui_lang")
        _current = v if v in LANGS else DEFAULT
    except Exception:  # noqa: BLE001  settings table may not exist yet
        _current = DEFAULT


def set_lang(v: str):
    global _current
    if v not in LANGS:
        return
    from .tasks import set_setting
    set_setting("ui_lang", v)
    _current = v


def tr(text: str, **kw) -> str:
    if not isinstance(text, str):
        return text
    out = text if _current == "en" else _catalog(_current).get(text, text)
    if kw:
        try:
            return out.format(**kw)
        except (KeyError, IndexError, ValueError):
            return text.format(**kw)
    return out


def N_(text: str) -> str:
    return text
