"""Fetch configured CAD font files into a content-addressed application cache."""

import io
import json
import logging
import re
from dataclasses import dataclass
from hashlib import sha256
from http.client import HTTPException
from pathlib import Path, PureWindowsPath
from tempfile import NamedTemporaryFile
from time import monotonic
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, build_opener

from ezdxf.fonts import fonts, shapefile
from ezdxf.fonts.font_face import FontFace
from ezdxf.fonts.ttfonts import TTFontRenderer
from fontTools.ttLib import TTFont

FONT_TYPES = {".shx", ".ttf", ".otf"}
MAX_FONT_BYTES = 16 * 1024 * 1024
DOWNLOAD_BUDGET = 5.0
log = logging.getLogger(__name__)


class FontUnavailable(ValueError):
    """A safe diagnostic message for a configured font that could not be used."""


class ExactUrlOnly(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def font_key(value: str | None) -> str:
    name = PureWindowsPath((value or "").strip()).name.lower()
    if name and not PureWindowsPath(name).suffix:
        name += ".shx"
    return name


@dataclass(frozen=True)
class FontSource:
    url: str
    sha256: str


@dataclass(frozen=True)
class CachedFont:
    face: FontFace
    sha256: str
    characters: frozenset[int]

    def supports(self, text: str) -> bool:
        return all(char in " \t\r\n" or ord(char) in self.characters for char in text)


def character_codes(data: bytes, suffix: str) -> frozenset[int]:
    try:
        if suffix == ".shx":
            shape_font = shapefile.shx_load(data)
            if not shape_font.is_font:
                raise ValueError("SHX defines shapes without a text encoding")
            shapefile.GlyphCache(shape_font)
            codes = frozenset(shape_font.shapes)
        else:
            with TTFont(io.BytesIO(data)) as font:
                TTFontRenderer(font)
                codes = frozenset(font.getBestCmap() or {})
    except Exception as error:
        raise FontUnavailable("font format could not be parsed") from error
    if not codes:
        raise FontUnavailable("font has no usable characters")
    return codes


def publish(path: Path, data: bytes):
    temporary = None
    try:
        with NamedTemporaryFile(dir=path.parent, delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(data)
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


class FontCatalog:
    def __init__(self, sources: dict[str, FontSource], cache: Path):
        self.sources = sources
        self.cache = cache
        self.opener = build_opener(ProxyHandler({}), ExactUrlOnly())
        self.loaded: dict[tuple[str, str], CachedFont] = {}

    @classmethod
    def from_settings(cls, settings: dict[str, str]):
        catalog = settings.get("PHASE1_FONT_CATALOG")
        if not catalog:
            return None
        try:
            document = json.loads(Path(catalog).read_text(encoding="utf-8-sig"))
        except (OSError, ValueError) as error:
            raise ValueError("Cannot read PHASE1_FONT_CATALOG") from error
        if (not isinstance(document, dict) or document.get("schema_version") != 1
                or not isinstance(document.get("fonts"), dict)):
            raise ValueError("Font catalog requires schema_version 1 and a fonts object")
        sources = {}
        for requested, value in document["fonts"].items():
            normalized = font_key(requested)
            if (normalized != requested.lower() or normalized in sources
                    or Path(normalized).suffix not in FONT_TYPES or not isinstance(value, dict)):
                raise ValueError("Font catalog keys must be distinct SHX, TTF or OTF filenames")
            url, digest = value.get("url"), value.get("sha256")
            if not isinstance(url, str) or not isinstance(digest, str) or not re.fullmatch(r"[0-9a-fA-F]{64}", digest):
                raise ValueError("A font catalog entry requires a URL and SHA-256")
            address = urlsplit(url)
            if address.scheme not in ("http", "https") or not address.hostname or address.username is not None or address.fragment:
                raise ValueError("Font URLs must use HTTP(S) without embedded credentials or fragments")
            sources[normalized] = FontSource(url, digest.lower())
        if location := settings.get("PHASE1_FONT_CACHE"):
            cache = Path(location).expanduser().resolve()
        else:
            cache_root = settings.get("LOCALAPPDATA") or settings.get("XDG_CACHE_HOME")
            cache = (Path(cache_root).expanduser() if cache_root else Path.home() / ".cache") / "dwg-appraiser" / "fonts"
        return cls(sources, cache)

    def fetch(self, source: FontSource, deadline: float) -> bytes:
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise FontUnavailable("download budget exhausted")
        result = bytearray()
        with self.opener.open(source.url, timeout=min(2.0, remaining)) as response:
            while chunk := response.read1(64 * 1024):
                result.extend(chunk)
                if len(result) > MAX_FONT_BYTES or monotonic() >= deadline:
                    raise FontUnavailable("download exceeded its size or time limit")
        return bytes(result)

    def materialize(self, name: str, source: FontSource, deadline: float) -> CachedFont:
        suffix = Path(name).suffix
        key = source.sha256, suffix
        if key in self.loaded:
            return self.loaded[key]
        folder = self.cache / source.sha256
        path = folder / (source.sha256 + suffix)
        try:
            with path.open("rb") as stream:
                data = stream.read(MAX_FONT_BYTES + 1)
        except FileNotFoundError:
            data = b""
        if len(data) > MAX_FONT_BYTES or sha256(data).hexdigest() != source.sha256:
            data = self.fetch(source, deadline)
            if sha256(data).hexdigest() != source.sha256:
                raise FontUnavailable("download SHA-256 differs from the catalog")
            codes = character_codes(data, suffix)
            folder.mkdir(parents=True, exist_ok=True)
            publish(path, data)
        else:
            codes = character_codes(data, suffix)
        manager = fonts.font_manager
        try:
            manager.scan_folder(folder)
            face = fonts.find_font_face(path.name) if manager.has_font(path.name) else None
        except Exception as error:
            raise FontUnavailable(f"ezdxf font registration failed ({type(error).__name__})") from error
        if face is None:
            raise FontUnavailable("font could not be registered with the renderer")
        resource = CachedFont(face, source.sha256, codes)
        self.loaded[key] = resource
        return resource

    def prepare(self, requested):
        resolved: dict[str, CachedFont | None] = {}
        deadline = monotonic() + DOWNLOAD_BUDGET
        for name in dict.fromkeys(requested):
            source = self.sources.get(name)
            if source is None:
                continue
            try:
                resolved[name] = self.materialize(name, source, deadline)
            except (OSError, ValueError, HTTPException) as error:
                if isinstance(error, FontUnavailable):
                    reason = str(error)
                elif isinstance(error, HTTPError):
                    reason = f"HTTP {error.code}"
                    error.close()
                else:
                    reason = type(error).__name__
                log.warning("Configured CAD font %r unavailable: %s", name, reason)
                resolved[name] = None
        return resolved
