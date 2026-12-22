"""Strona startowa nowej aplikacji HTML: gotowa, bez zasobów z zewnątrz i bez niewypełnionych pól."""

import re

import pytest

from deployra_common import i18n
from deployra_backend.services import starter_page


@pytest.mark.parametrize("lang", ["pl", "en"])
def test_page_is_complete(lang):
    if hasattr(i18n, "set_language"):
        i18n.set_language(lang)
    page = starter_page.render("moja-strona")
    assert page.lstrip().lower().startswith("<!doctype html>") and "Deployr" in page
    assert not re.search(r"\{[a-z_0-9]+\}|\[\[|node\.placeholder", page)
    assert not re.search(r'(src|href)="https?://', page) and "prefers-color-scheme" in page


def test_name_is_escaped():
    assert "<script>x" not in starter_page.render("<script>x")
