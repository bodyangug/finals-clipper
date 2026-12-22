from __future__ import annotations

import json
import re
from html.parser import HTMLParser
from importlib import resources
from typing import TYPE_CHECKING

import pytest

from finals_clipper import i18n

if TYPE_CHECKING:
    from collections.abc import Iterator

REAL_SYSTEM_LANGUAGE = i18n.system_language  # before conftest's "always Russian"


@pytest.fixture
def english(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    catalog = {
        "Клипы": "Clips",
        "{n} клип": "{n} clip|{n} clips",
        "{n} клипов": "{n} clips",
        "свободно {gb} ГБ": "{gb} GB free",
        "Матч закончился: {what}": "Match over: {what}",
        "событий не найдено": "no events found",
    }
    monkeypatch.setattr(i18n, "catalog", lambda lang="en": catalog)
    i18n._compiled.cache_clear()
    i18n.set_language("en")
    yield
    i18n._compiled.cache_clear()


@pytest.mark.usefixtures("english")
def test_texts_patterns_and_parts_are_translated() -> None:
    assert i18n.tr("Клипы") == "Clips"
    assert i18n.tr("  Клипы\n") == "  Clips\n"  # the spacing around stays
    assert i18n.tr("1 клип") == "1 clip" and i18n.tr("21 клип") == "21 clips"
    assert i18n.tr("5 клипов") == "5 clips"
    assert i18n.tr("Матч закончился: событий не найдено") == "Match over: no events found"
    assert i18n.tr("5 клипов; свободно 640 ГБ") == "5 clips; 640 GB free"  # a list of parts
    assert i18n.tr("непонятно что") == "непонятно что"  # unknown: as it is
    assert i18n.tr("Finals Clipper") == "Finals Clipper"


def test_russian_is_the_source() -> None:
    assert i18n.language() == "ru" and i18n.tr("Клипы") == "Клипы"
    assert "FC_I18N = {}" in i18n.script()


def test_auto_reads_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(i18n, "_windows_languages", lambda: [0x409, 0x409])
    monkeypatch.setattr(i18n, "system_language", REAL_SYSTEM_LANGUAGE)
    assert i18n.set_language("auto") == "en"
    monkeypatch.setattr(i18n, "_windows_languages", lambda: [0x409, 0x422, 0x419])
    assert i18n.set_language("auto") == "ru"  # an English Windows with a Russian keyboard
    assert i18n.set_language("en") == "en"


def test_the_dictionaries_are_sound() -> None:
    """Every file parses; a value keeps its key's placeholders and is not Russian."""
    folder = resources.files("finals_clipper.i18n").joinpath("en")
    seen: dict[str, str] = {}
    for item in folder.iterdir():
        if not item.name.endswith(".json"):
            continue
        part = json.loads(item.read_text(encoding="utf-8"))
        for key, value in part.items():
            assert isinstance(value, str) and value, (item.name, key)
            assert not i18n.CYRILLIC.search(value), (item.name, key, value)
            names = set(re.findall(r"\{(\w+)\}", key))
            for form in value.split("|"):
                assert set(re.findall(r"\{(\w+)\}", form)) <= names, (item.name, key, value)
            assert seen.get(key, value) == value, f"{key!r}: two translations"
            seen[key] = value
    assert seen


class PageTexts(HTMLParser):
    """The Russian texts and tooltips written in a page's HTML, each on one line."""

    def __init__(self) -> None:
        super().__init__()
        self.found: set[str] = set()
        self._code = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._code = tag in ("script", "style")
        for name, value in attrs:
            if name in ("title", "placeholder", "aria-label", "data-menu"):
                self.handle_data(value or "")

    def handle_endtag(self, tag: str) -> None:
        self._code = False

    def handle_data(self, data: str) -> None:
        if not self._code and i18n.CYRILLIC.search(data):
            self.found.add(re.sub(r"\s*\n\s*", " ", data.strip()))


def test_every_text_of_the_pages_is_translated() -> None:
    known = i18n.catalog("en")
    pages = [p for p in resources.files("finals_clipper.ui").iterdir() if p.name.endswith(".html")]
    assert len(pages) == 5
    missing = {}
    for page in pages:
        texts = PageTexts()
        texts.feed(page.read_text(encoding="utf-8"))
        assert texts.found, page.name
        if gone := texts.found - known.keys():
            missing[page.name] = sorted(gone)
    assert missing == {}
