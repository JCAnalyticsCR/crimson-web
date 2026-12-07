"""Engine, sesion y Base declarativa (SQLAlchemy 2.0)."""

from collections.abc import Generator

from sqlalchemy import create_engine, event
from sqlalchemy.engine import Engine
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from .config import settings


def make_engine(url: str | None = None) -> Engine:
    url = url or settings.database_url
    # hide_parameters en produccion: el texto de un error de la base no lleva los valores de la fila (correos, cedulas,
    # el XML) a los logs, a task_run ni a los correos de falla (plan 1.8)
    kwargs: dict = {"pool_pre_ping": True, "hide_parameters": settings.is_prod}
    if url.startswith("sqlite"):
        kwargs["connect_args"] = {"check_same_thread": False}
    else:
        # Pool chico (DB_POOL_SIZE=2 + DB_MAX_OVERFLOW=3 = 5 por proceso; antes 5 + 10). Con max_connections=50 en
        # Postgres, el peor caso es un despliegue con dos copias de cada servicio: 2 x api (5) + 2 x worker (5) + el
        # proceso hijo de Eurocomp (5) + el respaldo (5, lee en serie: 1-2 en la practica) + alembic al arrancar (1) =
        # 31, mas las 3 reservadas al superusuario. En reposo quedan como mucho 2 abiertas por proceso. El api atiende
        # cada peticion con UNA conexion (get_db se resuelve una vez por peticion): con 5 peticiones lentas a la vez, la
        # sexta espera hasta 30 s (pool_timeout) a que se libere una. El worker (pool solo + beat en hilo) usa 1-2.
        kwargs["pool_size"] = settings.db_pool_size
        kwargs["max_overflow"] = settings.db_max_overflow
    engine = create_engine(url, **kwargs)
    if url.startswith("sqlite"):

        @event.listens_for(engine, "connect")
        def _fk_on(dbapi_conn, _):  # SQLite no aplica FKs por defecto
            dbapi_conn.execute("PRAGMA foreign_keys=ON")

    return engine


engine = make_engine()
SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


class Base(DeclarativeBase):
    pass


def get_db() -> Generator[Session, None, None]:
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
