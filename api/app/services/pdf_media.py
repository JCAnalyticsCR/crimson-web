"""Fotos de la propia multimedia dentro de los PDF (WeasyPrint): se leen del almacenamiento y se achican.

Antes WeasyPrint bajaba cada foto por su URL publica (https://panel.../api/media/f/<llave>): portal -> internet -> api ->
bucket, en tamano original (JPEG de 1,4 a 5 MB) y el PDF los incrustaba tal cual. Un informe de levantamiento con 48
fotos pesaba ~180 MB y costaba ~0,7 GB de trafico de salida (07/12).

Ahora, mientras se arma el PDF:
- Una URL de la propia multimedia (la ruta /api/media/f/<llave> del panel, o /media/f/<llave> del api, en los dominios
  propios) se lee con media_store (bucket o base), sin salir a internet. Las mismas reglas que la ruta publica
  (routers/media.py serve): un archivo privado solo con su firma vigente (?e=&s=); si no, la foto no sale, igual que
  antes con el 401/403.
- La foto se achica a MAX_SIDE px de lado largo (JPEG calidad JPEG_QUALITY). Image.draft decodifica el JPEG ya reducido
  (no el original completo): la RAM del api no se dispara con fotos de 12 MP. La orientacion EXIF se aplica antes de
  guardar (WeasyPrint la respetaba al pintar el original: la foto queda igual de derecha).
- Una foto que ya es chica, o que no se pudo leer como imagen, va tal cual (WeasyPrint hace con ella lo de siempre).
- Cualquier otra URL (externa, data:, otro dominio) va igual que hoy, por el fetcher de WeasyPrint.

El diseno del PDF no cambia: las cajas de las fotos miden 440 y 340 px (CSS) de alto; 1600 px de lado largo es mas del
doble de esa caja y se ve igual en pantalla e impreso.
"""

from __future__ import annotations

import io
import logging
import re
from urllib.parse import parse_qs, urlsplit

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..core.config import settings
from ..models import Media

log = logging.getLogger("crimson.pdf")

MAX_SIDE = 1600
JPEG_QUALITY = 80
# una foto que ya cabe en MAX_SIDE y pesa menos que esto va tal cual (no se vuelve a comprimir)
SMALL_BYTES = 400 * 1024
# PNG/WebP gigantes no tienen decodificacion reducida: por encima de esto van tal cual (como hoy)
MAX_PIXELS_FULL_DECODE = 40_000_000

_PATH = re.compile(r"^(?:/api)?/media/f/([A-Za-z0-9_-]{1,40})$")


def _host(url: str | None) -> str | None:
    if not url:
        return None
    try:
        return (urlsplit(url).hostname or "").lower() or None
    except ValueError:
        return None


def own_hosts() -> set[str]:
    """Dominios por los que la propia multimedia se sirve: el del panel (PUBLIC_BASE_URL) y el publico del api."""
    return {h for h in (_host(settings.public_base_url), _host(settings.api_public_url)) if h}


def own_media_key(url: str) -> str | None:
    """La llave si la URL es de la propia multimedia (http/https, dominio propio, ruta exacta); si no, None."""
    try:
        u = urlsplit(url)
    except ValueError:
        return None
    if u.scheme not in ("http", "https") or (u.hostname or "").lower() not in own_hosts():
        return None
    m = _PATH.match(u.path)
    return m.group(1) if m else None


def _signature(url: str) -> tuple[int | None, str | None]:
    q = parse_qs(urlsplit(url).query)
    e, s = (q.get("e") or [None])[0], (q.get("s") or [None])[0]
    try:
        return (int(e) if e else None), s
    except ValueError:
        return None, s


def shrink(data: bytes, content_type: str | None = None) -> tuple[bytes, str]:
    """(bytes, content-type) de la foto lista para el PDF: a lo sumo MAX_SIDE px de lado largo, orientacion EXIF aplicada.
    Si no hace falta o no se puede (sin Pillow, formato raro, error), los bytes originales."""
    ctype = content_type or "application/octet-stream"
    try:
        from PIL import Image, ImageOps
    except Exception:  # noqa: BLE001 - sin Pillow (no deberia pasar con WeasyPrint instalado): la foto tal cual
        return data, ctype
    try:
        with Image.open(io.BytesIO(data)) as im:
            fmt = (im.format or "").upper()
            if fmt not in ("JPEG", "PNG", "WEBP", "MPO"):
                return data, ctype
            w, h = im.size
            orient = im.getexif().get(0x0112, 1)
            if max(w, h) <= MAX_SIDE and len(data) <= SMALL_BYTES:
                return data, ctype
            if im.mode == "CMYK":  # la conversion ingenua cambiaria los colores: tal cual
                return data, ctype
            if fmt in ("JPEG", "MPO"):
                # decodifica directo a 1/2, 1/4 u 1/8 (lo mas chico cuyo lado largo siga >= MAX_SIDE): sin el original
                # completo en RAM. draft compara lado con lado: se le pide la medida final con la misma proporcion.
                k = MAX_SIDE / max(w, h)
                im.draft(im.mode, (max(1, int(w * k)), max(1, int(h * k))))
            elif w * h > MAX_PIXELS_FULL_DECODE:
                return data, ctype
            icc = im.info.get("icc_profile")
            out = ImageOps.exif_transpose(im) if orient != 1 else im
            out.thumbnail((MAX_SIDE, MAX_SIDE), Image.Resampling.LANCZOS)
            alpha = out.mode in ("RGBA", "LA", "PA") or (out.mode == "P" and "transparency" in out.info)
            buf = io.BytesIO()
            if alpha:  # transparencia: PNG (un JPEG la pintaria de negro)
                out.save(buf, "PNG", optimize=True, icc_profile=icc)
                new, new_type = buf.getvalue(), "image/png"
            else:
                if out.mode not in ("RGB", "L"):
                    out = out.convert("RGB")
                out.save(buf, "JPEG", quality=JPEG_QUALITY, optimize=True, icc_profile=icc)
                new, new_type = buf.getvalue(), "image/jpeg"
    except Exception as e:  # noqa: BLE001 - una foto rara nunca tumba el PDF: va como siempre
        log.warning("no se pudo achicar una foto para el PDF (%s): va tal cual", type(e).__name__)
        return data, ctype
    if len(new) >= len(data) and orient == 1 and max(w, h) <= MAX_SIDE:
        return data, ctype
    return new, new_type


def local_media(db: Session, url: str) -> tuple[bytes, str] | None:
    """(bytes achicados, content-type) de una URL de la propia multimedia; None si la URL no es propia.
    Lanza PermissionError / FileNotFoundError como la ruta publica respondia 401-403 / 404-503."""
    key = own_media_key(url)
    if not key:
        return None
    from . import media_access as ma
    from . import media_store

    m = db.scalar(select(Media).where(Media.key == key))
    if m is None:
        raise FileNotFoundError("archivo no encontrado")
    if m.visibility == "private":
        e, s = _signature(url)
        if ma.verify(m.key, e, s) != "ok":
            raise PermissionError("archivo privado sin firma vigente")
    data = media_store.read(m)
    if data is None:
        raise FileNotFoundError("archivo no disponible")
    if not (m.content_type or "").startswith("image/"):
        return data, m.content_type or "application/octet-stream"
    return shrink(data, m.content_type)


def url_fetcher(db: Session | None):
    """El fetcher para HTML(url_fetcher=...) de WeasyPrint, o None (sin base o sin WeasyPrint: el de siempre)."""
    if db is None:
        return None
    try:
        from weasyprint.urls import URLFetcher, URLFetcherResponse  # type: ignore
    except Exception:  # noqa: BLE001
        return None

    class MediaFetcher(URLFetcher):
        def fetch(self, url, headers=None):
            try:
                got = local_media(db, url)
            except (PermissionError, FileNotFoundError):
                raise
            except Exception as e:  # noqa: BLE001 - la base o el bucket fallaron aqui: se intenta como hoy, por la red
                log.warning("foto del PDF por la red (%s)", type(e).__name__)
                got = None
            if got is None:
                return super().fetch(url, headers)
            data, ctype = got
            return URLFetcherResponse(url, body=data, headers={"Content-Type": ctype})

    return MediaFetcher()
