"""Costo (07/12): menos RAM residente en api y worker sin cambiar el comportamiento.

Beat en un hilo del worker (no un proceso hijo), sin THP por proceso, api escuchando IPv4 + IPv6, pool de conexiones
chico, log de acceso de uvicorn apagado (llevaba la query con tokens), resultados de Celery que nadie lee fuera de
Redis, xmlschema al validar (no al arrancar) y la pasada diaria de Eurocomp decidiendo si toca antes del proceso hijo.
"""

from __future__ import annotations

import logging
import multiprocessing
import os
import re
import subprocess
import sys
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
API = ROOT / "api"


def _worker():
    pytest.importorskip("celery")
    sys.path.insert(0, str(ROOT / "worker"))
    try:
        import celery_app
    finally:
        sys.path.pop(0)
    return celery_app


def _cmd(dockerfile: str) -> str:
    text = (ROOT / dockerfile).read_text(encoding="utf-8")
    return next(x for x in text.splitlines() if x.startswith("CMD"))


def _app_de_prueba(w):
    from celery import Celery

    app = Celery("prueba-beat-hilo", broker="memory://", set_as_current=False)
    app.conf.update(task_ignore_result=True, beat_schedule={"cada-seg": {"task": "prueba.latido", "schedule": 1.0}})
    app.steps["worker"].add(w.BeatEnHilo)
    return app


def _controller(app, **kw):
    # scheduler en memoria (sin Redis); el de produccion es redbeat por --scheduler
    return app.WorkController(pool_cls="solo", without_heartbeat=True, without_mingle=True, without_gossip=True, scheduler="celery.beat:Scheduler", **kw)


def _step(wc, name):
    return next(s for s in wc.blueprint.order if type(s).__name__ == name)


# ---------- 1. beat en un hilo ----------
def test_el_beat_corre_en_un_hilo_y_no_en_un_proceso():
    w = _worker()
    wc = _controller(_app_de_prueba(w))
    step = _step(wc, "BeatEnHilo")
    assert step.enabled and _step(wc, "Beat").enabled is False  # el --beat de Celery (proceso hijo) queda apagado
    assert isinstance(step.obj, threading.Thread) and not isinstance(step.obj, multiprocessing.Process)
    assert step.obj.daemon and step.obj.service.scheduler_cls == "celery.beat:Scheduler"
    # en el worker real queda registrado, con el planificador y el candado de siempre
    assert w.BeatEnHilo in w.celery.steps["worker"]
    assert w.celery.conf.beat_scheduler == "redbeat.RedBeatScheduler"
    assert w.celery.conf.redbeat_lock_timeout == 5 * w.celery.conf.beat_max_loop_interval == 300


def test_con_beat_en_la_linea_de_comando_no_hay_dos_beats():
    w = _worker()
    wc = _controller(_app_de_prueba(w), beat=True)
    assert _step(wc, "BeatEnHilo").enabled is False and _step(wc, "Beat").enabled is True


def test_el_beat_del_hilo_despacha_y_el_mismo_worker_ejecuta(caplog):
    """Worker real (pool solo, broker en memoria): el beat del hilo manda la tarea y el worker la corre en el mismo
    proceso; al detener el worker el hilo termina."""
    w = _worker()
    app = _app_de_prueba(w)
    hechas: list[int] = []

    @app.task(name="prueba.latido")
    def latido():
        hechas.append(os.getpid())

    wc = _controller(app)
    caplog.set_level(logging.INFO, logger="crimson.worker")
    th = threading.Thread(target=wc.start, daemon=True)
    th.start()
    t0 = time.time()
    while len(hechas) < 2 and time.time() - t0 < 30:
        time.sleep(0.1)
    beat = _step(wc, "BeatEnHilo").obj
    try:
        assert len(hechas) >= 2 and set(hechas) == {os.getpid()}
        assert beat.is_alive()
        assert "beat: corre en un HILO del worker" in caplog.text
    finally:
        wc.stop(in_sighandler=False)
        th.join(20)
    assert not th.is_alive() and not beat.is_alive()


def test_cerrar_el_worker_no_se_cuelga_si_el_beat_espera_el_candado(monkeypatch):
    """Si otro contenedor tiene el candado de redbeat, el hilo se queda en beat_init y nunca llega a su bucle:
    stop(wait=True) de Celery esperaria para siempre. El cierre espera BEAT_STOP_TIMEOUT y sigue."""
    w = _worker()
    monkeypatch.setattr(w, "BEAT_STOP_TIMEOUT", 0.5)
    wc = _controller(_app_de_prueba(w))
    step = _step(wc, "BeatEnHilo")
    soltar = threading.Event()
    monkeypatch.setattr(step.obj.service, "start", lambda *a, **k: soltar.wait(30))  # "esperando el candado"
    step.start(wc)
    t0 = time.time()
    step.stop(wc)
    assert time.time() - t0 < 5
    soltar.set()


def test_horario_sin_cambios_y_worker_sin_beat_como_proceso():
    w = _worker()
    beat = w.celery.conf.beat_schedule
    assert len(beat) == 33  # 32 de antes + store.snapshot_al_dia (cada 5 min: rearma el snapshot viejo fuera del api)
    assert beat["store-snapshot-al-dia"]["task"] == "store.snapshot_al_dia"
    assert beat["suppliers-sync-eurocomp"]["schedule"] == __import__("celery").schedules.crontab(hour=3, minute=17)
    assert beat["salud-latido"]["task"] == "salud.latido"
    cmd = _cmd("worker/Dockerfile")
    assert '"--beat"' not in cmd and '"-B"' not in cmd  # con --beat Celery vuelve al proceso hijo
    assert "--scheduler=redbeat.RedBeatScheduler" in cmd and '"--pool=solo"' in cmd and '"--without-heartbeat"' in cmd
    assert cmd.startswith('CMD ["python", "app/tools/sin_thp.py", "celery", "-A", "worker_celery_app:celery", "worker"')


# ---------- 6. resultados de Celery ----------
def test_solo_auto_catalog_guarda_su_resultado():
    w = _worker()
    assert w.celery.conf.task_ignore_result is True
    guardan = sorted(n for n, t in w.celery.tasks.items() if not n.startswith("celery.") and not t.ignore_result)
    assert guardan == ["catalog.auto_catalog"]


def test_nadie_usa_inspect_ni_ping_de_celery():
    """--without-heartbeat: los eventos worker-heartbeat solo los leen monitores (flower, inspect). La salud la da el
    latido en task_run (salud.latido, /health/deep)."""
    usos = []
    for base in (API / "app", ROOT / "worker"):
        for f in base.rglob("*.py"):
            txt = f.read_text(encoding="utf-8")
            if re.search(r"\.control\.(inspect|ping|broadcast)|\.inspect\(\)\.|worker-heartbeat", txt):
                usos.append(str(f))
    assert usos == []


# ---------- 2. sin THP ----------
@pytest.mark.skipif(os.name != "posix", reason="exec de verdad solo en POSIX (Windows lo emula con un proceso nuevo)")
def test_el_lanzador_sin_thp_ejecuta_el_comando_y_conserva_el_codigo():
    script = API / "app" / "tools" / "sin_thp.py"
    code = "import sys; print(open('/proc/self/status').read() if sys.platform.startswith('linux') else 'otro'); sys.exit(7)"
    r = subprocess.run([sys.executable, str(script), sys.executable, "-c", code], capture_output=True, text=True, timeout=60)
    assert r.returncode == 7  # exec: el codigo de salida es el del comando real
    if "apagado" in r.stdout:  # el kernel acepto la marca; desde Linux 6.x /proc la muestra
        assert "THP_enabled" not in r.stdout or re.search(r"THP_enabled:\s+0", r.stdout), r.stdout
    else:
        assert "sin_thp:" in r.stderr  # sin prctl (u otro sistema) avisa por stderr y arranca igual
    sin_args = subprocess.run([sys.executable, str(script)], capture_output=True, text=True, timeout=60)
    assert sin_args.returncode == 2


def test_api_y_worker_arrancan_por_el_lanzador_sin_cambiar_el_arranque():
    cmd = _cmd("api/Dockerfile")
    assert cmd.startswith('CMD ["python", "app/tools/sin_thp.py", "sh", "-c", "alembic upgrade head && python -m app.bootstrap && uvicorn app.main:app ')
    assert "--proxy-headers --no-access-log" in cmd and "${PORT:-8000}" in cmd


# ---------- 3. IPv4 + IPv6 ----------
def test_el_api_escucha_ipv4_e_ipv6():
    """--host '' : asyncio abre 0.0.0.0 y :: (con --host :: marca IPV6_V6ONLY y el edge por IPv4 no entraria)."""
    import asyncio
    import socket

    cmd = _cmd("api/Dockerfile")
    assert "--host ''" in cmd and "--host 0.0.0.0" not in cmd and "--host ::" not in cmd

    async def familias():
        srv = await asyncio.get_running_loop().create_server(asyncio.Protocol, host="", port=0)
        try:
            return {s.family for s in srv.sockets}
        finally:
            srv.close()

    fams = asyncio.run(familias())
    assert socket.AF_INET in fams
    if socket.has_ipv6:
        assert socket.AF_INET6 in fams


def test_la_red_privada_ipv6_cuenta_como_interna_para_los_proxy_headers():
    import asyncio

    from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

    docker = (API / "Dockerfile").read_text(encoding="utf-8")
    trusted = re.search(r'ENV FORWARDED_ALLOW_IPS="([^"]+)"', docker).group(1)
    seen = {}

    async def app(scope, receive, send):
        seen["client"] = scope.get("client")

    xff = [(b"x-forwarded-for", b"6.6.6.6, 203.0.113.50")]
    for origen, esperado in ((("fd12:3456:789a::5", 4000), "203.0.113.50"), (("100.64.0.3", 4000), "203.0.113.50"), (("198.51.100.9", 4000), "198.51.100.9")):
        mw = ProxyHeadersMiddleware(app, trusted_hosts=trusted)
        asyncio.run(mw({"type": "http", "client": origen, "headers": xff, "scheme": "http"}, None, None))
        assert seen["client"][0] == esperado, origen


# ---------- 4. pool de conexiones ----------
def test_pool_chico_y_ajustable(monkeypatch):
    pytest.importorskip("psycopg")
    from app.core import db as dbmod
    from app.core.config import Settings, settings

    eng = dbmod.make_engine("postgresql+psycopg://u:p@127.0.0.1:1/x")  # no conecta hasta usarse
    assert eng.pool.size() == 2 and eng.pool._max_overflow == 3
    monkeypatch.setattr(settings, "db_pool_size", 1)
    monkeypatch.setattr(settings, "db_max_overflow", 0)
    eng = dbmod.make_engine("postgresql+psycopg://u:p@127.0.0.1:1/x")
    assert eng.pool.size() == 1 and eng.pool._max_overflow == 0
    # variables raras no tumban el arranque
    monkeypatch.setenv("DB_POOL_SIZE", "muchas")
    monkeypatch.setenv("DB_MAX_OVERFLOW", "4")
    s = Settings()
    assert s.db_pool_size == 2 and s.db_max_overflow == 4
    monkeypatch.setenv("DB_POOL_SIZE", "0")
    assert Settings().db_pool_size == 1
    # SQLite (desarrollo y pruebas) sigue como estaba: sin pool_size (su pool no lo acepta)
    dbmod.make_engine("sqlite://").dispose()


# ---------- 5. logs ----------
def test_uvicorn_no_escribe_el_acceso_aunque_lo_tenga_encendido():
    """uvicorn decide si escribe la linea con hasHandlers(); antes setup_logging le ponia propagate=True y el root la
    escribia (URL con la query: tokens de enlaces) ademas de request_log."""
    import uvicorn

    from app.core.logging import setup_logging

    for access_log in (True, False):
        uvicorn.Config(app="app.main:app", access_log=access_log, log_level="info").configure_logging()
        setup_logging("INFO")
        acc = logging.getLogger("uvicorn.access")
        assert acc.hasHandlers() is False and acc.propagate is False
        assert logging.getLogger("uvicorn.error").propagate is True  # errores y arranque siguen saliendo


def test_request_log_registra_la_ruta_sin_la_query(client, caplog):
    caplog.set_level(logging.INFO, logger="crimson")
    client.get("/health?token=SECRETO-DEL-ENLACE&t=abc123")
    lineas = [r.getMessage() for r in caplog.records if r.name == "crimson"]
    assert any(x.startswith("GET /health -> ") for x in lineas), lineas
    assert "SECRETO-DEL-ENLACE" not in caplog.text and "abc123" not in caplog.text


# ---------- 7. xmlschema perezoso ----------
def test_xmlschema_no_se_importa_al_arrancar():
    code = "import sys, app.providers.hacienda.provider, app.services.hacienda_prueba; print('xmlschema' in sys.modules, 'elementpath' in sys.modules)"
    env = {**os.environ, "PYTHONPATH": str(API)}
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, cwd=str(API), env=env, timeout=120)
    assert r.returncode == 0, r.stderr[-2000:]
    assert r.stdout.strip().splitlines()[-1] == "False False"


def test_la_validacion_xsd_sigue_igual():
    from app.providers.hacienda import xsd

    errs = xsd.validate("mensaje_receptor", "<MensajeReceptor/>")
    assert errs and "xmlschema" in sys.modules


# ---------- 8. Eurocomp: decidir antes del proceso hijo ----------
class _Ctx:
    def __init__(self, s):
        self.s = s

    def __enter__(self):
        return self.s

    def __exit__(self, *a):
        return False


@pytest.fixture
def eurocomp_tarea(db_session, auth, monkeypatch):
    from pydantic import SecretStr

    from app.core.config import settings
    from app.models import Tenant
    from app.services import supplier_sync as ss
    from app.tools import eurocomp_sync

    w = _worker()
    t = db_session.get(Tenant, auth["tenant"]["id"])
    monkeypatch.setattr(settings, "eurocomp_ws_key", SecretStr("sirett_cli_prueba"))
    monkeypatch.setattr(ss, "targets", lambda db: [t])
    monkeypatch.setattr("app.core.db.SessionLocal", lambda: _Ctx(db_session))
    calls = {"hijo": 0, "snapshot": 0}

    def hijo(module, timeout):
        calls["hijo"] += 1
        assert module == "app.tools.eurocomp_sync" and timeout == 3600
        return {"ok": True}

    monkeypatch.setattr(w, "_run_tool", hijo)
    monkeypatch.setattr(eurocomp_sync, "rebuild_snapshots", lambda db: calls.__setitem__("snapshot", calls["snapshot"] + 1))
    # los dias que no toca, el rearmado diario del snapshot va en un proceso hijo (store_snapshot.rebuild_in_child)
    from app.services import store_snapshot

    monkeypatch.setattr(store_snapshot, "rebuild_in_child", lambda tid, **kw: calls.__setitem__("snapshot", calls["snapshot"] + 1) or {})
    return w, t, calls, db_session


def test_si_no_toca_no_lanza_el_proceso_hijo(eurocomp_tarea):
    from app.services import supplier_sync as ss

    w, t, calls, db = eurocomp_tarea
    ss._save_state(t, last_global_at=datetime.now(UTC) - timedelta(days=1))  # la consulta fue ayer: cada 3 dias
    db.commit()
    out = w.suppliers_sync_eurocomp()
    assert "todavía no toca" in out["skipped"] and "cada 3 días" in out["skipped"]
    assert calls == {"hijo": 0, "snapshot": 1}  # el rearmado diario del snapshot sigue


def test_si_toca_lanza_el_proceso_hijo_como_siempre(eurocomp_tarea):
    from app.services import supplier_sync as ss

    w, t, calls, db = eurocomp_tarea
    ss._save_state(t, last_global_at=datetime.now(UTC) - timedelta(days=3))
    db.commit()
    assert w.suppliers_sync_eurocomp() == {"ok": True}
    assert calls == {"hijo": 1, "snapshot": 0}  # el hijo rearma el snapshot despues del catalogo


def test_bloqueado_o_sin_credencial_tampoco_lanza_el_hijo(eurocomp_tarea, monkeypatch):
    from app.core.config import settings
    from app.services import supplier_sync as ss

    w, t, calls, db = eurocomp_tarea
    ss._save_state(t, last_global_at=datetime.now(UTC) - timedelta(days=5), last_code=27)
    db.commit()
    assert w.suppliers_sync_eurocomp() == {"skipped": ss.BLOCKED_SKIP}
    ss._save_state(t, last_code=None)
    monkeypatch.setattr(settings, "eurocomp_ws_key", None)
    monkeypatch.setattr(settings, "eurocomp_ws_password", None)
    monkeypatch.setattr(settings, "eurocomp_ws_id", None)
    assert w.suppliers_sync_eurocomp() == {"skipped": "sin credenciales de Eurocomp"}
    assert calls["hijo"] == 0


def test_la_pasada_programada_da_el_mismo_motivo_que_sync_all(eurocomp_tarea, monkeypatch):
    from app.services import supplier_sync as ss

    _w, t, _calls, db = eurocomp_tarea
    ss._save_state(t, last_global_at=datetime.now(UTC) - timedelta(hours=30))
    db.commit()
    monkeypatch.setattr(ss, "fetch", lambda client: (_ for _ in ()).throw(AssertionError("no debia consultar")))
    assert ss.scheduled_skip(db) == ss.sync_all(db, scheduled=True)
    assert ss.scheduled_skip(db)["skipped"].startswith("todavía no toca")
