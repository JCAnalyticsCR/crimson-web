"""Fotos de la propia multimedia en los PDF (services/pdf_media.py, 07/12): se leen del almacenamiento, sin salir a
internet, y se achican a 1600 px de lado largo con la orientacion EXIF aplicada. Las imagenes son ficticias, generadas
aqui con Pillow. WeasyPrint no esta en el entorno de pruebas: el fetcher se prueba con un weasyprint.urls de mentira que
tiene la misma interfaz (URLFetcher.fetch / URLFetcherResponse) y que falla si alguien intenta ir a la red."""

import io
import sys
import types

import pytest
from PIL import Image

from app.core.config import settings
from app.services import pdf_media

PANEL = "https://panel.ejemplo.dev"


@pytest.fixture(autouse=True)
def _panel(monkeypatch):
    monkeypatch.setattr(settings, "public_base_url", PANEL)
    monkeypatch.setattr(settings, "api_public_url", "https://api-x.up.railway.app")


def foto(w: int, h: int, *, orientation: int = 1, fmt: str = "JPEG", mode: str = "RGB", quality: int = 95) -> bytes:
    """Imagen ficticia con detalle (degradado + ruido) para que pese como una foto de celular."""
    base = Image.linear_gradient("L").resize((w, h)).convert(mode if mode != "RGBA" else "RGB")
    ruido = Image.effect_noise((w, h), 60).convert(base.mode)
    im = Image.blend(base, ruido, 0.35)
    if mode == "RGBA":
        im = im.convert("RGBA")
        im.putalpha(Image.linear_gradient("L").resize((w, h)))
    buf = io.BytesIO()
    if fmt == "JPEG":
        exif = Image.Exif()
        if orientation != 1:
            exif[0x0112] = orientation
        im.save(buf, "JPEG", quality=quality, exif=exif.tobytes())
    else:
        im.save(buf, fmt)
    return buf.getvalue()


def medidas(data: bytes) -> tuple[str, tuple[int, int], int]:
    with Image.open(io.BytesIO(data)) as im:
        return im.format, im.size, im.getexif().get(0x0112, 1)


# ---------- achicar ----------
def test_foto_grande_baja_a_1600_px_y_jpeg_80():
    orig = foto(4000, 3000)
    assert len(orig) > 1_000_000
    data, tipo = pdf_media.shrink(orig, "image/jpeg")
    fmt, size, _ = medidas(data)
    assert (fmt, tipo) == ("JPEG", "image/jpeg")
    assert size == (1600, 1200)
    assert len(data) < len(orig) / 4


def test_orientacion_exif_aplicada_antes_de_guardar():
    """Foto vertical de celular: los pixeles vienen acostados con Orientation=6. El PDF la pintaba derecha (WeasyPrint
    respeta el EXIF): la achicada ya viene derecha y sin la marca, para que nadie la gire dos veces."""
    orig = foto(4000, 3000, orientation=6)
    data, _ = pdf_media.shrink(orig, "image/jpeg")
    fmt, size, orient = medidas(data)
    assert size == (1200, 1600) and orient == 1


def test_foto_chica_va_tal_cual():
    orig = foto(1200, 900, quality=70)
    assert len(orig) < pdf_media.SMALL_BYTES
    assert pdf_media.shrink(orig, "image/jpeg") == (orig, "image/jpeg")


def test_png_con_transparencia_sigue_png():
    orig = foto(2400, 1800, fmt="PNG", mode="RGBA")
    data, tipo = pdf_media.shrink(orig, "image/png")
    fmt, size, _ = medidas(data)
    assert (fmt, tipo, size) == ("PNG", "image/png", (1600, 1200))


def test_lo_que_no_es_imagen_va_tal_cual():
    raro = b"\xff\xd8\xff" + b"no es un jpeg" * 100
    assert pdf_media.shrink(raro, "image/jpeg") == (raro, "image/jpeg")


def test_jpeg_grande_se_decodifica_reducido(monkeypatch):
    """Image.draft: un JPEG de 4000 px se decodifica a 2000 (1/2), no completo: la RAM del api no se dispara."""
    vistos = []
    original = Image.Image.thumbnail

    def espia(self, size, *a, **k):
        vistos.append(self.size)
        return original(self, size, *a, **k)

    monkeypatch.setattr(Image.Image, "thumbnail", espia)
    pdf_media.shrink(foto(4000, 3000), "image/jpeg")
    assert vistos == [(2000, 1500)]


# ---------- URLs propias ----------
def test_solo_la_multimedia_propia_se_lee_local():
    k = "AbC_12-xyz"
    assert pdf_media.own_media_key(f"{PANEL}/api/media/f/{k}") == k
    assert pdf_media.own_media_key(f"{PANEL}/api/media/f/{k}?e=1&s=x") == k
    assert pdf_media.own_media_key(f"https://api-x.up.railway.app/media/f/{k}") == k
    assert pdf_media.own_media_key(f"https://cdn.ejemplo.com/api/media/f/{k}") is None  # otro dominio: como hoy
    assert pdf_media.own_media_key(f"{PANEL}/api/media/f/{k}/otra") is None
    assert pdf_media.own_media_key(f"{PANEL}/api/media/{k}") is None
    assert pdf_media.own_media_key("data:image/png;base64,AAAA") is None
    assert pdf_media.own_media_key(f"ftp://panel.ejemplo.dev/api/media/f/{k}") is None


def _subir(client, data: bytes, private: bool = False) -> str:
    url = "/media?visibility=private&module=field" if private else "/media"
    r = client.post(url, files={"file": ("foto.jpg", data, "image/jpeg")})
    assert r.status_code == 201, r.text
    return r.json()["url"]


def test_publica_desde_el_almacenamiento_y_achicada(client, auth, db_session):
    url = _subir(client, foto(3000, 2000))
    assert url.startswith(f"{PANEL}/api/media/f/")
    data, tipo = pdf_media.local_media(db_session, url)
    assert tipo == "image/jpeg" and medidas(data)[1] == (1600, 1067)


def test_privada_solo_con_firma_vigente(client, auth, db_session):
    from app.services import media_access as ma

    url = _subir(client, foto(3000, 2000), private=True)
    with pytest.raises(PermissionError):
        pdf_media.local_media(db_session, url)  # sin firma: antes el 401 dejaba la foto fuera del PDF
    with pytest.raises(PermissionError):
        pdf_media.local_media(db_session, url + "?e=99999999999&s=falsa")
    k = ma.key_of(url)
    data, _ = pdf_media.local_media(db_session, ma.with_signature(url, k))
    assert medidas(data)[1] == (1600, 1067)
    with pytest.raises(FileNotFoundError):
        pdf_media.local_media(db_session, f"{PANEL}/api/media/f/noexiste123")
    assert pdf_media.local_media(db_session, "https://cdn.ejemplo.com/f/1.jpg") is None


# ---------- el fetcher de WeasyPrint ----------
@pytest.fixture
def weasy_falso(monkeypatch):
    """weasyprint.urls minimo con la interfaz de WeasyPrint 70: el fetch de la clase base anota la URL (seria la red)."""
    red: list[str] = []

    class URLFetcher:
        def fetch(self, url, headers=None):
            red.append(url)
            return URLFetcherResponse(url, body=b"de-la-red", headers={"Content-Type": "image/jpeg"})

    class URLFetcherResponse:
        def __init__(self, url, body=None, headers=None, status=200):
            self.url, self.body, self.headers, self.status = url, body, headers or {}, status

    mod = types.ModuleType("weasyprint.urls")
    mod.URLFetcher, mod.URLFetcherResponse = URLFetcher, URLFetcherResponse
    monkeypatch.setitem(sys.modules, "weasyprint", types.ModuleType("weasyprint"))
    monkeypatch.setitem(sys.modules, "weasyprint.urls", mod)
    return red


def test_fetcher_del_informe_no_sale_a_la_red_por_las_fotos_propias(client, auth, db_session, weasy_falso):
    """El informe real del levantamiento: las fotos (privadas, firmadas al armar el HTML) se leen del almacenamiento
    y salen achicadas; una foto externa sigue yendo por la red como hoy."""
    import re

    from app.models import Survey, Tenant
    from app.services.survey_report import render_survey_html

    propias = [_subir(client, foto(3200, 2400 + i), private=True) for i in range(2)]
    externa = "https://cdn.ejemplo.com/f/1.jpg"
    s = client.post("/surveys", json={"kind": "cctv", "site": "Bodega", "points": [{"code": "CAM-01", "photos": [*propias, externa]}]}).json()
    page = render_survey_html(db_session, db_session.get(Survey, s["id"]), db_session.get(Tenant, auth["tenant"]["id"]))
    srcs = [u.replace("&amp;", "&") for u in re.findall(r'<img src="([^"]+)"', page)]
    assert len(srcs) == 3

    f = pdf_media.url_fetcher(db_session)
    for u in srcs[:2]:
        r = f.fetch(u)
        assert r.headers["Content-Type"] == "image/jpeg" and max(medidas(r.body)[1]) == 1600
    assert weasy_falso == []
    assert f.fetch(srcs[2]).body == b"de-la-red" and weasy_falso == [externa]


def test_sin_sesion_o_sin_weasyprint_el_fetcher_de_siempre(db_session, monkeypatch):
    assert pdf_media.url_fetcher(None) is None
    monkeypatch.setitem(sys.modules, "weasyprint.urls", None)  # import falla
    assert pdf_media.url_fetcher(db_session) is None
