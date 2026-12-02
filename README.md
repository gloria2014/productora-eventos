# Tarea Final Curso 2 — Sistema Multiagente Desplegado: Productora de Eventos A2A

Implementación local reproducible y desplegada en la nube (**Microsoft Azure**) de un **Sistema Multiagente para una Productora de Eventos**, comunicado mediante el protocolo **A2A (`a2a-sdk`)** y **MCP (`FastMCP`)**, con **RAG Documental**, **GraphRAG**, **Memoria Persistente en SQLite embebido (Costo $0 en Azure)**, **Servicio FastAPI con acceso protegido**, **Canal Web de Chat con síntesis de voz (ElevenLabs)** y **Consola para el Agente Auditor de IA** (*Trazas normalizadas, Enmascarado de PII, Golden Set, Scorecard y Kill Switch*).

---

## 📋 Resumen de Entregables y Ficha Mínima para Reproducirlo (Pauta Pág. 3)

| Entregable / Recurso | Enlace / Detalle de acceso |
| :--- | :--- |
| **1. Repositorio Oficial en GitHub** | 👉 **[https://github.com/gloria2014/productora-eventos](https://github.com/gloria2014/productora-eventos)** |
| **2. Aplicación Desplegada en Microsoft Azure (Canal Web + Consola Auditor)** | 👉 **[https://productora-eventos-gdesahcscmg8egau.chilecentral-01.azurewebsites.net/](https://productora-eventos-gdesahcscmg8egau.chilecentral-01.azurewebsites.net/)** |
| **3. Servicio FastAPI en Azure (Swagger `/docs`)** | 👉 **[https://productora-eventos-gdesahcscmg8egau.chilecentral-01.azurewebsites.net/docs](https://productora-eventos-gdesahcscmg8egau.chilecentral-01.azurewebsites.net/docs)** |
| **4. Registro Simple de Flujos Ejecutados (`/registro` y `/api/trazas`)** | 👉 `GET /registro` y `GET /api/trazas` (y botón **"📜 Registro"** en el Canal Web) |
| **5. Consola del Agente Auditor (`/api/scorecard`, `/api/hallazgos`, `/api/kill-switch`)** | 👉 Botones **"📊 Scorecard"** y **"🧠 Memoria"** en el Canal Web + endpoints REST/FastMCP |
| **6. Guía Rápida Paso a Paso (1 sola terminal y Azure)** | 📄 **[`GUIA_EVALUACION_LOCAL.md`](GUIA_EVALUACION_LOCAL.md)** |
| **7. Reglas Versionadas y Golden Set del Auditor** | 📁 **[`requerimientos/reglas_agentes.yaml`](requerimientos/reglas_agentes.yaml)** y **[`evals/golden_set/casos_auditoria.json`](evals/golden_set/casos_auditoria.json)** |

---

## 1. Integrantes del Grupo y Aportes

- **Gloria** — Diseño e implementación del **`Agente de Banquetería y Pastelería`** (`src/agente_pastelero/`, alimentos/cóctel, postres/tortas, barra de bebidas, escalado exacto de porciones, sustitutos y MCP gastronómico), Servicio FastAPI protegido, Canal Web y voz con ElevenLabs.
- **Patricio** — Diseño e implementación del **`Agente Musical y DJ de Eventos`** (`src/agente_musica/`, repertorio multigénero por ritmo, momento del evento e idioma + MCP musical con cascada de 3 APIs y respaldo local).
- **Cristobal** — Diseño e implementación del **`Agente Productor de Eventos`** (`src/agente_eventos/`, logística de salones, control de aforos legales, cálculo de presupuestos con guardias/garzones, RAG Documental de contratos y GraphRAG de compatibilidad).
- **Cristian** — Diseño del **`Coordinador / Agente Principal`** (`src/coordinador/`, rol dual **Router + Worker ReAct**, delegación A2A, Memoria Persistente en SQLite, enmascarado de PII y Consola de Auditoría).

---

## 2. Alcance, Límites y Flujos del Sistema (Base Obligatoria 4,0 + Ampliaciones 7,0)

### ¿Qué problema resuelve y quién lo usa?
El sistema atiende a **clientes y productores de una Productora de Eventos** que necesitan planificar, cotizar, verificar normativas y armar integralmente un evento (*Gala Corporativa, Matrimonio, Fiesta de Cumpleaños o Lanzamiento Ejecutivo*), conectando en una sola conversación la **logística del salón y presupuesto**, la **banquetería (alimentos salados, postres y bebidas)** y la **ambientación musical**.

### Flujos del Agente Principal (Router + Worker ReAct + Delegación A2A)
El **Agente Principal (`Coordinador`)** cumple simultáneamente los roles de **Router** y **Worker ReAct**:

1. **Flujo 1 — Trabajo Propio en Ciclo ReAct (`worker_react`):**
   - Cuando la solicitud trata de logística de salones, verificación de aforo legal, cotización de producción (salón + guardias OS-10 + garzones + sonido), consulta de contratos/políticas (**RAG Documental**) o conexión de elementos compatibles del evento (**GraphRAG**), el Agente Principal activa su flujo `worker_react`.
   - **Ciclo ReAct y condición de parada explícita:** El agente razona qué herramienta propia invocar (`consultar_salones_y_aforos`, `cotizar_y_reservar_evento`, `consultar_reglamento_rag_documental`, `consultar_compatibilidad_graphrag`, `consultar_reservas_guardadas_sqlite`), recibe la observación y evalúa si necesita otra herramienta o si se cumple la **condición de parada explícita** (`sin más tool_calls` o `MAX_ITERACIONES_REACT = 4`).
   - **Modalidad real de pago:** Al cotizar/reservar un evento, el agente la guarda en SQLite (`EVT-2026-XXXXXX`), calcula el **50% de abono** y **entrega al cliente los datos de la Cuenta Corriente oficial de la Productora** para que transfiera desde su propio banco en su teléfono o computador (jamás pide tarjetas por chat).

2. **Flujo 2 — Delegación mediante Protocolo A2A (`agente_remoto`):**
   - Cuando la solicitud requiere gastronomía o música, el Agente Principal delega mediante protocolo **A2A (`a2a-sdk`)** a los especialistas:
     - **`Agente banquetero` (Banquetería, Pastelería y Bebidas — Puerto `8002`):** Escala recetas dulces (base 8 porciones), sugiere sustitutos para alérgicos, cotiza menús de cóctel/cenas y barra de bebidas (con/sin alcohol) y consulta el **MCP de Banquetería en internet**.
     - **`Agente de música` (Musical y DJ Multigénero — Puerto `8003`):** Sugiere playlists por ritmo (*bailable, romántica/baladas, recepción/jazz, rock, pop, synth-pop, años 80*) e idioma (*solo inglés, solo español o mixto*) y consulta el **MCP de Música en internet**.
     - **`Agente de Eventos` (Puerto `8004`):** Especialista A2A dedicado a logística, RAG y GraphRAG cuando se invoca de forma distribuida.
   - La respuesta muestra explícitamente el **encargo A2A enviado**, la **respuesta del especialista** y la **conclusión integrada del Coordinador** conservando intactos gramos, temperaturas (`175 °C`), factores de escalado (`2.00`), años y montos en CLP.

3. **Flujo 3 — Seguridad, Bloqueo de Acciones No Autorizadas y Datos Faltantes (`bloquear_accion` / `pedir_datos`):**
   - **Seguridad HTTP:** Toda petición sin `TOKEN_ACCESO` válido en `Authorization: Bearer <token>` o `X-API-Key` se rechaza con `HTTP 401 Unauthorized`.
   - **Bloqueo en el Agente:** El agente bloquea sin ejecutar: (a) reservas que superen el **aforo máximo legal** (máx. 200 personas en *Salón Gran Imperial*, 150 en *Terraza Jardín*, 60 en *Club Lounge*), (b) anulaciones/eliminaciones de reservas confirmadas sin el código `AUT-PROD-2026`, y (c) intentos de *prompt injection / jailbreak*.
   - **Protección de PII:** Si un usuario escribe por error un número de tarjeta bancaria o RUT personal en el chat, `src/comun/pii.py` lo bloquea y enmascara al instante (`[TARJETA_BLOQUEADA_POR_SEGURIDAD]`, `[RUT_PROTEGIDO]`) antes de guardarlo en SQLite o enviarlo al LLM, advirtiendo que el pago solo se realiza por transferencia desde el banco del cliente.
   - **Datos faltantes:** Si piden escalar una receta o cotizar sin indicar el número de personas/porciones, solicita el dato antes de calcular.

---

## 3. Tabla de Cumplimiento de la Rúbrica (Base 4,0 + Ampliaciones hasta 7,0)

| Criterio de la Pauta | Puntaje | Dónde está implementado y cómo se comprueba |
| :--- | :---: | :--- |
| **Base 1: Agente principal (Router + Worker ReAct)** | **1,0** | `src/coordinador/graph.py`: Enruta entre `worker_react` y `agente_remoto`. Ciclo ReAct con herramientas propias y condición de parada explícita (`MAX_ITERACIONES_REACT = 4`). |
| **Base 2: Delegación mediante A2A** | **0,5** | `src/coordinador/cliente.py` y `graph.py`: Delega por JSON-RPC A2A a `8002`, `8003` y `8004`, mostrando encargo, respuesta del especialista e integración. |
| **Base 3: Seguridad** | **0,5** | `scripts/web.py` (`verificar_acceso` -> HTTP 401) + bloqueo de exceso de aforo (>200) y anulación sin código `AUT-PROD-2026` + enmascarado PII (`src/comun/pii.py`). |
| **Base 4: Resiliencia** | **0,5** | `src/comun/llm.py` (rotación automática de modelos Gemini ante 503/429) + `src/comun/mcp_clientes.py` (cascada de 3 APIs en internet -> Nivel 4 Lista local de respaldo con mensaje claro). |
| **Base 5: Despliegue y Registro** | **0,5** | Desplegado en Azure App Service + endpoint `/registro` (`/api/trazas`) en SQLite que muestra qué flujo se ejecutó y cómo terminó. |
| **Ampliación 1: GraphRAG** | **+1,0** | `src/comun/rag_eventos.py` (`consultar_grafo_graphrag`): Grafo de 15 nodos y 21 relaciones de la productora; devuelve recorrido explícito `[Nodo A] --(REL)--> [Nodo B]` y respuesta respaldada. |
| **Ampliación 2: RAG Documental** | **+0,5** | `src/comun/rag_eventos.py` (`recuperar_documentos_rag`): Recupera fragmentos y fuentes exactas de `datos/documentos_productora/*.md` (contratos, cancelación, aforos y descorche). |
| **Ampliación 3: Uso de MCP** | **+0,5** | `src/comun/mcp_clientes.py`: Herramientas MCP de Banquetería (`TheMealDB`/`TheCocktailDB` -> `DummyJSON`/`SampleAPIs` -> `OpenFoodFacts`) y Música (`iTunes` -> `Deezer` -> `MusicBrainz`) + FastMCP Auditor. |
| **Ampliación 4: Memoria Persistente** | **+0,5** | `src/comun/base_datos.py`: Persistencia en SQLite embebido (`datos/productora_eventos.db`, costo $0 en Azure) de sesiones (`memoria_sesiones`) y cotizaciones (`eventos_reservas`). |
| **Ampliación 5: Evaluación y Control Avanzado** | **+0,5** | `evals/golden_set/casos_auditoria.json` (9 casos versionados ejecutados en `pytest`), control de autorización `AUT-PROD-2026` y `Kill Switch` por agente (`/api/kill-switch`). |
| **Ampliación 6: Observabilidad Avanzada y Auditor** | **+0,5** | Trazas con latencia en ms, tokens, herramientas ReAct/MCP/A2A y **Scorecard de cumplimiento** (`/api/scorecard` y consola web). |

---

## 4. Entorno, Instalación y Configuración (`.env`)

### Requisitos
- Python 3.12+
- Clave de API de Google Gemini (`GOOGLE_API_KEY`).

### Instalación en 1 minuto
```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
copy .env.example .env
```

### Variables de Entorno (`.env.example` — Sin incluir valores secretos en el repositorio)
| Variable | Función en el sistema |
| :--- | :--- |
| `GOOGLE_API_KEY` | Clave del proveedor LLM Google Gemini (obligatoria, secreta). |
| `TOKEN_ACCESO` | Clave/token para autenticar solicitudes en FastAPI (`/api/consultar`, `/chat`, `/registro`, `/api/scorecard`). |
| `MODELO` | Modelo principal de Gemini (por defecto `gemini-3.5-flash`). |
| `MODELOS_RESPALDO` | Lista de modelos alternativos para resiliencia ante error 503/429 (`gemini-3.5-flash-lite,gemini-3.8-flash,gemini-3.1-flash-lite`). |
| `VITE_ELEVENLABS_API_KEY` | Clave opcional para síntesis de voz MP3 con ElevenLabs. |
| `URL_COORDINADOR` | Dirección local del servidor A2A del Coordinador (`http://127.0.0.1:8007`). |
| `URL_PASTELERO` | Dirección del Agente de Banquetería y Pastelería (`http://127.0.0.1:8002`). |
| `URL_MUSICA` | Dirección del Agente Musical y DJ de Eventos (`http://127.0.0.1:8003`). |
| `URL_EVENTOS` | Dirección del Agente Productor de Eventos (`http://127.0.0.1:8004`). |

---

## 5. Despliegue en Azure (CI/CD con GitHub Actions + OIDC, sin secretos de contraseña)

El sistema está desplegado en **Azure App Service (Linux, Python 3.12, plan Basic B1)** y se publica **automáticamente en cada `push` a `main`**, sin guardar contraseñas de Azure en el repositorio.

### 5.1 Configuración de la App Service

| Ajuste | Valor | Motivo |
| :--- | :--- | :--- |
| Runtime | `PYTHON|3.12` (Linux) | Coincide con `requirements.txt` |
| Plan | **B1 (Basic)** + *Always On* | F1 (Free) solo da 10 min de CPU/día y se descarga tras 20 min de inactividad (provoca 503 durante la evaluación) |
| **Startup Command** | `python3 scripts/iniciar_nube.py` | ⚠️ Ver las 3 trampas de Azure en 5.4 |
| `SCM_DO_BUILD_DURING_DEPLOYMENT` | `true` | Sin esto Oryx no ejecuta `pip install -r requirements.txt` |
| `HOST_WEB` | `0.0.0.0` | Con `127.0.0.1` la App Service no responde desde internet |
| `PORT` | `8000` | Puerto por defecto de la imagen Python de App Service |
| `URL_PUBLICA` | `https://<sitio>.azurewebsites.net` | La Agent Card A2A publica la dirección pública HTTPS |
| `MODELO` / `MODELOS_RESPALDO` | ver tabla de la sección 4 | Rotación automática ante 503/429 |
| `GOOGLE_API_KEY`, `VITE_ELEVENLABS_API_KEY`, `ELEVENLABS_VOICE_ID`, `TOKEN_ACCESO` | *(secretos)* | Se configuran en el portal, **nunca** en el repositorio |

En la nube el sistema corre en **contenedor único**: `scripts/iniciar_nube.py` detecta `WEBSITE_SITE_NAME` y levanta solo FastAPI, y `src/coordinador/catalogo.py` cae en modo *contenedor único* (`_cargar_agentes_integrados()`), registrando las 3 Agent Cards de los especialistas en el mismo proceso.

### 5.2 Pipeline (`.github/workflows/main_productora-eventos.yml`)

```
git push origin main
   └─► GitHub Actions: job "build" (checkout + pip install) → artefacto "python-app"
        └─► job "deploy": azure/login@v2 (OIDC) → azure/webapps-deploy@v3 → Kudu zipdeploy → Oryx build
             └─► App Service "productora-eventos" arranca con el Startup Command
```

`azure/login@v2` **no usa ni contraseña ni secreto**: se autentica con **OIDC** (OpenID Connect federado), por lo que no hay credenciales de Azure de larga duración en GitHub.

### 5.3 Configuración de la confianza OIDC (una sola vez por suscripción)

1. **App Registration** en el tenant de la suscripción (Microsoft Entra ID → Registros de aplicaciones → *Cuentas en este directorio organizativo únicamente*). Anotar el **Id. de cliente (aplicación)**.
2. **Credencial federada** (App Registration → *Certificados y secretos* → *Credenciales federadas* → *+ Agregar credencial*):
   - Escenario: **Acciones de GitHub**
   - Organización `gloria2014`, Repositorio `productora-eventos`, **Tipo de entidad: Rama**, rama `main`
   - Se autogeneran Emisor `https://token.actions.githubusercontent.com`, Audiencia `api://AzureADTokenExchange` y Asunto `repo:gloria2014@<OWNER_ID>/productora-eventos@<REPO_ID>:ref:refs/heads/main`
   > ⚠️ El asunto **inmutable** (con `@ID`) es el formato que emite GitHub para los repositorios creados después del 15-07-2026. Una credencial con el asunto por nombre (`repo:owner/repo:ref:...`) **no coincide** y el pipeline falla en "Login to Azure".
3. **Rol `Contributor`** sobre el *resource group* que contiene la App Service (IAM → *+ Agregar asignación de roles* → Colaborador → miembro = el App Registration).
4. **3 secrets** en el repositorio (Settings → Secrets and variables → Actions): `AZURE_CLIENT_ID_PERSONAL`, `AZURE_TENANT_ID_PERSONAL`, `AZURE_SUBSCRIPTION_ID_PERSONAL`.
5. **Workflow**: `app-name` = nombre del sitio y los 3 `secrets.*_PERSONAL` en `azure/login`.

### 5.4 Tres trampas de Azure que se diagnosticaron en producción

| # | Síntoma | Causa real | Solución |
| :-- | :--- | :--- | :--- |
| 1 | HTTP 503 en todo el sitio, contenedor con "exit code 127" y `syntax error near unexpected token 'do'` | Oryx envuelve el *Startup Command* en comillas simples (`-userStartupCommand '...'`); si el comando **contiene comillas simples**, el `eval` de `init_container.sh` se rompe y no se genera `startup.sh` | Startup Command **sin comillas simples**. Límite duro: **1024 caracteres** |
| 2 | El contenedor no encuentra el intérprete Python | Oryx extrae la app a un `/tmp/<hash>/` **dinámico** y deja las dependencias en `PYTHONPATH`, no en un venv de ruta fija | Usar `python3 scripts/iniciar_nube.py` (no una ruta absoluta a un venv) |
| 3 | HTTP 502 `NOT_FOUND: This model models/gemini-2.5-flash is no longer available to new users` | Los modelos `gemini-2.5-flash`, `gemini-2.5-flash-lite` y `gemini-2.0-flash` fueron **retirados** por Google | `MODELO=gemini-3.5-flash` y `MODELOS_RESPALDO=gemini-3.5-flash-lite,gemini-3.8-flash,gemini-3.1-flash-lite` |

> **Cómo diagnosticar un 503 en App Service Linux** (sin SSH): *Deployment Center → Logs* descarga el zip con `LogFiles/StartupLogs/*_failure.log`, que contiene el `ContainerStream` con el comando real de arranque y el error exacto. También sirve `az webapp log download --log-file <zip>`.

### 5.5 Verificación del despliegue

```bash
curl -s https://<sitio>.azurewebsites.net/salud
# {"ok":true,"servicio":"Productora de Eventos A2A - FastAPI + Consola de Auditoría",
#  "agentes_descubiertos":3,"acceso_protegido":true,"memoria_sqlite_activa":true, ...}
```
Además: `/docs` (Swagger), `/registro`, `/api/trazas`, `/api/scorecard`, `/api/kill-switch`, `/api/memoria` (todas requieren `Authorization: Bearer <TOKEN_ACCESO>`) y el redirect `http→https` (301) automático de App Service.

---

## 6. Ejecución en Una Sola Terminal y Pruebas Reproducibles (Pauta Pág. 4)

### Paso 1: Levantar todos los agentes A2A y el Servicio FastAPI en una sola terminal
```bash
python scripts/iniciar_nube.py
```
Este comando levanta automáticamente en la misma terminal:
- `127.0.0.1:8002` $\rightarrow$ **Agente Banquetería y Pastelería**
- `127.0.0.1:8003` $\rightarrow$ **Agente Musical y DJ de Eventos**
- `127.0.0.1:8004` $\rightarrow$ **Agente Productor de Eventos**
- `127.0.0.1:8007` $\rightarrow$ **Coordinador Principal A2A (Router + Worker ReAct)**
- `127.0.0.1:8000` $\rightarrow$ **Servicio FastAPI Protegido + Canal Web + Consola de Auditoría**

### Paso 2: Ejecutar el Script Automatizado de Evidencias (Base + Ampliaciones)
En otra terminal con el entorno virtual activo, ejecute:
```bash
python scripts/probar_entrega.py
```
Este script ejecuta e imprime las tablas completas de las **6 pruebas obligatorias de la página 4 del PDF** y de las **ampliaciones**:
1. **Seguridad (HTTP 401 + Bloqueo de acción no autorizada por exceso de aforo >200).**
2. **Recorrido 1 (Enrutamiento a `worker_react` + Ciclo ReAct con llamada a herramientas, cotización SQLite, datos de transferencia de la Productora, RAG Documental y condición de parada explícita).**
3. **Recorrido 2 (Enrutamiento a `agente_remoto` + Delegación A2A a Banquetería y Música conservando gramos, factor 2.00 y canciones).**
4. **Fallo controlado / Resiliencia (`simular_fallo` en las 3 APIs del MCP activando la Lista Local de Respaldo de alimentos, bebidas y postres).**
5. **GraphRAG (Recorrido explícito de relaciones del grafo para una Gala Corporativa en invierno con invitados celíacos).**
6. **Servicio desplegado, Registro de Flujos (`GET /registro`), Memoria Persistente SQLite (`GET /api/memoria/{context_id}`) y Scorecard del Auditor (`GET /api/scorecard`).**

### Paso 3: Pruebas por Terminal sin Servidor (Contrato `AGENTS.md`)
```bash
python main.py coordinador "Cotiza el Salón Gran Imperial para 100 invitados" --saltos
python main.py eventos "¿Cuál es la política de cancelación 20 días antes y el costo de descorche?" --saltos
python main.py banquetero "menú de cóctel y bebidas sin alcohol para 30 personas" --saltos
python main.py musica "canciones bailables solo en inglés" --saltos
python main.py coordinador --diagrama
```

### Paso 4: Ejecutar Suite de Evaluación y Golden Set con `pytest`
```bash
pytest -v
```
