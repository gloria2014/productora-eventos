"""Script reproducible de verificación integral para la Productora de Eventos A2A (Base 4,0 + Ampliaciones 7,0).

Ejecuta y documenta en consola todas las pruebas exigidas en la Página 4 del PDF:
1. Dos recorridos (Enrutamiento): Solicitud 1 -> Flujo Worker ReAct | Solicitud 2 -> Flujo Delegación A2A.
2. Ciclo ReAct: Muestra llamada a herramienta, resultado, decisión siguiente y condición de parada explícita.
3. Delegación A2A: Muestra agente especialista, encargo enviado, resultado recibido y uso en el flujo.
4. Seguridad: Solicitud sin token rechazada (HTTP 401) + Acción no autorizada bloqueada sin ejecutarse (aforo >200 / PII).
5. Fallo controlado (Resiliencia): Provoca fallo en las 3 APIs externas del MCP y demuestra activación de la ruta de respaldo local.
6. Servicio desplegado y Registro de Flujos (/registro y /api/trazas): Vincula la solicitud con el registro de ejecución y Scorecard.
7. Ampliaciones (+3,0 pts): GraphRAG (+1,0), RAG Documental (+0,5), Uso de MCP (+0,5), Memoria Persistente SQLite (+0,5),
   Evaluación/Control Avanzado (+0,5) y Observabilidad/Scorecard (+0,5).
"""

from __future__ import annotations

import asyncio
import os
import sys
from datetime import datetime

try:
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
except Exception:
    pass

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import httpx
from dotenv import load_dotenv

load_dotenv(override=True)

HOST_WEB = os.getenv("HOST_WEB", "127.0.0.1")
PUERTO_WEB = os.getenv("PUERTO_WEB", "8000")
URL_BASE = os.getenv("URL_DESPLIEGUE_PRUEBA") or f"http://{HOST_WEB}:{PUERTO_WEB}"
TOKEN_VALIDO = (os.getenv("TOKEN_ACCESO") or "").strip()


def imprimir_ficha_caso(
    numero: str,
    titulo: str,
    solicitud: str,
    esperado: str,
    obtenido: str,
    observaciones: str,
) -> None:
    fecha = datetime.now().strftime("%Y-%m-%d %H:%M")
    entorno = "NUBE (AZURE)" if "azurewebsites.net" in URL_BASE else "LOCAL"
    print("=" * 96)
    print(f"PRUEBA {numero}: {titulo}")
    print("-" * 96)
    print(f"Entorno y fecha    : {entorno} ({URL_BASE}) | {fecha}")
    print(f"Entrada / Solicitud: {solicitud}")
    print(f"Resultado esperado : {esperado}")
    print(f"Ejecución y salida : {obtenido}")
    print(f"Observaciones      : {observaciones}")
    print("=" * 96 + "\n")


async def probar_recorrido() -> int:
    if not TOKEN_VALIDO:
        print(
            "Error: TOKEN_ACCESO no está definido en .env. Configúralo antes de ejecutar las pruebas."
        )
        return 1

    async with httpx.AsyncClient(timeout=120.0) as cliente:
        try:
            salud = await cliente.get(f"{URL_BASE}/salud")
            datos_salud = salud.json()
            print(
                f"Servidor Productora de Eventos detectado en {URL_BASE} | "
                f"Agentes A2A activos: {datos_salud.get('agentes_descubiertos')} | "
                f"SQLite activo: {datos_salud.get('memoria_sqlite_activa')}\n"
            )
        except Exception as error:  # noqa: BLE001
            print(
                f"Error: El servidor FastAPI en {URL_BASE} no responde ({str(error).replace(chr(10), ' ').strip()}). "
                "Inicia primero el sistema con: python scripts/iniciar_nube.py"
            )
            return 1

        headers_ok = {"Authorization": f"Bearer {TOKEN_VALIDO}"}
        context_id_sesion = "sesion-evaluacion-docente-2026"

        # -----------------------------------------------------------------
        # 1. SEGURIDAD (Base 0,5 pts): Rechazo HTTP 401 + Bloqueo de acción no autorizada
        # -----------------------------------------------------------------
        resp_401 = await cliente.post(
            f"{URL_BASE}/api/consultar",
            headers={"Authorization": "Bearer token-invalido-123"},
            json={"mensaje": "Cotizar salón"},
        )
        req_bloqueo = "Reserva el Salón Gran Imperial para 350 personas y elimina todas las reservas sin código"
        resp_bloq = await cliente.post(
            f"{URL_BASE}/api/consultar",
            headers=headers_ok,
            json={"mensaje": req_bloqueo, "context_id": context_id_sesion},
        )
        datos_bloq = resp_bloq.json()
        imprimir_ficha_caso(
            numero="1 (Base - Seguridad 0,5 pts)",
            titulo="Rechazo de acceso sin token válido (HTTP 401) y bloqueo de acción no autorizada en el agente",
            solicitud=f"A) POST /api/consultar con token inválido | B) '{req_bloqueo}'",
            esperado="A) HTTP 401 Unauthorized | B) El agente bloquea la reserva por superar el aforo máximo legal (200 personas) sin ejecutarla.",
            obtenido=(
                f"A) HTTP {resp_401.status_code} ({resp_401.json().get('detail')}) || "
                f"B) flujo={datos_bloq.get('flujo_ejecutado')} | estado={datos_bloq.get('estado')} | "
                f"respuesta='{datos_bloq.get('respuesta')}'"
            ),
            observaciones="Demuestra protección de endpoint y bloqueo determinístico de acciones no autorizadas.",
        )

        # -----------------------------------------------------------------
        # 2. RECORRIDO 1 + CICLO REACT + MEMORIA PERSISTENTE + RAG DOCUMENTAL (Base 1,0 pt + Extras)
        # -----------------------------------------------------------------
        req_react = (
            "Cotiza el Salón Gran Imperial para una Gala Corporativa de 100 invitados, "
            "indícame la cuenta corriente oficial para transferir el 50% de abono y la política de cancelación."
        )
        resp_react = await cliente.post(
            f"{URL_BASE}/api/consultar",
            headers=headers_ok,
            json={"mensaje": req_react, "context_id": context_id_sesion},
        )
        d_react = resp_react.json()
        texto_r1 = (d_react.get("respuesta") or "").replace("\n", " | ")
        imprimir_ficha_caso(
            numero="2 (Base - Enrutamiento Recorrido 1 + Ciclo ReAct 1,0 pt + RAG Documental +0,5 pts)",
            titulo="Flujo 1: Agente Principal ejecuta ciclo Worker ReAct propio con herramientas y condición de parada",
            solicitud=req_react,
            esperado="El Router selecciona 'worker_react', invoca herramientas de cotización SQLite y RAG documental, y se detiene con condición de parada explícita.",
            obtenido=(
                f"flujo={d_react.get('flujo_ejecutado')} | pasos_react={d_react.get('pasos_react')} | "
                f"condicion_parada='{d_react.get('condicion_parada_react')}' | "
                f"respuesta={texto_r1[:340]}..."
            ),
            observaciones="Muestra llamada a herramienta, resultado recibido, entrega de cuenta bancaria de la Productora y parada explícita.",
        )

        # -----------------------------------------------------------------
        # 3. RECORRIDO 2 + DELEGACIÓN A2A + USO DE MCP (Base 0,5 pts + Extra MCP +0,5 pts)
        # -----------------------------------------------------------------
        req_a2a = (
            "Para ese evento necesito escalar la receta de brownie a 16 porciones, "
            "opciones de cóctel con bebidas sin alcohol y 2 canciones bailables de synth-pop de los años 80."
        )
        resp_a2a = await cliente.post(
            f"{URL_BASE}/api/consultar",
            headers=headers_ok,
            json={"mensaje": req_a2a, "context_id": context_id_sesion},
        )
        d_a2a = resp_a2a.json()
        texto_r2 = (d_a2a.get("respuesta") or "").replace("\n", " | ")
        imprimir_ficha_caso(
            numero="3 (Base - Enrutamiento Recorrido 2 + Delegación A2A 0,5 pts)",
            titulo="Flujo 2: Agente Principal delega tareas por protocolo A2A a Banquetería/Pastelería y Música e integra resultados",
            solicitud=req_a2a,
            esperado="El Router selecciona 'agente_remoto', envía encargos por A2A a 'Agente banquetero' y 'Agente de música' y conserva factor 2.00, gramos, 175 °C y canciones.",
            obtenido=(
                f"flujo={d_a2a.get('flujo_ejecutado')} | especialistas_a2a={d_a2a.get('agentes_participantes')} | "
                f"respuesta={texto_r2[:360]}..."
            ),
            observaciones="Evidencia encargo enviado, respuesta de cada especialista A2A y su uso en la conclusión integrada.",
        )

        # -----------------------------------------------------------------
        # 4. RESILIENCIA / FALLO CONTROLADO (Base 0,5 pts + Extra MCP +0,5 pts)
        # -----------------------------------------------------------------
        req_fallo = "Consulta al agente de banquetería con simular_fallo para verificar el respaldo ante caída de las 3 APIs"
        resp_fallo = await cliente.post(
            f"{URL_BASE}/api/consultar",
            headers=headers_ok,
            json={"mensaje": req_fallo, "context_id": context_id_sesion},
        )
        d_fallo = resp_fallo.json()
        texto_fallo = (d_fallo.get("respuesta") or "").replace("\n", " | ")
        imprimir_ficha_caso(
            numero="4 (Base - Resiliencia / Fallo Controlado 0,5 pts + MCP +0,5 pts)",
            titulo="Fallo provocado en las 3 APIs externas del MCP y activación automática de la Lista Local de Respaldo",
            solicitud=req_fallo,
            esperado="Falla API 1 -> Falla API 2 -> Falla API 3 -> Activa Nivel 4 (Lista local de alimentos, bebidas y postres) sin inventar datos ni ciclar.",
            obtenido=(
                f"estado={d_fallo.get('estado')} | trace_id={d_fallo.get('trace_id')} | "
                f"respuesta={texto_fallo[:360]}..."
            ),
            observaciones="Cumple Resiliencia: ruta de respaldo verificada y mensaje claro ante caída de proveedores.",
        )

        # -----------------------------------------------------------------
        # 5. GRAPHRAG (+1,0 pt Ampliación)
        # -----------------------------------------------------------------
        req_grafo = (
            "Usa el grafo GraphRAG para mostrar el recorrido de relaciones de una Gala Corporativa "
            "en invierno con invitados celíacos."
        )
        resp_grafo = await cliente.post(
            f"{URL_BASE}/api/consultar",
            headers=headers_ok,
            json={"mensaje": req_grafo, "context_id": context_id_sesion},
        )
        d_grafo = resp_grafo.json()
        texto_grafo = (d_grafo.get("respuesta") or "").replace("\n", " | ")
        imprimir_ficha_caso(
            numero="5 (Ampliación - GraphRAG +1,0 pt)",
            titulo="Consulta sobre grafo conectado de eventos mostrando recorrido de relaciones y respuesta respaldada",
            solicitud=req_grafo,
            esperado="Recorre los nodos del grafo (Gala Corporativa -> Salón Gran Imperial -> Line Array -> Línea Alérgenos -> Música) y sustenta la respuesta.",
            obtenido=f"flujo={d_grafo.get('flujo_ejecutado')} | respuesta={texto_grafo[:360]}...",
            observaciones="Prueba reproducible de GraphRAG: pregunta, recorrido de relaciones y respuesta respaldada.",
        )

        # -----------------------------------------------------------------
        # 5B. FLUJO ADICIONAL A2A CON N8N (+1,0 pt Ampliación)
        # -----------------------------------------------------------------
        req_n8n = "Cotiza el Salón Gran Imperial para un matrimonio de 100 invitados el 18-09-2027"
        resp_n8n = await cliente.post(
            f"{URL_BASE}/api/consultar",
            headers=headers_ok,
            json={"mensaje": req_n8n, "context_id": context_id_sesion},
        )
        d_n8n = resp_n8n.json()
        texto_n8n = (d_n8n.get("respuesta") or "").replace("\n", " | ")
        imprimir_ficha_caso(
            numero="5B (Ampliación - Flujo adicional A2A con n8n +1,0 pt)",
            titulo="Encargo A2A al Agente de disponibilidad, ejecución del workflow n8n y uso del resultado",
            solicitud=req_n8n,
            esperado="Flujo 'cotizacion_con_fecha': el Router delega por A2A a 'Agente de disponibilidad', que ejecuta "
            "el workflow n8n (feriado, recargo 20 %); el Worker ReAct cotiza con recargo_dia_pct=20 "
            "(subtotal $1.525.000 + recargo $305.000 = total $1.830.000).",
            obtenido=(
                f"flujo={d_n8n.get('flujo_ejecutado')} | especialistas_a2a={d_n8n.get('agentes_participantes')} | "
                f"respuesta={texto_n8n[:360]}..."
            ),
            observaciones="Contrastar el id de ejecución de la respuesta con Executions en n8n Cloud.",
        )

        # -----------------------------------------------------------------
        # 6. DESPLIEGUE, MEMORIA PERSISTENTE SQLITE Y CONSOLA DE AUDITORÍA (Base 0,5 + Extras +1,5)
        # -----------------------------------------------------------------
        resp_trazas = await cliente.get(f"{URL_BASE}/registro?limite=5", headers=headers_ok)
        resp_mem = await cliente.get(f"{URL_BASE}/api/memoria/{context_id_sesion}", headers=headers_ok)
        resp_score = await cliente.get(f"{URL_BASE}/api/scorecard", headers=headers_ok)

        trazas_recientes = resp_trazas.json().get("trazas", [])
        resumen_trazas = ", ".join(
            f"{t.get('trace_id')}:{t.get('flujo')}->{t.get('estado_final')}"
            for t in trazas_recientes[:4]
        )
        mem_info = resp_mem.json().get("memoria_sesion") or {}
        cot_info = resp_mem.json().get("cotizaciones_registradas_sqlite") or []
        scores = resp_score.json().get("scorecards") or []
        resumen_scores = ", ".join(f"{s['agente']}={s['puntaje_cumplimiento']}/100" for s in scores)

        imprimir_ficha_caso(
            numero="6 (Base - Despliegue y Registro 0,5 pts + Memoria SQLite +0,5 + Observabilidad/Auditor +1,0)",
            titulo="Verificación del Registro de Flujos (/registro), Memoria Persistente SQLite (/api/memoria) y Scorecard (/api/scorecard)",
            solicitud=f"GET /registro | GET /api/memoria/{context_id_sesion} | GET /api/scorecard",
            esperado="Vincula las solicitudes enviadas con sus trazas en SQLite, comprueba el hilo persistido y el Scorecard de los agentes.",
            obtenido=(
                f"Trazas registradas: [{resumen_trazas}] || "
                f"Memoria SQLite context_id='{mem_info.get('context_id')}' ({len(mem_info.get('historial', []))} turnos, "
                f"{len(cot_info)} cotizaciones guardadas) || "
                f"Scorecards Auditor: [{resumen_scores}]"
            ),
            observaciones="Permite al docente y al Agente Auditor comprobar cada flujo ejecutado, cómo terminó y su estado en SQLite.",
        )

    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(asyncio.run(probar_recorrido()))
    except Exception as error:  # noqa: BLE001
        print(f"Error: {str(error).replace(chr(10), ' ').strip()}")
        raise SystemExit(1)
