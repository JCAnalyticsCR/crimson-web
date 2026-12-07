"""gzip del API (core/compression.py, 07/12): JSON y HTML comprimidos para quien acepta gzip; las subpeticiones SSI del
nginx del portal (Accept-Encoding vacio) reciben texto plano, que es lo que se pega en el HTML; fotos y descargas
binarias no se tocan."""

import gzip
import io

from PIL import Image

from tests.test_store_vitrina import _catalogo, _publicar

GZ = {"Accept-Encoding": "gzip"}
SSI = {"Accept-Encoding": "", "X-Store-Host": "tienda.crimsoncr.com"}


def _crudo(client, url: str, headers: dict) -> tuple[int, dict, bytes]:
    """Respuesta sin descomprimir (httpx descomprime solo): bytes tal cual salen del API."""
    with client.stream("GET", url, headers=headers) as r:
        return r.status_code, dict(r.headers), b"".join(r.iter_raw())


def test_json_grande_va_comprimido(client, auth, db_session):
    _publicar(client)
    _catalogo(db_session)
    for url in ("/products", "/public/store/crimson/showcase"):
        st, h, body = _crudo(client, url, GZ)
        assert st == 200 and h["content-encoding"] == "gzip" and "accept-encoding" in h["vary"].lower(), url
        plano = gzip.decompress(body)
        assert plano.startswith(b"{") and len(body) < len(plano) / 2, url
        assert int(h["content-length"]) == len(body), url
        # sin gzip aceptado: igual que antes
        st, h, body = _crudo(client, url, {"Accept-Encoding": "identity"})
        assert st == 200 and "content-encoding" not in h and body == plano, url


def test_snapshot_ya_comprimido_no_se_comprime_dos_veces(client, auth, db_session):
    """El snapshot se guarda en gzip y sale con Content-Encoding propio: el middleware no lo toca."""
    _publicar(client)
    _catalogo(db_session)
    st, h, body = _crudo(client, "/public/store/crimson/snapshot", GZ)
    assert st == 200 and h["content-encoding"] == "gzip"
    assert gzip.decompress(body).startswith(b"{")


def test_subpeticiones_ssi_en_texto_plano(client, auth, db_session):
    """nginx manda Accept-Encoding "" a /public/seo/*: si llegara gzip, el SSI pegaria basura binaria en la pagina."""
    _publicar(client)
    prods = _catalogo(db_session)
    cam = prods["DS-2CD1043G2-LIU"]
    for url in (f"/public/seo/head/p/x-{cam.id}", "/public/seo/boot/", f"/public/seo/body/p/x-{cam.id}", "/public/seo/noscript"):
        st, h, body = _crudo(client, url, SSI)
        assert st == 200, url
        assert "content-encoding" not in h, url
        assert b"\x1f\x8b" not in body[:2], url
        body.decode("utf-8")  # texto, no binario
    st, h, body = _crudo(client, f"/public/seo/head/p/x-{cam.id}", SSI)
    assert b"<title>" in body and len(body) > 1024  # grande: se comprimiria si lo pidiera


def test_fotos_no_se_recomprimen(client, auth):
    buf = io.BytesIO()
    Image.effect_noise((900, 700), 80).convert("RGB").save(buf, "JPEG", quality=90)
    r = client.post("/media", files={"file": ("f.jpg", buf.getvalue(), "image/jpeg")})
    assert r.status_code == 201, r.text
    key = r.json()["url"].rsplit("/", 1)[-1]
    st, h, body = _crudo(client, f"/media/f/{key}", GZ)
    assert st == 200 and "content-encoding" not in h and body == buf.getvalue()


def test_json_chico_sin_comprimir(client, auth):
    st, h, body = _crudo(client, "/health", GZ)
    assert st == 200 and len(body) < 1024 and "content-encoding" not in h


def test_excluidos_binarios():
    from app.core.compression import EXCLUDED_CONTENT_TYPES

    for t in ("image/*", "application/pdf", "application/zip", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", "text/event-stream"):
        assert t in EXCLUDED_CONTENT_TYPES
    assert "application/json" not in EXCLUDED_CONTENT_TYPES and "text/html" not in EXCLUDED_CONTENT_TYPES
