"""Lanzador sin Transparent Huge Pages: python app/tools/sin_thp.py <comando> [args...]

Costo (07/12): el host de Railway tiene THP en `always`; el kernel le da al api y al worker paginas de 2 MB aunque
usen unos pocos KB de cada una (en produccion: 147 MB del api y 226 MB del worker estaban en THP, y Railway cobra la
RAM tomada). prctl(PR_SET_THP_DISABLE) apaga THP para ESTE proceso; la marca se hereda en fork y se conserva en
execve, asi que vale para el comando de abajo y todos sus hijos (alembic, bootstrap, uvicorn, los procesos de
_run_tool del worker).

Si prctl falla (kernel viejo, sandbox, fuera de Linux) avisa por stderr y arranca igual: nunca impide el arranque.
Se ejecuta como script (no con -m) para no importar el paquete app antes del exec.
"""

from __future__ import annotations

import ctypes
import os
import sys

PR_SET_THP_DISABLE = 41  # include/uapi/linux/prctl.h (Linux >= 3.15)


def disable_thp() -> bool:
    """True si el kernel acepto la marca. Nunca levanta."""
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        if libc.prctl(PR_SET_THP_DISABLE, 1, 0, 0, 0) != 0:
            err = ctypes.get_errno()
            print(f"sin_thp: prctl(PR_SET_THP_DISABLE) fallo ({os.strerror(err)}): se arranca con THP", file=sys.stderr)
            return False
    except (OSError, AttributeError, TypeError) as exc:  # sin libc (Windows) o sin prctl
        print(f"sin_thp: prctl no disponible ({exc.__class__.__name__}): se arranca con THP", file=sys.stderr)
        return False
    return True


def main(argv: list[str]) -> None:
    if not argv:
        print("uso: python app/tools/sin_thp.py <comando> [args...]", file=sys.stderr)
        raise SystemExit(2)
    if disable_thp():
        print("sin_thp: Transparent Huge Pages apagado para este proceso y sus hijos (prctl PR_SET_THP_DISABLE)", flush=True)
    sys.stderr.flush()
    os.execvp(argv[0], argv)  # mismo PID: las señales de Railway (SIGTERM) llegan al comando real


if __name__ == "__main__":
    main(sys.argv[1:])
