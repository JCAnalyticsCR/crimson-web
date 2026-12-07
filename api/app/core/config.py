"""Configuracion central (pydantic-settings). Todo secreto viene de variables de entorno."""

import base64
import binascii
import logging
from functools import lru_cache
from typing import Literal

from pydantic import AliasChoices, Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


def parse_fiscal_keys(raw: str | None) -> list[tuple[str, bytes]]:
    """FISCAL_KEYS = "kid:llave,kid:llave" (llave = base64url de 32 bytes). La primera cifra; todas descifran.
    Lanza ValueError con un mensaje claro (sin mostrar las llaves) si el formato no sirve."""
    out: list[tuple[str, bytes]] = []
    for part in [p.strip() for p in (raw or "").split(",") if p.strip()]:
        kid, sep, key = part.partition(":")
        kid = kid.strip()
        if not sep or not kid or not kid.isascii() or not kid.replace("_", "").replace("-", "").isalnum() or len(kid) > 20:
            raise ValueError("FISCAL_KEYS: cada llave va como kid:llave (kid alfanumérico de hasta 20 caracteres)")
        try:
            raw_key = base64.urlsafe_b64decode(key.strip() + "=" * (-len(key.strip()) % 4))
        except (binascii.Error, ValueError) as e:
            raise ValueError(f"FISCAL_KEYS: la llave {kid} no es base64url válido") from e
        if len(raw_key) != 32:
            raise ValueError(f"FISCAL_KEYS: la llave {kid} debe decodificar a 32 bytes")
        if any(k == kid for k, _ in out):
            raise ValueError(f"FISCAL_KEYS: el kid {kid} está repetido")
        out.append((kid, raw_key))
    return out


class Settings(BaseSettings):
    # env_ignore_empty: una variable creada sin valor en Railway vale lo mismo que no tenerla (antes un
    # HACIENDA_PRODUCTION_ALLOWED='' o RECEPTION_IMAP_PORT='' tumbaban api, worker y alembic al importar Settings)
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore", env_ignore_empty=True)

    app_name: str = "Crimson API"
    env: str = Field("local", description="local | staging | production")
    debug: bool = False

    database_url: str = Field(
        "sqlite:///./crimson.db",
        description="Postgres en staging/produccion (postgresql+psycopg://...). SQLite solo para desarrollo rapido.",
    )
    redis_url: str = "redis://localhost:6379/0"
    # Conexiones a Postgres por proceso (api, worker, cada herramienta): pool_size abiertas como maximo en reposo +
    # max_overflow temporales. 2 + 3 = 5 por proceso (antes 5 + 10 de SQLAlchemy): la suma de todos los procesos queda
    # muy por debajo de max_connections=50 (cuenta en api/app/core/db.py). Ajustables sin desplegar codigo.
    db_pool_size: int = 2
    db_max_overflow: int = 3

    # Auth
    jwt_secret: str = Field("solo-desarrollo-cambia-esto-en-.env-0123456789", min_length=32)
    jwt_algorithm: str = "HS256"
    access_token_minutes: int = 15
    refresh_token_days: int = 30
    cookie_secure: bool = False  # True en staging/produccion (HTTPS)
    cookie_domain: str | None = None

    # CORS: origenes del portal (nunca "*")
    cors_origins: list[str] = ["http://localhost:5173", "http://127.0.0.1:5173"]
    # Sitios publicos (landing) que pueden llamar a /public/incidents. Aparte del portal para no tener que
    # reescribir CORS_ORIGINS: en Railway LANDING_ORIGINS='["https://crimsoncr.com","https://www.crimsoncr.com"]'
    landing_origins: list[str] = []
    # Empresa que recibe los reportes de la pagina web (slug). Vacio = la unica empresa activa, si hay una sola.
    # Nunca sale del cuerpo de la peticion: el que reporta no elige a que empresa le cae el ticket.
    public_incident_tenant: str | None = None

    # IP real del cliente detras del portal (core/clientip.py). El nginx del portal manda X-Crimson-Client-IP junto con
    # X-Crimson-Proxy-Key = esta llave (la misma variable en portal y api, >= 32 caracteres). Sin llave, o si no
    # coincide, la IP es la que entrega uvicorn (FORWARDED_ALLOW_IPS en api/Dockerfile: solo redes internas), que por el
    # panel y la tienda es la del nginx del portal para todos: obligatoria en produccion (ERROR al arrancar, /health).
    proxy_shared_key: SecretStr | None = None

    # Enlaces publicos de pago
    public_base_url: str = "http://localhost:5173"
    payment_link_days: int = 30

    # Archivos privados (fotos de levantamientos, OT, proyectos, adjuntos contables, tickets): se sirven solo con
    # enlace firmado HMAC que vence. Sin MEDIA_URL_SECRET se deriva del JWT_SECRET (nunca se usa el JWT tal cual).
    media_url_secret: str | None = Field(None, min_length=32)
    media_url_minutes: int = 30  # vida del enlace que pide el portal para mostrar una foto
    media_email_url_days: int = 30  # informes que viajan por correo: el cliente abre el correo dias despues
    # Tope de archivos (fotos y PDF) que puede subir cada empresa aliada desde su portal, en MB (se guardan en la base)
    ally_media_quota_mb: int = 1024

    # ---------- Donde viven los bytes de multimedia (services/media_store.py) ----------
    # db (por defecto, lo de siempre): media.data en Postgres. s3: los archivos NUEVOS van al Storage Bucket de Railway.
    # Con MEDIA_STORAGE=s3 pero sin las cinco variables del bucket, sigue en db (y lo avisa en el log): nunca tumba el
    # arranque. Leer del bucket lo decide cada fila (media.storage), no esta variable.
    media_storage: Literal["db", "s3"] = "db"
    # Nombres EXACTOS que publica un Railway Bucket (docs.railway.com/storage-buckets). En el api y el worker se crean
    # como referencias: BUCKET=${{<bucket>.BUCKET}}, etc. Tambien se aceptan los nombres estandar del SDK de AWS.
    media_s3_endpoint: str | None = Field(None, validation_alias=AliasChoices("ENDPOINT", "AWS_ENDPOINT_URL", "MEDIA_S3_ENDPOINT"))
    media_s3_bucket: str | None = Field(None, validation_alias=AliasChoices("BUCKET", "MEDIA_S3_BUCKET"))
    media_s3_access_key_id: str | None = Field(None, validation_alias=AliasChoices("ACCESS_KEY_ID", "AWS_ACCESS_KEY_ID", "MEDIA_S3_ACCESS_KEY_ID"))
    media_s3_secret_access_key: SecretStr | None = Field(
        None, validation_alias=AliasChoices("SECRET_ACCESS_KEY", "AWS_SECRET_ACCESS_KEY", "MEDIA_S3_SECRET_ACCESS_KEY")
    )
    media_s3_region: str = Field("auto", validation_alias=AliasChoices("REGION", "AWS_REGION", "AWS_DEFAULT_REGION", "MEDIA_S3_REGION"))
    media_s3_path_style: bool = False  # solo si la pestana Credentials del bucket pide path-style (buckets viejos)
    # Archivos PUBLICOS en el bucket: por defecto el api los entrega en streaming (mismas cabeceras y cache de siempre, RAM
    # acotada a un bloque). True = 302 a una URL prefirmada de vida corta (sin egreso del api). Los privados SIEMPRE en
    # streaming despues de la firma propia: nunca una URL prefirmada.
    media_public_redirect: bool = False
    media_presign_seconds: int = Field(3600, ge=300, le=6 * 3600)  # ventana de la URL prefirmada (vale entre 1 y 2 ventanas)

    # Integraciones (vacias = adaptadores en modo manual/sandbox)
    # ONVO por variable de entorno = respaldo de una sola empresa; lo normal es Ajustes -> Pasarelas (cifrado por empresa)
    onvo_public_key: str | None = None
    onvo_secret_key: str | None = None
    onvo_webhook_secret: str | None = None
    # Empresa (slug) a la que aplican las llaves ONVO de entorno. Vacio = la unica empresa activa, si hay una sola.
    onvo_env_tenant: str | None = None
    # URL publica de la API para armar la URL del webhook que se registra en ONVO. Vacio = PUBLIC_BASE_URL + "/api"
    # (el nginx del portal pasa /api a la API sin tocar cuerpo ni headers).
    api_public_url: str | None = None
    einvoice_provider: str = "none"  # none | sandbox | alanube | gti ("hacienda" solo lo pone Ajustes -> Hacienda)

    # ---------- Eurocomp (SiReTT WebService, Crimson entra como CLIENTE wsc_) ----------
    # API Key (sirett_cli_...) o, mientras Eurocomp no la emita, la credencial heredada ID + contrasena. Vacio = sin
    # sincronizacion (el catalogo del proveedor sigue entrando por Excel). Ver services/supplier_sync.py.
    eurocomp_ws_url: str = "https://eurocompcr.com/webservice.php"
    eurocomp_ws_key: SecretStr | None = None
    eurocomp_ws_id: str | None = None
    eurocomp_ws_password: SecretStr | None = None
    eurocomp_bodega: int = 1  # bodega de Eurocomp con existencias para Crimson (las demas reportan 0)
    eurocomp_supplier: str = "Eurocomp Costa Rica"  # nombre del proveedor en el catalogo de proveedores

    # ---------- Hacienda (factura electronica directa) y recepcion ----------
    # Llaves de cifrado de las credenciales fiscales (kid:base64url32, separadas por coma; la primera cifra).
    fiscal_keys: SecretStr | None = None
    # Segunda llave para produccion: solo cuenta con ENV=production y la huella de instancia guardada al activar.
    hacienda_production_allowed: bool = False
    hacienda_proveedor_sistemas: str | None = None  # cedula de ProveedorSistemas; vacio = la de la empresa
    hacienda_env_tenant: str | None = None  # slug de la empresa de las credenciales de entorno; vacio = la unica activa
    hacienda_environment: Literal["pruebas", "produccion"] = "pruebas"  # ambiente de las credenciales de entorno
    hacienda_username: SecretStr | None = None
    hacienda_password: SecretStr | None = None
    hacienda_p12_b64: SecretStr | None = None
    hacienda_p12_pin: SecretStr | None = None
    railway_environment_id: str | None = None  # lo pone Railway; parte de la huella de instancia
    # Buzon de recepcion de facturas (IMAP). Sin host, usuario o contrasena: buzon de entorno apagado.
    reception_imap_host: str | None = None
    reception_imap_port: int = 993
    reception_imap_user: str | None = None
    reception_imap_password: SecretStr | None = None
    reception_imap_folder: str = "INBOX"
    reception_imap_tenant: str | None = None
    reception_imap_since_days: int = 30

    # Arranque inicial de entornos compartidos (ver app/bootstrap.py): invitacion de admin, nunca contrasena
    bootstrap_admin_email: str | None = None
    bootstrap_demo: bool = False
    # Cuentas de prueba: "correo:rol,correo:rol" (p. ej. "vendedor@ejemplo.com:ventas"). Se invita una vez por correo.
    bootstrap_invites: str | None = None

    @field_validator("database_url")
    @classmethod
    def _psycopg3(cls, v: str) -> str:
        # Railway/Heroku entregan postgres:// o postgresql://; SQLAlchemy necesita el driver psycopg 3 explicito
        for prefix in ("postgres://", "postgresql://"):
            if v.startswith(prefix):
                return "postgresql+psycopg://" + v[len(prefix) :]
        return v

    @field_validator("einvoice_provider", mode="before")
    @classmethod
    def _provider(cls, v) -> str:
        # "hacienda" solo lo escriben Ajustes -> Hacienda y el interruptor de produccion (nunca una variable). Tolerante:
        # Settings se valida al importar (alembic, bootstrap, api, worker, respaldo) y un valor raro que en main pasaba
        # ("", "Sandbox", "manual") no puede impedir que el servicio arranque: se normaliza o queda en "none" con aviso.
        s = str(v or "").strip().lower()
        if s in ("none", "sandbox", "alanube", "gti"):
            return s
        if s:
            logging.getLogger("crimson.config").warning("EINVOICE_PROVIDER=%r no es none | sandbox | alanube | gti: se usa none", s[:20])
        return "none"

    @field_validator("eurocomp_bodega", mode="before")
    @classmethod
    def _eurocomp_bodega(cls, v) -> int:
        # mismo criterio: una variable rara no tumba el arranque (se usa la bodega 1, la que tiene existencias)
        try:
            return max(1, int(str(v).strip()))
        except (TypeError, ValueError):
            logging.getLogger("crimson.config").warning("EUROCOMP_BODEGA=%r no es un numero: se usa 1", str(v)[:20])
            return 1

    @field_validator("db_pool_size", "db_max_overflow", mode="before")
    @classmethod
    def _db_pool(cls, v, info) -> int:
        # mismo criterio: DB_POOL_SIZE / DB_MAX_OVERFLOW raros no tumban el arranque (se usa el valor por defecto)
        default, minimo = (2, 1) if info.field_name == "db_pool_size" else (3, 0)
        try:
            return min(max(minimo, int(str(v).strip())), 20)
        except (TypeError, ValueError):
            logging.getLogger("crimson.config").warning("%s=%r no es un numero: se usa %s", info.field_name.upper(), str(v)[:20], default)
            return default

    @field_validator("hacienda_environment", mode="before")
    @classmethod
    def _hacienda_env(cls, v) -> str:
        # ambiente de las credenciales de ENTORNO: un valor raro nunca tumba el arranque ni apunta a produccion
        s = str(v or "").strip().lower()
        if s in ("pruebas", "produccion"):
            return s
        if s:
            logging.getLogger("crimson.config").warning("HACIENDA_ENVIRONMENT=%r no es pruebas | produccion: se usa pruebas", s[:20])
        return "pruebas"

    @field_validator("proxy_shared_key")
    @classmethod
    def _proxy_key(cls, v: SecretStr | None) -> SecretStr | None:
        # una llave corta se adivina: se ignora (la IP vuelve a ser la del proxy) en vez de impedir el arranque
        if v is not None and len(v.get_secret_value().strip()) < 32:
            logging.getLogger("crimson.config").warning("PROXY_SHARED_KEY tiene menos de 32 caracteres: se ignora")
            return None
        return v

    @field_validator("fiscal_keys")
    @classmethod
    def _fiscal_keys(cls, v: SecretStr | None) -> SecretStr | None:
        # El formato se revisa en core/secretbox.keys(): una FISCAL_KEYS mal escrita deja las credenciales fiscales sin
        # llave (503 al guardarlas, aviso en el log) en vez de impedir que api, worker y alembic arranquen.
        return v

    @model_validator(mode="after")
    def _no_dev_secret_outside_local(self):
        if self.env != "local" and self.jwt_secret.startswith("solo-desarrollo"):
            raise ValueError("JWT_SECRET de desarrollo en un entorno compartido: definir uno propio (>= 32 caracteres)")
        if self.env != "local" and self.database_url.startswith("sqlite"):
            raise ValueError("Entornos compartidos requieren Postgres (DATABASE_URL)")
        return self

    @property
    def is_prod(self) -> bool:
        return self.env == "production"


@lru_cache
def get_settings() -> Settings:
    return Settings()


settings = get_settings()
