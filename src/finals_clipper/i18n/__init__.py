"""The app's languages: Russian (the source: every string is written in it) and English.

English is a dictionary from the Russian text to the English one, in `en/*.json` (one file
per part of the app). A key may hold `{name}` placeholders: it then matches any text there,
and the value puts that text (itself translated, if it is Russian) where the same name
stands. A value "singular|plural" picks by the first placeholder: "1" takes the first.

Pages are translated in the browser by `i18n.js` (sent ahead of nav.js), which swaps any
text and tooltip found in the dictionary, also the ones a page builds later; Python calls
`tr` where its text leaves the app outside a page (notifications, the tray's menu).
"""

from __future__ import annotations

import functools
import json
import logging
import re
import sys
from importlib import resources
from typing import Literal

log = logging.getLogger(__name__)

Language = Literal["ru", "en"]
SETTINGS = ("auto", "ru", "en")
# Windows UI languages answered in Russian (primary language ids): Russian, Ukrainian,
# Belarusian, Kazakh. Everyone else gets English.
RUSSIAN_SPEAKING = {0x19, 0x22, 0x23, 0x3F}
CYRILLIC = re.compile("[\u0400-\u04ff]")
PLACEHOLDER = re.compile(r"\{(\w+)\}")
NUMBER = r"-?\d+(?:[.,]\d+)?"  # what {n} matches: a key with "{n} клипов" means a count
# A path inside a message stays as it is (a folder may be named in Russian).
PATH = re.compile(r"[A-Za-z]:[\\/]|\\")

_language: Language = "ru"


def system_language() -> Language:
    """Russian when Windows says the player reads it: its display language, the regional
    format or an installed keyboard layout is Russian, Ukrainian, Belarusian or Kazakh
    (many run an English Windows with a Russian keyboard); else English."""
    if sys.platform != "win32":
        return "ru"
    try:
        ids = _windows_languages()
    except (AttributeError, OSError):
        return "ru"
    return "ru" if any(i & 0x3FF in RUSSIAN_SPEAKING for i in ids) else "en"


def _windows_languages() -> list[int]:
    import ctypes

    kernel32, user32 = ctypes.windll.kernel32, ctypes.windll.user32
    ids = [kernel32.GetUserDefaultUILanguage(), kernel32.GetUserDefaultLCID()]
    count = user32.GetKeyboardLayoutList(0, None)
    layouts = (ctypes.c_void_p * count)()
    user32.GetKeyboardLayoutList(count, layouts)
    ids += [(h or 0) & 0xFFFF for h in layouts]  # the low word: the layout's language
    return ids


def set_language(setting: str) -> Language:
    """Use `setting` ("auto", "ru" or "en"); the language now in use."""
    global _language
    _language = system_language() if setting not in ("ru", "en") else setting  # type: ignore[assignment]
    return _language


def language() -> Language:
    return _language


@functools.cache
def catalog(lang: str = "en") -> dict[str, str]:
    """Russian → `lang`, all parts merged."""
    merged: dict[str, str] = {}
    folder = resources.files(__package__).joinpath(lang)
    if not folder.is_dir():
        return merged
    for item in sorted(folder.iterdir(), key=lambda i: i.name):
        if not item.name.endswith(".json"):
            continue
        try:
            part = json.loads(item.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            log.exception("bad translation file %s", item.name)
            continue
        merged.update({k: v for k, v in part.items() if isinstance(v, str) and v})
    return merged


@functools.cache
def _compiled(
    lang: str,
) -> tuple[dict[str, str], list[tuple[re.Pattern[str], str, list[str]]]]:
    exact: dict[str, str] = {}
    patterns: list[tuple[re.Pattern[str], str, list[str]]] = []
    for key, value in catalog(lang).items():
        if PLACEHOLDER.search(key):
            patterns.append((pattern(key), value, PLACEHOLDER.findall(key)))
        else:
            exact[key] = value
    # Longer keys first: "{n} клипов в папке" before "{n} клипов".
    patterns.sort(key=lambda p: -len(p[0].pattern))
    return exact, patterns


def pattern(key: str) -> re.Pattern[str]:
    """`key` as a regex: placeholders match any text, the rest itself."""
    out, at = [], 0
    for m in PLACEHOLDER.finditer(key):
        out.append(re.escape(key[at : m.start()]))
        out.append(f"(?P<{m.group(1)}>{NUMBER if m.group(1) == 'n' else '.+?'})")
        at = m.end()
    out.append(re.escape(key[at:]))
    return re.compile("^" + "".join(out) + "$", re.DOTALL)


def fill(value: str, groups: dict[str, str], names: list[str], lang: str, depth: int) -> str:
    if "|" in value:
        one, _, many = value.partition("|")
        first = groups.get(names[0], "") if names else ""
        value = one if first.strip() == "1" else many

    def put(m: re.Match[str]) -> str:
        part = groups.get(m.group(1), m.group(0))
        return part if PATH.search(part) else _tr(part, lang, depth + 1)

    return PLACEHOLDER.sub(put, value)


def _tr(text: str, lang: str, depth: int = 0) -> str:
    if lang == "ru" or depth > 3 or not CYRILLIC.search(text):
        return text
    exact, patterns = _compiled(lang)
    stripped = text.strip()
    if stripped in exact:
        return text.replace(stripped, exact[stripped])
    for regex, value, names in patterns:
        m = regex.match(stripped)
        if m:
            return text.replace(stripped, fill(value, m.groupdict(), names, lang, depth))
    for sep in ("; ", ", ", ": "):  # a list or "what: why" of known parts
        if sep in stripped:
            parts = stripped.split(sep)
            done = [_tr(p, lang, depth + 1) for p in parts]
            if done != parts:
                return text.replace(stripped, sep.join(done))
    return text


def tr(text: str) -> str:
    """`text` in the app's language (unchanged when there is no translation)."""
    return _tr(text, _language)


def script() -> str:
    """What pages run before nav.js: the language, its dictionary and the translator."""
    lang = _language
    data = json.dumps(catalog(lang) if lang != "ru" else {}, ensure_ascii=False)
    code = resources.files(__package__).joinpath("i18n.js").read_text(encoding="utf-8")
    from finals_clipper import version

    head = f"window.FC_LANG = {json.dumps(lang)};\nwindow.FC_VERSION = {json.dumps(version())};\n"
    return f"{head}window.FC_I18N = {data};\n{code}\n"
