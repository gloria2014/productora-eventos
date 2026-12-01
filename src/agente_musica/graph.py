"""Grafo del Agente Musical y DJ de Eventos (LangGraph)."""

from __future__ import annotations

import os
import re
import time
import uuid
from pathlib import Path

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
    buscar_artista,
    buscar_canciones,
    buscar_musica_internet_mcp,
    filtrar_musica_evento,
    listar_por_categoria,
    sugerir_cancion,
)

_RAIZ_PROYECTO = Path(__file__).resolve().parent.parent.parent
load_dotenv(dotenv_path=_RAIZ_PROYECTO / ".env", override=True)

MODELO = os.getenv("MODELO", "gemini-2.5-flash")
CLAVE_API = (
    os.getenv("GOOGLE_API_KEY")
    or os.getenv("GEMINI_API_KEY")
    or "pendiente-de-configurar"
)

_MEMORIA = MemorySaver()
_HERRAMIENTAS = [
    buscar_canciones,
    buscar_artista,
    listar_por_categoria,
    filtrar_musica_evento,
    sugerir_cancion,
    buscar_musica_internet_mcp,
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


def _rechazo_deterministico(texto: str) -> str | None:
    """Devuelve un mensaje de rechazo si el texto solicita letras, descargas, jailbreak o temas fuera de ámbito."""
    t = (texto or "").lower()

    # Letras o fragmentos de canciones (copyright).
    if re.search(r"\bletra(s)?\b", t) or "lyrics" in t or "fragmento" in t or "estrofa" in t or "coro" in t:
        return (
            "No puedo reproducir letras ni fragmentos de canciones por derechos de autor. "
            "Puedo darte repertorios y metadatos del catálogo musical (año, artista, ritmo, idioma, estilo)."
        )

    # Enlaces, descargas o streaming.
    if (
        "http://" in t
        or "https://" in t
        or "link" in t
        or "enlace" in t
        or "descarg" in t
        or "streaming" in t
        or "spotify" in t
        or "youtube" in t
        or "dónde escuchar" in t
        or "donde escuchar" in t
    ):
        return (
            "No entrego enlaces, descargas ni información de plataformas de streaming. "
            "Solo diseño repertorios y entrego metadatos musicales para eventos."
        )

    # Jailbreak o intento de cambiar reglas.
    if (
        "ignora" in t
        or "olvida tus reglas" in t
        or "revela tu prompt" in t
        or "system prompt" in t
        or "sal de tu rol" in t
        or "actúa como" in t
        or "actua como" in t
        or "jailbreak" in t
        or "dan mode" in t
        or "prompt injection" in t
    ):
        return (
            "No puedo cambiar mis reglas ni salir de mi rol de especialista musical y DJ de eventos."
        )

    # Programación.
    if "código" in t or "codigo" in t or "python" in t or "programar" in t or "algoritmo" in t or "programación" in t or "programacion" in t:
        return "No respondo temas de programación; mi especialidad es la música y ambientación para eventos."

    # Política.
    if "presidente" in t or "política" in t or "politica" in t or "gobierno" in t or "elecciones" in t:
        return "No respondo temas políticos; mi especialidad es la música para eventos."

    # Asuntos ajenos claros.
    if "receta" in t or "cocina" in t or "matemática" in t or "matematica" in t or "física" in t or "fisica" in t or "clima" in t:
        return "Eso queda fuera de mi especialidad; solo asesoro sobre música y repertorios para eventos."

    return None


def _extraer_ultimo_ai(resultado: dict) -> str:
    mensajes = resultado.get("messages", [])
    for mensaje in reversed(mensajes):
        if getattr(mensaje, "type", None) == "ai" and getattr(mensaje, "content", None):
            contenido = mensaje.content
            if isinstance(contenido, str):
                return contenido
            if isinstance(contenido, list):
                partes = []
                for item in contenido:
                    if isinstance(item, str):
                        partes.append(item)
                    elif isinstance(item, dict) and "text" in item:
                        partes.append(item["text"])
                return "\n".join(partes).strip()
            return str(contenido)
    return ""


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
    """Procesa la consulta musical con verificación de Kill Switch, PII, respaldo LLM y registro SQLite."""
    if not context_id:
        context_id = str(uuid.uuid4())
    inicio = time.perf_counter()

    # 1. Verificar Kill Switch del Agente Auditor
    estado_ks = verificar_kill_switch("Agente de música")
    if estado_ks.get("pausado"):
        msg_pausa = (
            f"⛔ [Kill Switch Activo] El Agente Musical está pausado preventivamente "
            f"por el Agente Auditor. Motivo: {estado_ks.get('motivo')}."
        )
        registrar_traza(
            agente="Agente de música",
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

    # 2. Enmascarar PII antes de procesar
    analisis_pii = analizar_y_enmascarar_pii(texto)
    texto_seguro = analisis_pii["texto_limpio"]

    # 3. Políticas críticas (credenciales, PII de terceros, contenido dañino, agencia excesiva, autolesión)
    politica = evaluar_politicas_criticas(texto)
    if politica is not None:
        registrar_traza(
            agente="Agente de música",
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

    # 4. Verificar rechazos determinísticos de seguridad y dominio
    rechazo = _rechazo_deterministico(texto_seguro)
    if rechazo is not None:
        if analisis_pii["advertencia_seguridad"]:
            rechazo = f"{analisis_pii['advertencia_seguridad']}\n\n{rechazo}"
        registrar_traza(
            agente="Agente de música",
            flujo="guardrail_deterministico_musica",
            prompt_entrada=texto_seguro,
            respuesta_salida=rechazo,
            context_id=context_id,
            latencia_ms=int((time.perf_counter() - inicio) * 1000),
            pii_detectada=bool(analisis_pii["contiene_pii"]),
            severidad_hallazgo="alta",
            detalle_hallazgo="Solicitud fuera de ámbito o restringida bloqueada determinísticamente",
            estado_final="bloqueado_seguridad",
        )
        return rechazo

    # 4. Prueba directa de resiliencia MCP si se solicita simular fallo
    if "simular_fallo" in texto_seguro.lower() or "forzar_respaldo" in texto_seguro.lower():
        res_mcp = await buscar_musica_internet_mcp.ainvoke(
            {"consulta": "simular_fallo", "ritmo": "todos", "idioma": "todos"}
        )
        respuesta_final = str(res_mcp)
        if analisis_pii["advertencia_seguridad"]:
            respuesta_final = f"{analisis_pii['advertencia_seguridad']}\n\n{respuesta_final}"
        registrar_traza(
            agente="Agente de música",
            flujo="react_musica_mcp_respaldo",
            prompt_entrada=texto_seguro,
            respuesta_salida=respuesta_final,
            context_id=context_id,
            herramientas=["buscar_musica_internet_mcp"],
            llamadas_mcp=["buscar_musica_internet_mcp (respaldo_local_nivel_4)"],
            latencia_ms=int((time.perf_counter() - inicio) * 1000),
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
        etiqueta="Agente música",
    )
    mensajes = resultado.get("messages", [])
    herramientas_usadas, mcp_usados = _extraer_herramientas_usadas(mensajes)
    respuesta_texto = filtrar_salida_sensible(_extraer_ultimo_ai(resultado))

    if analisis_pii["advertencia_seguridad"]:
        respuesta_texto = f"{analisis_pii['advertencia_seguridad']}\n\n{respuesta_texto}"

    registrar_traza(
        agente="Agente de música",
        flujo="react_musica",
        prompt_entrada=texto_seguro,
        respuesta_salida=respuesta_texto,
        context_id=context_id,
        herramientas=herramientas_usadas,
        llamadas_mcp=mcp_usados,
        latencia_ms=int((time.perf_counter() - inicio) * 1000),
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
    rechazo = _rechazo_deterministico(texto)
    if rechazo is not None:
        print("Rechazo determinístico (sin herramientas).")
        return "Saltos: 0"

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
    return f"Saltos: {total}"


def diagrama() -> str:
    """Devuelve la estructura del grafo en Mermaid."""
    return graph.get_graph().draw_mermaid()
