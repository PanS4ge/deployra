"""Parametry z adresu i z `params` muszą dojść oba (httpx sam zastępuje pierwsze drugimi)."""

from deployra_common.client import SignedClient


def test_params_are_added_to_the_ones_in_the_path():
    client = SignedClient("http://wezel:2750", b"s" * 32)
    url = client.build("GET", "/api/containers/abc/logs?ep=ct-101", params={"tail": 300}).url
    assert dict(url.params) == {"ep": "ct-101", "tail": "300"} and url.path == "/api/containers/abc/logs"
    assert dict(client.build("GET", "/api/x", params={"a": "b c"}).url.params) == {"a": "b c"}
    assert dict(client.build("GET", "/api/x?ep=local").url.params) == {"ep": "local"}
