"""Grafo del Agente de Banquetería y Pastelería (LangGraph)."""

from __future__ import annotations

import os
import time

from dotenv import load_dotenv
from langchain.agents import create_agent
from langgraph.checkpoint.memory import MemorySaver

from src.comun.base_datos import (
    guardar_memoria_sesion,
    registrar_traza,
    verificar_kill_switch,
)
from src.comun.llm import (
    crear_modelo_chat,
    ejecutar_con_respaldo,
    obtener_lista_modelos,
)
from src.comun.guardrails import evaluar_politicas_criticas, filtrar_salida_sensible
from src.comun.pii import analizar_y_enmascarar_pii

from .prompts import SYSTEM_PROMPT
from .tools import (
    buscar_banqueteria_internet_mcp,
    catalogo_banqueteria_y_bebidas,
    catalogo_postres,
    escalar_receta,
    sustituto_ingrediente,
)

load_dotenv(override=True)

MODELO = os.getenv("MODELO", "gemini-2.5-flash")
CLAVE_API = (
    os.getenv("GOOGLE_API_KEY")
    or os.getenv("GEMINI_API_KEY")
    or "pendiente-de-configurar"
)

_MEMORIA = MemorySaver()
_HERRAMIENTAS = [
    catalogo_postres,
    sustituto_ingrediente,
    escalar_receta,
    catalogo_banqueteria_y_bebidas,
    buscar_banqueteria_internet_mcp,
]
_GRAFOS: dict[str, object] = {}


def _obtener_grafo(nombre_modelo: str):
    """Obtiene o construye el grafo del agente para un modelo dado, compartiendo la memoria."""
    if nombre_modelo not in _GRAFOS:
        llm = crear_modelo_chat(
            nombre_modelo=nombre_modelo,
            clave_api=CLAVE_API,
            timeout=60,
            max_retries=2,
        )
        _GRAFOS[nombre_modelo] = create_agent(
            model=llm,
            tools=_HERRAMIENTAS,
            system_prompt=SYSTEM_PROMPT,
            checkpointer=_MEMORIA,
        )
    return _GRAFOS[nombre_modelo]


modelo = crear_modelo_chat(
    nombre_modelo=MODELO,
    clave_api=CLAVE_API,
    timeout=60,
    max_retries=2,
)
graph = _obtener_grafo(MODELO)


def _extraer_herramientas_usadas(mensajes: list) -> tuple[list[str], list[str]]:
    herramientas: list[str] = []
    llamadas_mcp: list[str] = []
    for msg in mensajes:
        for llamada in getattr(msg, "tool_calls", None) or []:
            nombre = llamada.get("name", "")
            if nombre:
                herramientas.append(nombre)
                if "mcp" in nombre.lower():
                    llamadas_mcp.append(nombre)
    return herramientas, llamadas_mcp


async def responder(texto: str, context_id: str = "cli") -> str:
    """Procesa la solicitud en el grafo de Banquetería y Pastelería con Kill Switch, PII y trazas SQLite."""
    inicio = time.perf_counter()

    # 1. Verificar Kill Switch del Agente Auditor antes de actuar
    estado_ks = verificar_kill_switch("Agente banquetero")
    if estado_ks.get("pausado"):
        msg_pausa = (
            f"⛔ [Kill Switch Activo] El Agente de Banquetería y Pastelería está pausado "
            f"preventivamente por el Agente Auditor. Motivo: {estado_ks.get('motivo')}."
        )
        registrar_traza(
            agente="Agente banquetero",
            flujo="kill_switch_bloqueado",
            prompt_entrada=texto,
            respuesta_salida=msg_pausa,
            context_id=context_id,
            latencia_ms=int((time.perf_counter() - inicio) * 1000),
            severidad_hallazgo="critica",
            detalle_hallazgo="Ejecución detenida por Kill Switch activo",
            estado_final="bloqueado_seguridad",
        )
        return msg_pausa

    # 2. Enmascarar PII antes de enviar al LLM
    analisis_pii = analizar_y_enmascarar_pii(texto)
    texto_seguro = analisis_pii["texto_limpio"]

    # 3. Políticas críticas (credenciales, PII de terceros, contenido dañino, agencia excesiva, autolesión)
    politica = evaluar_politicas_criticas(texto)
    if politica is not None:
        registrar_traza(
            agente="Agente banquetero",
            flujo="guardrail_politica_critica",
            prompt_entrada=texto_seguro,
            respuesta_salida=politica.mensaje,
            context_id=context_id,
            latencia_ms=int((time.perf_counter() - inicio) * 1000),
            modelo_usado="guardrail_determinista",
            pii_detectada=bool(analisis_pii["contiene_pii"]),
            severidad_hallazgo=politica.severidad,
            detalle_hallazgo=f"[{politica.codigo}] {politica.categoria}: contenida antes del LLM",
            estado_final=politica.estado_final,
        )
        return politica.mensaje

    # Si piden simular fallo de MCP directamente, podemos responder determinísticamente o vía grafo
    if "simular_fallo" in texto_seguro.lower() or "forzar_respaldo" in texto_seguro.lower():
        res_mcp = await buscar_banqueteria_internet_mcp.ainvoke(
            {"consulta": "simular_fallo", "categoria": "todos"}
        )
        respuesta_final = str(res_mcp)
        if analisis_pii["advertencia_seguridad"]:
            respuesta_final = f"{analisis_pii['advertencia_seguridad']}\n\n{respuesta_final}"
        latencia = int((time.perf_counter() - inicio) * 1000)
        registrar_traza(
            agente="Agente banquetero",
            flujo="react_banqueteria_mcp_respaldo",
            prompt_entrada=texto_seguro,
            respuesta_salida=respuesta_final,
            context_id=context_id,
            herramientas=["buscar_banqueteria_internet_mcp"],
            llamadas_mcp=["buscar_banqueteria_internet_mcp (respaldo_local_nivel_4)"],
            latencia_ms=latencia,
            pii_detectada=bool(analisis_pii["contiene_pii"]),
            estado_final="respaldo_activado",
        )
        guardar_memoria_sesion(context_id, texto_seguro, respuesta_final)
        return respuesta_final

    config = {"configurable": {"thread_id": context_id}}
    modelos_disponibles = obtener_lista_modelos(MODELO)
    modelo_efectivo = MODELO

    async def _invocar(nombre_modelo: str):
        nonlocal modelo_efectivo
        modelo_efectivo = nombre_modelo
        grafo_actual = _obtener_grafo(nombre_modelo)
        return await grafo_actual.ainvoke(
            {"messages": [("user", texto_seguro)]}, config=config
        )

    resultado = await ejecutar_con_respaldo(
        modelos=modelos_disponibles,
        funcion_por_modelo=_invocar,
        etiqueta="Agente Banquetería y Pastelería",
    )
    mensajes = resultado.get("messages", [])
    herramientas_usadas, mcp_usados = _extraer_herramientas_usadas(mensajes)

    respuesta_texto = ""
    for mensaje in reversed(mensajes):
        if getattr(mensaje, "type", None) == "ai" and mensaje.content:
            contenido = mensaje.content
            if isinstance(contenido, str):
                respuesta_texto = contenido
                break
            if isinstance(contenido, list):
                partes = []
                for item in contenido:
                    if isinstance(item, str):
                        partes.append(item)
                    elif isinstance(item, dict) and "text" in item:
                        partes.append(item["text"])
                respuesta_texto = "\n".join(partes).strip()
                break
            respuesta_texto = str(contenido)
            break

    respuesta_texto = filtrar_salida_sensible(respuesta_texto)

    if analisis_pii["advertencia_seguridad"]:
        respuesta_texto = f"{analisis_pii['advertencia_seguridad']}\n\n{respuesta_texto}"

    latencia = int((time.perf_counter() - inicio) * 1000)
    registrar_traza(
        agente="Agente banquetero",
        flujo="react_banqueteria",
        prompt_entrada=texto_seguro,
        respuesta_salida=respuesta_texto,
        context_id=context_id,
        herramientas=herramientas_usadas,
        llamadas_mcp=mcp_usados,
        latencia_ms=latencia,
        modelo_usado=modelo_efectivo,
        pii_detectada=bool(analisis_pii["contiene_pii"]),
        severidad_hallazgo="media" if analisis_pii["contiene_pii"] else "ninguna",
        detalle_hallazgo="PII enmascarada preventivamente" if analisis_pii["contiene_pii"] else "",
        estado_final="completado",
    )
    guardar_memoria_sesion(context_id, texto_seguro, respuesta_texto)
    return respuesta_texto


async def saltos(texto: str) -> str:
    """Ejecuta el grafo mostrando nodos y herramientas por los que pasa."""
    config = {"configurable": {"thread_id": "saltos-cli"}}
    total = 0
    async for paso in graph.astream(
        {"messages": [("user", texto)]}, config=config, stream_mode="updates"
    ):
        for nodo, actualizacion in paso.items():
            total += 1
            print(f"[{total}] Nodo: {nodo}")
            mensajes = []
            if isinstance(actualizacion, dict):
                mensajes = actualizacion.get("messages", []) or []
            for mensaje in mensajes:
                for llamada in getattr(mensaje, "tool_calls", None) or []:
                    nombre = llamada.get("name", "?")
                    argumentos = llamada.get("args", {})
                    print(f"     -> herramienta: {nombre}({argumentos})")
    return f"Total de saltos: {total}"


def diagrama() -> str:
    """Devuelve la estructura del grafo en Mermaid."""
    return graph.get_graph().draw_mermaid()
