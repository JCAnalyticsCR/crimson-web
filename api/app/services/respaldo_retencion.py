"""Retencion del bucket de respaldos (infra/RESPALDO.md 4, "Retencion"): que se borra y que se conserva.

Solo decide (plan()); listar, leer resumenes y borrar lo hace app.tools.respaldo_diario con rclone. Los buckets de Railway
no tienen reglas de ciclo de vida, versionado ni bloqueo de objetos: esto las reemplaza y por eso es conservador.

Objetos que entiende (todo lo demas NUNCA se borra):
  <carpeta>/crimson-AAAAMMDD-HHMMSS.zip.age y <carpeta>/crimson-AAAAMMDD-HHMMSS.json   un respaldo (fecha UTC del nombre)
  media/<sha256>.age                                                                   un archivo de multimedia cifrado

Reglas:
- diario/ conserva los 14 mas recientes, semanal/ 8 y mensual/ 12. Ademas, nunca borra un respaldo dentro de su periodo
  (14 dias, 8 semanas, 12 meses): si el cron corre dos veces un dia, no se pierde un dia viejo antes de tiempo.
- anual/ y cualquier otra carpeta: no se borran nunca.
- Nada de las ultimas 48 h (por la fecha del nombre y por la del objeto), y siempre el mas reciente de cada carpeta.
- Un respaldo se borra entero: primero el resumen .json (si no hay resumen, el respaldo no cuenta como completo) y
  despues el .zip.age.
- media/<sha256>.age se borra solo si NINGUN respaldo que se conserva lo nombra en su resumen ("media_objetos"). Si el
  resumen de algun respaldo conservado no se pudo leer (o falta), o si ningun resumen nombra multimedia, no se borra nada
  de media/ esa noche.
"""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

# carpeta -> (cuantos se conservan, periodo minimo)
REGLAS: dict[str, tuple[int, timedelta]] = {
    "diario": (14, timedelta(days=14)),
    "semanal": (8, timedelta(weeks=8)),
    "mensual": (12, timedelta(days=366)),
}
PROTEGIDO = timedelta(hours=48)
MODOS = ("simular", "aplicar", "apagada")
_RESPALDO = re.compile(r"^(?P<carpeta>[a-z]+)/(?P<base>crimson-(?P<sello>\d{8}-\d{6}))\.(?P<tipo>zip\.age|json)$")
_MEDIA = re.compile(r"^media/(?P<sha>[0-9a-f]{64})\.age$")
SHA = re.compile(r"^[0-9a-f]{64}$")


@dataclass(frozen=True)
class Objeto:
    ruta: str  # relativa al destino: "diario/crimson-20261207-091503.zip.age", "media/<sha>.age"
    bytes: int = 0
    modificado: datetime | None = None


@dataclass
class Plan:
    borrar: list[Objeto] = field(default_factory=list)  # en el orden en que se borran
    conservados: dict[str, int] = field(default_factory=dict)  # carpeta -> respaldos que quedan
    media_total: int = 0
    media_referidos: int = 0
    media_bloqueada: str | None = None  # por que no se toca media/ esta vez
    desconocidos: int = 0

    @property
    def bytes(self) -> int:
        return sum(o.bytes for o in self.borrar)


def modo(valor: str | None) -> tuple[str, str | None]:
    """RESPALDO_RETENCION -> (modo, aviso). Vacia = simular. Un valor que no se entiende tambien simula (y avisa)."""
    v = (valor or "").strip().lower()
    if not v:
        return "simular", None
    if v in MODOS:
        return v, None
    return "simular", "RESPALDO_RETENCION no es simular, aplicar ni apagada: se simula"


def _sello(s: str) -> datetime:
    return datetime.strptime(s, "%Y%m%d-%H%M%S").replace(tzinfo=UTC)


def _reciente(o: Objeto, ahora: datetime) -> bool:
    return o.modificado is None or ahora - o.modificado < PROTEGIDO


def plan(objetos: Iterable[Objeto], referencias: Callable[[str], set[str] | None], ahora: datetime, extra: set[str] | None = None) -> Plan:
    """Que borrar. referencias(ruta_del_json) -> los sha256 de multimedia que nombra ese resumen (set() si es un respaldo
    con la multimedia dentro del zip) o None si no se pudo leer. extra: los de la corrida de hoy (siempre se conservan)."""
    p = Plan()
    grupos: dict[tuple[str, str], dict[str, Objeto]] = defaultdict(dict)
    sellos: dict[tuple[str, str], datetime] = {}
    media: list[tuple[str, Objeto]] = []
    for o in objetos:
        if m := _RESPALDO.match(o.ruta):
            k = (m["carpeta"], m["base"])
            grupos[k][m["tipo"]] = o
            sellos[k] = _sello(m["sello"])
        elif m := _MEDIA.match(o.ruta):
            media.append((m["sha"], o))
        else:
            p.desconocidos += 1

    por_carpeta: dict[str, list[tuple[str, str]]] = defaultdict(list)
    for k in grupos:
        por_carpeta[k[0]].append(k)
    conservar: list[tuple[str, str]] = []
    for carpeta, ks in por_carpeta.items():
        ks.sort(key=lambda k: sellos[k], reverse=True)
        regla = REGLAS.get(carpeta)
        for i, k in enumerate(ks):
            reciente = ahora - sellos[k] < PROTEGIDO or any(_reciente(o, ahora) for o in grupos[k].values())
            if regla is None or i < regla[0] or ahora - sellos[k] <= regla[1] or reciente:
                conservar.append(k)
            else:
                g = grupos[k]
                p.borrar += [g[t] for t in ("json", "zip.age") if t in g]  # el resumen primero
        p.conservados[carpeta] = sum(1 for k in conservar if k[0] == carpeta)

    p.media_total = len(media)
    if not media:
        return p
    usados = set(extra or ())
    for k in conservar:
        js = grupos[k].get("json")
        refs = referencias(js.ruta) if js is not None else None
        if refs is None:
            p.media_bloqueada = f"{k[0]}/{k[1]} no tiene un resumen legible: no se borra nada de media/"
            return p
        usados |= refs
    if not usados:
        p.media_bloqueada = "ningun respaldo conservado nombra archivos de multimedia: no se borra nada de media/"
        return p
    p.media_referidos = sum(1 for sha, _ in media if sha in usados)
    p.borrar += [o for sha, o in sorted(media, key=lambda x: x[1].ruta) if sha not in usados and not _reciente(o, ahora)]
    return p


def parse_modtime(v: str | None) -> datetime | None:
    """ModTime de `rclone lsjson` (RFC 3339 con hasta nanosegundos y zona) -> datetime con zona, o None."""
    if not v:
        return None
    m = re.match(r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(\.\d+)?(Z|[+-]\d{2}:\d{2})?$", v.strip())
    if not m:
        return None
    frac = (m[2] or "")[:7]  # punto + 6 digitos
    zona = "+00:00" if m[3] in (None, "Z") else m[3]
    try:
        return datetime.fromisoformat(m[1] + frac + zona).astimezone(UTC)
    except ValueError:
        return None
