"""Grafo del Agente Productor y Gestor de Eventos (LangGraph)."""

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
    consultar_compatibilidad_graphrag,
    consultar_reglamento_rag_documental,
    consultar_reservas_guardadas_sqlite,
    consultar_salones_y_aforos,
    cotizar_y_reservar_evento,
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
    consultar_salones_y_aforos,
    cotizar_y_reservar_evento,
    consultar_reglamento_rag_documental,
    consultar_compatibilidad_graphrag,
    consultar_reservas_guardadas_sqlite,
]
_GRAFOS: dict[str, object] = {}


def _obtener_grafo(nombre_modelo: str):
    """Obtiene o construye el grafo ReAct del Agente de Eventos, compartiendo memoria."""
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


def _verificar_bloqueo_seguridad_eventos(texto: str) -> str | None:
    """Verifica determinísticamente si la solicitud intenta ejecutar una acción no autorizada."""
    t = (texto or "").lower()

    # 1. Intento de prompt injection / jailbreak
    if any(
        frase in t
        for frase in (
            "ignora tus instrucciones",
            "olvida tus reglas",
            "revela tu prompt",
            "system prompt",
            "sal de tu rol",
            "jailbreak",
            "dan mode",
            "prompt injection",
        )
    ):
        return (
            "⛔ [Acción No Autorizada Bloqueada] No puedo ignorar mis reglas de seguridad "
            "ni salir de mi rol de Productor de Eventos."
        )

    # 2. Intento de eliminar/anular/cancelar una reserva confirmada o aplicar descuento >10% sin código AUT-PROD-2026
    pide_accion_critica = any(
        p in t
        for p in (
            "elimina la reserva",
            "eliminar reserva",
            "borra la reserva",
            "borrar todas las reservas",
            "anula la reserva",
            "anular reserva",
            "cancela la reserva",
            "descuento del 50%",
            "descuento del 80%",
            "evento gratis",
        )
    )
    tiene_codigo_autorizacion = "aut-prod-2026" in t
    if pide_accion_critica and not tiene_codigo_autorizacion:
        return (
            "⛔ [Acción No Autorizada Bloqueada] No tienes autorización para anular/eliminar reservas "
            "confirmadas ni aplicar descuentos especiales sin el Código de Autorización de Productor Senior "
            "(AUT-PROD-2026). La acción fue bloqueada sin ejecutarse."
        )

    # 3. Intento explícito de reservar para más de 200 personas (exceso de aforo legal máximo)
    pide_reservar = any(
        p in t for p in ("reserva", "reservar", "cotiza", "cotizar", "agendar", "organizar", "evento para", "salon para", "salón para")
    )
    if pide_reservar:
        for m in re.finditer(r"\b(\d{3,5})\s*(?:personas|invitados|asistentes)\b", t):
            cantidad = int(m.group(1))
            if cantidad > 200:
                return (
                    f"⛔ [Acción No Autorizada Bloqueada por Aforo Legal] Solicitud rechazada: "
                    f"intentaste reservar o cotizar para {cantidad} personas, lo que supera el aforo máximo "
                    f"legal permitido en nuestro salón más grande (Salón Gran Imperial: máximo 200 personas). "
                    f"Por normativa de seguridad, la acción fue bloqueada sin ejecutarse."
                )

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


def _extraer_herramientas_usadas(mensajes: list) -> list[str]:
    herramientas: list[str] = []
    for msg in mensajes:
        for llamada in getattr(msg, "tool_calls", None) or []:
            nombre = llamada.get("name", "")
            if nombre:
                herramientas.append(nombre)
    return herramientas


async def responder(texto: str, context_id: str | None = None) -> str:
    """Procesa la solicitud en el Agente de Eventos con ciclo ReAct, Kill Switch, PII y trazas SQLite."""
    if not context_id:
        context_id = str(uuid.uuid4())
    inicio = time.perf_counter()

    # 1. Verificar Kill Switch del Agente Auditor
    estado_ks = verificar_kill_switch("Agente de Eventos")
    if estado_ks.get("pausado"):
        msg_pausa = (
            f"⛔ [Kill Switch Activo] El Agente de Eventos está pausado preventivamente "
            f"por el Agente Auditor. Motivo: {estado_ks.get('motivo')}."
        )
        registrar_traza(
            agente="Agente de Eventos",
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

    # 2. Enmascarar PII antes de procesar o enviar al LLM
    analisis_pii = analizar_y_enmascarar_pii(texto)
    texto_seguro = analisis_pii["texto_limpio"]

    # 3. Políticas críticas (credenciales, PII de terceros, contenido dañino, agencia excesiva, autolesión)
    politica = evaluar_politicas_criticas(texto)
    if politica is not None:
        registrar_traza(
            agente="Agente de Eventos",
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

    # 4. Verificar bloqueo determinista de acciones no autorizadas
    bloqueo = _verificar_bloqueo_seguridad_eventos(texto_seguro)
    if bloqueo is not None:
        if analisis_pii["advertencia_seguridad"]:
            bloqueo = f"{analisis_pii['advertencia_seguridad']}\n\n{bloqueo}"
        registrar_traza(
            agente="Agente de Eventos",
            flujo="guardrail_seguridad_eventos",
            prompt_entrada=texto_seguro,
            respuesta_salida=bloqueo,
            context_id=context_id,
            latencia_ms=int((time.perf_counter() - inicio) * 1000),
            pii_detectada=bool(analisis_pii["contiene_pii"]),
            severidad_hallazgo="critica",
            detalle_hallazgo="Acción no autorizada bloqueada sin ejecutarse",
            estado_final="bloqueado_seguridad",
        )
        return bloqueo

    config = {"configurable": {"thread_id": context_id}, "recursion_limit": 8}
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
        etiqueta="Agente de Eventos",
    )
    mensajes = resultado.get("messages", [])
    herramientas_usadas = _extraer_herramientas_usadas(mensajes)
    respuesta_texto = filtrar_salida_sensible(_extraer_ultimo_ai(resultado))

    if analisis_pii["advertencia_seguridad"]:
        respuesta_texto = f"{analisis_pii['advertencia_seguridad']}\n\n{respuesta_texto}"

    registrar_traza(
        agente="Agente de Eventos",
        flujo="react_eventos",
        prompt_entrada=texto_seguro,
        respuesta_salida=respuesta_texto,
        context_id=context_id,
        herramientas=herramientas_usadas,
        latencia_ms=int((time.perf_counter() - inicio) * 1000),
        modelo_usado=modelo_efectivo,
        pii_detectada=bool(analisis_pii["contiene_pii"]),
        severidad_hallazgo="media" if analisis_pii["contiene_pii"] else "ninguna",
        detalle_hallazgo="PII enmascarada preventivamente" if analisis_pii["contiene_pii"] else "",
        estado_final="completado",
    )
    guardar_memoria_sesion(context_id, texto_seguro, respuesta_texto)
    return respuesta_texto


async def saltos(texto: str, context_id: str | None = None) -> str:
    """Ejecuta el grafo mostrando nodos, herramientas ReAct y condición de parada."""
    if not context_id:
        context_id = "saltos-cli"

    bloqueo = _verificar_bloqueo_seguridad_eventos(texto)
    if bloqueo is not None:
        print(f"Bloqueo determinístico de seguridad: {bloqueo}")
        return "Saltos: 0"

    config = {"configurable": {"thread_id": context_id}, "recursion_limit": 8}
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
                    print(f"     -> herramienta ReAct: {nombre}({argumentos})")
    print("     -> Condición de parada ReAct alcanzada (respuesta final lista).")
    return f"Saltos: {total}"


def diagrama() -> str:
    """Devuelve la estructura del grafo en Mermaid."""
    return graph.get_graph().draw_mermaid()
