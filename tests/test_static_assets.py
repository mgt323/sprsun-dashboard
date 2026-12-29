"""Offline checks of the dashboard assets: PL/EN parity and no external requests."""

import re
from pathlib import Path

STATIC = Path(__file__).resolve().parents[1] / "src" / "sprsun_monitor" / "api" / "static"


def _asset(name: str) -> str:
    return (STATIC / name).read_text(encoding="utf-8")


def _message_keys() -> dict[str, set[str]]:
    block = _asset("i18n.js").split("const MESSAGES = {", 1)[1].split("\n};", 1)[0]
    polish, english = block.split("\n  en: {", 1)
    key = re.compile(r'^    "([^"]+)":', re.MULTILINE)
    return {"pl": set(key.findall(polish)), "en": set(key.findall(english))}


def test_polish_and_english_define_the_same_keys() -> None:
    keys = _message_keys()

    assert keys["pl"]
    assert keys["pl"] ^ keys["en"] == set()


def test_referenced_translation_keys_exist() -> None:
    used = set(re.findall(r'data-i18n(?:-title|-aria-label)?="([^"]+)"', _asset("index.html")))
    for script in STATIC.glob("*.js"):
        used.update(re.findall(r'\bt\(\s*"([^"]+)"', script.read_text(encoding="utf-8")))

    assert used - _message_keys()["pl"] == set()


def test_assets_make_no_external_requests() -> None:
    external = re.compile(r"""https?://|(?:src|href)=["']//|url\(\s*["']?//""")
    assets = [path for path in STATIC.rglob("*") if path.suffix in {".html", ".css", ".js"}]
    offenders = [
        path.name
        for path in assets
        if "vendor" not in path.parts and external.search(path.read_text(encoding="utf-8"))
    ]

    assert assets
    assert offenders == []


def test_polish_preserves_defrost_glossary_term() -> None:
    i18n_text = _asset("i18n.js")
    assert "odszranian" not in i18n_text.lower()
    assert '"Defrost"' in i18n_text
