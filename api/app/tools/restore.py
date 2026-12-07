"""Restaura un respaldo .zip de app.tools.backup en una base VACIA y verifica conteos y hashes.

    uv run python -m app.tools.restore respaldos/crimson-respaldo-todo-20261012-031500.zip --target sqlite:///./prueba.db
    uv run python -m app.tools.restore respaldo.zip --target postgresql://usuario:clave@host:5432/crimson_prueba
    uv run python -m app.tools.restore respaldo.zip --target ... --media ./media   # respaldo con la multimedia aparte
    uv run python -m app.tools.restore respaldo.zip --target ... --sin-media       # sin los archivos (prueba mensual)

Multimedia aparte (formato 2, el respaldo diario desde 12/2026): el zip trae la base y la lista de archivos (id,
sha256, objeto media/<sha256>.age del bucket de respaldos), no los bytes. --media CARPETA = los archivos ya descifrados,
con nombre <sha256> (los deja ahi `python -m app.tools.media_respaldo`); cada uno se compara con su sha256. Si falta
alguno, sale con codigo 8 sin tocar la base. --sin-media restaura las filas sin bytes y verifica con el sha256
declarado (la prueba mensual: la llave de prueba no abre la multimedia). Un zip con la multimedia adentro no pide nada.

Reglas:
- Se niega si la base destino tiene datos (cualquier fila en cualquier tabla del sistema). Nunca mezcla.
- Si la base destino no tiene tablas, las crea con el modelo actual y marca la migracion del respaldo.
  Si ya tiene el esquema (alembic upgrade head), la migracion debe coincidir con la del respaldo.
  --permitir-version-distinta lo intenta igual (solo si las columnas son compatibles).
- Primero verifica el hash de cada archivo del zip; luego inserta todo en UNA transaccion respetando el orden
  de llaves foraneas; al final re-lee el destino y compara conteos y hash de cada tabla. Codigo 0 = identico.
- Los errores no muestran datos de las filas (la prueba mensual corre en GitHub Actions y el respaldo diario en los
  logs de Railway): solo el tipo, el SQLSTATE y la tabla, columna o restriccion. --detalle-error muestra el error
  completo de la base, solo en una maquina de confianza.
"""

from __future__ import annotations

import argparse
import sys
import zipfile
from pathlib import Path

import sqlalchemy as sa

from .. import models  # noqa: F401  (registra todas las tablas en Base.metadata)
from ..core.db import Base, make_engine
from ..services import backup as bk
from .backup import normalize_url


def code_heads() -> list[str]:
    try:
        from alembic.config import Config
        from alembic.script import ScriptDirectory

        ini = Path(__file__).resolve().parents[2] / "alembic.ini"
        cfg = Config(str(ini))
        cfg.set_main_option("script_location", str(ini.parent / "alembic"))
        return sorted(ScriptDirectory.from_config(cfg).get_heads())
    except Exception:  # noqa: BLE001
        return []


def error_seguro(e: BaseException) -> str:
    """Un error de la base o de un valor del respaldo SIN los datos. El texto de Postgres (DETAIL: Key (email)=(...)),
    los parametros de la sentencia y el valor que no se pudo convertir (int('...'), fromisoformat('...')) pueden traer
    datos personales. Queda el tipo, el SQLSTATE y la tabla, columna, tipo o restriccion que nombra la base."""
    partes = [type(e).__name__]
    orig = getattr(e, "orig", None)
    if orig is not None:
        partes.append(type(orig).__name__)
        diag = getattr(orig, "diag", None)  # psycopg
        if diag is not None:
            for etiqueta, attr in (
                ("sqlstate", "sqlstate"),
                ("tabla", "table_name"),
                ("columna", "column_name"),
                ("tipo", "datatype_name"),
                ("restriccion", "constraint_name"),
            ):
                v = getattr(diag, attr, None)
                if v:
                    partes.append(f"{etiqueta} {v}")
        elif type(orig).__module__ == "sqlite3":
            # SQLite nombra tabla.columna o la restriccion, nunca el valor ("UNIQUE constraint failed: user.email")
            partes.append(str(orig).splitlines()[0][:200] if str(orig) else "")
    return " · ".join(x for x in partes if x)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m app.tools.restore", description="Restaura un respaldo de Crimson en una base vacia")
    ap.add_argument("zip", help="archivo .zip generado por app.tools.backup")
    ap.add_argument("--target", required=True, help="DATABASE_URL de la base destino (vacia)")
    ap.add_argument("--permitir-version-distinta", action="store_true", help="restaurar aunque la migracion no coincida")
    ap.add_argument(
        "--detalle-error",
        action="store_true",
        help="si falla, mostrar el error completo de la base (puede traer datos de las filas: solo en una maquina de confianza)",
    )
    ap.add_argument("--media", metavar="CARPETA", help="archivos de multimedia descifrados (<sha256>) de un respaldo con la multimedia aparte")
    ap.add_argument("--sin-media", action="store_true", help="restaurar sin la multimedia aparte (filas sin bytes; verifica con el sha256 declarado)")
    a = ap.parse_args(argv)

    src = Path(a.zip)
    if not src.is_file():
        print(f"No existe {src}", file=sys.stderr)
        return 2
    try:
        z = zipfile.ZipFile(src)
        m = bk.read_manifest(z)
        bk.verify_zip(z, m)
    except (bk.BackupError, zipfile.BadZipFile) as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 3
    tot = m["totals"]
    print(
        f"Respaldo {m['created_at']} - alcance {m['scope']}{' (' + m['tenant']['slug'] + ')' if m.get('tenant') else ''} - {tot['rows']} filas - hash verificado"
    )
    if m.get("redacted"):
        print("AVISO: respaldo SIN secretos: los usuarios deberan restablecer contrasena y 2FA; las pasarelas, sus llaves.")
    if not m.get("blobs_included", True):
        print("AVISO: respaldo sin archivos de multimedia: las imagenes y PDF quedaran vacios.")
    media = None
    ext = bk.external_refs(m)
    if ext:
        if a.sin_media:
            media = bk.MediaAparte(omitir=True)
            print(f"AVISO: --sin-media: {len(ext)} filas de multimedia quedan SIN bytes (se verifican con el sha256 declarado).")
        elif a.media:
            media = bk.MediaAparte(Path(a.media))
            faltan = media.faltantes(m)
            if faltan:
                print(
                    f"ERROR: faltan {len(faltan)} archivos de multimedia en {a.media} (p. ej. {faltan[0][:16]}...). "
                    "Bajelos con python -m app.tools.media_respaldo (infra/RESPALDO.md seccion 5).",
                    file=sys.stderr,
                )
                z.close()
                return 8
            print(f"Multimedia aparte: {len({x['sha256'] for x in ext.values()})} archivos desde {a.media}")
        else:
            print(
                f"ERROR: este respaldo guarda {len(ext)} archivos de multimedia aparte. Bajelos con python -m app.tools.media_respaldo "
                "y use --media <carpeta> (o --sin-media para restaurar sin ellos). Ver infra/RESPALDO.md seccion 5.",
                file=sys.stderr,
            )
            z.close()
            return 8

    engine = make_engine(normalize_url(a.target))
    try:
        return _restaurar(engine, z, m, a.permitir_version_distinta, media)
    except Exception as e:  # noqa: BLE001  (un valor que no se pudo leer, la base que se cayo a media restauracion...)
        if a.detalle_error:
            print(f"ERROR al restaurar (no quedo ningun dato a medias): {type(e).__name__}: {e}", file=sys.stderr)
        else:
            print(
                f"ERROR al restaurar (no quedo ningun dato a medias): {error_seguro(e)}. Detalle: --detalle-error, solo en una maquina de confianza.",
                file=sys.stderr,
            )
        return 6
    finally:
        # sin conexiones abiertas al terminar: el cron de respaldo restaura aqui su verificacion y tiene que salir limpio
        engine.dispose()
        z.close()


def _restaurar(engine, z: zipfile.ZipFile, m: dict, permitir: bool, media: bk.MediaAparte | None = None) -> int:
    md = Base.metadata
    revs = m.get("alembic_revisions") or []
    heads = code_heads()
    with engine.connect() as conn:
        insp = sa.inspect(conn)
        has_schema = insp.has_table("tenant")
        if has_schema:
            busy = {t: n for t, n in bk.target_counts(conn, md).items() if n}
            if busy:
                t, n = next(iter(busy.items()))
                print(
                    f"ERROR: la base destino NO esta vacia ({t} tiene {n} filas; {len(busy)} tablas con datos). Restaure solo en una base nueva.",
                    file=sys.stderr,
                )
                return 4
            current = bk.alembic_revisions(conn)
            if revs and current and sorted(current) != sorted(revs) and not permitir:
                print(
                    f"ERROR: el destino esta en la migracion {current} y el respaldo en {revs}. Use la misma version del codigo o --permitir-version-distinta.",
                    file=sys.stderr,
                )
                return 5
        else:
            if revs and heads and sorted(revs) != heads and not permitir:
                print(
                    f"ERROR: el respaldo es de la migracion {revs} y este codigo esta en {heads}. Haga checkout de la version del respaldo o use --permitir-version-distinta.",
                    file=sys.stderr,
                )
                return 5
            md.create_all(conn)
            stamp = revs or heads
            if stamp:
                conn.execute(sa.text("CREATE TABLE IF NOT EXISTS alembic_version (version_num VARCHAR(32) NOT NULL PRIMARY KEY)"))
                for r in stamp:
                    conn.execute(sa.text("INSERT INTO alembic_version (version_num) VALUES (:r)"), {"r": r})
            conn.commit()
            print(f"Esquema creado en el destino (migracion marcada: {', '.join(stamp) or 'ninguna'})")
        if conn.in_transaction():
            conn.commit()
        try:
            with conn.begin():
                bk.restore(conn, md, z, m, media=media)
        except bk.BackupError as e:  # nombra tablas y columnas, nunca valores
            print(f"ERROR al restaurar (no quedo nada a medias): {e}", file=sys.stderr)
            return 6
        problems = bk.verify_restored(conn, md, m, media_omitida=bool(media and media.omitir))
    if problems:
        print("VERIFICACION FALLIDA:", file=sys.stderr)
        for p in problems:
            print(f"  - {p}", file=sys.stderr)
        return 7
    print(f"OK restaurado y verificado: {len(m['tables'])} tablas, {m['totals']['rows']} filas, hashes identicos al respaldo ({m['sha256'][:16]}...)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
