"""Baja y descifra la multimedia de un respaldo diario con la multimedia aparte (formato 2), para restaurarlo.
Ver infra/RESPALDO.md seccion 5. Solo en una maquina de confianza: usa la llave PRIVADA de un custodio.

    python -m app.tools.media_respaldo ~/recuperacion/crimson.zip --dir ~/recuperacion/media \
        --identidad ~/recuperacion/llave-privada.txt --destino respaldo:crimson-respaldos

Lee la lista de archivos del zip (manifest "external_blobs": id -> sha256 -> objeto media/<sha256>.age), baja cada
objeto del bucket de respaldos con rclone, lo descifra con age y comprueba su sha256 y su tamano. Deja cada archivo en
<dir>/<sha256> (descifrado: datos personales; se borra al terminar la recuperacion). Lo que ya esta en <dir> y coincide
no se vuelve a bajar (se puede cortar y volver a correr). Despues:

    python -m app.tools.restore ~/recuperacion/crimson.zip --target <base vacia> --media ~/recuperacion/media

--destino por defecto: RESPALDO_DESTINO. Codigos: 0 bien · 1 configuracion · 3 zip danado o descarga · 4 descifrado o
hash distinto.
"""

from __future__ import annotations

import argparse
import os
import sys
import zipfile
from pathlib import Path

from ..services import backup as bk
from .respaldo_diario import Fallo, correr, herramienta, sha256_archivo

CONFIG, DESCARGA, DESCIFRADO = 1, 3, 4


def bajar(zip_path: Path, carpeta: Path, identidad: Path, destino: str, log=print) -> dict:
    """Baja y descifra lo que falte. Devuelve {"archivos", "bajados", "bytes"}."""
    rclone, age = herramienta("rclone"), herramienta("age")
    if not identidad.is_file():
        raise Fallo(CONFIG, "configuracion", "--identidad no apunta a un archivo")
    try:
        with zipfile.ZipFile(zip_path) as z:
            m = bk.read_manifest(z)
            bk.verify_zip(z, m)  # la lista de archivos sale de un zip integro
    except (bk.BackupError, zipfile.BadZipFile, OSError) as e:
        raise Fallo(DESCARGA, "zip", str(e)) from e
    por_sha = {x["sha256"]: x for x in bk.external_refs(m).values()}
    carpeta.mkdir(parents=True, exist_ok=True)
    bajados = total = 0
    for i, (h, info) in enumerate(sorted(por_sha.items()), 1):
        final = carpeta / h
        total += info["size"]
        if final.is_file() and final.stat().st_size == info["size"] and sha256_archivo(final) == h:
            continue
        cifrado = carpeta / f"{h}.age.parcial"
        parcial = carpeta / f"{h}.parcial"
        try:
            correr([rclone, "copyto", f"{destino}/{info['objeto']}", str(cifrado)], DESCARGA, "descarga")
            correr([age, "-d", "-i", str(identidad), "-o", str(parcial), str(cifrado)], DESCIFRADO, "descifrado")
            if parcial.stat().st_size != info["size"] or sha256_archivo(parcial) != h:
                raise Fallo(DESCIFRADO, "hash", f"{info['objeto']} no coincide con el respaldo (danado o reemplazado)")
            parcial.replace(final)
        finally:
            cifrado.unlink(missing_ok=True)
            parcial.unlink(missing_ok=True)
        bajados += 1
        if bajados % 25 == 0:
            log(f"  {i}/{len(por_sha)} archivos")
    return {"archivos": len(por_sha), "bajados": bajados, "bytes": total}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m app.tools.media_respaldo", description="Baja y descifra la multimedia de un respaldo diario")
    ap.add_argument("zip", help="el respaldo YA descifrado (crimson-....zip)")
    ap.add_argument("--dir", required=True, help="carpeta donde quedan los archivos descifrados (fuera del repositorio)")
    ap.add_argument("--identidad", required=True, help="archivo con la llave privada de age de un custodio")
    ap.add_argument("--destino", help="remoto de rclone del bucket de respaldos (por defecto RESPALDO_DESTINO)")
    a = ap.parse_args(argv)
    destino = (a.destino or os.environ.get("RESPALDO_DESTINO") or "").strip().rstrip("/")
    if ":" not in destino:
        print("FALLO configuracion: falta --destino o RESPALDO_DESTINO (p. ej. respaldo:crimson-respaldos)", file=sys.stderr)
        return CONFIG
    try:
        r = bajar(Path(a.zip), Path(a.dir), Path(a.identidad), destino)
    except Fallo as f:
        print(f"FALLO {f.paso}: {f.detalle}", file=sys.stderr)
        return f.codigo
    if not r["archivos"]:
        print("OK este respaldo trae la multimedia dentro del zip: no hay nada que bajar")
        return 0
    print(f"OK {r['archivos']} archivos de multimedia en {a.dir} ({r['bajados']} bajados ahora, {r['bytes'] / 1_048_576:.1f} MB en total)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
