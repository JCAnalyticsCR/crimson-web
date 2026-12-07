"""Arma el snapshot de la tienda de una empresa en ESTE proceso y termina (lo lanza el worker como proceso hijo:
store_snapshot.rebuild_in_child). Asi la memoria que usa recorrer el catalogo vuelve al sistema al salir y ni el
worker ni el api crecen con el catalogo.

    python -m app.tools.snapshot_rebuild <tenant_id> [--solo-si-viejo]

--solo-si-viejo: no arma si el snapshot ya esta al dia (los pedidos del api y la revision periodica pueden llegar
varios por el mismo cambio). La ultima linea de la salida es JSON: {"tenant_id", "rearmado", "bytes"}.
"""

from __future__ import annotations

import argparse
import json


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m app.tools.snapshot_rebuild", description="Arma el snapshot de la tienda de una empresa")
    ap.add_argument("tenant_id", type=int)
    ap.add_argument("--solo-si-viejo", action="store_true", help="no arma si ya esta al dia")
    a = ap.parse_args(argv)

    from ..core.db import SessionLocal
    from ..models import StoreSnapshot
    from ..services import store_snapshot

    with SessionLocal() as db:
        if a.solo_si_viejo and not store_snapshot.needs_rebuild(db, a.tenant_id):
            print(json.dumps({"tenant_id": a.tenant_id, "rearmado": False}))
            return 0
        store_snapshot.rebuild(db, a.tenant_id)
        row = db.get(StoreSnapshot, a.tenant_id)
        n = len(row.gz) if row is not None and row.gz else 0
    print(json.dumps({"tenant_id": a.tenant_id, "rearmado": True, "bytes": n}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
