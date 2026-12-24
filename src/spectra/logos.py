"""Account logos: the pictures kept by this Spectra, and the optional Logo.dev search."""

from __future__ import annotations

import base64
import binascii
import logging
import os
import re
import unicodedata
from pathlib import Path
from typing import Any

import httpx

from spectra.accounts import account_slug

logger = logging.getLogger("spectra.logos")

ENABLED_SETTING = "logo_dev_enabled"
KEY_SETTING = "logo_dev_key"

IMAGE_TYPES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp"}
_MAX_FILE_BYTES = 2 * 1024 * 1024
_MAX_LOGO_LENGTH = 100_000
_LOGO_PREFIX = "data:image/png;base64,"
_PNG_START = b"\x89PNG\r\n\x1a\n"
BAD_IMAGE = "This image cannot be used as a logo."

_API = "https://api.logo.dev/v2"
_KEY_RE = re.compile(r"sk_[A-Za-z0-9_-]{6,200}")
_DOMAIN_RE = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z0-9-]{2,63}")
# Words that say what an account is, not which bank it belongs to.
_GENERIC_WORDS = frozenset(
    "account card checking contocorrente conto corrente carta cointestato cointestata comune condiviso "
    "credito current debit debito deposito joint personal personale prepaid prepagata risparmio savings shared "
    "eur usd gbp chf jpy".split()
)
# Words many banks share, so they do not tell one from another.
_BANK_WORDS = frozenset("banca banco bank banque group groupe gruppo spa".split())
_BANK_AFFIX_RE = re.compile(r"^(?:banca|banco)(?=\w{3})|(?<=\w{3})(?:bank|banca)$")
_HOME_DOMAIN = ".it"
_MAX_RESULTS = 12
_SHARP_PIXELS = 64


# ── Pictures ─────────────────────────────────────────────────────


def png_bytes(value: Any) -> bytes:
    """Decode the small PNG that the page prepares, sent as a data URL."""
    text = str(value or "")
    try:
        if len(text) > _MAX_LOGO_LENGTH or not text.startswith(_LOGO_PREFIX):
            raise ValueError
        content = base64.b64decode(text[len(_LOGO_PREFIX):], validate=True)
        if not content.startswith(_PNG_START):
            raise ValueError
    except (ValueError, binascii.Error) as exc:
        raise ValueError(BAD_IMAGE) from exc
    return content


def clean_logo(value: Any) -> str:
    """Accept a small PNG data URL, or nothing."""
    if not value:
        return ""
    png_bytes(value)
    return str(value)


def list_logos(folder: Path) -> list[dict[str, str]]:
    """The pictures in the folder, also those copied there by hand."""
    if not folder.is_dir():
        return []
    return [
        {"file": path.name, "name": path.stem.replace("-", " ").replace("_", " ").strip().title()}
        for path in sorted(folder.iterdir(), key=lambda item: item.name.casefold())
        if path.suffix.lower() in IMAGE_TYPES and not path.name.startswith(".")
        and path.is_file() and not path.is_symlink() and path.stat().st_size <= _MAX_FILE_BYTES
    ]


def find_logo(folder: Path, name: str) -> Path | None:
    """Resolve a listed file name; anything else, such as a path, is not found."""
    return folder / name if any(item["file"] == name for item in list_logos(folder)) else None


def save_logo(folder: Path, name: str, image: Any) -> str:
    """Add a picture under a readable name and return its file name."""
    content = png_bytes(image)
    folder.mkdir(parents=True, exist_ok=True)
    stem = account_slug(name)[:60] or "logo"
    for number in range(1, 1000):
        path = folder / (f"{stem}.png" if number == 1 else f"{stem}-{number}.png")
        try:
            handle = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            if path.is_file() and path.read_bytes() == content:
                return path.name
            continue
        with os.fdopen(handle, "wb") as file:
            file.write(content)
        return path.name
    raise ValueError(BAD_IMAGE)


# ── Logo.dev ─────────────────────────────────────────────────────


class LogoServiceError(RuntimeError):
    """Logo.dev did not answer as expected; the message is shown to the user."""


def valid_key(key: str) -> bool:
    return bool(_KEY_RE.fullmatch(key))


def active_key(db: Any) -> str:
    """The key to use, or nothing while the service is off."""
    if db.get_app_setting(ENABLED_SETTING, "") != "1":
        return ""
    return str(db.get_app_setting(KEY_SETTING, "") or "")


def search_terms(name: str) -> list[str]:
    """What to look for: the name without generic words, then shorter forms of it."""
    words = [
        word for word in re.split(r"[\s/|(),;:–—-]+", name)
        if word and not word.isdigit() and word.casefold() not in _GENERIC_WORDS
    ]
    return [" ".join(words[:count]) for count in range(len(words), max(len(words) - 3, 0), -1)]


def _brand_words(text: str) -> list[str]:
    """The words that identify a bank, without accents."""
    plain = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode().lower()
    words = [_BANK_AFFIX_RE.sub("", word) for word in re.findall(r"[a-z0-9]+", plain)]
    return [word for word in words if word not in _BANK_WORDS] or words


def match_distance(name: str, company: str, domain: str) -> int | None:
    """How many words differ between an account and a company; nothing when they do not match."""
    wanted = _brand_words(" ".join(search_terms(name)[:1]))
    found = _brand_words(company.lower().removesuffix(domain[domain.rfind("."):]) if company.lower() == domain else company)
    if not wanted or not found:
        return None
    if "".join(wanted) == "".join(found):
        return 0
    mine, theirs = set(wanted), set(found)
    # The main word must be there, and one name must contain the whole other one.
    if wanted[0] not in theirs or not (mine <= theirs or theirs <= mine):
        return None
    return len(mine ^ theirs)


def _owns_name(name: str, domain: str) -> bool:
    """Whether the address is the name itself, such as amazon.com and not amazon-jobs.it.

    Those of other countries do not count: coop.ch is not the Italian Coop.
    """
    ending = domain[domain.rfind("."):]
    if len(ending) == 3 and ending not in (_HOME_DOMAIN, ".eu"):
        return False
    label = _brand_words(domain.split(".")[0].replace("-", " "))
    return "".join(label) == "".join(_brand_words(" ".join(search_terms(name)[:1])))


def _client() -> httpx.Client:
    return httpx.Client(timeout=5.0)


def _get(client: httpx.Client, path: str, key: str, params: dict[str, Any]) -> dict[str, Any]:
    try:
        response = client.get(f"{_API}{path}", params=params, headers={"Authorization": f"Bearer {key}"})
        if response.status_code in (401, 403):
            raise LogoServiceError("Logo.dev does not accept this key.")
        if response.status_code in (402, 429):
            raise LogoServiceError("The Logo.dev limit has been reached. Try again later.")
        if response.status_code in (202, 404):
            return {}
        response.raise_for_status()
        payload = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        logger.warning("Logo.dev request failed (%s)", type(exc).__name__)
        raise LogoServiceError("Logo.dev cannot be reached right now.") from exc
    return payload if isinstance(payload, dict) else {}


def search_logos(key: str, name: str) -> list[dict[str, Any]]:
    """Companies found for a name, best match first, with a preview for the browser."""
    others: list[dict[str, Any]] = []
    with _client() as client:
        for term in search_terms(name):
            found = []
            rows = _get(client, "/search", key, {"q": term, "limit": 25}).get("data")
            for row in rows if isinstance(rows, list) else []:
                if not isinstance(row, dict):
                    continue
                domain, preview = str(row.get("domain") or "").lower(), str(row.get("logo_url") or "")
                if _DOMAIN_RE.fullmatch(domain) and preview.startswith("https://img.logo.dev/"):
                    try:
                        url = httpx.URL(preview).copy_merge_params({"size": "128", "format": "png", "fallback": "404"})
                    except httpx.InvalidURL:
                        continue
                    company = str(row.get("name") or domain)[:80]
                    distance = match_distance(name, company, domain)
                    rank = (
                        distance is None, distance or 0, not _owns_name(name, domain), not domain.endswith(_HOME_DOMAIN),
                    )
                    found.append((rank, {
                        "name": company, "domain": domain, "preview": str(url), "match": distance is not None,
                    }))
            found.sort(key=lambda item: item[0])
            results = [item for _, item in found[:_MAX_RESULTS]]
            if results and results[0]["match"]:
                return results
            others = others or results
    return others


def download_logo(key: str, domain: str) -> tuple[str, int]:
    """The logo of a company and the size of its original, or nothing."""
    if not _DOMAIN_RE.fullmatch(domain):
        return "", 0
    with _client() as client:
        data = _get(client, "/brands/logo", key, {"domain": domain}).get("data")
        data = data if isinstance(data, dict) else {}
        url = str(data.get("url") or "")
        if not url.startswith("https://"):
            return "", 0
        try:
            # The key stays out of this request: the address is already signed.
            with client.stream("GET", httpx.URL(url).copy_merge_params({"size": "128", "format": "png"})) as response:
                if response.status_code != 200:
                    return "", 0
                content = b""
                for chunk in response.iter_bytes():
                    content += chunk
                    if len(content) > _MAX_LOGO_LENGTH:
                        return "", 0
        except (httpx.HTTPError, httpx.InvalidURL) as exc:
            raise LogoServiceError("Logo.dev cannot be reached right now.") from exc
    try:
        logo = clean_logo(_LOGO_PREFIX + base64.b64encode(content).decode())
    except ValueError:
        return "", 0
    source = data.get("source")
    source = source if isinstance(source, dict) else {}
    sides = [side for side in (source.get("width"), source.get("height")) if isinstance(side, int)]
    # An unknown size, or a drawing without pixels, counts as sharp.
    return logo, _SHARP_PIXELS if source.get("is_vector") or not sides else max(sides)


def fetch_logo(key: str, domain: str) -> str:
    """Download the logo of a company to keep it here; empty when there is none."""
    return download_logo(key, domain)[0]


def first_logo(key: str, name: str) -> str:
    """The logo for an account created without choosing one; empty when no company matches its name."""
    best, best_size = "", 0
    try:
        for match in [item for item in search_logos(key, name) if item["match"]][:3]:
            logo, size = download_logo(key, match["domain"])
            if logo and size > best_size:
                best, best_size = logo, size
            if best_size >= _SHARP_PIXELS:
                break
    except LogoServiceError:
        pass
    return best
