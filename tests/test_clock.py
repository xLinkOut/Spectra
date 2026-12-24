"""The saved time zone decides which day is today."""

from __future__ import annotations

import os
import time
from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient

from spectra.clock import set_timezone, timezones
from tests.test_web_server import client, web_settings  # noqa: F401

pytestmark = pytest.mark.skipif(not timezones(), reason="this system cannot change time zone")


@pytest.fixture(autouse=True)
def server_timezone() -> Iterator[None]:
    yield
    set_timezone("")


def test_zone_changes_the_local_day_and_can_be_removed() -> None:
    before = os.environ.get("TZ")
    noon = 1_782_907_200  # 2026-07-01 12:00 UTC
    set_timezone("Pacific/Kiritimati")
    assert time.localtime(noon)[:4] == (2026, 7, 2, 2)
    set_timezone("Europe/Rome")
    assert time.localtime(noon)[:4] == (2026, 7, 1, 14)
    set_timezone("Not/AZone")
    assert os.environ.get("TZ") == before


def test_zone_is_saved_and_applied(client: TestClient) -> None:  # noqa: F811
    def save(value) -> int:
        return client.patch("/api/settings/preferences", json={"timezone": value}).status_code

    assert save("Pacific/Kiritimati") == 200
    assert time.localtime().tm_gmtoff == 14 * 3600
    client.patch("/api/settings/preferences", json={"base_currency": "EUR"})
    assert '<option value="Pacific/Kiritimati" selected>' in client.get("/settings").text
    assert [save(value) for value in ("Mars/Base", None, 3, ["UTC"])] == [400] * 4
    assert save("") == 200
