"""Saved account logos, and the optional Logo.dev search."""

from __future__ import annotations

import base64

import httpx
import pytest
from fastapi.testclient import TestClient

from spectra import logos
from spectra.db import BookmarkDB
from tests.test_web_server import client, web_settings  # noqa: F401

PNG = b"\x89PNG\r\n\x1a\nlogo"
KEY = "sk_test_123456"


def data_url(content: bytes = PNG) -> str:
    return "data:image/png;base64," + base64.b64encode(content).decode()


@pytest.fixture
def calls(monkeypatch: pytest.MonkeyPatch, web_settings) -> list[httpx.Request]:  # noqa: F811
    """A Logo.dev that knows Example, and whose best match for Demo has no logo."""
    with BookmarkDB(web_settings.db_path) as db:
        db.set_app_setting("base_currency", "EUR")
    seen: list[httpx.Request] = []
    known = {
        "Example": [("EXAMPLE Innovation", "exampleinnovation.com"), ("Example", "example.com"), ("EXAMPLE", "example.it")],
        "Banca Demo": [("Banca Demo", "nologo.it"), ("Demo", "demo.it")],
        "Postepay Evolution": [("Evolution", "evolution.com")],
        "Generic": [("Generic", "small.it"), ("Generic Italia", "generic.it")],
        "Visa": [("Visa", "visa.com")],
        "Zara": [("ZARA", "hizara.it"), ("Zara", "zara-jobs.it"), ("Zara", "zara.com")],
        "Coop": [("Coop", "coop.ch"), ("Coop", "coop.farm"), ("Coop", "e-coop.it")],
    }

    def answer(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.host == "img.logo.dev":
            return httpx.Response(200, content=PNG + (b"small" if request.url.path.endswith("/32") else b""))
        if request.headers["authorization"] != f"Bearer {KEY}":
            return httpx.Response(401, json={"msg": "invalid"})
        if request.url.path == "/v2/search":
            return httpx.Response(200, json={"data": [
                {"name": company, "domain": domain, "logo_url": f"https://img.logo.dev/{domain}?token=pk_x"}
                for company, domain in known.get(request.url.params["q"], [])
            ] + [{"name": "Bad", "domain": "../x", "logo_url": "javascript:alert(1)"}]})
        if request.url.params["domain"] == "nologo.it":
            return httpx.Response(202, json={"data": {"status": "not_indexed"}})
        side = 32 if request.url.params["domain"] == "small.it" else 200
        return httpx.Response(200, json={"data": {
            "url": f"https://img.logo.dev/assets/{side}", "source": {"width": side, "height": side, "is_vector": False},
        }})

    monkeypatch.setattr(logos, "_client", lambda: httpx.Client(transport=httpx.MockTransport(answer)))
    return seen


def turn_on(client: TestClient) -> None:  # noqa: F811
    assert client.put("/api/settings/logo-dev", json={"enabled": True, "key": KEY}).status_code == 200


def test_saved_pictures_are_offered_until_deleted(client: TestClient, web_settings, calls) -> None:  # noqa: F811
    assert client.get("/api/logos").json() == {"logos": []}

    def save(content: bytes) -> str:
        return client.post("/api/logos", json={"name": "Crédit Generic", "image": data_url(content)}).json()["file"]

    assert [save(PNG), save(PNG), save(PNG + b"2")] == ["credit-generic.png", "credit-generic.png", "credit-generic-2.png"]
    assert client.post("/api/logos", json={"name": "../../x", "image": data_url(b"<svg/>")}).status_code == 400
    assert client.post("/api/logos", json={"name": "../../x", "image": data_url()}).json()["file"] == "x.png"

    folder = web_settings.logos_dir
    (folder / "by_hand.webp").write_bytes(b"RIFF")
    (folder / "page.svg").write_text("<svg/>")
    (folder / "link.png").symlink_to(web_settings.db_path)
    listed = [item["file"] for item in client.get("/api/logos").json()["logos"]]
    assert listed == ["by_hand.webp", "credit-generic-2.png", "credit-generic.png", "x.png"]

    picture = client.get("/api/logos/credit-generic.png")
    assert (picture.content, picture.headers["content-type"]) == (PNG, "image/png")
    for name in ("page.svg", "link.png", "..%2Fweb.db", "missing.png"):
        assert client.get(f"/api/logos/{name}").status_code == 404
        assert client.delete(f"/api/logos/{name}").status_code == 404
    assert client.delete("/api/logos/x.png").status_code == 200
    assert client.get("/api/logos/x.png").status_code == 404
    assert not calls


def test_nothing_is_sent_while_the_search_is_off(client: TestClient, calls) -> None:  # noqa: F811
    assert client.post("/api/logo-search", json={"name": "Example"}).status_code == 409
    assert client.post("/api/logo-search/logo", json={"domain": "example.it"}).status_code == 409
    assert client.post("/api/accounts", json={"name": "Example"}).json()["account"]["logo"] == ""
    assert 'id="logoResults"' not in client.get("/accounts").text
    assert not calls


def test_the_key_is_tried_kept_and_never_shown(client: TestClient, web_settings, calls) -> None:  # noqa: F811
    def save(**body) -> tuple[int, str]:
        response = client.put("/api/settings/logo-dev", json=body)
        return response.status_code, response.json().get("error", "")

    assert save(enabled=True)[0] == 400
    assert save(enabled=True, key="pk_public_key")[0] == 400
    assert not calls
    assert save(enabled=True, key="sk_wrong_key") == (400, "Logo.dev does not accept this key.")
    turn_on(client)
    for path in ("/settings", "/accounts", "/api/settings"):
        assert KEY not in client.get(path).text
    # Off and on again uses the saved key; deleting it turns the search off.
    assert save(enabled=False)[0] == 200
    assert client.post("/api/logo-search", json={"name": "Example"}).status_code == 409
    assert save(enabled=True)[0] == 200
    assert save(enabled=False, key="")[0] == 200
    assert save(enabled=True)[0] == 400
    with BookmarkDB(web_settings.db_path) as db:
        assert db.get_app_setting(logos.KEY_SETTING) == ""


def test_search_and_choice(client: TestClient, calls) -> None:  # noqa: F811
    turn_on(client)
    results = client.post("/api/logo-search", json={"name": "Conto Example"}).json()["results"]
    assert [item["domain"] for item in results] == ["example.it", "example.com", "exampleinnovation.com"]
    assert results[0]["preview"].startswith("https://img.logo.dev/example.it?token=pk_x&")
    assert client.post("/api/logo-search/logo", json={"domain": "example.it"}).json() == {"logo": data_url()}
    # The secret key goes to the API only, not to the address of the picture.
    assert calls[-1].url.host == "img.logo.dev" and "authorization" not in calls[-1].headers
    for domain in ("nologo.it", "http://localhost/", ""):
        assert client.post("/api/logo-search/logo", json={"domain": domain}).status_code == 404
    for name, best in (("Zara", "zara.com"), ("Coop", "e-coop.it")):
        assert client.post("/api/logo-search", json={"name": name}).json()["results"][0]["domain"] == best


def test_a_new_account_takes_a_matching_logo_unless_one_was_chosen(client: TestClient, calls) -> None:  # noqa: F811
    turn_on(client)

    def created(**fields) -> str:
        return client.post("/api/accounts", json=fields).json()["account"]["logo"]

    assert created(name="Banca Demo / Example") == data_url()
    assert created(name="Unknown") == ""
    # Another company is offered in the picker, but never chosen; a small picture gives way to a sharp one.
    assert created(name="Postepay Evolution") == ""
    results = client.post("/api/logo-search", json={"name": "Postepay Evolution"}).json()["results"]
    assert [(item["domain"], item["match"]) for item in results] == [("evolution.com", False)]
    assert created(name="Generic") == data_url()
    before = len(calls)
    assert created(name="Example", logo="") == ""
    assert created(name="Example 2", logo=data_url(PNG + b"mine")) == data_url(PNG + b"mine")
    assert len(calls) == before


def test_search_failures_do_not_stop_an_account(client: TestClient, calls, monkeypatch) -> None:  # noqa: F811
    turn_on(client)

    def answer_with(status: int) -> None:
        transport = httpx.MockTransport(lambda request: httpx.Response(status))
        monkeypatch.setattr(logos, "_client", lambda: httpx.Client(transport=transport))

    for status, message in ((429, "The Logo.dev limit has been reached. Try again later."),
                            (500, "Logo.dev cannot be reached right now.")):
        answer_with(status)
        response = client.post("/api/logo-search", json={"name": "Example"})
        assert (response.status_code, response.json()["error"]) == (502, message)
        assert client.post("/api/accounts", json={"name": f"Example {status}"}).json()["account"]["logo"] == ""


def test_search_terms_leave_out_generic_words() -> None:
    assert logos.search_terms("Conto cointestato Banca Demo 1234") == ["Banca Demo", "Banca"]
    assert logos.search_terms("A26") == ["A26"]
    assert logos.search_terms("Carta 12") == []
    assert logos.search_terms("a b c d") == ["a b c d", "a b c", "a b"]


@pytest.mark.parametrize(("name", "company", "domain", "distance"), [
    ("Credit Generic", "Crédit Generic", "credit-generic.fr", 0),
    ("Credit Generic", "credit-generic-sa.fr", "credit-generic-sa.fr", 1),
    ("Credit Generic", "Credit Other", "credit-other.com", None),
    ("Credit Generic", "Generic", "generic.mx", None),
    ("Conto Banca Demo", "bancademo.it", "bancademo.it", 0),
    ("Banca Demo", "Banca Patrimoni Demo & C.", "bpd.it", 2),
    ("Sample", "SampleBank", "samplebank.com", 0),
    ("Revolut vacanze", "Revolut", "revolut.com", 1),
    ("Example", "EXAMPLE Innovation", "exampleinnovation.com", 1),
    ("Postepay Evolution", "Evolution", "evolution.com", None),
    ("Conto corrente", "Corrente", "corrente.it", None),
])
def test_match_distance(name: str, company: str, domain: str, distance: int | None) -> None:
    assert logos.match_distance(name, company, domain) == distance
