# SXF MCP — Salkantay Ventures (portafolio + fondo; servicio de Cloud Run: portfolio-mcp)

Un mismo `server.py` sirve para dos modos:

- **Local (Claude Desktop)**: stdio, sin autenticación, igual que antes. No cambia nada de cómo lo usas hoy.
- **Nube (Cloud Run + conector remoto en claude.ai)**: HTTP con OAuth 2.1 propio (registro de cliente, login con usuario/contraseña, tokens), para poder usarlo desde claude.ai web o móvil sin depender de tu compu.

El modo se elige solo con variables de entorno — el mismo código, sin ramas que mantener por separado.

## Herramientas (desde el 25 nov 2026: portafolio + fondo)

Portafolio, sobre el Master Report (Autom.): `portfolio_list_startups`, `portfolio_get_startup_metrics`,
`portfolio_compare_startups`, `portfolio_get_summary`, `portfolio_search_indicators`.

Fondo SXF, sobre Base_Fondo_SXF_vf (ID `1hDahkgyYEP_YAy9Z4S_POG0JgGEIS5pSJSmFDvqAXf8`, compartido como Lector con la service account):

| Herramienta | Pestaña | Qué devuelve |
|---|---|---|
| fund_get_summary | resumen | Portafolio contable / adj1 / adj2, MOIC, TVPI, DPI, IRR, NAV, caja, paid-in por trimestre |
| fund_list_companies | empresas | Industria, alias, fecha de 1a inversión, % fully diluted, estado |
| fund_get_investments | inversiones | Tickets: instrumento, monto, ronda, cap, descuento, step ups |
| fund_get_valuations | valuaciones | Valor contable / adj1 / adj2 por empresa y trimestre, con totales |
| fund_get_positions | posiciones | Costo y valor según Piedmont, con archivo fuente |
| fund_get_capital_flows | capital_calls + contribuciones | Calls y aportes, con totales |
| fund_get_financials | finanzas_fondo | Líneas de Piedmont (NAV, caja, commitments, Net IRR) con fuente |
| fund_get_lp_report | reporte_lps | Invertido, FMV, gross IRR y MOIC por empresa |
| fund_get_cash_projection | proyeccion | Supuestos, resultado y proyección semestral de caja |
| fund_get_exit_scenarios | exits_historico / exits_supuestos | Escenarios de exit guardados por trimestre (1 = fin 2029, 2 = 2030, 3 = 2031): total del fondo y detalle por empresa, o los supuestos. No lee exits_esc1/2/3 ni exits_resumen |

Las tablas del fondo se ubican buscando su encabezado (no por número de fila): se pueden agregar
filas o columnas sin romper nada, pero si se renombra un encabezado hay que actualizar server.py.
Convenciones: montos en USD, porcentajes e IRR en decimales (0.1 = 10%), múltiplos como número.

## IDs de métricas (desde el 2 dic 2026)

- Estándar: `SXF_n` (ej. `SXF_15` = Total revenue). Propias de cada startup: código de 3 letras + número (ej. `ARL_1`).
- El catálogo completo vive en la pestaña `Metrics` del Master. Si no se puede leer, `portfolio_search_indicators` usa la lista estándar del código y no muestra las propias.
- Un ID numérico antiguo menor a 80 se traduce a `SXF_n`. Uno desde 80 se deja tal cual: eran métricas propias (ej. 80 a 82 de Aerialoop, hoy `ARL_1` a `ARL_3`) y sin la startup no se puede saber cuál era.

---

## Parte A — Uso local (si solo quieres seguir usándolo en Desktop)

Nada cambia respecto a la v2: reemplaza `server.py` y deja `credentials.json` como está. No necesitas nada de la Parte B.

---

## Parte B — Desplegar en la nube (Cloud Run)

### Requisitos

- Tener el [SDK de gcloud](https://cloud.google.com/sdk/docs/install) instalado y autenticado (`gcloud auth login`)
- El mismo proyecto de GCP donde ya creaste la Service Account (`salkantay-portfolio-mcp`)
- Docker no es necesario instalarlo — Cloud Run puede construir la imagen por ti con `gcloud run deploy --source .`

### Paso 1 — Elegir tus credenciales de acceso

Vas a necesitar un usuario y contraseña que usarás **tú** para aprobar el acceso cuando conectes claude.ai (no son las credenciales de Google, son solo para este login). Genera una contraseña fuerte:

```bash
openssl rand -base64 24
```

Guárdala — la vas a usar en el Paso 3 y cada vez que conectes un cliente nuevo en claude.ai.

### Paso 2 — Primer deploy (para obtener la URL pública)

Desde la carpeta `portfolio-mcp/` (con `server.py`, `requirements.txt`, `Dockerfile`, `.dockerignore` y tu `credentials.json` real, el mismo que ya usas local):

```bash
gcloud run deploy portfolio-mcp \
  --source . \
  --region us-central1 \
  --allow-unauthenticated \
  --set-env-vars MCP_AUTH_USERNAME=admin,MCP_AUTH_PASSWORD="TU_CONTRASEÑA_DEL_PASO_1" \
  --set-secrets GOOGLE_CREDENTIALS_JSON=portfolio-mcp-credentials:latest
```

Antes de correr esto, sube el `credentials.json` como secreto (una sola vez):

```bash
gcloud secrets create portfolio-mcp-credentials --data-file=credentials.json
```

> `--allow-unauthenticated` es sobre el acceso a nivel de Cloud Run (quién puede llegar al contenedor), no sobre tus datos — la autenticación real es el OAuth que ya implementamos. Sin este flag, Cloud Run pediría *además* un token de Google IAM y complicaría innecesariamente la conexión desde claude.ai.

Al terminar, el comando imprime algo como:

```
Service URL: https://portfolio-mcp-abc123xyz-uc.a.run.app
```

Copia esa URL — todavía el login OAuth no funciona bien porque el servidor no la conoce (ver el aviso "MCP_PUBLIC_URL no está definida" en los logs). Eso se resuelve en el paso 3.

### Paso 3 — Segundo deploy (con la URL real)

```bash
gcloud run deploy portfolio-mcp \
  --source . \
  --region us-central1 \
  --allow-unauthenticated \
  --set-env-vars MCP_AUTH_USERNAME=admin,MCP_AUTH_PASSWORD="TU_CONTRASEÑA_DEL_PASO_1",MCP_PUBLIC_URL="https://portfolio-mcp-abc123xyz-uc.a.run.app" \
  --set-secrets GOOGLE_CREDENTIALS_JSON=portfolio-mcp-credentials:latest
```

(Reemplaza la URL por la que te dio el Paso 2. Redeploys futuros del código no necesitan repetir este paso — la URL de Cloud Run no cambia mientras no borres el servicio.)

### Paso 4 — Conectar en claude.ai

1. En claude.ai: **Configuración → Connectors → Add custom connector**
2. Pega la URL del servicio (la del Paso 2/3)
3. Click "Add" — te va a redirigir a la página de login que armamos (tu usuario/contraseña del Paso 1)
4. Apruebas el acceso una vez, y queda conectado

---

## Parte C — Nube sin clave descargada (recomendado)

Si no hay `GOOGLE_CREDENTIALS_JSON` ni `credentials.json`, el servidor usa las credenciales por defecto de Google. En Cloud Run eso es la Service Account con la que corre el servicio, así que no hace falta descargar ni guardar ninguna clave:

```bash
gcloud run deploy portfolio-mcp \
  --source . \
  --region us-central1 \
  --service-account portfolio-mcp@graphite-prism-489917-p6.iam.gserviceaccount.com \
  --remove-secrets GOOGLE_CREDENTIALS_JSON
```

El Sheet master debe estar compartido (Lector) con el correo de esa Service Account, y la API de Sheets habilitada en el proyecto.

---

## Notas importantes

- **`credentials.json` nunca se sube a la imagen** (`.dockerignore` lo excluye) — va como secreto de Google Secret Manager, separado del código.
- **Sesiones OAuth persistentes.** Con `MCP_SESSION_STORE=firestore`, los registros de cliente y los tokens se guardan en Firestore (colecciones `mcp_*`, con las claves como hash SHA-256), así que la conexión de claude.ai sobrevive a reinicios, escalado a cero y redeploys. El access token dura 7 días y se renueva solo con un refresh token de 90 días. Sin esa variable, todo queda en memoria y hay que reconectar tras cada reinicio. Requisitos: base de datos Firestore `(default)` en el proyecto y el rol `roles/datastore.user` para la service account.
- **Costo:** Cloud Run cobra por uso; para el volumen de consultas de un solo usuario probablemente quedes dentro de la capa gratuita mensual de Cloud Run.
- **El MCP local (Desktop) y el de la nube son instancias independientes** — ambos leen el mismo Master, pero no comparten sesión ni estado entre sí.
