"""App factory FastAPI · monolito modular (core · catalogo · ventas · pagos · publico)."""

from __future__ import annotations

import logging
import time

from fastapi import FastAPI, Request

from .core.config import settings
from .routers import (
    accounting,
    allies,
    ally_admin,
    ally_portal,
    approvals,
    auth,
    banking,
    cabys_masivo,
    catalog,
    catalog_completar,
    client_access,
    client_portal,
    commissions,
    core,
    crm_extra,
    cxp,
    data_export,
    events,
    fieldwork,
    hacienda_prueba_real,
    hacienda_settings,
    imports,
    media,
    ops,
    payroll,
    pipeline,
    pos,
    projects,
    public,
    public_access,
    public_api,
    public_incidents,
    quickbooks,
    reception,
    roles_admin,
    sales,
    stock,
    store,
    store_catalog,
    store_checkout,
    store_seo,
    store_showcase,
    store_test,
    supplier_catalog,
    support,
    support_desk,
    users_admin,
    vehicles,
    warranties,
    webhooks,
)
from .routers import bank_books as bank_books_router
from .routers import bitacora as bitacora_router
from .routers import cartera as cartera_router
from .routers import expense_tax as expense_tax_router
from .routers import fiscal_queue as fiscal_queue_router
from .routers import income_statement as income_statement_router
from .routers import invoice_proofs as invoice_proofs_router
from .routers import public_quotes as public_quotes_router
from .routers import report_board as report_board_router
from .routers import scope_items as scope_items_router
from .routers import settings as settings_router
from .routers import store_inventory as store_inventory_router
from .routers import store_panel as store_panel_router
from .routers import store_web as store_web_router
from .routers import ventas3 as ventas3_router

log = logging.getLogger("crimson")


def create_app() -> FastAPI:
    from .core import secretbox
    from .core.logging import setup_logging

    setup_logging()  # INFO a stdout, WARNING+ a stderr (Railway marcaba todo como error); uvicorn incluido
    secretbox.keys()  # registra (INFO) solo los kid y sha256(llave)[:8] de FISCAL_KEYS: api y worker deben coincidir
    if settings.is_prod and settings.proxy_shared_key is None:
        # plan 1.10: sin la llave el API ve todo el panel y la tienda con la IP de salida del nginx del portal: los
        # limites por IP (login, checkout, Mi pedido, comprobantes...) pasan a ser globales y la bitacora no muestra la
        # IP real. No se impide el arranque (tumbaria el panel y la tienda); /health lo dice en "proxy_key".
        log.error(
            "PROXY_SHARED_KEY falta (o tiene menos de 32 caracteres): los limites por IP son GLOBALES. Cargar la misma "
            "llave en portal y api y verificar /api/auth/ip-check por el panel (debe decir 'firmadas' con la IP propia)."
        )
    app = FastAPI(
        title=settings.app_name,
        version="0.1.0",
        description="Facturacion, cobros y control financiero · Crimson Consulting x JC Analytics",
        docs_url="/docs" if not settings.is_prod else None,
        redoc_url=None,
    )
    from .core.bodylimit import BodyLimitMiddleware
    from .core.clientip import ClientIPMiddleware
    from .core.cors import SplitCORSMiddleware, log_origins, split_origins

    app.add_middleware(BodyLimitMiddleware)  # antes que CORS: el 413 lleva sus encabezados
    # cookies solo para el panel (en produccion, solo el origen de PUBLIC_BASE_URL); la landing sin cookies y solo en sus
    # rutas publicas (core/cors.py)
    origins = split_origins(list(settings.cors_origins), list(settings.landing_origins), settings.public_base_url, settings.is_prod)
    log_origins(origins)
    app.add_middleware(SplitCORSMiddleware, origins=origins)
    from .core.compression import add_compression

    # gzip de JSON y HTML (07/12, trafico de salida). Adentro de request_log: ese middleware entrega todo por partes y
    # gzip, si lo envolviera, ya no veria el tamano (comprimiria hasta lo minimo y sin Content-Length).
    add_compression(app)

    from fastapi.responses import JSONResponse

    from .services.fx import FxMissing

    @app.exception_handler(FxMissing)
    async def fx_missing(request: Request, exc: FxMissing):
        # plan 1.12: sin tipo de cambio nunca se convierte con 1; lo que lo necesita responde un 422 claro
        return JSONResponse(status_code=422, content={"detail": exc.detail})

    from fastapi.exception_handlers import request_validation_exception_handler
    from fastapi.exceptions import RequestValidationError

    @app.exception_handler(RequestValidationError)
    async def validation_without_input(request: Request, exc: RequestValidationError):
        # 09/11: un 422 de Pasarelas (llave demasiado larga, campo de mas) devolvia el valor enviado en "input": sin el
        # valor ni el contexto, solo donde esta el error y por que. El resto de la API responde como siempre.
        if "/settings/gateways" in request.url.path:
            errs = [{k: v for k, v in e.items() if k in ("type", "loc", "msg")} for e in exc.errors()]
            return JSONResponse(status_code=422, content={"detail": errs})
        return await request_validation_exception_handler(request, exc)

    @app.middleware("http")
    async def request_log(request: Request, call_next):
        t0 = time.perf_counter()
        response = await call_next(request)
        ms = (time.perf_counter() - t0) * 1000
        # Nunca loguear Authorization ni cuerpos: solo metodo, ruta, estado y duracion
        log.info("%s %s -> %s (%.0f ms)", request.method, request.url.path, response.status_code, ms)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        return response

    # el ultimo que se agrega es el de afuera: la IP real queda puesta antes de CORS, limitadores y request_log
    app.add_middleware(ClientIPMiddleware)

    app.include_router(core.router)
    app.include_router(auth.router)
    app.include_router(catalog.router)
    app.include_router(cabys_masivo.router)
    app.include_router(catalog_completar.router)
    app.include_router(sales.router)
    app.include_router(ops.router)
    app.include_router(report_board_router.router)  # tablero y estado de resultados completo (reunion 2)
    app.include_router(bitacora_router.router)  # antes que ajustes: /settings/audit
    app.include_router(hacienda_settings.router)  # antes que ajustes: /settings/hacienda
    app.include_router(hacienda_prueba_real.router)  # «Prueba real con Hacienda» (/settings/hacienda/prueba-real)
    app.include_router(fiscal_queue_router.router)  # cola "Por emitir" (plan 1.7)
    app.include_router(settings_router.router)
    app.include_router(users_admin.router)  # Ajustes -> Usuarios (/settings/users, /settings/invitations)
    app.include_router(roles_admin.router)  # Ajustes -> Usuarios -> Roles (/settings/roles)
    app.include_router(webhooks.router)
    app.include_router(store.router)
    app.include_router(store_inventory_router.router)
    app.include_router(store_checkout.router)
    app.include_router(store_test.router)  # Tienda de pruebas (ONVO modo Test), solo panel y solo admin (/store/pruebas)
    app.include_router(invoice_proofs_router.router)  # comprobantes de la pagina de pago de facturas (/pagar)
    app.include_router(store_showcase.router)
    app.include_router(store_catalog.router)  # O3-11: Contenido por aprobar
    app.include_router(store_showcase.pub)
    app.include_router(store_panel_router.router)  # Mi Tienda por secciones: resumen e historial (Ola 4)
    app.include_router(store_web_router.router)  # Mi Tienda -> Catalogo: cuadricula, cajon y lote (O4-04, O4-05)
    app.include_router(store_seo.seo)
    app.include_router(reception.router)
    app.include_router(accounting.router)
    app.include_router(expense_tax_router.router)  # IVA por tarifa y categoria automatica de gastos (10/11)
    app.include_router(income_statement_router.router)  # Contable -> Resultados (estado de resultados mensual)
    app.include_router(quickbooks.router)  # asientos QBO (conta-asientos)
    app.include_router(public_api.admin)
    app.include_router(public_api.v1)
    app.include_router(media.router)
    app.include_router(crm_extra.router)
    app.include_router(cartera_router.router)  # traspaso de cartera (ventas etapa 2)
    app.include_router(ventas3_router.router)  # metas, agenda, kits y plantillas (ventas etapa 3)
    app.include_router(public_quotes_router.router)  # aceptacion en linea (ventas etapa 3)
    app.include_router(payroll.router)
    app.include_router(banking.router)
    app.include_router(bank_books_router.router)  # saldos, libro, estados de cuenta y conciliacion (contadora 10/11)
    app.include_router(events.router)
    app.include_router(events.pub)
    app.include_router(pos.router)
    app.include_router(imports.router)
    app.include_router(supplier_catalog.router)
    app.include_router(support.router)
    app.include_router(pipeline.router)
    app.include_router(allies.router)
    app.include_router(scope_items_router.router)  # alcances y responsables (revision 2, puntos 3 y A3)
    app.include_router(approvals.router)
    app.include_router(fieldwork.router)
    app.include_router(projects.router)
    app.include_router(stock.router)
    app.include_router(commissions.router)  # comisiones, ganancias de aliados y Mis numeros (economia)
    app.include_router(support_desk.router)
    app.include_router(warranties.router)  # garantias: revision de Crimson -> distribuidor -> cliente
    app.include_router(public.router)
    app.include_router(public_incidents.router)
    app.include_router(public_access.router)
    app.include_router(client_access.router)
    app.include_router(client_portal.router)
    app.include_router(ally_admin.router)  # Administracion -> Aliados (/allies)
    app.include_router(ally_portal.router)  # portal de aliados (/aliado): solo get_ally
    app.include_router(vehicles.router)
    app.include_router(data_export.router)
    app.include_router(cxp.router)  # cuentas por pagar
    return app


app = create_app()
