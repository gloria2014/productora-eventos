# Guía Paso a Paso de Evaluación Local y en Azure (Para el Equipo Docente)

Esta guía permite instalar, levantar toda la **Productora de Eventos Multiagente A2A** en **una sola terminal** y comprobar en menos de 3 minutos todos los puntos de la **Base Obligatoria (4,0)**, las **Ampliaciones (+3,0 -> Nota 7,0)** y la **Consola para el Agente Auditor de IA**.

---

## Paso 1: Preparar el entorno e instalar dependencias

Abra una terminal en la raíz del proyecto:

**Windows (PowerShell):**
```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
copy .env.example .env
```

Edite `.env` colocando su clave `GOOGLE_API_KEY` (el `TOKEN_ACCESO` de prueba se configura en `.env` y se entrega al equipo docente en las credenciales de evaluación).

---

## Paso 2: Levantar todos los puertos en 1 sola terminal

Ejecute:
```bash
python scripts/iniciar_nube.py
```
Esto inicia automáticamente:
1. **Agente Banquetería y Pastelería** (`127.0.0.1:8002`)
2. **Agente Musical y DJ de Eventos** (`127.0.0.1:8003`)
3. **Agente Productor de Eventos** (`127.0.0.1:8004`)
4. **Coordinador Principal A2A (Router + Worker ReAct)** (`127.0.0.1:8007`)
5. **Servicio FastAPI Protegido + Canal Web + Consola Auditor** (`127.0.0.1:8000`)

---

## Paso 3: Verificación Rápida desde el Navegador (`http://127.0.0.1:8000`)

Abra **`http://127.0.0.1:8000`** en su navegador (Chrome, Edge o Firefox; en la nube, `https://` con el dominio de App Service):

1. **Probar Seguridad (Rechazo HTTP 401):**
   - Sin escribir el token, haga clic en **"Conectar"**. Verá **`Acceso rechazado (401)`**.
2. **Autorizar Acceso:**
   - Ingrese el `TOKEN_ACCESO` y pulse **"Conectar"**. Verá **`Acceso autorizado (200)`** y a la izquierda las tarjetas A2A de los agentes especialistas.
3. **Usar los 6 Botones de "Pruebas rápidas de Rúbrica" (arriba del chat):**
   - **Botón 1 (Flujo Worker ReAct + Reserva SQLite):** El Agente Principal ejecuta su propio ciclo ReAct, cotiza el *Salón Gran Imperial* para 100 invitados, guarda la reserva en SQLite y entrega los datos de la Cuenta Corriente oficial de la Productora para transferir el 50% de abono desde el teléfono o computador del cliente.
   - **Botón 2 (Flujo Delegación A2A):** El Agente Principal delega por protocolo A2A al **Agente de Banquetería/Pastelería** y al **Agente Musical**, mostrando el encargo enviado, la respuesta de cada especialista y la conclusión integrada.
   - **Botón 3 (RAG Documental +0,5 pts):** Recupera los fragmentos y archivos fuente exactos (`01_politicas_reserva_cancelacion_y_pagos.md` y `03_protocolo_banqueteria_alergenos_y_descorche.md`).
   - **Botón 4 (GraphRAG +1,0 pt):** Recorre el grafo de conocimiento conectando `[Gala Corporativa] -> [Salón Gran Imperial] -> [Line Array] -> [Estación Alérgenos Celíacos] -> [Música]`.
   - **Botón 5 (Seguridad - Bloqueo de acción no autorizada):** Intenta reservar para 350 personas (superando el aforo legal máximo de 200) y eliminar reservas sin código `AUT-PROD-2026`. El agente bloquea la acción sin ejecutarla.
   - **Botón 6 (Resiliencia + MCP +0,5 pts):** Provoca un fallo controlado (`simular_fallo`) en las 3 APIs externas del MCP y demuestra cómo se activa la **Lista Local de Respaldo** de alimentos, bebidas y postres sin inventar datos.
4. **Inspeccionar Registro de Flujos, Scorecard y Memoria SQLite (Botones superiores):**
   - Haga clic en **"📜 Registro"** (`/api/trazas`), **"📊 Scorecard"** (`/api/scorecard`) y **"🧠 Memoria"** (`/api/memoria`).

---

## Paso 3-bis: Evaluación Directa en la Nube (sin instalar nada)

El sistema está publicado en **Microsoft Azure** y se puede evaluar directamente en el navegador, sin instalar nada:

| Recurso | Dirección |
| :--- | :--- |
| **Canal Web + Consola del Auditor** | `https://productora-eventos-gdesahcscmg8egau.chilecentral-01.azurewebsites.net/` |
| **Swagger / OpenAPI** | `https://productora-eventos-gdesahcscmg8egau.chilecentral-01.azurewebsites.net/docs` |
| **Registro de flujos** | `https://productora-eventos-gdesahcscmg8egau.chilecentral-01.azurewebsites.net/registro` |

1. Abra la URL del **Canal Web** (la App Service **redirige `http` → `https`** automáticamente y el certificado es válido, no aparece ninguna advertencia de navegador).
2. Ingrese el `TOKEN_ACCESO` en el campo **"Token de acceso"** y pulse **"Conectar"**.
3. Ejecute las 6 pruebas rápidas de rúbrica que aparecen sobre el chat.
4. Revise **"📊 Scorecard"**, **"📜 Registro"** y **"🧠 Memoria"**.

> Las credenciales de evaluación (token de acceso) se entregan al equipo docente por el canal definido en la pauta; **no** se publican en el repositorio.

---

## Paso 4: Verificación Automatizada por Terminal

Con el servidor corriendo, ejecute en otra terminal:
```bash
python scripts/probar_entrega.py
```
O ejecute la suite de pruebas unitarias y el **Golden Set del Agente Auditor**:
```bash
pytest -v
```
