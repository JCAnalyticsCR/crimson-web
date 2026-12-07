"""gzip de las respuestas del API (07/12, trafico de salida: salvo el snapshot de la tienda, que se guarda ya en gzip, el
api no comprimia nada: ni el JSON del panel ni el de la vitrina).

- Solo si quien pide manda Accept-Encoding: gzip. Las subpeticiones SSI del nginx del portal (/__seo/, /__boot/,
  /__body/, /__noscript, /__exists) mandan Accept-Encoding vacio A PROPOSITO (el SSI pega el cuerpo tal cual en el
  HTML): a esas nunca se les comprime.
- Desde MINIMUM_SIZE bytes: lo chico no gana nada.
- Lo que ya viene comprimido o es binario no se toca (fotos, PDF, ZIP, XLSX, DOCX, respaldos, flujos de eventos): gastaria
  CPU sin achicar nada. Tampoco una respuesta parcial (206) ni una que ya trae Content-Encoding (lo hace Starlette).
- Nivel 6: casi lo mismo que 9 en JSON, bastante menos CPU. Los cuerpos grandes se comprimen en un hilo (Starlette).
"""

from __future__ import annotations

from fastapi import FastAPI
from starlette.middleware.gzip import DEFAULT_EXCLUDED_CONTENT_TYPES, GZipMiddleware

MINIMUM_SIZE = 1024
COMPRESS_LEVEL = 6

EXCLUDED_CONTENT_TYPES = (
    *DEFAULT_EXCLUDED_CONTENT_TYPES,
    "image/*",
    "application/pdf",
    "application/octet-stream",
    "application/x-zip-compressed",
    "application/x-7z-compressed",
    "application/x-rar-compressed",
    "application/x-tar",
    "application/zstd",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    "application/vnd.ms-excel",
    "application/msword",
)


def add_compression(app: FastAPI) -> None:
    app.add_middleware(GZipMiddleware, minimum_size=MINIMUM_SIZE, compresslevel=COMPRESS_LEVEL, exclude_content_types=EXCLUDED_CONTENT_TYPES)
