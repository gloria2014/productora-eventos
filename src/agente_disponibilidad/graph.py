"""Grafo del Agente de Disponibilidad de Fechas (LangGraph + flujo n8n).

Este agente es el puente A2A hacia un flujo ejecutable en n8n:
    extraer_fecha -> consultar_n8n -> formatear

1. ``extraer_fecha``: detecta la fecha del evento en el texto del usuario.
2. ``consultar_n8n``: encarga al workflow n8n "disponibilidad-fecha" que revise
   feriados de Chile (API Nager.Date) y aplique las reglas de recargo por día.
3. ``formatear``: arma la respuesta con el resultado y el id de ejecución de n8n,
   que sirve como evidencia de que el trabajo se ejecutó en n8n.
"""

from __future__ import annotations

import os
import re
import time
from datetime import date
from typing import TypedDict

import httpx
from dotenv import load_dotenv
from langgraph.graph import END, START, StateGraph

from src.comun.base_datos import registrar_traza, verificar_kill_switch

load_dotenv(override=True)

NOMBRE_AGENTE = "Agente de disponibilidad"
TIMEOUT_N8N_SEGUNDOS = 20.0

_MESES = {
    "enero": 1, "febrero": 2, "marzo": 3, "abril": 4, "mayo": 5, "junio": 6,
    "julio": 7, "agosto": 8, "septiembre": 9, "setiembre": 9, "octubre": 10,
    "noviembre": 11, "diciembre": 12,
}


class EstadoDisponibilidad(TypedDict, total=False):
    texto: str
    fecha: str
    resultado_n8n: dict
    error: str
    respuesta: str


def _url_webhook() -> str:
    return (os.getenv("N8N_WEBHOOK_URL") or "").strip()


def _token_n8n() -> str:
    return (os.getenv("N8N_TOKEN") or "").strip()


def extraer_fecha_texto(texto: str, hoy: date | None = None) -> str | None:
    """Devuelve la fecha del texto en formato AAAA-MM-DD, o None si no hay una fecha válida.

    Acepta ``18-09-2027``, ``18/09/2027``, ``2027-09-18`` y ``18 de septiembre de 2027``.
    Si falta el año se usa el año actual, o el siguiente si la fecha ya pasó.
    """
    hoy = hoy or date.today()
    t = (texto or "").lower()

    candidatos: list[tuple[int, int, int | None]] = []
    if m := re.search(r"\b(\d{4})-(\d{1,2})-(\d{1,2})\b", t):
        candidatos.append((int(m.group(3)), int(m.group(2)), int(m.group(1))))
    if m := re.search(r"\b(\d{1,2})[-/](\d{1,2})(?:[-/](\d{4}))?\b", t):
        candidatos.append((int(m.group(1)), int(m.group(2)), int(m.group(3)) if m.group(3) else None))
    patron_meses = "|".join(_MESES)
    if m := re.search(rf"\b(\d{{1,2}})\s+de\s+({patron_meses})(?:\s+(?:de|del)\s+(\d{{4}}))?", t):
        candidatos.append((int(m.group(1)), _MESES[m.group(2)], int(m.group(3)) if m.group(3) else None))

    for dia, mes, anio in candidatos:
        try:
            if anio is None:
                fecha = date(hoy.year, mes, dia)
                if fecha < hoy:
                    fecha = date(hoy.year + 1, mes, dia)
            else:
                fecha = date(anio, mes, dia)
            return fecha.isoformat()
        except ValueError:
            continue
    return None


async def _nodo_extraer_fecha(estado: EstadoDisponibilidad) -> EstadoDisponibilidad:
    fecha = extraer_fecha_texto(estado.get("texto", ""))
    if not fecha:
        return {"error": "falta_fecha"}
    return {"fecha": fecha}


async def consultar_flujo_n8n(fecha: str, texto: str) -> dict:
    """Encarga al workflow n8n la revisión de la fecha. Lanza RuntimeError con un mensaje de una línea si falla."""
    url = _url_webhook()
    if not url:
        raise RuntimeError("N8N_WEBHOOK_URL no está configurada en .env (flujo disponibilidad-fecha)")
    cabeceras = {"X-Token-N8N": _token_n8n()} if _token_n8n() else {}
    try:
        async with httpx.AsyncClient(timeout=TIMEOUT_N8N_SEGUNDOS) as cliente:
            respuesta = await cliente.post(url, json={"fecha": fecha, "consulta": texto}, headers=cabeceras)
        respuesta.raise_for_status()
        datos = respuesta.json()
    except httpx.TimeoutException:
        raise RuntimeError(
            f"n8n no respondió en {int(TIMEOUT_N8N_SEGUNDOS)} s (flujo disponibilidad-fecha)"
        ) from None
    except httpx.HTTPStatusError as error:
        raise RuntimeError(
            f"n8n devolvió HTTP {error.response.status_code} (flujo disponibilidad-fecha)"
        ) from None
    except (httpx.HTTPError, ValueError) as error:
        detalle = str(error).replace("\n", " ").strip() or type(error).__name__
        raise RuntimeError(f"No se pudo contactar a n8n (flujo disponibilidad-fecha): {detalle}") from None

    # n8n puede responder un objeto o una lista con un objeto.
    if isinstance(datos, list):
        datos = datos[0] if datos else {}
    if not isinstance(datos, dict) or "recargo_pct" not in datos:
        raise RuntimeError("n8n respondió en un formato inesperado (flujo disponibilidad-fecha)")
    return datos


async def _nodo_consultar_n8n(estado: EstadoDisponibilidad) -> EstadoDisponibilidad:
    try:
        resultado = await consultar_flujo_n8n(estado["fecha"], estado.get("texto", ""))
        print(
            f"[N8N] Ejecución {resultado.get('id_ejecucion', '?')} | fecha={estado['fecha']} | "
            f"recargo={resultado.get('recargo_pct')}% | fuente={resultado.get('fuente')}"
        )
        return {"resultado_n8n": resultado}
    except RuntimeError as error:
        print(f"[N8N] Error: {error}")
        return {"error": str(error)}


def _ruta_tras_extraer(estado: EstadoDisponibilidad) -> str:
    return "formatear" if estado.get("error") else "consultar_n8n"


async def _nodo_formatear(estado: EstadoDisponibilidad) -> EstadoDisponibilidad:
    error = estado.get("error")
    if error == "falta_fecha":
        return {
            "respuesta": (
                "Para revisar la disponibilidad necesito la fecha del evento "
                "(por ejemplo 18-09-2027 o 18 de septiembre de 2027)."
            )
        }
    if error:
        return {
            "respuesta": (
                f"Error: {error}. No puedo confirmar feriados ni recargos para esa fecha; "
                "inténtalo nuevamente en unos minutos."
            )
        }

    r = estado.get("resultado_n8n", {})
    if r.get("es_feriado") is None:
        feriado = "No verificado (la API de feriados no respondió)"
    elif r.get("es_feriado"):
        feriado = f"Sí, es feriado en Chile ({r.get('nombre_feriado')})"
    else:
        feriado = "No es feriado en Chile"
    lineas = [
        f"[Flujo n8n disponibilidad-fecha | ejecución {r.get('id_ejecucion', '?')}]",
        f"- Fecha: {r.get('fecha', estado.get('fecha'))} ({r.get('dia_semana', '?')})",
        f"- Feriado: {feriado}",
        f"- Recargo por día: {r.get('recargo_pct', 0)}%",
    ]
    if r.get("observacion"):
        lineas.append(f"- Observación: {r['observacion']}")
    lineas.append(f"- Fuente de feriados: {r.get('fuente', 'desconocida')}")
    return {"respuesta": "\n".join(lineas)}


def _construir_grafo():
    constructor = StateGraph(EstadoDisponibilidad)
    constructor.add_node("extraer_fecha", _nodo_extraer_fecha)
    constructor.add_node("consultar_n8n", _nodo_consultar_n8n)
    constructor.add_node("formatear", _nodo_formatear)
    constructor.add_edge(START, "extraer_fecha")
    constructor.add_conditional_edges(
        "extraer_fecha", _ruta_tras_extraer, {"consultar_n8n": "consultar_n8n", "formatear": "formatear"}
    )
    constructor.add_edge("consultar_n8n", "formatear")
    constructor.add_edge("formatear", END)
    return constructor.compile()


graph = _construir_grafo()


async def responder(texto: str, context_id: str = "cli") -> str:
    """Revisa la fecha del evento mediante el flujo n8n y devuelve el resultado en texto."""
    inicio = time.perf_counter()

    estado_ks = verificar_kill_switch(NOMBRE_AGENTE)
    if estado_ks.get("pausado"):
        mensaje = (
            f"⛔ [Kill Switch Activo] El Agente de disponibilidad está pausado por el Agente Auditor. "
            f"Motivo: {estado_ks.get('motivo')}."
        )
        registrar_traza(
            agente=NOMBRE_AGENTE,
            flujo="kill_switch_bloqueado",
            prompt_entrada=texto,
            respuesta_salida=mensaje,
            context_id=context_id,
            latencia_ms=int((time.perf_counter() - inicio) * 1000),
            severidad_hallazgo="critica",
            detalle_hallazgo="Ejecución detenida por Kill Switch activo",
            estado_final="bloqueado_seguridad",
        )
        return mensaje

    estado = await graph.ainvoke({"texto": texto})
    respuesta = estado.get("respuesta", "")
    error = estado.get("error")
    resultado = estado.get("resultado_n8n") or {}

    registrar_traza(
        agente=NOMBRE_AGENTE,
        flujo="flujo_n8n_disponibilidad",
        prompt_entrada=texto,
        respuesta_salida=respuesta,
        context_id=context_id,
        herramientas=["n8n:disponibilidad-fecha"] if resultado else [],
        latencia_ms=int((time.perf_counter() - inicio) * 1000),
        modelo_usado="sin_llm",
        detalle_hallazgo=f"id_ejecucion_n8n={resultado.get('id_ejecucion')}" if resultado else (error or ""),
        estado_final="completado" if resultado else ("datos_faltantes" if error == "falta_fecha" else "error_n8n"),
    )
    return respuesta


async def saltos(texto: str) -> str:
    """Ejecuta el grafo mostrando los nodos por los que pasa y la ejecución en n8n."""
    total = 0
    async for paso in graph.astream({"texto": texto}, stream_mode="updates"):
        for nodo, actualizacion in paso.items():
            total += 1
            print(f"[{total}] Nodo: {nodo}")
            actualizacion = actualizacion or {}
            if actualizacion.get("fecha"):
                print(f"     fecha detectada: {actualizacion['fecha']}")
            if actualizacion.get("resultado_n8n"):
                r = actualizacion["resultado_n8n"]
                print(f"     -> n8n ejecución {r.get('id_ejecucion', '?')}: recargo {r.get('recargo_pct')}%")
            if actualizacion.get("error"):
                print(f"     error: {actualizacion['error']}")
            if actualizacion.get("respuesta"):
                print(f"     respuesta:\n{actualizacion['respuesta']}")
    return f"Total de saltos: {total}"


def diagrama() -> str:
    """Devuelve la estructura del grafo en Mermaid."""
    return graph.get_graph().draw_mermaid()
