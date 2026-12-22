#!/usr/bin/env python3
"""
SXF MCP Server — Salkantay Ventures (portafolio + fondo SXF)
Lee en tiempo real, solo lectura:
  * Portafolio (herramientas portfolio_*): Master Report (Autom.), Sheet1 (mensual) y Sheet2 (trimestral).
  * Fondo SXF (herramientas fund_*): Base_Fondo_SXF_vf (resumen, empresas, inversiones,
    valuaciones, posiciones, capital calls, contribuciones, finanzas, reporte a LPs y proyección).

Modo local (Claude Desktop): stdio, sin autenticación, credentials.json en disco.
Modo nube (Cloud Run + conector remoto en claude.ai): HTTP + OAuth 2.1 propio,
credenciales por variable de entorno. Ver README para ambos modos.

Prerequisitos:
  pip install -r requirements.txt
"""

import base64
import hashlib
import json
import logging
import os
import re
import secrets
import time
import unicodedata
from datetime import date, datetime
from typing import Literal, Optional, Union
from pathlib import Path

from mcp.server.fastmcp import FastMCP
from mcp.types import Icon
from pydantic import AnyHttpUrl, BaseModel, Field, ConfigDict

import google.auth
import google.auth.exceptions
from google.oauth2 import service_account
from googleapiclient.discovery import build

# ---------------------------------------------------------------------------
# Configuración
# ---------------------------------------------------------------------------

CREDENTIALS_FILE = Path(__file__).parent / "credentials.json"
ICON_FILE = Path(__file__).parent / "icon.png"
FAVICON_FILE = Path(__file__).parent / "favicon.ico"
GOOGLE_CREDENTIALS_JSON_ENV = "GOOGLE_CREDENTIALS_JSON"

MASTER_SPREADSHEET_ID = "12SVOSvGTRaq0f_EyyeLDWWFsSnV1HSKTUv8hZzi5Xms"

# Base_Fondo_SXF_vf (herramientas fund_*). Se puede cambiar con FUND_SPREADSHEET_ID.
FUND_SPREADSHEET_ID = os.environ.get("FUND_SPREADSHEET_ID", "1hDahkgyYEP_YAy9Z4S_POG0JgGEIS5pSJSmFDvqAXf8")

SHEET_TAB = {
    "monthly": "Sheet1",
    "quarterly": "Sheet2",
}

LABEL_COLUMNS = ["Startup", "ID", "Category", "Indicator", "Unit"]

SCOPES = ["https://www.googleapis.com/auth/spreadsheets.readonly"]

MONTH_MAP = {
    "Jan": "01", "Feb": "02", "Mar": "03", "Apr": "04", "May": "05", "Jun": "06",
    "Jul": "07", "Aug": "08", "Sep": "09", "Oct": "10", "Nov": "11", "Dec": "12",
}

# IDs de métricas (desde 02/12/2026): estándar = "SXF_n"; propias de cada startup =
# código de 3 letras + número ("ARL_1"). El catálogo completo vive en la pestaña
# "Metrics" del Master; esta lista es el respaldo si esa pestaña no se puede leer.
CATALOG_TAB = "Metrics"

STANDARD_INDICATORS = {
    "SXF_1":  ("Funding",    "Last funding round",            "Text"),
    "SXF_2":  ("Funding",    "Last funding round size",       "USD"),
    "SXF_3":  ("Funding",    "Last funding round date",       "YYYY-MM-DD"),
    "SXF_5":  ("Funding",    "Post-money valuation",          "USD"),
    "SXF_9":  ("Funding",    "Total equity capital raised",   "USD"),
    "SXF_10": ("Funding",    "Total debt capital raised",     "USD"),
    "SXF_11": ("Funding",    "New financing round next 12mo", "Yes/No"),
    "SXF_15": ("Financials", "Total revenue",                 "USD"),
    "SXF_18": ("Financials", "ARR",                           "USD"),
    "SXF_19": ("Financials", "ARR projection EoY",            "USD"),
    "SXF_20": ("Financials", "Gross profit",                  "USD"),
    "SXF_21": ("Financials", "EBITDA",                        "USD"),
    "SXF_22": ("Financials", "Net profit",                    "USD"),
    "SXF_28": ("Financials", "Cash position",                 "USD"),
    "SXF_29": ("Financials", "Burn rate",                     "USD"),
    "SXF_30": ("Financials", "LTV",                           "USD"),
    "SXF_31": ("Financials", "CAC",                           "USD"),
    "SXF_80": ("Financials", "Passive assets",                "USD"),
    "SXF_32": ("Employment", "Total employees",               "#"),
    "SXF_34": ("Employment", "Female employees",              "#"),
    "SXF_36": ("Employment", "Total C-level",                 "#"),
    "SXF_56": ("Employment", "Total annual wages",            "USD"),
    "SXF_66": ("Impact",     "Lives impacted (cumulative)",   "#"),
    "SXF_70": ("ESG",        "Scope 1 GHG emissions",         "tCO2eq"),
    "SXF_79": ("Traction",   "Monthly active users (MAU)",    "#"),
    "SXF_81": ("Traction",   "Paying customers",              "#"),
    "SXF_82": ("Traction",   "New paying customers",          "#"),
}

KEY_METRICS = {
    "SXF_15": "Revenue",
    "SXF_18": "ARR",
    "SXF_28": "Cash",
    "SXF_29": "Burn Rate",
    "SXF_1":  "Funding Round",
    "SXF_32": "Employees",
}


def normalize_id(raw) -> Optional[str]:
    """Normaliza un ID de métrica a texto.
    "SXF_15" / "sxf_15" → "SXF_15"; 15 o "15" (ID antiguo estándar, < 80) → "SXF_15".
    Un número antiguo >= 80 era una métrica propia: se devuelve tal cual ("151")."""
    if raw is None:
        return None
    s = str(raw).strip()
    if not s:
        return None
    if re.fullmatch(r"\d+(\.0+)?", s):
        n = int(float(s))
        return f"SXF_{n}" if n < 80 else str(n)
    return s.upper()


# ---------------------------------------------------------------------------
# Cliente Google Sheets — inicializado una sola vez al arrancar el servidor
# ---------------------------------------------------------------------------

def _build_sheets_client():
    """Credenciales, en este orden:
    1. GOOGLE_CREDENTIALS_JSON: el JSON completo de una Service Account.
    2. credentials.json en disco (uso local con clave).
    3. Credenciales por defecto de Google (ADC): en Cloud Run, la Service
       Account con la que corre el servicio, sin clave descargada; en local,
       las de `gcloud auth application-default login`."""
    env_json = os.environ.get(GOOGLE_CREDENTIALS_JSON_ENV)
    if env_json:
        info = json.loads(env_json)
        creds = service_account.Credentials.from_service_account_info(info, scopes=SCOPES)
    elif CREDENTIALS_FILE.exists():
        creds = service_account.Credentials.from_service_account_file(
            str(CREDENTIALS_FILE), scopes=SCOPES
        )
    else:
        try:
            creds, _ = google.auth.default(scopes=SCOPES)
        except google.auth.exceptions.DefaultCredentialsError as e:
            raise RuntimeError(
                f"Sin credenciales: no hay {GOOGLE_CREDENTIALS_JSON_ENV}, ni credentials.json en "
                f"{CREDENTIALS_FILE}, ni credenciales por defecto de Google.\nSigue el README."
            ) from e
    return build("sheets", "v4", credentials=creds, cache_discovery=False).spreadsheets()

SHEETS_CLIENT = _build_sheets_client()

# ---------------------------------------------------------------------------
# OAuth 2.1 propio (solo para el modo HTTP/nube) — habilitado únicamente si
# MCP_AUTH_USERNAME y MCP_AUTH_PASSWORD están definidas. En modo local
# (Claude Desktop, stdio) esto no se usa y no hace falta configurarlo.
#
# Basado en el ejemplo de referencia oficial del SDK de MCP
# (examples/servers/simple-auth de modelcontextprotocol/python-sdk), adaptado
# a un solo servidor combinado (Authorization Server + Resource Server) y a
# las credenciales del Master en vez de un usuario demo.
# ---------------------------------------------------------------------------

AUTH_USERNAME = os.environ.get("MCP_AUTH_USERNAME")
AUTH_PASSWORD = os.environ.get("MCP_AUTH_PASSWORD")
PUBLIC_URL = os.environ.get("MCP_PUBLIC_URL", "").rstrip("/")
HTTP_MODE = os.environ.get("MCP_TRANSPORT", "stdio").lower() == "http"

# Logo que el cliente (claude.ai, Desktop) puede mostrar junto al conector.
ICONS = (
    [Icon(
        src="data:image/png;base64," + base64.b64encode(ICON_FILE.read_bytes()).decode(),
        mimeType="image/png",
        sizes=["256x256"],
    )]
    if ICON_FILE.exists() else None
)

if HTTP_MODE:
    from starlette.exceptions import HTTPException
    from starlette.requests import Request
    from starlette.responses import HTMLResponse, RedirectResponse, Response

    from mcp.server.auth.provider import (
        AccessToken,
        AuthorizationCode,
        AuthorizationParams,
        OAuthAuthorizationServerProvider,
        RefreshToken,
        construct_redirect_uri,
    )
    from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions
    from mcp.shared.auth import OAuthClientInformationFull, OAuthToken

    if not AUTH_USERNAME or not AUTH_PASSWORD:
        raise RuntimeError(
            "MCP_TRANSPORT=http requiere MCP_AUTH_USERNAME y MCP_AUTH_PASSWORD "
            "(las credenciales que vas a usar para aprobar el acceso desde claude.ai)."
        )
    if not PUBLIC_URL:
        # Bootstrap: en el primer deploy a Cloud Run todavía no sabes la URL
        # pública (Cloud Run recién te la asigna). Arranca igual con un
        # placeholder para que el deploy no falle, y una vez que tengas la
        # URL real, vuelve a desplegar con MCP_PUBLIC_URL puesta — el login
        # OAuth no funciona correctamente hasta ese segundo deploy.
        import sys as _sys
        print(
            "AVISO: MCP_PUBLIC_URL no está definida, arrancando con un placeholder. "
            "El login OAuth NO va a funcionar hasta que redespliegues con la URL pública real.",
            file=_sys.stderr,
        )
        PUBLIC_URL = "http://localhost:8080"

    MCP_SCOPE = "portfolio"
    ACCESS_TOKEN_TTL = 3600 * 24 * 7    # 7 días
    REFRESH_TOKEN_TTL = 3600 * 24 * 90  # 90 días

    class SessionStore:
        """Guarda registros de clientes, logins en curso y tokens.

        Con MCP_SESSION_STORE=firestore se guardan en Firestore y sobreviven a
        reinicios, escalado a cero y redeploys de Cloud Run. Sin esa variable
        quedan solo en memoria (uso local o pruebas). Las claves se guardan
        como hash SHA-256, así que Firestore nunca contiene un token usable.
        Cada instancia mantiene además una copia en memoria para no leer
        Firestore en cada consulta."""

        def __init__(self, backend: str):
            self.cache: dict[tuple[str, str], dict] = {}
            self.db = None
            if backend == "firestore":
                from google.cloud import firestore
                self.db = firestore.AsyncClient()
            elif backend not in ("", "memory"):
                raise RuntimeError(f"MCP_SESSION_STORE desconocido: {backend!r} (usa 'firestore' o 'memory')")

        @staticmethod
        def _doc_id(key: str) -> str:
            return hashlib.sha256(key.encode()).hexdigest()

        async def get(self, kind: str, key: str) -> dict | None:
            cached = self.cache.get((kind, key))
            if cached is not None or self.db is None:
                return cached
            snap = await self.db.collection(f"mcp_{kind}").document(self._doc_id(key)).get()
            if not snap.exists:
                return None
            data = snap.to_dict()
            self.cache[(kind, key)] = data
            return data

        async def set(self, kind: str, key: str, data: dict) -> None:
            self.cache[(kind, key)] = data
            if self.db is not None:
                await self.db.collection(f"mcp_{kind}").document(self._doc_id(key)).set(data)

        async def delete(self, kind: str, key: str) -> None:
            self.cache.pop((kind, key), None)
            if self.db is not None:
                await self.db.collection(f"mcp_{kind}").document(self._doc_id(key)).delete()

    session_store = SessionStore(os.environ.get("MCP_SESSION_STORE", "memory").lower())

    class _IgnoreStatelessRouterNoise(logging.Filter):
        """mcp 1.16 en modo stateless registra 'Error in message router'
        (ClosedResourceError) al cerrar cada consulta, aunque respondió bien.
        Se descarta solo ese caso para no llenar los logs de errores falsos."""

        def filter(self, record: logging.LogRecord) -> bool:
            exc = record.exc_info[1] if record.exc_info else None
            return not (record.getMessage() == "Error in message router" and type(exc).__name__ == "ClosedResourceError")

    logging.getLogger("mcp.server.streamable_http").addFilter(_IgnoreStatelessRouterNoise())

    class SimpleOAuthProvider(OAuthAuthorizationServerProvider[AuthorizationCode, RefreshToken, AccessToken]):
        """Servidor de autorización mínimo: login por formulario con
        usuario/contraseña fijos (MCP_AUTH_USERNAME/PASSWORD). Clientes,
        códigos y tokens viven en session_store; con Firestore la conexión de
        claude.ai sobrevive a reinicios y redeploys, y el refresh token la
        renueva sin volver a pedir login."""

        async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
            data = await session_store.get("clients", client_id)
            return OAuthClientInformationFull.model_validate(data) if data else None

        async def register_client(self, client_info: OAuthClientInformationFull) -> None:
            if not client_info.client_id:
                raise ValueError("No client_id provided")
            await session_store.set("clients", client_info.client_id, client_info.model_dump(mode="json"))

        async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
            state = params.state or secrets.token_hex(16)
            await session_store.set("states", state, {
                "redirect_uri": str(params.redirect_uri),
                "code_challenge": params.code_challenge,
                "redirect_uri_provided_explicitly": str(params.redirect_uri_provided_explicitly),
                "client_id": client.client_id,
                "resource": params.resource,
                "expires_at": time.time() + 600,
            })
            return f"{PUBLIC_URL}/login?state={state}&client_id={client.client_id}"

        async def get_login_page(self, state: str) -> HTMLResponse:
            if not state:
                raise HTTPException(400, "Missing state parameter")
            html = f"""
            <!DOCTYPE html>
            <html>
            <head>
                <title>SXF MCP — Salkantay Ventures</title>
                <style>
                    body {{ font-family: -apple-system, Arial, sans-serif; max-width: 420px; margin: 60px auto; padding: 0 20px; }}
                    .form-group {{ margin-bottom: 14px; }}
                    label {{ font-size: 13px; font-weight: 600; }}
                    input {{ width: 100%; padding: 9px; margin-top: 4px; box-sizing: border-box; border: 1px solid #ccc; border-radius: 6px; }}
                    button {{ background-color: #0092B7; color: white; padding: 10px 16px; border: none; border-radius: 6px; cursor: pointer; font-weight: 600; width: 100%; }}
                </style>
            </head>
            <body>
                <h2>SXF MCP</h2>
                <p>Ingresa tus credenciales para autorizar el acceso desde claude.ai.</p>
                <form action="{PUBLIC_URL}/login/callback" method="post">
                    <input type="hidden" name="state" value="{state}">
                    <div class="form-group">
                        <label>Usuario</label>
                        <input type="text" name="username" required>
                    </div>
                    <div class="form-group">
                        <label>Contraseña</label>
                        <input type="password" name="password" required>
                    </div>
                    <button type="submit">Autorizar acceso</button>
                </form>
            </body>
            </html>
            """
            return HTMLResponse(content=html)

        async def handle_login_callback(self, request: Request) -> Response:
            form = await request.form()
            username = form.get("username")
            password = form.get("password")
            state = form.get("state")
            if not isinstance(username, str) or not isinstance(password, str) or not isinstance(state, str):
                raise HTTPException(400, "Missing or invalid username, password, or state parameter")

            state_data = await session_store.get("states", state)
            if not state_data or state_data.get("expires_at", 0) < time.time():
                raise HTTPException(400, "Invalid state parameter")

            if not secrets.compare_digest(username, AUTH_USERNAME) or not secrets.compare_digest(password, AUTH_PASSWORD):
                raise HTTPException(401, "Credenciales inválidas")

            redirect_uri = state_data["redirect_uri"]
            code_challenge = state_data["code_challenge"]
            redirect_uri_provided_explicitly = state_data["redirect_uri_provided_explicitly"] == "True"
            client_id = state_data["client_id"]
            resource = state_data.get("resource")
            assert redirect_uri is not None and code_challenge is not None and client_id is not None

            new_code = f"mcp_{secrets.token_hex(16)}"
            auth_code = AuthorizationCode(
                code=new_code,
                client_id=client_id,
                redirect_uri=AnyHttpUrl(redirect_uri),
                redirect_uri_provided_explicitly=redirect_uri_provided_explicitly,
                expires_at=time.time() + 300,
                scopes=[MCP_SCOPE],
                code_challenge=code_challenge,
                resource=resource,
            )
            await session_store.set("codes", new_code, auth_code.model_dump(mode="json"))
            await session_store.delete("states", state)
            return RedirectResponse(url=construct_redirect_uri(redirect_uri, code=new_code, state=state), status_code=302)

        async def load_authorization_code(
            self, client: OAuthClientInformationFull, authorization_code: str
        ) -> AuthorizationCode | None:
            data = await session_store.get("codes", authorization_code)
            return AuthorizationCode.model_validate(data) if data else None

        async def _issue_tokens(self, client_id: str, scopes: list[str], resource: str | None) -> OAuthToken:
            now = int(time.time())
            access = f"mcp_{secrets.token_hex(32)}"
            refresh = f"mcp_r_{secrets.token_hex(32)}"
            await session_store.set("access_tokens", access, AccessToken(
                token=access, client_id=client_id, scopes=scopes,
                expires_at=now + ACCESS_TOKEN_TTL, resource=resource,
            ).model_dump(mode="json"))
            await session_store.set("refresh_tokens", refresh, {
                **RefreshToken(
                    token=refresh, client_id=client_id, scopes=scopes,
                    expires_at=now + REFRESH_TOKEN_TTL,
                ).model_dump(mode="json"),
                "resource": resource,
            })
            return OAuthToken(
                access_token=access, token_type="Bearer", expires_in=ACCESS_TOKEN_TTL,
                refresh_token=refresh, scope=" ".join(scopes),
            )

        async def exchange_authorization_code(
            self, client: OAuthClientInformationFull, authorization_code: AuthorizationCode
        ) -> OAuthToken:
            if not await session_store.get("codes", authorization_code.code):
                raise ValueError("Invalid authorization code")
            if not client.client_id:
                raise ValueError("No client_id provided")
            await session_store.delete("codes", authorization_code.code)
            return await self._issue_tokens(client.client_id, authorization_code.scopes, authorization_code.resource)

        async def load_access_token(self, token: str) -> AccessToken | None:
            data = await session_store.get("access_tokens", token)
            if not data:
                return None
            access_token = AccessToken.model_validate(data)
            if access_token.expires_at and access_token.expires_at < time.time():
                await session_store.delete("access_tokens", token)
                return None
            return access_token

        async def load_refresh_token(self, client: OAuthClientInformationFull, refresh_token: str) -> RefreshToken | None:
            data = await session_store.get("refresh_tokens", refresh_token)
            return RefreshToken.model_validate(data) if data else None

        async def exchange_refresh_token(
            self, client: OAuthClientInformationFull, refresh_token: RefreshToken, scopes: list[str],
        ) -> OAuthToken:
            # Rotación: el refresh token usado deja de servir y se entrega uno nuevo.
            data = await session_store.get("refresh_tokens", refresh_token.token) or {}
            await session_store.delete("refresh_tokens", refresh_token.token)
            if not client.client_id:
                raise ValueError("No client_id provided")
            return await self._issue_tokens(client.client_id, scopes, data.get("resource"))

        async def revoke_token(self, token, token_type_hint: str | None = None) -> None:
            tok = token.token if hasattr(token, "token") else token
            await session_store.delete("access_tokens", tok)
            await session_store.delete("refresh_tokens", tok)

    oauth_provider = SimpleOAuthProvider()
    mcp = FastMCP(
        "sxf_mcp",
        icons=ICONS,
        auth_server_provider=oauth_provider,
        auth=AuthSettings(
            issuer_url=AnyHttpUrl(PUBLIC_URL),
            client_registration_options=ClientRegistrationOptions(
                enabled=True, valid_scopes=[MCP_SCOPE], default_scopes=[MCP_SCOPE],
            ),
            required_scopes=[MCP_SCOPE],
            resource_server_url=None,
        ),
        host="0.0.0.0",
        port=int(os.environ.get("PORT", 8080)),
        # Sin sesiones MCP en memoria: cada consulta es independiente, así un
        # reinicio del contenedor no deja a claude.ai con una sesión inválida.
        stateless_http=True,
    )

    @mcp.custom_route("/login", methods=["GET"])
    async def login_page_handler(request):
        state = request.query_params.get("state")
        if not state:
            raise HTTPException(400, "Missing state parameter")
        return await oauth_provider.get_login_page(state)

    @mcp.custom_route("/login/callback", methods=["POST"])
    async def login_callback_handler(request):
        return await oauth_provider.handle_login_callback(request)

    @mcp.custom_route("/favicon.ico", methods=["GET"])
    async def favicon_handler(request):
        if not FAVICON_FILE.exists():
            raise HTTPException(404)
        return Response(FAVICON_FILE.read_bytes(), media_type="image/x-icon")

    @mcp.custom_route("/icon.png", methods=["GET"])
    async def icon_handler(request):
        if not ICON_FILE.exists():
            raise HTTPException(404)
        return Response(ICON_FILE.read_bytes(), media_type="image/png")

else:
    mcp = FastMCP("sxf_mcp", icons=ICONS)

# ---------------------------------------------------------------------------
# Helpers de parsing
# ---------------------------------------------------------------------------

def parse_month_header(label: str) -> Optional[str]:
    """'Jan - 22' -> '2022-01'"""
    m = re.match(r'^([A-Za-z]{3})\s*-\s*(\d{2})$', label.strip())
    if not m:
        return None
    month = MONTH_MAP.get(m.group(1).title())
    return f"20{m.group(2)}-{month}" if month else None


def parse_quarter_header(label: str) -> Optional[str]:
    """'1Q-22' -> '2022-Q1'"""
    m = re.match(r'^([1-4])Q\s*-\s*(\d{2})$', label.strip())
    return f"20{m.group(2)}-Q{m.group(1)}" if m else None


def fetch_master(granularity: Literal["monthly", "quarterly"] = "quarterly") -> list[dict]:
    """Lee y parsea el Master Report completo (todas las startups) en una sola llamada.

    La fila de encabezado se ubica dinámicamente buscando
    Startup/ID/Category/Indicator/Unit, en vez de asumir un número de fila
    fijo — el Master puede tener filas de instrucciones o espaciadoras arriba.
    """
    tab = SHEET_TAB[granularity]
    result = SHEETS_CLIENT.values().get(
        spreadsheetId=MASTER_SPREADSHEET_ID,
        range=tab,
        valueRenderOption="UNFORMATTED_VALUE",
    ).execute()
    raw = result.get("values", [])

    header_idx = next(
        (i for i, row in enumerate(raw)
         if [str(c).strip() for c in row[:5]] == LABEL_COLUMNS),
        None,
    )
    if header_idx is None:
        raise RuntimeError(
            f"No se encontró la fila de encabezado (Startup/ID/Category/Indicator/Unit) en '{tab}'."
        )

    header = raw[header_idx]
    parse_header = parse_quarter_header if granularity == "quarterly" else parse_month_header
    col_periods: dict[int, str] = {}
    for i in range(5, len(header)):
        label = str(header[i]).strip()
        period = parse_header(label) if label else None
        if period:
            col_periods[i] = period

    records = []
    for row in raw[header_idx + 1:]:
        if not row or not str(row[0]).strip():
            continue
        startup = str(row[0]).strip()
        id_raw = row[1] if len(row) > 1 else None
        indicator_id = normalize_id(id_raw)
        category = str(row[2]).strip() if len(row) > 2 else ""
        indicator_name = str(row[3]).strip() if len(row) > 3 else ""
        unit = str(row[4]).strip() if len(row) > 4 else ""

        for col_idx, period in col_periods.items():
            if col_idx >= len(row):
                continue
            raw_val = row[col_idx]
            if raw_val in (None, ""):
                continue
            try:
                num = float(raw_val)
                value = str(int(num)) if num == int(num) else str(round(num, 4))
                value_num = num
            except (ValueError, TypeError):
                value = str(raw_val).strip()
                value_num = None

            records.append({
                "startup": startup,
                "indicator_id": indicator_id,
                "indicator_name": indicator_name,
                "category": category,
                "unit": unit,
                "period": period,
                "value": value,
                "value_num": value_num,
            })
    return records


def latest_value(records: list[dict], indicator_id: str, period: Optional[str] = None) -> Optional[dict]:
    matches = [r for r in records if r["indicator_id"] == indicator_id]
    if not matches:
        return None
    if period:
        exact = [r for r in matches if r["period"] == period]
        return exact[0] if exact else None
    return max(matches, key=lambda r: r["period"])


def resolve_startup(name: str, known: list[str]) -> Optional[str]:
    lname = name.strip().lower()
    for s in known:
        if s.lower() == lname:
            return s
    return None


# ---------------------------------------------------------------------------
# Tool 1: Listar startups
# ---------------------------------------------------------------------------

@mcp.tool(name="portfolio_list_startups")
def portfolio_list_startups() -> str:
    """Lista todas las startups del portafolio de Salkantay Ventures, leídas del Master Report.

    Returns:
        str: JSON con lista de nombres de startups.
    """
    records = fetch_master("quarterly")
    return json.dumps(sorted({r["startup"] for r in records}), ensure_ascii=False)


# ---------------------------------------------------------------------------
# Tool 2: Métricas de una startup
# ---------------------------------------------------------------------------

class GetMetricsInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    startup:      str                              = Field(..., description="Nombre de la startup (ej. 'Welli', 'Galgo')")
    category:     Optional[str]                     = Field(default=None, description="'Funding', 'Financials', 'Employment', 'Impact', 'ESG', 'Traction', 'Business-Specific'")
    indicator_id: Optional[Union[str, int]]         = Field(default=None, description="ID del indicador. Ej: SXF_15=Revenue, SXF_18=ARR, SXF_28=Cash, SXF_29=Burn, SXF_32=Employees; propios: ARL_1, GLG_11. Un número antiguo (15) se traduce a SXF_15")
    period_from:  Optional[str]                     = Field(default=None, description="Período inicial (ej. '2024-01' mensual, '2024-Q3' trimestral)")
    period_to:    Optional[str]                     = Field(default=None, description="Período final (mismo formato)")
    latest_only:  bool                               = Field(default=False, description="Si True, solo devuelve el valor más reciente de cada indicador")
    granularity:  Literal["monthly", "quarterly"]    = Field(default="quarterly", description="Sheet1 (mensual) o Sheet2 (trimestral) del Master")


@mcp.tool(name="portfolio_get_startup_metrics")
def portfolio_get_startup_metrics(params: GetMetricsInput) -> str:
    """Obtiene métricas de una startup leyendo el Master Report en tiempo real.

    Returns:
        str: JSON con lista de {indicator_id, indicator, category, unit, period, value}.
    """
    records = fetch_master(params.granularity)
    known = sorted({r["startup"] for r in records})
    startup = resolve_startup(params.startup, known)
    if startup is None:
        close = [s for s in known if params.startup.lower() in s.lower()]
        return json.dumps({"error": f"'{params.startup}' no encontrada.", "sugerencias": close})

    records = [r for r in records if r["startup"] == startup]

    if params.indicator_id is not None:
        wanted = normalize_id(params.indicator_id)
        records = [r for r in records if r["indicator_id"] == wanted]
    elif params.category:
        records = [r for r in records if r["category"].lower() == params.category.lower()]

    if params.period_from:
        records = [r for r in records if r["period"] >= params.period_from]
    if params.period_to:
        records = [r for r in records if r["period"] <= params.period_to]

    if params.latest_only:
        seen: dict[str, dict] = {}
        for r in records:
            k = r["indicator_name"]
            if k not in seen or r["period"] > seen[k]["period"]:
                seen[k] = r
        records = list(seen.values())

    return json.dumps(
        [{"indicator_id": r["indicator_id"], "indicator": r["indicator_name"],
          "category": r["category"], "unit": r["unit"],
          "period": r["period"], "value": r["value"]}
         for r in records],
        ensure_ascii=False, indent=2
    )


# ---------------------------------------------------------------------------
# Tool 3: Comparar startups
# ---------------------------------------------------------------------------

class CompareInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    indicator_id:   Optional[Union[str, int]]        = Field(default=None, description="ID del indicador. Ej: SXF_15=Revenue, SXF_18=ARR, SXF_28=Cash, SXF_29=Burn, SXF_32=Employees; propios: ARL_1, GLG_11. Un número antiguo (15) se traduce a SXF_15")
    indicator_name: Optional[str]                    = Field(default=None, description="Nombre parcial (ej. 'ARR', 'burn rate', 'employees')")
    period:         Optional[str]                    = Field(default=None, description="Período a comparar. Si None, usa el más reciente de cada startup.")
    startups:       Optional[list[str]]              = Field(default=None, description="Lista de startups. Si None, compara todas.")
    granularity:    Literal["monthly", "quarterly"]  = Field(default="quarterly", description="Sheet1 (mensual) o Sheet2 (trimestral) del Master")


@mcp.tool(name="portfolio_compare_startups")
def portfolio_compare_startups(params: CompareInput) -> str:
    """Compara un indicador entre múltiples startups. Devuelve ranking de mayor a menor.

    Lee el Master Report en una sola llamada (todas las startups a la vez).

    Returns:
        str: JSON con {indicator, ranking: [{rank, startup, period, value, unit}]}.
    """
    if params.indicator_id is None and params.indicator_name is None:
        return json.dumps({"error": "Debes proveer indicator_id o indicator_name."})

    records = fetch_master(params.granularity)
    known = sorted({r["startup"] for r in records})
    target = set(params.startups) if params.startups else set(known)

    by_startup: dict[str, list[dict]] = {}
    for r in records:
        if r["startup"] in target or r["startup"].lower() in {t.lower() for t in target}:
            by_startup.setdefault(r["startup"], []).append(r)

    ranking = []
    for name, recs in by_startup.items():
        if params.indicator_id is not None:
            matches = [r for r in recs if r["indicator_id"] == normalize_id(params.indicator_id)]
        else:
            matches = [r for r in recs if params.indicator_name.lower() in r["indicator_name"].lower()]
        if not matches:
            continue

        best = (
            next((r for r in matches if r["period"] == params.period), None)
            if params.period
            else max(matches, key=lambda r: r["period"])
        )
        if best:
            ranking.append({
                "startup":   name,
                "period":    best["period"],
                "value":     best["value"],
                "value_num": best["value_num"],
                "unit":      best["unit"],
                "indicator": best["indicator_name"],
            })

    ranking.sort(key=lambda r: r.get("value_num") or 0, reverse=True)
    for i, r in enumerate(ranking):
        r["rank"] = i + 1
        r.pop("value_num", None)

    label = next((r.get("indicator") for r in ranking if "indicator" in r), None) or \
            (f"ID:{params.indicator_id}" if params.indicator_id else params.indicator_name)

    return json.dumps({
        "indicator":   label,
        "period_note": params.period or "último período disponible por startup",
        "ranking":     ranking,
    }, ensure_ascii=False, indent=2)


# ---------------------------------------------------------------------------
# Tool 4: Resumen del portafolio
# ---------------------------------------------------------------------------

class SummaryInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    startups:     Optional[list[str]]                = Field(default=None, description="Startups a incluir. Si None, incluye todas.")
    period:       Optional[str]                      = Field(default=None, description="Período (ej. '2025-Q1'). Si None, usa el más reciente.")
    granularity:  Literal["monthly", "quarterly"]     = Field(default="quarterly", description="Sheet1 (mensual) o Sheet2 (trimestral) del Master")


@mcp.tool(name="portfolio_get_summary")
def portfolio_get_summary(params: SummaryInput) -> str:
    """Resumen del portafolio con métricas clave: Revenue, ARR, Cash, Burn Rate, Funding, Empleados.

    Lee el Master Report en una sola llamada — siempre datos actualizados desde el último
    'Consolidar Dashboards' automático.

    Returns:
        str: JSON con {startup: {metric: {value, unit, period}}}.
    """
    records = fetch_master(params.granularity)
    known = sorted({r["startup"] for r in records})
    target = sorted(params.startups) if params.startups else known

    by_startup: dict[str, list[dict]] = {}
    for r in records:
        by_startup.setdefault(r["startup"], []).append(r)

    summary = {}
    for name in target:
        resolved = resolve_startup(name, known)
        if resolved is None:
            summary[name] = {"error": f"'{name}' no encontrada en el Master."}
            continue
        recs = by_startup.get(resolved, [])
        data = {}
        for ind_id, label in KEY_METRICS.items():
            best = latest_value(recs, ind_id, params.period)
            if best:
                data[label] = {"value": best["value"], "unit": best["unit"], "period": best["period"]}
        summary[resolved] = data

    return json.dumps(summary, ensure_ascii=False, indent=2)


# ---------------------------------------------------------------------------
# Tool 5: Buscar indicadores
# ---------------------------------------------------------------------------

def fetch_catalog() -> list[dict]:
    """Lee la pestaña Metrics del Master (catálogo completo, estándar y propias).
    Columnas: ID | Alcance | Startup | Métrica | Categoría | Unidad | Agregación | Estado | ID anterior | Nota."""
    result = SHEETS_CLIENT.values().get(
        spreadsheetId=MASTER_SPREADSHEET_ID,
        range=f"{CATALOG_TAB}!A2:J",
        valueRenderOption="UNFORMATTED_VALUE",
    ).execute()
    out = []
    for r in result.get("values", []):
        r = list(r) + [""] * (10 - len(r))
        if not str(r[0]).strip():
            continue
        out.append({
            "id": str(r[0]).strip(), "scope": str(r[1]).strip(), "startup": str(r[2]).strip(),
            "name": str(r[3]).strip(), "category": str(r[4]).strip(), "unit": str(r[5]).strip(),
            "aggregation": str(r[6]).strip(), "status": str(r[7]).strip(),
            "legacy_id": str(r[8]).strip(),
        })
    return out


@mcp.tool(name="portfolio_search_indicators")
def portfolio_search_indicators(
    query:    Optional[str] = None,
    category: Optional[str] = None,
    startup:  Optional[str] = None,
    include_inactive: bool = False,
) -> str:
    """Lista los indicadores del catálogo del Master (pestaña Metrics) con sus IDs.

    Útil para descubrir qué métricas existen antes de consultar datos. Incluye las
    estándar (SXF_n) y las propias de cada startup (código_n, ej. ARL_1).

    Args:
        query:    Texto a buscar en el nombre (ej. 'revenue', 'employees', 'ARR')
        category: Filtrar por categoría ('Funding', 'Financials', 'Employment', 'Impact', 'ESG', 'Traction', 'Business-Specific')
        startup:  Filtrar por startup (devuelve las estándar más las propias de esa startup)
        include_inactive: Si True, incluye descontinuadas y traspasadas

    Returns:
        str: JSON con [{id, category, name, unit, startup, status, legacy_id}].
    """
    try:
        catalog = fetch_catalog()
    except Exception:
        catalog = [
            {"id": i, "scope": "SXF", "startup": "Todas", "name": n, "category": c, "unit": u,
             "aggregation": "", "status": "Activa", "legacy_id": i.split("_")[1]}
            for i, (c, n, u) in STANDARD_INDICATORS.items()
        ]
    results = [
        {"id": m["id"], "category": m["category"], "name": m["name"], "unit": m["unit"],
         "startup": m["startup"], "status": m["status"], "legacy_id": m["legacy_id"]}
        for m in catalog
        if (include_inactive or m["status"] == "Activa")
        and (not query    or query.lower()    in m["name"].lower())
        and (not category or category.lower() == m["category"].lower())
        and (not startup  or m["scope"] == "SXF" or startup.lower() == m["startup"].lower())
    ]
    return json.dumps(results, ensure_ascii=False, indent=2)


# ---------------------------------------------------------------------------
# FONDO SXF: lectura y parsing de Base_Fondo_SXF_vf (herramientas fund_*)
#
# Convenciones de los valores devueltos:
#   * Montos en USD como número.
#   * Porcentajes y tasas (IRR, % fully diluted, tasa anual, descuento) en
#     decimales: 0.1 = 10%.
#   * Múltiplos (MOIC, TVPI, DPI, step ups) como número: 1.36 = 1.36x.
#   * Periodos como 'AAAA-QN' (ej. '2026-Q3'); fechas como 'AAAA-MM-DD'.
#   * Los campos vacíos en el Sheet se omiten.
# ---------------------------------------------------------------------------

DATE_FMT_NOTE = (
    "Montos en USD; porcentajes, IRR y tasas en decimales (0.1 = 10%); "
    "múltiplos como número (1.36 = 1.36x). Campos vacíos se omiten."
)


def read_tab(tab: str) -> list[list]:
    """Lee una pestaña completa con valores sin formato y fechas como texto."""
    result = SHEETS_CLIENT.values().get(
        spreadsheetId=FUND_SPREADSHEET_ID,
        range=f"'{tab}'",
        valueRenderOption="UNFORMATTED_VALUE",
        dateTimeRenderOption="FORMATTED_STRING",
    ).execute()
    return result.get("values", [])


def norm(text) -> str:
    """Minúsculas, sin tildes ni espacios sobrantes, para comparar encabezados y nombres."""
    s = unicodedata.normalize("NFKD", str(text)).encode("ascii", "ignore").decode()
    return re.sub(r"\s+", " ", s).strip().lower()


def cell(row: list, j: int):
    return row[j] if j < len(row) else None


def is_blank(v) -> bool:
    return v is None or (isinstance(v, str) and not v.strip())


def to_num(v) -> Optional[float]:
    """Convierte a número. Acepta números y también textos como '$1,000.00',
    '4.9%', '1.36x' o '(174,614)', por si alguna celda está guardada como texto."""
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v).strip()
    if not s or s in ("-", "—", "–"):
        return None
    neg = s.startswith("(") and s.endswith(")")
    s = s.strip("()").replace("$", "").replace(",", "").replace("US", "").strip()
    pct = s.endswith("%")
    s = s.rstrip("%x").strip()
    try:
        n = float(s)
    except ValueError:
        return None
    if pct:
        n /= 100
    return -n if neg else n


def tidy(n: Optional[float]):
    """Redondea para que el JSON no arrastre ruido de punto flotante."""
    if n is None:
        return None
    r = round(n, 6)
    return int(r) if r == int(r) and abs(r) < 1e15 else r


def to_text(v) -> Optional[str]:
    if is_blank(v):
        return None
    if isinstance(v, float) and v == int(v):
        return str(int(v))
    return str(v).strip()


def to_iso_date(v) -> Optional[str]:
    """'2020-01-05', '1/5/2020' (M/D/AAAA) o '01-Jul-26' -> '2020-01-05'."""
    s = to_text(v)
    if not s:
        return None
    for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%d-%b-%y", "%d-%b-%Y", "%Y/%m/%d"):
        try:
            return datetime.strptime(s, fmt).date().isoformat()
        except ValueError:
            continue
    return s


def quarter_of(iso: Optional[str]) -> Optional[str]:
    try:
        d = date.fromisoformat(iso)
    except (TypeError, ValueError):
        return None
    return f"{d.year}-Q{(d.month - 1) // 3 + 1}"


def find_row(raw: list[list], first_cell: str, start: int = 0) -> Optional[int]:
    target = norm(first_cell)
    for i in range(start, len(raw)):
        if raw[i] and norm(raw[i][0]) == target:
            return i
    return None


def read_table(
    tab: str,
    first_header: str,
    numeric: set[str] = frozenset(),
    dates: set[str] = frozenset(),
    rename: Optional[dict[str, str]] = None,
    stop_at_blank: bool = False,
    raw: Optional[list[list]] = None,
) -> list[dict]:
    """Lee una tabla cuya fila de encabezado empieza con `first_header`.
    La fila se ubica buscando ese texto, no por número de fila."""
    raw = raw if raw is not None else read_tab(tab)
    idx = find_row(raw, first_header)
    if idx is None:
        raise RuntimeError(f"No se encontró el encabezado '{first_header}' en la pestaña '{tab}'.")
    rename = rename or {}
    header = []
    for h in raw[idx]:
        name = str(h).strip()
        header.append(rename.get(name, name))

    rows = []
    for row in raw[idx + 1:]:
        if all(is_blank(c) for c in row):
            if stop_at_blank:
                break
            continue
        rec = {}
        for j, h in enumerate(header):
            if not h:
                continue
            v = cell(row, j)
            if h in numeric:
                val = tidy(to_num(v))
            elif h in dates:
                val = to_iso_date(v)
            else:
                val = to_text(v)
            if val is not None:
                rec[h] = val
        if rec:
            rows.append(rec)
    return rows


def dumps(obj) -> str:
    return json.dumps(obj, ensure_ascii=False, indent=2)


# --- Empresas y alias -------------------------------------------------------

def load_companies() -> list[dict]:
    return read_table(
        "empresas", "empresa",
        numeric={"pct_fully_diluted"}, dates={"fecha_1a_inversion"},
    )


def resolve_company(name: str, companies: list[dict]) -> tuple[Optional[str], list[str]]:
    """Devuelve (nombre oficial, sugerencias). Acepta el nombre o el alias
    de la pestaña empresas (ej. 'Lengio' -> 'Slang', 'Betterfly' -> 'Minu')."""
    target = norm(name)
    for c in companies:
        aliases = [c.get("empresa", "")] + re.split(r"[,/;]", c.get("alias", "") or "")
        if any(norm(a) == target for a in aliases if a):
            return c["empresa"], []
    suggestions = [
        c["empresa"] for c in companies
        if target in norm(c.get("empresa", "")) or target in norm(c.get("alias", "") or "")
    ]
    return None, suggestions


def company_filter(name: Optional[str]):
    """Devuelve (empresa_oficial, error_json). Si name es None, (None, None)."""
    if not name:
        return None, None
    official, sugg = resolve_company(name, load_companies())
    if official is None:
        return None, dumps({"error": f"Empresa '{name}' no encontrada en la pestaña empresas.", "sugerencias": sugg})
    return official, None


def same_company(value: Optional[str], official: str) -> bool:
    return norm(value or "") == norm(official)


def in_range(period: Optional[str], p_from: Optional[str], p_to: Optional[str]) -> bool:
    if not period:
        return not (p_from or p_to)
    if p_from and period < p_from:
        return False
    if p_to and period > p_to:
        return False
    return True


def sum_field(rows: list[dict], field: str):
    vals = [r[field] for r in rows if isinstance(r.get(field), (int, float))]
    return tidy(sum(vals)) if vals else None




# ---------------------------------------------------------------------------
# Tool 1: Resumen del fondo por periodo (pestaña resumen)
# ---------------------------------------------------------------------------

class FundSummaryInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    period_from: Optional[str] = Field(default=None, description="Periodo inicial 'AAAA-QN'")
    period_to: Optional[str] = Field(default=None, description="Periodo final 'AAAA-QN'")
    latest_only: bool = Field(default=False, description="Si True, solo el último periodo con portafolio valorizado")
    include_definitions: bool = Field(default=False, description="Si True, incluye la definición y la fuente de cada columna")


@mcp.tool(name="fund_get_summary")
def fund_get_summary(params: FundSummaryInput) -> str:
    """Resumen trimestral del fondo SXF (pestaña resumen de Base_Fondo_SXF_vf): portafolio
    contable, ajustado 1 y ajustado 2; MOIC, TVPI, DPI, Net IRR y Gross IRR (cada uno en
    versión contable, ajustado 1 y ajustado 2); fin del periodo, invertido en startups,
    NAV, caja SVB, otros activos netos, paid-in y distribuciones.

    Ajustado 1 = posiciones valorizadas con rondas internas y valuation caps.
    Ajustado 2 = posiciones valorizadas con los múltiplos internos de SXF.
    Usa include_definitions=True para ver cómo se calcula cada columna.

    Returns:
        str: JSON con {periodos: [...], definiciones?: [...], nota}.
    """
    raw = read_tab("resumen")
    rows = read_table(
        "resumen", "Periodo", raw=raw, stop_at_blank=True,
        numeric={
            "Portafolio contable", "Portafolio ajustado 1", "Portafolio ajustado 2",
            "MOIC", "MOIC ajustado 1", "MOIC ajustado 2",
            "TVPI", "TVPI ajustado 1", "TVPI ajustado 2", "DPI",
            "Net IRR", "Net IRR ajustado 1", "Net IRR ajustado 2",
            "Gross IRR", "Gross IRR ajustado 1", "Gross IRR ajustado 2",
            "Invertido en startups", "NAV", "Caja SVB", "Otros activos netos",
            "Paid-in", "Distribuciones",
        },
        dates={"Fin del periodo"},
        rename={"Calculos": "", "Cálculos": ""},
    )
    # La pestaña repite 'Portafolio contable' como insumo; read_table se queda con el último valor, que es el mismo.
    rows = [r for r in rows if in_range(r.get("Periodo"), params.period_from, params.period_to)]
    if params.latest_only:
        valued = [r for r in rows if r.get("Portafolio contable") is not None or r.get("NAV") is not None]
        rows = valued[-1:] if valued else rows[-1:]

    out = {"periodos": rows, "nota": DATE_FMT_NOTE}

    if params.include_definitions:
        idx = find_row(raw, "Columna")
        defs = []
        if idx is not None:
            for row in raw[idx + 1:]:
                if all(is_blank(c) for c in row):
                    break
                d = {"columna": to_text(cell(row, 0)), "calculo": to_text(cell(row, 1)), "fuente": to_text(cell(row, 8))}
                defs.append({k: v for k, v in d.items() if v})
        out["definiciones"] = defs
    return dumps(out)


# ---------------------------------------------------------------------------
# Tool 2: Empresas del portafolio del fondo (pestaña empresas)
# ---------------------------------------------------------------------------

class CompaniesInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    estado: Optional[str] = Field(default=None, description="Filtrar por estado (ej. 'Activa', 'Baja')")
    industria: Optional[str] = Field(default=None, description="Filtrar por industria (ej. 'Fintech', 'SaaS')")


@mcp.tool(name="fund_list_companies")
def fund_list_companies(params: CompaniesInput) -> str:
    """Lista las empresas en las que invirtió el fondo SXF (pestaña empresas): nombre, alias
    (nombre anterior o de marca), industria, fecha de primera inversión, % fully diluted
    actual del fondo (decimal) y estado.

    Returns:
        str: JSON con {total, empresas: [...]}.
    """
    rows = load_companies()
    if params.estado:
        rows = [r for r in rows if norm(r.get("estado", "")) == norm(params.estado)]
    if params.industria:
        rows = [r for r in rows if norm(params.industria) in norm(r.get("industria", ""))]
    return dumps({"total": len(rows), "empresas": rows, "nota": DATE_FMT_NOTE})


# ---------------------------------------------------------------------------
# Tool 3: Inversiones (pestaña inversiones)
# ---------------------------------------------------------------------------

class InvestmentsInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    empresa: Optional[str] = Field(default=None, description="Empresa o alias. Si None, todas")
    instrumento: Optional[str] = Field(default=None, description="Texto a buscar en el instrumento (ej. 'SAFE', 'Note', 'Equity')")
    date_from: Optional[str] = Field(default=None, description="Fecha inicial 'AAAA-MM-DD'")
    date_to: Optional[str] = Field(default=None, description="Fecha final 'AAAA-MM-DD'")


@mcp.tool(name="fund_get_investments")
def fund_get_investments(params: InvestmentsInput) -> str:
    """Tickets invertidos por el fondo SXF (pestaña inversiones): empresa, instrumento, monto,
    fecha, ronda, tasa anual y vencimiento (notas), tamaño de ronda, valuation cap, descuento,
    pre money, post money, step up contable, step up ajustado 1 y % fully diluted post.

    Returns:
        str: JSON con {total_monto_usd, n_inversiones, inversiones: [...]}.
    """
    official, err = company_filter(params.empresa)
    if err:
        return err
    rows = read_table(
        "inversiones", "id",
        numeric={"id", "monto_usd", "tasa_anual", "tamano_ronda_usd", "valuation_cap_usd", "descuento",
                 "pre_money_usd", "post_money_usd", "step_up_contable", "step_up_adj1", "pct_fully_diluted_post"},
        dates={"fecha", "vencimiento"},
    )
    if official:
        rows = [r for r in rows if same_company(r.get("empresa"), official)]
    if params.instrumento:
        rows = [r for r in rows if norm(params.instrumento) in norm(r.get("instrumento", ""))]
    if params.date_from:
        rows = [r for r in rows if r.get("fecha", "") >= params.date_from]
    if params.date_to:
        rows = [r for r in rows if r.get("fecha", "9999") <= params.date_to]
    return dumps({
        "total_monto_usd": sum_field(rows, "monto_usd"),
        "n_inversiones": len(rows),
        "inversiones": rows,
        "nota": DATE_FMT_NOTE,
    })


# ---------------------------------------------------------------------------
# Tools 4 y 5: Valuaciones y posiciones por periodo
# ---------------------------------------------------------------------------

class PeriodCompanyInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    empresa: Optional[str] = Field(default=None, description="Empresa o alias")
    periodo: Optional[str] = Field(default=None, description="Periodo exacto 'AAAA-QN'")
    period_from: Optional[str] = Field(default=None, description="Periodo inicial 'AAAA-QN'")
    period_to: Optional[str] = Field(default=None, description="Periodo final 'AAAA-QN'")


def filter_by_period_company(rows: list[dict], params: PeriodCompanyInput, official: Optional[str]) -> tuple[list[dict], str]:
    """Regla: con periodo o rango, filtra por eso. Sin periodo y con empresa, devuelve
    toda la historia de la empresa. Sin periodo ni empresa, devuelve el último periodo."""
    if official:
        rows = [r for r in rows if same_company(r.get("empresa"), official)]
    if params.periodo:
        rows = [r for r in rows if r.get("periodo") == params.periodo]
        scope = f"periodo {params.periodo}"
    elif params.period_from or params.period_to:
        rows = [r for r in rows if in_range(r.get("periodo"), params.period_from, params.period_to)]
        scope = f"rango {params.period_from or 'inicio'} a {params.period_to or 'último'}"
    elif official:
        scope = "toda la historia de la empresa"
    else:
        latest = max((r.get("periodo", "") for r in rows), default=None)
        rows = [r for r in rows if r.get("periodo") == latest]
        scope = f"último periodo disponible ({latest})"
    rows.sort(key=lambda r: (r.get("periodo", ""), r.get("empresa", "")))
    return rows, scope


def totals_by_period(rows: list[dict], fields: list[str]) -> dict:
    out: dict[str, dict] = {}
    for p in sorted({r.get("periodo") for r in rows if r.get("periodo")}):
        sub = [r for r in rows if r.get("periodo") == p]
        out[p] = {f: sum_field(sub, f) for f in fields}
    return out


@mcp.tool(name="fund_get_valuations")
def fund_get_valuations(params: PeriodCompanyInput) -> str:
    """Valuaciones de las posiciones del fondo SXF por empresa y trimestre (pestaña
    valuaciones): monto invertido, % fully diluted, ARR, valor de la posición contable,
    ajustado 1 y ajustado 2, valuación de compañía implícita en adj 2, múltiplo implícito
    sobre ARR, regla aplicada en adj 2 y si fue manual.

    Sin periodo ni empresa devuelve el último trimestre; con empresa y sin periodo, toda su
    historia. Incluye totales por periodo (suman igual que el portafolio de la pestaña resumen).

    Returns:
        str: JSON con {alcance, totales_por_periodo, valuaciones: [...]}.
    """
    official, err = company_filter(params.empresa)
    if err:
        return err
    rows = read_table(
        "valuaciones", "-", rename={"-": "id"},
        numeric={"id", "inversion_usd", "pct_fully_diluted", "arr_usd", "valuation_cont_usd",
                 "valuation_adj1_usd", "valuation_adj2_usd", "company_valuation_adj2_usd", "multiplo_implicito"},
    )
    rows, scope = filter_by_period_company(rows, params, official)
    return dumps({
        "alcance": scope,
        "totales_por_periodo": totals_by_period(
            rows, ["inversion_usd", "valuation_cont_usd", "valuation_adj1_usd", "valuation_adj2_usd"]),
        "valuaciones": rows,
        "nota": DATE_FMT_NOTE,
    })


@mcp.tool(name="fund_get_positions")
def fund_get_positions(params: PeriodCompanyInput) -> str:
    """Posiciones del fondo SXF según los estados financieros de Piedmont (pestaña
    posiciones): por trimestre y empresa, instrumento, descripción, costo, valor y el
    archivo de Piedmont del que salió.

    Sin periodo ni empresa devuelve el último trimestre; con empresa y sin periodo, toda su
    historia. Incluye totales de costo y valor por periodo.

    Returns:
        str: JSON con {alcance, totales_por_periodo, posiciones: [...]}.
    """
    official, err = company_filter(params.empresa)
    if err:
        return err
    rows = read_table("posiciones", "id", numeric={"id", "costo_usd", "valor_usd"})
    rows, scope = filter_by_period_company(rows, params, official)
    return dumps({
        "alcance": scope,
        "totales_por_periodo": totals_by_period(rows, ["costo_usd", "valor_usd"]),
        "posiciones": rows,
        "nota": DATE_FMT_NOTE,
    })


# ---------------------------------------------------------------------------
# Tool 6: Capital calls y contribuciones
# ---------------------------------------------------------------------------

class FlowsInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    period_from: Optional[str] = Field(default=None, description="Periodo inicial 'AAAA-QN'")
    period_to: Optional[str] = Field(default=None, description="Periodo final 'AAAA-QN'")
    tipo: Optional[str] = Field(default=None, description="Filtrar contribuciones por tipo (ej. 'Aporte')")


@mcp.tool(name="fund_get_capital_flows")
def fund_get_capital_flows(params: FlowsInput) -> str:
    """Flujos de capital del fondo SXF a nivel fondo (no por LP): capital calls emitidos
    (pestaña capital_calls: nombre, monto, fecha) y contribuciones recibidas (pestaña
    contribuciones: fecha efectiva, monto, periodo, tipo y archivo fuente de Piedmont).

    Returns:
        str: JSON con {capital_calls, total_capital_calls_usd, contribuciones,
        total_contribuciones_por_tipo}.
    """
    calls = read_table("capital_calls", "id", numeric={"id", "monto_usd"}, dates={"fecha"})
    for c in calls:
        q = quarter_of(c.get("fecha"))
        if q:
            c["periodo"] = q
    contribs = read_table("contribuciones", "id", numeric={"id", "monto_usd"}, dates={"fecha_efectiva"})

    calls = [c for c in calls if in_range(c.get("periodo"), params.period_from, params.period_to)]
    contribs = [c for c in contribs if in_range(c.get("periodo"), params.period_from, params.period_to)]
    if params.tipo:
        contribs = [c for c in contribs if norm(c.get("tipo", "")) == norm(params.tipo)]

    by_type: dict[str, float] = {}
    for c in contribs:
        if isinstance(c.get("monto_usd"), (int, float)):
            t = c.get("tipo", "Sin tipo")
            by_type[t] = by_type.get(t, 0) + c["monto_usd"]

    return dumps({
        "total_capital_calls_usd": sum_field(calls, "monto_usd"),
        "capital_calls": calls,
        "total_contribuciones_por_tipo": {k: tidy(v) for k, v in by_type.items()},
        "contribuciones": contribs,
        "nota": DATE_FMT_NOTE,
    })


# ---------------------------------------------------------------------------
# Tool 7: Finanzas del fondo (pestaña finanzas_fondo)
# ---------------------------------------------------------------------------

class FinancialsInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    periodo: Optional[str] = Field(default=None, description="Periodo exacto 'AAAA-QN'. Si nada de periodo, el último disponible")
    period_from: Optional[str] = Field(default=None, description="Periodo inicial 'AAAA-QN'")
    period_to: Optional[str] = Field(default=None, description="Periodo final 'AAAA-QN'")
    linea: Optional[str] = Field(default=None, description="Texto a buscar en la línea (ej. 'NAV', 'Cash', 'Commitment', 'IRR')")


@mcp.tool(name="fund_get_financials")
def fund_get_financials(params: FinancialsInput) -> str:
    """Líneas financieras del fondo SXF por trimestre tomadas de los reportes de Piedmont
    (pestaña finanzas_fondo): NAV (Residual Value), Total Partners Capital, valor contable del
    portafolio, Cash SVB, Net Income del trimestre, Change in Unrealized Gain/(Loss),
    Commitment total, Outstanding Commitment y Net IRR, cada una con su archivo y celda fuente.

    Sin periodo ni linea devuelve el último trimestre; con linea y sin periodo, toda su historia.

    Returns:
        str: JSON con {alcance, lineas: [...]}.
    """
    rows = read_table("finanzas_fondo", "id", numeric={"id", "valor_usd"})
    if params.linea:
        rows = [r for r in rows if norm(params.linea) in norm(r.get("linea", ""))]
    if params.periodo:
        rows = [r for r in rows if r.get("periodo") == params.periodo]
        scope = f"periodo {params.periodo}"
    elif params.period_from or params.period_to:
        rows = [r for r in rows if in_range(r.get("periodo"), params.period_from, params.period_to)]
        scope = f"rango {params.period_from or 'inicio'} a {params.period_to or 'último'}"
    elif params.linea:
        scope = "toda la historia de la línea"
    else:
        latest = max((r.get("periodo", "") for r in rows), default=None)
        rows = [r for r in rows if r.get("periodo") == latest]
        scope = f"último periodo disponible ({latest})"
    rows.sort(key=lambda r: (r.get("periodo", ""), r.get("linea", "")))
    return dumps({"alcance": scope, "lineas": rows, "nota": DATE_FMT_NOTE})


# ---------------------------------------------------------------------------
# Tool 8: Reporte a LPs (pestaña reporte_lps)
# ---------------------------------------------------------------------------

class LPReportInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    empresa: Optional[str] = Field(default=None, description="Empresa o alias. Si None, todas")


@mcp.tool(name="fund_get_lp_report")
def fund_get_lp_report(params: LPReportInput) -> str:
    """Tabla del reporte a LPs del fondo SXF (pestaña reporte_lps) para el periodo que esté
    cargado en la pestaña: por empresa, monto invertido, fair market value, gross IRR y MOIC.
    Incluye totales de invertido y FMV, y el MOIC agregado calculado por el MCP (FMV total
    entre invertido total).

    Returns:
        str: JSON con {periodo, fin_del_periodo, totales, empresas: [...]}.
    """
    official, err = company_filter(params.empresa)
    if err:
        return err
    raw = read_tab("reporte_lps")
    header_idx = find_row(raw, "empresa")
    meta = {}
    for row in raw[: header_idx if header_idx is not None else 0]:
        k, v = to_text(cell(row, 0)), cell(row, 1)
        if k and not is_blank(v):
            meta[norm(k).replace(" ", "_")] = to_iso_date(v) if "fin" in norm(k) else to_text(v)
    rows = read_table(
        "reporte_lps", "empresa", raw=raw, stop_at_blank=True,
        numeric={"monto_invertido_usd", "fair_market_value_usd", "gross_irr", "moic"},
    )
    if official:
        rows = [r for r in rows if same_company(r.get("empresa"), official)]
    invested = sum_field(rows, "monto_invertido_usd")
    fmv = sum_field(rows, "fair_market_value_usd")
    return dumps({
        "periodo": meta.get("periodo"),
        "fin_del_periodo": meta.get("fin_del_periodo"),
        "totales": {
            "monto_invertido_usd": invested,
            "fair_market_value_usd": fmv,
            "moic_agregado_calculado": tidy(fmv / invested) if invested and fmv is not None else None,
        },
        "empresas": rows,
        "nota": DATE_FMT_NOTE,
    })


# ---------------------------------------------------------------------------
# Tool 9: Proyección de caja y vida del fondo (pestaña proyeccion)
# ---------------------------------------------------------------------------

class ProjectionInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    seccion: Literal["todo", "supuestos", "resultado", "proyeccion"] = Field(
        default="todo", description="Bloque a devolver: supuestos, resultado, proyeccion semestral o todo")


def clean_value(v):
    """Números como número; textos numéricos guardados como texto también; el resto como texto."""
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return tidy(float(v))
    s = to_text(v)
    if s is None:
        return None
    if re.fullmatch(r"\(?-?\$?[\d,]+(\.\d+)?%?x?\)?", s):
        return tidy(to_num(s))
    return s


@mcp.tool(name="fund_get_cash_projection")
def fund_get_cash_projection(params: ProjectionInput) -> str:
    """Proyección de caja y vida del fondo SXF (pestaña proyeccion). Lee el escenario que esté
    cargado en el Sheet; el MCP no cambia supuestos.

    supuestos: fecha de corte, caja SVB, commitments, paid-in, unfunded, capital por cobrar,
    base y tasa del management fee, plazo del fondo y extensiones (LPA 2.6), si se cobra fee
    en la extensión, gastos operativos por semestre, crecimiento y cash reserve, con su fuente.
    resultado: recursos totales, gasto anual, años de cobertura, fecha en que se acaba la
    caja, recursos al fin del plazo y si alcanzan.
    proyeccion: tabla semestral (S2-2026 en adelante) con supuestos por semestre, base y días
    del management fee, flujo de caja, unfunded, faltante y recursos disponibles.

    Returns:
        str: JSON con {supuestos, resultado, proyeccion: {semestres, filas}} según seccion.
    """
    raw = read_tab("proyeccion")
    i_sup = find_row(raw, "SUPUESTOS")
    i_res = find_row(raw, "RESULTADO")
    i_proj = find_row(raw, "PROYECCION SEMESTRAL")
    if None in (i_sup, i_res, i_proj):
        return dumps({"error": "No se encontraron los bloques SUPUESTOS, RESULTADO y PROYECCIÓN SEMESTRAL en la pestaña proyeccion."})

    def kv_block(start: int, end: int) -> list[dict]:
        out = []
        for row in raw[start + 1:end]:
            concepto = to_text(cell(row, 0))
            if not concepto:
                continue
            item = {"concepto": concepto, "valor": clean_value(cell(row, 1)), "nota": to_text(cell(row, 2))}
            out.append({k: v for k, v in item.items() if v is not None})
        return out

    out: dict = {}
    if params.seccion in ("todo", "supuestos"):
        out["supuestos"] = kv_block(i_sup, i_res)
    if params.seccion in ("todo", "resultado"):
        out["resultado"] = kv_block(i_res, i_proj)
    if params.seccion in ("todo", "proyeccion"):
        header = raw[i_proj]
        semesters = {j: to_text(header[j]) for j in range(1, len(header)) if to_text(header[j])}
        filas, grupo = [], None
        for row in raw[i_proj + 1:]:
            concepto = to_text(cell(row, 0))
            if not concepto:
                continue
            values = {s: clean_value(cell(row, j)) for j, s in semesters.items()}
            if all(v is None for v in values.values()):
                grupo = concepto  # fila de subtítulo (ej. 'Flujo de caja')
                continue
            if concepto.startswith(("Inicio del semestre", "Fin del semestre")):
                values = {s: to_iso_date(cell(row, j)) for j, s in semesters.items()}
            fila = {"concepto": concepto, "valores": values}
            if grupo:
                fila["grupo"] = grupo
            filas.append(fila)
        out["proyeccion"] = {"semestres": list(semesters.values()), "filas": filas}
    out["nota"] = "Montos en USD; tasas en decimales (0.025 = 2.5%). Escenario según las celdas de supuestos del Sheet al momento de la consulta."
    return dumps(out)


# ---------------------------------------------------------------------------
# Tool 10 (fondo): Escenarios de exit guardados (exits_historico y exits_supuestos)
#
# Solo lee las pestañas congeladas. NO lee exits_esc1/2/3 ni exits_resumen:
# son el modelo vivo y cambian cada vez que alguien mueve un supuesto.
# ---------------------------------------------------------------------------

# Columnas por clave interna -> inicio normalizado del encabezado en el Sheet.
# Se compara por prefijo para tolerar textos como "Múltiplo de exit (vacío = sector)".
EXITS_HIST_COLS = {
    "trimestre": "trimestre", "fecha_guardado": "fecha de guardado", "escenario": "escenario",
    "anio_fin_fondo": "ano fin del fondo", "nivel": "nivel", "empresa": "empresa",
    "resultado": "resultado", "anio_exit": "ano de exit", "inversion": "inversion",
    "valor_adj2": "valor adj 2", "proceeds": "proceeds", "moic": "moic",
    "dpi_final": "dpi final", "tvpi_final": "tvpi final", "gross_irr": "gross irr",
    "net_irr": "net irr", "comentario": "comentario",
}
EXITS_SUP_COLS = {
    "trimestre": "trimestre", "escenario": "escenario", "empresa": "empresa",
    "resultado": "resultado", "anio_exit": "ano de exit", "crecimiento_anual_arr": "crecimiento anual arr",
    "multiplo_exit": "multiplo de exit", "dilucion_esperada": "dilucion esperada",
    "valor_exit_compania": "valor de exit de la compania", "comentario": "comentario",
}
EXITS_NUMERIC = {"escenario", "anio_fin_fondo", "anio_exit", "inversion", "valor_adj2", "proceeds", "moic",
                 "dpi_final", "tvpi_final", "gross_irr", "net_irr", "crecimiento_anual_arr",
                 "multiplo_exit", "dilucion_esperada", "valor_exit_compania"}
EXITS_DESC = {2029: "Sin extensión (fin 2029)", 2030: "+1 año de extensión (fin 2030)", 2031: "+2 años de extensión (fin 2031)"}


def read_keyed_table(tab: str, cols: dict[str, str]) -> list[dict]:
    """Lee una pestaña con encabezados en la fila 1 y devuelve filas con claves internas."""
    raw = read_tab(tab)
    if not raw:
        return []
    header = [norm(h) for h in raw[0]]
    col_idx = {}
    for key, prefix in cols.items():
        j = next((i for i, h in enumerate(header) if h.startswith(prefix)), None)
        if j is not None:
            col_idx[key] = j
    missing = [k for k in ("trimestre", "escenario", "empresa") if k not in col_idx]
    if missing:
        raise RuntimeError(f"Faltan columnas {missing} en la pestaña '{tab}'.")
    rows = []
    for row in raw[1:]:
        if all(is_blank(c) for c in row):
            continue
        rec = {}
        for key, j in col_idx.items():
            v = cell(row, j)
            if key in EXITS_NUMERIC:
                val = tidy(to_num(v))
            elif key == "fecha_guardado":
                val = to_iso_date(v)
            else:
                val = to_text(v)
            if val is not None:
                rec[key] = val
        if rec.get("trimestre"):
            rows.append(rec)
    return rows


def company_matcher(official: str, companies: list[dict]):
    """Devuelve una función que reconoce una empresa por su nombre oficial o cualquier alias
    (las pestañas de exits pueden usar el alias, por ejemplo 'Betterfly' para 'Minu')."""
    def check(name: Optional[str]) -> bool:
        if not name:
            return False
        resolved, _ = resolve_company(name, companies)
        return norm(resolved or name) == norm(official)
    return check


class ExitScenariosInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    seccion: Literal["resultados", "supuestos"] = Field(default="resultados", description="'resultados' (exits_historico) o 'supuestos' (exits_supuestos)")
    trimestre: Optional[str] = Field(default=None, description="Trimestre base 'AAAA-QN'. Si None, el último disponible en la pestaña")
    escenario: Optional[Literal[1, 2, 3]] = Field(default=None, description="1 = sin extensión (2029), 2 = +1 año (2030), 3 = +2 años (2031). Si None, los tres")
    nivel: Optional[Literal["fondo", "empresa"]] = Field(default=None, description="Solo para resultados: 'fondo' (total) o 'empresa' (detalle). Si None, ambos")
    empresa: Optional[str] = Field(default=None, description="Empresa o alias (ej. 'Betterfly' o 'Minu')")
    fecha_guardado: Optional[str] = Field(default=None, description="Solo para resultados: versión guardada 'AAAA-MM-DD'. Si None, la más reciente de cada trimestre y escenario")


@mcp.tool(name="fund_get_exit_scenarios")
def fund_get_exit_scenarios(params: ExitScenariosInput) -> str:
    """Escenarios de exit del fondo SXF guardados al cierre de cada trimestre (valores
    congelados, no se recalculan). Tres escenarios según la duración del fondo (LPA 2.6):
    1 = sin extensión (fin 2029), 2 = +1 año (2030), 3 = +2 años (2031).

    seccion='resultados' (pestaña exits_historico): por escenario, el total del fondo
    (inversión, valor adj 2 del trimestre base, proceeds, MOIC, DPI y TVPI finales, gross IRR
    y net IRR antes de carry) y el detalle por empresa (resultado exit o write-off, año de
    exit, inversión, valor adj 2, proceeds y MOIC). Si un trimestre y escenario se guardó
    varias veces, devuelve la versión más reciente salvo que se pida fecha_guardado.

    seccion='supuestos' (pestaña exits_supuestos): por escenario y empresa, resultado, año de
    exit, crecimiento anual de ARR, múltiplo de exit (vacío = múltiplo del sector), dilución
    esperada y valor de exit de la compañía si se fijó a mano.

    Returns:
        str: JSON con {alcance, escenarios: [...], nota}.
    """
    official = None
    companies = None
    if params.empresa:
        companies = load_companies()
        official, sugg = resolve_company(params.empresa, companies)
        if official is None:
            # La pestaña de exits puede tener una empresa que no está en 'empresas'; se busca por nombre exacto.
            official = params.empresa
    is_company = company_matcher(official, companies or load_companies()) if official else None

    tab = "exits_historico" if params.seccion == "resultados" else "exits_supuestos"
    rows = read_keyed_table(tab, EXITS_HIST_COLS if params.seccion == "resultados" else EXITS_SUP_COLS)
    if not rows:
        return dumps({"error": f"La pestaña {tab} está vacía."})

    trimestre = params.trimestre or max(r["trimestre"] for r in rows)
    rows = [r for r in rows if r.get("trimestre") == trimestre]
    if params.escenario is not None:
        rows = [r for r in rows if r.get("escenario") == params.escenario]
    if not rows:
        disponibles = sorted({r["trimestre"] for r in read_keyed_table(tab, EXITS_HIST_COLS if params.seccion == "resultados" else EXITS_SUP_COLS)})
        return dumps({"error": f"No hay datos en {tab} para el trimestre {trimestre}" + (f" y escenario {params.escenario}" if params.escenario else "") + ".",
                      "trimestres_disponibles": disponibles})

    alcance = {"trimestre": trimestre, "escenarios": sorted({int(r["escenario"]) for r in rows if "escenario" in r}),
               "seccion": params.seccion}
    escenarios_out = []

    if params.seccion == "resultados":
        alcance["nivel"] = params.nivel or "fondo y empresa"
        if params.empresa:
            alcance["empresa"] = official
        for esc in alcance["escenarios"]:
            sub = [r for r in rows if r.get("escenario") == esc]
            versiones = sorted({r.get("fecha_guardado", "") for r in sub})
            if params.fecha_guardado:
                fecha = params.fecha_guardado
                if fecha not in versiones:
                    escenarios_out.append({"escenario": esc, "error": f"No hay versión guardada el {fecha}.", "versiones_disponibles": versiones})
                    continue
            else:
                fecha = versiones[-1]
            sub = [r for r in sub if r.get("fecha_guardado", "") == fecha]
            anio_fin = next((r.get("anio_fin_fondo") for r in sub if r.get("anio_fin_fondo")), None)
            item = {"escenario": esc, "descripcion": EXITS_DESC.get(anio_fin, f"Fin del fondo {anio_fin}"),
                    "anio_fin_fondo": anio_fin, "fecha_guardado": fecha or None}
            if len(versiones) > 1:
                item["otras_versiones"] = [v for v in versiones if v != fecha]
            if params.nivel in (None, "fondo"):
                total = next((r for r in sub if norm(r.get("nivel", "")) == "fondo"), None)
                if total:
                    item["fondo"] = {k: total[k] for k in ("inversion", "valor_adj2", "proceeds", "moic", "dpi_final",
                                                           "tvpi_final", "gross_irr", "net_irr", "comentario") if k in total}
            if params.nivel in (None, "empresa"):
                emp = [r for r in sub if norm(r.get("nivel", "")) == "empresa"]
                if is_company:
                    emp = [r for r in emp if is_company(r.get("empresa"))]
                item["empresas"] = [{k: r[k] for k in ("empresa", "resultado", "anio_exit", "inversion", "valor_adj2",
                                                       "proceeds", "moic", "comentario") if k in r} for r in emp]
            escenarios_out.append(item)
        nota = ("Valores congelados al cierre del trimestre; no se recalculan. Net IRR antes de carry y sin management fee "
                "de la extensión. Montos en USD; porcentajes y múltiplos en decimales (0.103 = 10.3%, 2.56 = 2.56x).")
    else:
        if params.empresa:
            alcance["empresa"] = official
        for esc in alcance["escenarios"]:
            sub = [r for r in rows if r.get("escenario") == esc]
            if is_company:
                sub = [r for r in sub if is_company(r.get("empresa"))]
            escenarios_out.append({
                "escenario": esc,
                "descripcion": {1: EXITS_DESC[2029], 2: EXITS_DESC[2030], 3: EXITS_DESC[2031]}.get(esc),
                "empresas": [{k: v for k, v in r.items() if k not in ("trimestre", "escenario")} for r in sub],
            })
        nota = ("Supuestos guardados al cierre del trimestre. multiplo_exit vacío = se usa el múltiplo del sector. "
                "Porcentajes y múltiplos en decimales (0.75 = 75%, 7.0 = 7.0x).")

    return dumps({"alcance": alcance, "escenarios": escenarios_out, "nota": nota})


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    if HTTP_MODE:
        mcp.run(transport="streamable-http")
    else:
        mcp.run()
