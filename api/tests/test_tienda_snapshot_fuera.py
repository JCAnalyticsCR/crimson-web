"""Costo (12/2026): el snapshot de la tienda ya no se arma dentro de los procesos que viven siempre. El api sirve el
ultimo aunque este viejo y pide el rearmado al worker (un pedido por empresa por minuto, sin esperar a la cola); solo
si no hay ninguno lo arma en el momento. El worker lo arma en un proceso hijo (app.tools.snapshot_rebuild) y una
revision cada 5 min (store.snapshot_al_dia) atrapa lo que no se pidio."""

import os
import threading
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from app.models import Product, StoreSnapshot, Tenant
from app.services import store_snapshot
from tests.test_ram_catalogo import _make_catalog, _publicar

S = "/public/store/crimson/snapshot"
_ENVIAR_REAL = store_snapshot._enviar  # al importar el modulo de pruebas, antes de que el conftest lo reemplace


class _Ctx:
    def __init__(self, s):
        self.s = s

    def __enter__(self):
        return self.s

    def __exit__(self, *a):
        return False


@pytest.fixture
def produccion(monkeypatch, db_session):
    """Como el api en produccion: sin rearmado en linea; los pedidos a la cola quedan anotados."""
    pedidos = []
    monkeypatch.setattr(store_snapshot, "rearmar_viejo", None)
    monkeypatch.setattr(store_snapshot, "_enviar", lambda tid: pedidos.append(tid))
    monkeypatch.setattr("app.core.db.SessionLocal", lambda: _Ctx(db_session))
    store_snapshot._pedidos.clear()
    return pedidos


def _esperar_hilos():
    for th in threading.enumerate():
        if th.name.startswith("snapshot-"):
            th.join(5)


def _tenant(db):
    return db.scalar(select(Tenant).where(Tenant.slug == "crimson"))


def _viejo(db):
    db.expire_all()
    row = db.get(StoreSnapshot, _tenant(db).id)
    row.built_at = datetime.now(UTC) - timedelta(seconds=60)
    db.commit()


def _cambiar_precio(client, p, delta=5):
    r = client.put(
        f"/products/{p.id}", json={"code": p.code, "name": p.name, "price": float(p.price) + delta, "currency": "USD", "item_type": "bien", "tax_ids": []}
    )
    assert r.status_code == 200, r.text


def test_sin_snapshot_lo_arma_en_el_momento_y_viejo_lo_sirve_y_lo_pide(client, auth, db_session, produccion):
    from app.tools import snapshot_rebuild

    _publicar(client)
    prods = _make_catalog(db_session, 5)
    tid = _tenant(db_session).id
    assert db_session.get(StoreSnapshot, tid) is None
    r1 = client.get(S)
    assert r1.status_code == 200 and db_session.get(StoreSnapshot, tid) is not None  # la primera vez: en el momento
    etag1 = r1.headers.get("etag")
    assert produccion == []

    _cambiar_precio(client, prods[0])
    _viejo(db_session)
    built = db_session.get(StoreSnapshot, tid).built_at
    r2 = client.get(S)
    _esperar_hilos()
    assert r2.status_code == 200 and r2.headers.get("etag") == etag1  # sirve el que hay, aunque este viejo
    db_session.expire_all()
    assert db_session.get(StoreSnapshot, tid).built_at == built  # el api no lo armo
    assert produccion == [tid]  # y pidio el rearmado
    client.get(S)
    _esperar_hilos()
    assert produccion == [tid]  # un pedido por empresa por minuto

    # el worker (proceso hijo) lo arma; la visita siguiente ya ve el cambio
    assert snapshot_rebuild.main([str(tid), "--solo-si-viejo"]) == 0
    db_session.expire_all()
    etag3 = client.get(S).headers.get("etag")
    assert etag3 != etag1
    # un segundo pedido por el mismo cambio no vuelve a armar
    db_session.expire_all()
    built = db_session.get(StoreSnapshot, tid).built_at
    assert snapshot_rebuild.main([str(tid), "--solo-si-viejo"]) == 0
    db_session.expire_all()
    assert db_session.get(StoreSnapshot, tid).built_at == built


def test_revision_periodica_rearma_lo_viejo_en_un_proceso_hijo(client, auth, db_session, produccion, monkeypatch):
    from app.tasks import tienda
    from app.tasks.salud import idle

    _publicar(client)
    prods = _make_catalog(db_session, 3)
    tid = _tenant(db_session).id
    client.get(S)
    hijos = []

    def _hijo(t, solo_si_viejo=False, timeout=900):
        hijos.append((t, solo_si_viejo))
        with _Ctx(db_session) as db:
            if solo_si_viejo and not store_snapshot.needs_rebuild(db, t):
                return {"tenant_id": t, "rearmado": False}
            store_snapshot.rebuild(db, t)
        return {"tenant_id": t, "rearmado": True}

    monkeypatch.setattr(store_snapshot, "rebuild_in_child", _hijo)
    r = tienda.snapshot_al_dia_task()
    assert r == {"rearmados": 0, "errores": 0} and idle(r) and hijos == []  # nada viejo: nada que hacer
    _cambiar_precio(client, prods[1])
    _viejo(db_session)
    assert store_snapshot.stale_tenants(db_session) == [tid]
    assert tienda.snapshot_al_dia_task() == {"rearmados": 1, "errores": 0} and hijos == [(tid, True)]
    assert store_snapshot.stale_tenants(db_session) == []


def test_el_pedido_va_a_la_cola_sin_esperarla(monkeypatch):
    """El envio real: la tarea del worker con solo_si_viejo y sin reintentos; un broker caido solo deja un aviso."""
    from celery import Celery

    enviados = []
    monkeypatch.setattr(store_snapshot, "_cola_app", Celery("prueba", broker="memory://", set_as_current=False))
    monkeypatch.setattr(Celery, "send_task", lambda self, *a, **kw: enviados.append((a, kw)))
    _ENVIAR_REAL(7)
    assert enviados == [(("store.rebuild_snapshot",), {"args": [7], "kwargs": {"solo_si_viejo": True}, "retry": False})]

    def _caida(self, *a, **kw):
        raise ConnectionError("broker caido")

    monkeypatch.setattr(Celery, "send_task", _caida)
    _ENVIAR_REAL(8)  # no lanza: la revision periodica del worker lo rearma igual


def test_rebuild_in_child_corre_un_proceso_aparte(tmp_path, monkeypatch):
    """De verdad en un proceso hijo, contra una SQLite en archivo: arma, devuelve el JSON y el padre no carga nada."""
    from app.core.db import Base, make_engine
    from app.seeds import seed
    from tests.conftest import ADMIN

    url = f"sqlite:///{(tmp_path / 'tienda.db').as_posix()}"
    eng = make_engine(url)
    Base.metadata.create_all(eng)
    with sessionmaker(bind=eng)() as s:
        seed(s, *ADMIN)
        tid = s.scalar(select(Tenant.id).order_by(Tenant.id))
    monkeypatch.setenv("DATABASE_URL", url)
    monkeypatch.setenv("ENV", "local")
    monkeypatch.setenv("PYTHONPATH", os.getcwd())
    r = store_snapshot.rebuild_in_child(tid)
    assert r["tenant_id"] == tid and r["rearmado"] is True and r["bytes"] > 0
    assert store_snapshot.rebuild_in_child(tid, solo_si_viejo=True)["rearmado"] is False
    with eng.connect() as c:
        assert c.scalar(select(StoreSnapshot.n_products).where(StoreSnapshot.tenant_id == tid)) is not None
    eng.dispose()
    # si el hijo falla, el error llega al worker (y a task_run) con el final de su stderr
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{(tmp_path / 'vacia.db').as_posix()}")
    with pytest.raises(RuntimeError, match="snapshot_rebuild fallo"):
        store_snapshot.rebuild_in_child(tid, timeout=120)


def test_producto_sin_cambios_visibles_no_pide_nada(client, auth, db_session, produccion):
    _publicar(client)
    _make_catalog(db_session, 2)
    client.get(S)
    for _ in range(3):
        client.get(S)
    _esperar_hilos()
    assert produccion == []
    assert db_session.scalar(select(Product.id).limit(1)) is not None
