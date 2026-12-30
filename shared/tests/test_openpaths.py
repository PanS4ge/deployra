import pytest

from deployra_common import openpaths


@pytest.mark.parametrize(("pattern", "uri", "ok"), [
    ("/public/link", "/public/link", True), ("/public/link", "/public/link/", False), ("/v/*", "/v/", True), ("/v/*", "/v", False), ("/v/*", "/v/a/b?c=/../", True),
    ("/v/*.mp4", "/v/a.mp4", True), ("/v/*.mp4", "/v/a/b.mp4", False), ("/**/*.css", "/a/b/c.css", True), ("/", "/", True), ("/", "/a", False),
    ("/a.b", "/axb", False), ("/żółw", "/%C5%BC%C3%B3%C5%82w", True), ("/a b", "/a%20b", True), ("/v/*", "/v/..;/x", False), ("/v/*", "/v/a#b", False),
])  # fmt: skip
def test_matching(pattern, uri, ok):
    assert openpaths.matches([openpaths.check(pattern)], uri) is ok


def test_whole_address_and_encoded_paths_are_accepted():
    assert openpaths.check("https://a.example.com/v/film?x=1") == "/v/film" and openpaths.check("/%C5%BC") == "/ż"


@pytest.mark.parametrize("bad", ["", "v", "/*", "/**", "https://a.example.com/*", "/a/../b", "/a//b", "/a%2fb%252e", '/a"b', "/a;b", "/a\nb", "/a{1}", "/a|b", "/" + "a" * 300])
def test_bad_patterns(bad):
    with pytest.raises(ValueError):
        openpaths.check(bad)
