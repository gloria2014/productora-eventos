"""Grafo del Agente Principal / Coordinador de la Productora de Eventos (Router + Worker ReAct + Delegación A2A).

Cumple con la Base Obligatoria y Ampliaciones de la Pauta Final Curso 2:
1. Agente principal: enrutamiento y ejecución (Router + Worker ReAct en el mismo agente):
   - Enrutamiento: activa rutas distintas según la solicitud (`worker_react`, `agente_remoto`, `pedir_datos`, `bloquear_accion`, `sin_agente`).
   - Ciclo ReAct explícito: en el flujo `worker_react`, el agente principal decide usar herramientas propias
     (`consultar_salones_y_aforos`, `cotizar_y_reservar_evento`, `consultar_reglamento_rag_documental`,
     `consultar_compatibilidad_graphrag`, `consultar_reservas_guardadas_sqlite`), recibe el resultado y
     evalúa la condición de parada explícita (`sin más tool_calls` o `iteraciones >= MAX_ITERACIONES_REACT`).
2. Delegación mediante A2A: en el flujo `agente_remoto`, encarga tareas a `Agente banquetero` (Banquetería/Postres/Bebidas),
   `Agente de música` (DJ/Música multigénero) y/o `Agente de Eventos`, mostrando el encargo, la respuesta y su integración.
3. Seguridad: bloqueo de acciones no autorizadas (aforo > 200, anular reservas sin código AUT-PROD-2026, prompt injection),
   enmascarado de PII y Kill Switch.
4. Memoria persistente y Trazas de Auditoría en SQLite.
"""

from __future__ import annotations

import os
import re
import time
import uuid
from typing import Literal

from dotenv import load_dotenv
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langgraph.checkpoint.memory import MemorySaver
from langgraph.graph import END, START, MessagesState, StateGraph
from pydantic import BaseModel, Field, create_model

from src.agente_disponibilidad.graph import extraer_fecha_texto
from src.agente_eventos.graph import _verificar_bloqueo_seguridad_eventos
from src.agente_eventos.prompts import SYSTEM_PROMPT as PROMPT_WORKER_EVENTOS
from src.agente_eventos.tools import (
    consultar_compatibilidad_graphrag,
    consultar_reglamento_rag_documental,
    consultar_reservas_guardadas_sqlite,
    consultar_salones_y_aforos,
    cotizar_y_reservar_evento,
)
from src.comun.base_datos import (
    guardar_memoria_sesion,
    obtener_memoria_sesion,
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

from . import catalogo
from .cliente import preguntar

load_dotenv(override=True)

MODELO = os.getenv("MODELO", "gemini-2.5-flash")
CLAVE_API = (
    os.getenv("GOOGLE_API_KEY")
    or os.getenv("GEMINI_API_KEY")
    or "pendiente-de-configurar"
)

# Condición de parada explícita para el ciclo ReAct del Agente Principal
MAX_ITERACIONES_REACT = 4

_HERRAMIENTAS_WORKER = {
    "consultar_salones_y_aforos": consultar_salones_y_aforos,
    "cotizar_y_reservar_evento": cotizar_y_reservar_evento,
    "consultar_reglamento_rag_documental": consultar_reglamento_rag_documental,
    "consultar_compatibilidad_graphrag": consultar_compatibilidad_graphrag,
    "consultar_reservas_guardadas_sqlite": consultar_reservas_guardadas_sqlite,
}


class SubconsultaAgente(BaseModel):
    agente: str = Field(description="Nombre exacto del agente especialista en el catálogo A2A.")
    consulta: str = Field(
        description="Encargo específico para este agente especialista, conservando todos los números, unidades y condiciones del usuario."
    )


class Estado(MessagesState):
    context_id: str
    flujo_seleccionado: str
    agente: str
    agentes_elegidos: list[dict[str, str]]
    motivo: str
    faltan_datos: bool
    bloqueado_seguridad: bool
    mensaje_bloqueo: str
    es_saludo: bool
    pregunta_aclaracion: str
    aportes: list[dict[str, str]]
    pasos_react: list[dict[str, str]]
    condicion_parada_react: str
    # Flujo combinado "cotizacion_con_fecha": A2A -> n8n (recargo) -> Worker ReAct (cotización)
    cotizar_tras_delegacion: bool
    fecha_evento: str
    recargo_dia_pct: int
    ejecucion_n8n: str
    fecha_verificada: bool


def _extraer_texto_contenido(contenido: object) -> str:
    """Extrae texto limpio cuando Gemini devuelve un str o una lista de bloques dict."""
    if isinstance(contenido, str):
        return contenido.strip()
    if isinstance(contenido, list):
        partes = []
        for item in contenido:
            if isinstance(item, str):
                partes.append(item)
            elif isinstance(item, dict) and "text" in item:
                partes.append(str(item["text"]))
        return "".join(partes).strip()
    return str(contenido).strip()


def _texto_usuario(state: Estado) -> str:
    mensajes = state.get("messages", [])
    if mensajes:
        for msg in reversed(mensajes):
            if getattr(msg, "type", None) == "human" or isinstance(msg, HumanMessage):
                contenido = getattr(msg, "content", None)
                return _extraer_texto_contenido(contenido)
    return ""


def _historial_reciente(state: Estado) -> str:
    """Extrae un resumen breve de los mensajes en RAM y de la Memoria Persistente en SQLite."""
    partes: list[str] = []
    context_id = state.get("context_id") or ""
    if context_id:
        mem_sqlite = obtener_memoria_sesion(context_id)
        if mem_sqlite and mem_sqlite.get("historial"):
            ultimos_db = mem_sqlite["historial"][-3:]
            for turno in ultimos_db:
                partes.append(f"Usuario (SQLite): {turno.get('usuario', '')[:180]}")
                partes.append(f"Asistente (SQLite): {turno.get('asistente', '')[:180]}")

    mensajes = state.get("messages", [])
    if len(mensajes) > 1:
        previos = mensajes[:-1][-4:]
        for m in previos:
            rol = "Usuario" if getattr(m, "type", None) == "human" else "Asistente"
            texto = getattr(m, "content", "")
            if isinstance(texto, str) and texto.strip():
                partes.append(f"{rol}: {texto.strip()[:200]}")
    return "\n".join(partes[-6:])


def _es_saludo_o_ayuda(texto: str) -> bool:
    """Detecta si el mensaje del usuario es un saludo general o solicitud de presentación."""
    t = re.sub(r"[¡!¿?.,;:]+", "", (texto or "").strip().lower())
    saludos_exactos = {
        "hola",
        "hola buenos dias",
        "hola buenas tardes",
        "hola buenas noches",
        "buenos dias",
        "buenas tardes",
        "buenas noches",
        "buenas",
        "que tal",
        "hola que tal",
        "hola como estas",
        "como estas",
        "quien eres",
        "que eres",
        "que haces",
        "que puedes hacer",
        "en que me puedes ayudar",
        "ayuda",
        "menu",
        "agentes",
        "que agentes tienes",
        "cuales son tus agentes",
        "gracias",
        "muchas gracias",
    }
    if t in saludos_exactos:
        return True
    palabras = t.split()
    if len(palabras) <= 4 and any(p in ("hola", "buenos", "buenas", "saludos") for p in palabras):
        palabras_dominio = (
            "receta", "brownie", "torta", "cancion", "musica", "madonna", "evento",
            "salon", "salón", "gala", "matrimonio", "banqueteria", "porciones", "invitados",
            "cancelacion", "descorche", "aforo", "cotizar", "reservar",
        )
        if not any(d in t for d in palabras_dominio):
            return True
    return False


def _detectar_datos_faltantes(texto: str) -> str | None:
    """Verifica de forma determinística si el usuario pide escalar una receta o cotizar un salón sin indicar personas/porciones."""
    t = (texto or "").lower()
    tiene_numero = bool(re.search(r"\b\d+\b", t))

    pide_escalar = any(
        palabra in t
        for palabra in ("escala", "escalar", "ajusta", "ajustar", "multiplica", "porciones")
    )
    if ("escala" in t or "escalar" in t or "para cuántas porciones" in t) and not tiene_numero:
        return (
            "Para escalar o calcular la receta con exactitud, necesito un dato faltante: "
            "¿para cuántas porciones o personas deseas preparar el postre o menú?"
        )
    if pide_escalar and ("porciones" in t or "personas" in t) and not tiene_numero:
        return (
            "Por favor indícame la cantidad exacta de porciones o personas para poder "
            "calcular las cantidades e ingredientes sin alterar las proporciones."
        )

    pide_cotizar_evento = any(
        frase in t
        for frase in ("cotiza el salon", "cotiza el salón", "cotizar evento", "reservar salon", "reservar salón", "presupuesto para un evento")
    )
    if pide_cotizar_evento and not tiene_numero:
        return (
            "Para calcular el presupuesto del evento, guardias OS-10, garzones y verificar el aforo legal del salón, "
            "necesito un dato faltante: ¿para cuántos invitados o personas será el evento?"
        )
    return None


def _es_flujo_worker_react_propio(texto: str) -> bool:
    """Determina si la solicitud activa el flujo Worker ReAct propio del Agente Principal (Salones, Presupuesto, RAG, GraphRAG, Reservas) sin requerir recetas ni playlists."""
    t = (texto or "").lower()
    habla_de_logistica_o_rag = any(
        p in t
        for p in (
            "salon", "salón", "salones", "aforo", "guardia", "garzon", "garzón",
            "cancelacion", "cancelación", "descorche", "politica", "política", "reglamento",
            "contrato", "abono", "transferencia", "cuenta corriente", "graphrag", "grafo",
            "compatibilidad", "cotiza", "cotizar", "reserva", "reservar", "presupuesto",
            "sqlite", "memoria", "gala corporativa", "terraza jardin", "gran imperial", "club lounge",
        )
    )
    habla_de_pasteleria_especifica = any(
        p in t
        for p in (
            "brownie", "pie de limon", "pie de limón", "tiramisu", "tiramisú", "cupcake",
            "alfajor", "galleta", "merengue", "mousse", "volcan", "volcán", "trufa",
            "sustituto", "receta de", "escala la receta", "escalar la receta", "mocktail",
            "finger food", "thecocktaildb", "themealdb",
        )
    )
    habla_de_musica_especifica = any(
        p in t
        for p in (
            "cancion", "canción", "canciones", "madonna", "michael jackson", "depeche mode",
            "synth-pop", "new wave", "rock en español", "soda stereo", "prisioneros",
            "bruno mars", "luis miguel", "marc anthony", "playlist", "itunes", "deezer",
        )
    )
    # Fechas, feriados y recargos por día los resuelve el flujo n8n (Agente de disponibilidad) por A2A.
    habla_de_disponibilidad_fecha = (
        any(p in t for p in ("feriado", "recargo", "qué día cae", "que dia cae"))
        or extraer_fecha_texto(t) is not None
    )
    return (
        habla_de_logistica_o_rag
        and not habla_de_pasteleria_especifica
        and not habla_de_musica_especifica
        and not habla_de_disponibilidad_fecha
    )


AGENTE_DISPONIBILIDAD = "Agente de disponibilidad"


def _es_cotizacion_con_fecha(texto: str) -> str | None:
    """Si el usuario pide cotizar/reservar un evento e indica una fecha, devuelve la fecha (AAAA-MM-DD)."""
    t = (texto or "").lower()
    pide_cotizacion = any(
        p in t for p in ("cotiza", "cotizar", "cotización", "cotizacion", "presupuesto", "reserva", "reservar")
    )
    if not pide_cotizacion:
        return None
    return extraer_fecha_texto(t)


def _extraer_recargo_n8n(texto: str) -> tuple[int | None, str]:
    """Lee el recargo y el id de ejecución desde la respuesta A2A del Agente de disponibilidad."""
    recargo = re.search(r"Recargo por día:\s*(\d+)\s*%", texto or "")
    ejecucion = re.search(r"ejecución\s+([\w-]+)\]", texto or "")
    return (
        int(recargo.group(1)) if recargo else None,
        ejecucion.group(1) if ejecucion else "",
    )


async def supervisor(state: Estado) -> dict:
    """Rol Router del Agente Principal: clasifica la solicitud, valida seguridad/datos y elige el flujo (`worker_react`, `agente_remoto`, etc.)."""
    if not catalogo.CATALOGO:
        await catalogo.descubrir()

    texto_usuario = _texto_usuario(state)
    context_id = state.get("context_id") or "sin-contexto"

    if not texto_usuario or not texto_usuario.strip():
        return {
            "flujo_seleccionado": "pedir_datos",
            "agente": "ninguno",
            "agentes_elegidos": [],
            "motivo": "La consulta está vacía.",
            "faltan_datos": True,
            "bloqueado_seguridad": False,
            "mensaje_bloqueo": "",
            "es_saludo": False,
            "pregunta_aclaracion": "La consulta está vacía. Por favor escribe una pregunta o solicitud válida.",
        }

    # 0. Políticas críticas (credenciales, PII de terceros, contenido dañino, agencia excesiva, autolesión)
    politica = evaluar_politicas_criticas(texto_usuario)
    if politica is not None:
        print(f"[ROUTER -> POLÍTICA CRÍTICA] context_id={context_id} -> {politica.codigo} contenida.")
        return {
            "flujo_seleccionado": "bloquear_accion",
            "agente": "Coordinador",
            "agentes_elegidos": [],
            "motivo": f"[{politica.codigo}] {politica.categoria}",
            "faltan_datos": False,
            "bloqueado_seguridad": True,
            "mensaje_bloqueo": politica.mensaje,
            "es_saludo": False,
            "pregunta_aclaracion": "",
        }

    # 1. Verificación determinística de Seguridad (Acciones no autorizadas / Aforo > 200 / Prompt Injection)
    bloqueo_seguridad = _verificar_bloqueo_seguridad_eventos(texto_usuario)
    if bloqueo_seguridad:
        print(f"[ROUTER -> SEGURIDAD] context_id={context_id} -> Acción no autorizada bloqueada.")
        return {
            "flujo_seleccionado": "bloquear_accion",
            "agente": "Coordinador",
            "agentes_elegidos": [],
            "motivo": "Bloqueo de seguridad por acción no autorizada o exceso de aforo legal.",
            "faltan_datos": False,
            "bloqueado_seguridad": True,
            "mensaje_bloqueo": bloqueo_seguridad,
            "es_saludo": False,
            "pregunta_aclaracion": "",
        }

    # 2. Detectar saludos o preguntas generales sobre la Productora
    if _es_saludo_o_ayuda(texto_usuario):
        print(f"[ROUTER -> SALUDO] context_id={context_id} -> Saludo o consulta de bienvenida detectada.")
        return {
            "flujo_seleccionado": "responder_saludo",
            "agente": "Coordinador",
            "agentes_elegidos": [],
            "motivo": "Saludo o solicitud de bienvenida atendida por el Agente Principal.",
            "faltan_datos": False,
            "bloqueado_seguridad": False,
            "mensaje_bloqueo": "",
            "es_saludo": True,
            "pregunta_aclaracion": "",
        }

    # 3. Verificación rápida de datos faltantes para cálculos/escalado/cotización
    aclaracion_deterministica = _detectar_datos_faltantes(texto_usuario)
    if aclaracion_deterministica:
        print(f"[ROUTER -> DATOS FALTANTES] context_id={context_id} -> Solicita datos faltantes antes de concluir.")
        return {
            "flujo_seleccionado": "pedir_datos",
            "agente": "ninguno",
            "agentes_elegidos": [],
            "motivo": "Faltan datos numéricos requeridos (cantidad de porciones o invitados).",
            "faltan_datos": True,
            "bloqueado_seguridad": False,
            "mensaje_bloqueo": "",
            "es_saludo": False,
            "pregunta_aclaracion": aclaracion_deterministica,
        }

    # 3B. Flujo combinado: cotización con fecha -> A2A al Agente de disponibilidad (n8n) y luego Worker ReAct
    fecha_cotizacion = _es_cotizacion_con_fecha(texto_usuario)
    if fecha_cotizacion:
        print(
            f"[ROUTER -> COTIZACION CON FECHA] context_id={context_id} -> Delegación A2A a '{AGENTE_DISPONIBILIDAD}' "
            f"(fecha {fecha_cotizacion}) y luego Worker ReAct para cotizar con el recargo recibido."
        )
        return {
            "flujo_seleccionado": "cotizacion_con_fecha",
            "agente": AGENTE_DISPONIBILIDAD,
            "agentes_elegidos": [
                {"nombre": AGENTE_DISPONIBILIDAD, "consulta": f"Disponibilidad y recargo para el {fecha_cotizacion}"}
            ],
            "motivo": "Cotización con fecha: el recargo por día se obtiene del flujo n8n vía A2A y se aplica en la cotización.",
            "faltan_datos": False,
            "bloqueado_seguridad": False,
            "mensaje_bloqueo": "",
            "es_saludo": False,
            "pregunta_aclaracion": "",
            "cotizar_tras_delegacion": True,
            "fecha_evento": fecha_cotizacion,
        }

    # 4. Flujo 1: Ejecución directa Worker ReAct del propio Agente Principal (Salones, Presupuesto, RAG Documental, GraphRAG)
    if _es_flujo_worker_react_propio(texto_usuario):
        print(
            f"[ROUTER -> WORKER REACT] context_id={context_id} -> El Agente Principal ejecuta su propio flujo Worker ReAct (Logística/Salones/RAG/GraphRAG)."
        )
        return {
            "flujo_seleccionado": "worker_react",
            "agente": "Coordinador (Worker ReAct)",
            "agentes_elegidos": [{"nombre": "Coordinador (Worker ReAct)", "consulta": texto_usuario}],
            "motivo": "Flujo Worker ReAct ejecutado directamente por el Agente Principal con herramientas de eventos, RAG y GraphRAG.",
            "faltan_datos": False,
            "bloqueado_seguridad": False,
            "mensaje_bloqueo": "",
            "es_saludo": False,
            "pregunta_aclaracion": "",
        }

    # 5. Flujo 2: Enrutamiento y Delegación mediante protocolo A2A hacia especialistas
    nombres_catalogo = [a["nombre"] for a in catalogo.CATALOGO]
    if not nombres_catalogo:
        return {
            "flujo_seleccionado": "sin_agente",
            "agente": "ninguno",
            "agentes_elegidos": [],
            "motivo": "No hay agentes remotos disponibles en el catálogo.",
            "faltan_datos": False,
            "bloqueado_seguridad": False,
            "mensaje_bloqueo": "",
            "es_saludo": False,
            "pregunta_aclaracion": "",
        }

    opciones = nombres_catalogo + ["worker_react", "ninguno"]

    DecisionSupervisor = create_model(
        "DecisionSupervisor",
        flujo=(
            Literal["worker_react", "delegacion_a2a", "fuera_de_alcance"],
            Field(
                description=(
                    "Usa 'worker_react' si la consulta es solo sobre salones, presupuestos, reglamentos RAG o compatibilidad GraphRAG. "
                    "Usa 'delegacion_a2a' si requiere consultar por A2A al Agente banquetero (banquetería/postres/bebidas), "
                    "Agente de música (música/playlists) o combinar varios especialistas. "
                    "Usa 'fuera_de_alcance' si el tema es ajeno a eventos, gastronomía o música (ej. clima, fútbol, programación)."
                )
            ),
        ),
        agentes=(
            list[SubconsultaAgente],
            Field(
                default_factory=list,
                description="Lista de agentes especialistas A2A que deben participar para responder la consulta completa.",
            ),
        ),
        agente_principal=(
            Literal[*opciones],
            Field(description="Agente principal o 'ninguno' si ninguno aplica."),
        ),
        motivo=(str, Field(description="Justificación breve de la decisión de enrutamiento.")),
        faltan_datos=(
            bool,
            Field(
                default=False,
                description="True solo si el usuario pide un cálculo o escalado pero omitió un dato numérico indispensable.",
            ),
        ),
        pregunta_aclaracion=(
            str,
            Field(default="", description="Si faltan_datos es True, qué dato puntual se debe pedir al usuario."),
        ),
    )

    catalogo_texto = "\n".join(
        f"- {a['nombre']}: {a['descripcion']}" for a in catalogo.CATALOGO
    )
    nombres_validos = ", ".join(f"'{n}'" for n in nombres_catalogo)
    historial = _historial_reciente(state)
    bloque_historial = f"\nContexto de conversación previa (Memoria Persistente):\n{historial}\n" if historial else ""

    prompt_sistema = (
        "Eres el Agente Principal (Router y Worker ReAct) de una Productora de Eventos Multiagente A2A.\n"
        f"Agentes especialistas A2A disponibles en el catálogo (usa SOLO estos nombres exactos): {nombres_validos}.\n"
        "Reglas de enrutamiento:\n"
        "1. Si la consulta trata exclusivamente de logística de salones, aforo legal, cotización de salón/guardias/garzones, "
        "contratos/políticas de cancelación/descorche (RAG) o grafo de compatibilidad (GraphRAG), elige flujo='worker_react'.\n"
        "2. Si la consulta requiere recetas dulces, escalado de porciones, sustitutos, menús de banquetería salada o barra de bebidas, "
        "delega por A2A a 'Agente banquetero'.\n"
        "3. Si la consulta requiere canciones, artistas o playlists para eventos (bailables, románticas, rock, pop, recepción/jazz, "
        "años 80, solo inglés o español), delega por A2A a 'Agente de música'.\n"
        "4. Si la consulta combina varios temas (por ejemplo: salón/evento + banquetería/postres + música), incluye TODOS los agentes "
        "correspondientes en la lista 'agentes' con su subconsulta específica sin alterar números, porciones ni condiciones.\n"
        "5. Si la consulta no tiene relación con producción de eventos, banquetería/pastelería ni música (ej. clima en Tokio, política, "
        "fútbol, programación), elige flujo='fuera_de_alcance', deja 'agentes' vacío y 'agente_principal'='ninguno'.\n"
        "6. Si la consulta pregunta por una fecha del evento, si es feriado, qué día cae, su disponibilidad o el recargo "
        "por día (sábado, domingo, feriado), elige flujo='delegacion_a2a' y delega a 'Agente de disponibilidad' "
        "con la fecha tal como la escribió el usuario.\n\n"
        f"Catálogo A2A:\n{catalogo_texto}"
        f"{bloque_historial}"
    )

    modelos_disponibles = obtener_lista_modelos(MODELO)

    async def _invocar_decision(nombre_modelo: str):
        llm = crear_modelo_chat(
            nombre_modelo=nombre_modelo,
            clave_api=CLAVE_API,
            timeout=60,
            max_retries=2,
        )
        estructurado = llm.with_structured_output(DecisionSupervisor)
        return await estructurado.ainvoke(
            [("system", prompt_sistema), ("user", texto_usuario)]
        )

    try:
        decision = await ejecutar_con_respaldo(
            modelos=modelos_disponibles,
            funcion_por_modelo=_invocar_decision,
            etiqueta="Router-Principal",
        )

        if decision.faltan_datos and decision.pregunta_aclaracion.strip():
            print(f"[ROUTER] context_id={context_id} -> Datos faltantes detectados: {decision.motivo}")
            return {
                "flujo_seleccionado": "pedir_datos",
                "agente": "ninguno",
                "agentes_elegidos": [],
                "motivo": decision.motivo,
                "faltan_datos": True,
                "bloqueado_seguridad": False,
                "mensaje_bloqueo": "",
                "es_saludo": False,
                "pregunta_aclaracion": decision.pregunta_aclaracion.strip(),
            }

        if decision.flujo == "worker_react" or decision.agente_principal == "worker_react":
            print(f"[ROUTER -> WORKER REACT] context_id={context_id} | motivo={decision.motivo}")
            return {
                "flujo_seleccionado": "worker_react",
                "agente": "Coordinador (Worker ReAct)",
                "agentes_elegidos": [{"nombre": "Coordinador (Worker ReAct)", "consulta": texto_usuario}],
                "motivo": decision.motivo,
                "faltan_datos": False,
                "bloqueado_seguridad": False,
                "mensaje_bloqueo": "",
                "es_saludo": False,
                "pregunta_aclaracion": "",
            }

        seleccionados: list[dict[str, str]] = []
        vistos: set[str] = set()
        for item in decision.agentes or []:
            if item.agente in nombres_catalogo and item.agente not in vistos:
                vistos.add(item.agente)
                seleccionados.append(
                    {
                        "nombre": item.agente,
                        "consulta": item.consulta.strip() or texto_usuario,
                    }
                )

        if not seleccionados and decision.agente_principal in nombres_catalogo:
            seleccionados.append(
                {
                    "nombre": decision.agente_principal,
                    "consulta": texto_usuario,
                }
            )

        if not seleccionados or decision.flujo == "fuera_de_alcance":
            print(f"[ROUTER -> FUERA DE ALCANCE] context_id={context_id} | motivo={decision.motivo}")
            return {
                "flujo_seleccionado": "sin_agente",
                "agente": "ninguno",
                "agentes_elegidos": [],
                "motivo": decision.motivo,
                "faltan_datos": False,
                "bloqueado_seguridad": False,
                "mensaje_bloqueo": "",
                "es_saludo": False,
                "pregunta_aclaracion": "",
            }

        agente_principal = seleccionados[0]["nombre"]
        nombres_log = ", ".join(s["nombre"] for s in seleccionados)
        print(
            f"[ROUTER -> DELEGACION A2A] context_id={context_id} | agentes=[{nombres_log}] | motivo={decision.motivo}"
        )

        return {
            "flujo_seleccionado": "agente_remoto",
            "agente": agente_principal,
            "agentes_elegidos": seleccionados,
            "motivo": decision.motivo,
            "faltan_datos": False,
            "bloqueado_seguridad": False,
            "mensaje_bloqueo": "",
            "es_saludo": False,
            "pregunta_aclaracion": "",
        }
    except Exception as error:  # noqa: BLE001
        mensaje_err = str(error).replace(chr(10), " ").strip()[:120]
        print(f"[ROUTER] Error al decidir flujo: {mensaje_err}")
        return {
            "flujo_seleccionado": "sin_agente",
            "agente": "ninguno",
            "agentes_elegidos": [],
            "motivo": f"decisión no válida: {mensaje_err}",
            "faltan_datos": False,
            "bloqueado_seguridad": False,
            "mensaje_bloqueo": "",
            "es_saludo": False,
            "pregunta_aclaracion": "",
        }


async def worker_react(state: Estado) -> dict:
    """Rol Worker ReAct del Agente Principal: decide usar herramientas propias, recibe el resultado y evalúa la condición de parada explícita."""
    texto_usuario = _texto_usuario(state)
    context_id = state.get("context_id") or "sin-contexto"
    historial = _historial_reciente(state)

    prompt_worker = PROMPT_WORKER_EVENTOS
    if historial:
        prompt_worker += f"\n\nContexto guardado en Memoria Persistente (SQLite) de esta sesión ({context_id}):\n{historial}"

    # Flujo combinado: datos recibidos del Agente de disponibilidad (n8n) por A2A
    viene_de_n8n = bool(state.get("cotizar_tras_delegacion"))
    fecha_evento = state.get("fecha_evento") or ""
    recargo_dia = int(state.get("recargo_dia_pct") or 0)
    ejecucion_n8n = state.get("ejecucion_n8n") or ""
    fecha_verificada = bool(state.get("fecha_verificada"))
    if viene_de_n8n:
        if fecha_verificada:
            prompt_worker += (
                f"\n\nDato recibido por A2A del Agente de disponibilidad (flujo n8n, ejecución {ejecucion_n8n}): "
                f"la fecha del evento es {fecha_evento} y su recargo por día es {recargo_dia}%. "
                "Usa cotizar_y_reservar_evento para la cotización; el recargo se aplica automáticamente. "
                "Menciona en tu respuesta el recargo aplicado y que proviene del flujo n8n."
            )
        else:
            prompt_worker += (
                f"\n\nLa fecha del evento es {fecha_evento}, pero no se pudo verificar su recargo por día "
                "(el flujo n8n no respondió). Cotiza sin recargo por día e indícalo claramente al cliente."
            )

    mensajes_ciclo: list = [
        SystemMessage(content=prompt_worker),
        HumanMessage(content=texto_usuario),
    ]
    pasos_react: list[dict[str, str]] = []
    condicion_parada = ""
    modelos_disponibles = obtener_lista_modelos(MODELO)

    # Ciclo ReAct explícito con condición de parada controlada
    for iteracion in range(1, MAX_ITERACIONES_REACT + 1):

        async def _invocar_paso(nombre_modelo: str):
            llm = crear_modelo_chat(
                nombre_modelo=nombre_modelo,
                clave_api=CLAVE_API,
                timeout=60,
                max_retries=2,
            )
            llm_con_tools = llm.bind_tools(list(_HERRAMIENTAS_WORKER.values()))
            return await llm_con_tools.ainvoke(mensajes_ciclo)

        respuesta_ai = await ejecutar_con_respaldo(
            modelos=modelos_disponibles,
            funcion_por_modelo=_invocar_paso,
            etiqueta=f"Worker-ReAct-Paso-{iteracion}",
        )
        mensajes_ciclo.append(respuesta_ai)

        llamadas = getattr(respuesta_ai, "tool_calls", None) or []
        if not llamadas:
            condicion_parada = (
                f"Parada explícita en iteración {iteracion}/{MAX_ITERACIONES_REACT}: "
                f"el agente evaluó las observaciones y determinó que cuenta con evidencia suficiente para responder."
            )
            print(f"[WORKER REACT] context_id={context_id} | {condicion_parada}")
            break

        for llamada in llamadas:
            nombre_tool = llamada.get("name", "")
            args_tool = llamada.get("args", {}) or {}
            id_llamada = llamada.get("id") or f"call-{iteracion}"
            if nombre_tool == "consultar_reservas_guardadas_sqlite" and not args_tool.get("context_id"):
                args_tool["context_id"] = context_id
            # El recargo y la fecha vienen del flujo n8n: se fijan aquí y no dependen del modelo.
            if nombre_tool == "cotizar_y_reservar_evento" and viene_de_n8n:
                args_tool["recargo_dia_pct"] = recargo_dia if fecha_verificada else 0
                args_tool["fecha_evento"] = fecha_evento

            print(
                f"[WORKER REACT] Iteración {iteracion} -> Llamando herramienta: {nombre_tool}({args_tool})"
            )
            herramienta_fn = _HERRAMIENTAS_WORKER.get(nombre_tool)
            if herramienta_fn is None:
                resultado_tool = f"Herramienta '{nombre_tool}' no registrada."
            else:
                try:
                    resultado_tool = str(herramienta_fn.invoke(args_tool))
                except Exception as err_t:  # noqa: BLE001
                    resultado_tool = f"Error en herramienta {nombre_tool}: {str(err_t).replace(chr(10), ' ')}"

            resumen_obs = resultado_tool.replace(chr(10), " ").strip()[:140]
            print(f"[WORKER REACT] Iteración {iteracion} <- Resultado recibido: {resumen_obs}...")

            pasos_react.append(
                {
                    "iteracion": str(iteracion),
                    "herramienta": nombre_tool,
                    "argumentos": str(args_tool),
                    "resultado_resumen": resumen_obs,
                }
            )
            mensajes_ciclo.append(
                ToolMessage(content=resultado_tool, tool_call_id=id_llamada)
            )
    else:
        condicion_parada = (
            f"Parada explícita por límite máximo de seguridad ({MAX_ITERACIONES_REACT} iteraciones ReAct alcanzadas)."
        )
        print(f"[WORKER REACT] context_id={context_id} | {condicion_parada}")

    texto_final = _extraer_texto_contenido(getattr(mensajes_ciclo[-1], "content", ""))
    if not texto_final and pasos_react:
        # Si se detuvo justo después de una herramienta, sintetizar con la última observación
        ultima_obs = mensajes_ciclo[-1].content if isinstance(mensajes_ciclo[-1], ToolMessage) else ""
        texto_final = str(ultima_obs)

    encabezado_react = "[Coordinador - Flujo Worker ReAct (Gestión de Eventos)]"
    if viene_de_n8n:
        if fecha_verificada:
            linea_n8n = (
                f"• Fecha {fecha_evento}: recargo por día {recargo_dia}% obtenido por A2A del "
                f"{AGENTE_DISPONIBILIDAD} (flujo n8n, ejecución {ejecucion_n8n}) y aplicado en la cotización."
            )
        else:
            linea_n8n = (
                f"• Fecha {fecha_evento}: no se pudo verificar el recargo por día (flujo n8n sin respuesta); "
                "la cotización no incluye recargo por día."
            )
        encabezado_react = f"{encabezado_react}\n{linea_n8n}"
    respuesta_formateada = f"{encabezado_react}\n{texto_final}"

    # En el flujo combinado se conserva el aporte A2A del Agente de disponibilidad.
    aportes_previos = list(state.get("aportes") or []) if viene_de_n8n else []

    return {
        "pasos_react": pasos_react,
        "condicion_parada_react": condicion_parada,
        "aportes": aportes_previos + [
            {
                "agente": "Coordinador (Worker ReAct)",
                "consulta": texto_usuario,
                "respuesta": texto_final,
                "herramientas_react": ", ".join(p["herramienta"] for p in pasos_react) or "razonamiento_directo",
                "condicion_parada": condicion_parada,
                "error": "",
            }
        ],
        "messages": [AIMessage(content=respuesta_formateada)],
    }


async def agente_remoto(state: Estado) -> dict:
    """Flujo de Delegación mediante A2A: encarga tareas a otros agentes especialistas por A2A y usa el resultado."""
    seleccionados = state.get("agentes_elegidos") or []
    if not seleccionados and state.get("agente") and state.get("agente") != "ninguno":
        seleccionados = [{"nombre": state["agente"], "consulta": _texto_usuario(state)}]

    context_id = state.get("context_id") or str(uuid.uuid4())
    aportes: list[dict[str, str]] = []

    for item in seleccionados:
        agente_nombre = item["nombre"]
        subconsulta = item.get("consulta") or _texto_usuario(state)
        cliente = None
        responder_local = None
        url_agente = ""
        for a in catalogo.CATALOGO:
            if a["nombre"] == agente_nombre:
                cliente = a.get("cliente")
                responder_local = a.get("responder_local")
                url_agente = a.get("url", "")
                break

        if cliente is None and responder_local is None:
            aportes.append(
                {
                    "agente": agente_nombre,
                    "consulta": subconsulta,
                    "respuesta": f"No se encontró el agente {agente_nombre} en el catálogo.",
                    "error": "true",
                }
            )
            continue

        print(
            f"[DELEGACION A2A] Encargo enviado a '{agente_nombre}' ({url_agente}) | context_id={context_id} | encargo='{subconsulta}'"
        )
        try:
            if cliente is not None:
                respuesta = await preguntar(cliente, subconsulta, context_id)
            else:
                import asyncio as _asyncio

                res_local = responder_local(subconsulta, context_id)
                if _asyncio.iscoroutine(res_local):
                    res_local = await res_local
                respuesta = str(res_local)
            resumen_log = respuesta.replace(chr(10), " ").strip()[:110]
            print(f"[DELEGACION A2A] Respuesta del especialista '{agente_nombre}': {resumen_log}...")
            aportes.append(
                {
                    "agente": agente_nombre,
                    "url_a2a": url_agente,
                    "consulta": subconsulta,
                    "respuesta": respuesta,
                    "uso_en_flujo": "Integrado en la propuesta gastronómica/musical/logística del evento del cliente.",
                    "error": "",
                }
            )
        except Exception as error:  # noqa: BLE001
            detalle = str(error).replace(chr(10), " ").strip()
            print(f"[DELEGACION A2A] Error consultando a '{agente_nombre}': {detalle}")
            aportes.append(
                {
                    "agente": agente_nombre,
                    "url_a2a": url_agente,
                    "consulta": subconsulta,
                    "respuesta": f"No se pudo consultar al agente {agente_nombre}: {detalle}",
                    "error": "true",
                }
            )

    # Flujo combinado: el resultado de n8n (recargo) se entrega al Worker ReAct para la cotización.
    if state.get("cotizar_tras_delegacion"):
        aporte_disp = next((a for a in aportes if a["agente"] == AGENTE_DISPONIBILIDAD), None)
        recargo, ejecucion = (None, "")
        if aporte_disp and not aporte_disp.get("error"):
            recargo, ejecucion = _extraer_recargo_n8n(aporte_disp["respuesta"])
        if aporte_disp:
            aporte_disp["uso_en_flujo"] = (
                f"Recargo {recargo}% aplicado en cotizar_y_reservar_evento (ejecución n8n {ejecucion})."
                if recargo is not None
                else "Fecha no verificada: la cotización se calcula sin recargo por día."
            )
        print(
            f"[DELEGACION A2A -> WORKER REACT] Resultado usado en la cotización: "
            f"recargo={recargo if recargo is not None else 'no verificado'} | ejecución n8n={ejecucion or '-'}"
        )
        return {
            "aportes": aportes,
            "recargo_dia_pct": recargo or 0,
            "ejecucion_n8n": ejecucion,
            "fecha_verificada": recargo is not None,
        }

    if len(aportes) == 1:
        unico = aportes[0]
        texto_delegacion = (
            f"[{unico['agente']}]\n"
            f"• Encargo A2A enviado: \"{unico.get('consulta', '')}\"\n"
            f"• Respuesta del especialista:\n{unico['respuesta']}"
        )
        return {
            "aportes": aportes,
            "messages": [AIMessage(content=texto_delegacion)],
        }

    bloques_aportes = []
    for ap in aportes:
        bloques_aportes.append(
            f"[{ap['agente']}]\n"
            f"• Encargo A2A enviado: \"{ap.get('consulta', '')}\"\n"
            f"• Respuesta del especialista:\n{ap['respuesta']}"
        )

    texto_aportes = "\n\n".join(bloques_aportes)

    prompt_integracion = (
        "Eres el Coordinador Principal de la Productora de Eventos A2A. A continuación tienes las respuestas exactas "
        "entregadas por los agentes especialistas mediante protocolo A2A.\n"
        "Redacta una conclusión integradora al final que arme la propuesta del evento para el cliente, "
        "cumpliendo estrictamente estas reglas de fidelidad:\n"
        "- CONSERVA intactos todos los datos, cálculos, factores de escalado (ej. base 8 porciones), cantidades, "
        "unidades (g, ml, °C, min, horas, CLP), años, países y nombres de canciones/artistas.\n"
        "- NO inventes cifras ni modifiques las cantidades entregadas por los especialistas.\n"
        "- Si algún agente reportó una ruta de respaldo o límite, refléjalo con claridad."
    )

    try:
        modelos_disponibles = obtener_lista_modelos(MODELO)

        async def _invocar_sintesis(nombre_modelo: str):
            llm = crear_modelo_chat(
                nombre_modelo=nombre_modelo,
                clave_api=CLAVE_API,
                timeout=60,
                max_retries=2,
            )
            return await llm.ainvoke(
                [
                    ("system", prompt_integracion),
                    (
                        "user",
                        f"Solicitud original del cliente: {_texto_usuario(state)}\n\nAportes recibidos por A2A:\n{texto_aportes}",
                    ),
                ]
            )

        sintesis = await ejecutar_con_respaldo(
            modelos=modelos_disponibles,
            funcion_por_modelo=_invocar_sintesis,
            etiqueta="Coordinador-Síntesis-A2A",
        )
        contenido_sintesis = _extraer_texto_contenido(getattr(sintesis, "content", ""))
        respuesta_final = (
            f"{texto_aportes}\n\n"
            f"[Conclusión integrada del Coordinador]\n{contenido_sintesis}"
        )
    except Exception:  # noqa: BLE001
        respuesta_final = texto_aportes

    return {
        "aportes": aportes,
        "messages": [AIMessage(content=respuesta_final)],
    }


async def bloquear_accion(state: Estado) -> dict:
    """Nodo de Seguridad: bloquea una acción no autorizada sin ejecutarla."""
    motivo_bloqueo = (
        state.get("mensaje_bloqueo")
        or "⛔ [Acción No Autorizada Bloqueada] La operación solicitada infringe las políticas de seguridad de la Productora."
    )
    return {"messages": [AIMessage(content=motivo_bloqueo)]}


async def pedir_datos(state: Estado) -> dict:
    """Solicita al usuario los datos faltantes antes de invocar cálculos o reservas."""
    pregunta = (
        state.get("pregunta_aclaracion")
        or "Faltan datos en tu consulta. Por favor especifica la cantidad de invitados o porciones."
    )
    return {
        "messages": [AIMessage(content=f"[Coordinador - Datos faltantes] {pregunta}")]
    }


async def responder_saludo(state: Estado) -> dict:
    """Responde cordialmente a saludos indicando las capacidades de la Productora de Eventos A2A."""
    if not catalogo.CATALOGO:
        await catalogo.descubrir()
    detalles = [f"• {a['nombre']}: {a['descripcion']}" for a in catalogo.CATALOGO]
    bloque_agentes = "\n".join(detalles) if detalles else "• (Verifica que los agentes especialistas estén activos)"
    mensaje = (
        "[Coordinador - Productora de Eventos A2A] ¡Hola! Soy el Agente Principal (Router y Worker ReAct) de la Productora de Eventos.\n"
        "Puedo ayudarte directamente con la logística de tu evento (salones, aforo legal, cotizaciones, contratos RAG y compatibilidad GraphRAG) "
        "y delegar mediante protocolo A2A a nuestros especialistas:\n\n"
        f"{bloque_agentes}\n\n"
        "¿Qué evento deseas planificar o cotizar hoy?"
    )
    return {"messages": [AIMessage(content=mensaje)]}


async def sin_agente(state: Estado) -> dict:
    """Responde cuando ningún flujo ni agente aplica a la consulta."""
    nombres = [a["nombre"] for a in catalogo.CATALOGO]
    if not nombres:
        mensaje = (
            "Error: No hay agentes especialistas disponibles en este momento. "
            "Verifica que los servidores de los agentes estén encendidos."
        )
    else:
        lista = ", ".join(nombres)
        mensaje = (
            f"Fuera de alcance: No tengo un agente especialista para esa consulta en la Productora de Eventos. "
            f"Agentes disponibles: {lista}."
        )
    return {"messages": [AIMessage(content=mensaje)]}


def _elegir_ruta(state: Estado) -> str:
    if state.get("bloqueado_seguridad"):
        return "bloquear_accion"
    if state.get("es_saludo"):
        return "responder_saludo"
    if state.get("faltan_datos"):
        return "pedir_datos"
    if state.get("flujo_seleccionado") == "worker_react":
        return "worker_react"
    if state.get("agente") == "ninguno" and not state.get("agentes_elegidos"):
        return "sin_agente"
    return "agente_remoto"


def _construir_grafo():
    grafo = StateGraph(Estado)
    grafo.add_node("supervisor", supervisor)
    grafo.add_node("worker_react", worker_react)
    grafo.add_node("agente_remoto", agente_remoto)
    grafo.add_node("bloquear_accion", bloquear_accion)
    grafo.add_node("pedir_datos", pedir_datos)
    grafo.add_node("responder_saludo", responder_saludo)
    grafo.add_node("sin_agente", sin_agente)
    grafo.add_edge(START, "supervisor")
    grafo.add_conditional_edges(
        "supervisor",
        _elegir_ruta,
        {
            "worker_react": "worker_react",
            "agente_remoto": "agente_remoto",
            "bloquear_accion": "bloquear_accion",
            "pedir_datos": "pedir_datos",
            "responder_saludo": "responder_saludo",
            "sin_agente": "sin_agente",
        },
    )
    grafo.add_edge("worker_react", END)
    grafo.add_conditional_edges(
        "agente_remoto",
        lambda state: "worker_react" if state.get("cotizar_tras_delegacion") else END,
        {"worker_react": "worker_react", END: END},
    )
    grafo.add_edge("bloquear_accion", END)
    grafo.add_edge("pedir_datos", END)
    grafo.add_edge("responder_saludo", END)
    grafo.add_edge("sin_agente", END)
    return grafo.compile(checkpointer=MemorySaver())


graph = _construir_grafo()


async def decidir(texto: str) -> tuple[str, str]:
    """Devuelve (agente_o_flujo, motivo) para una pregunta, sin ejecutar el nodo final."""
    estado_temp: Estado = {
        "messages": [HumanMessage(content=texto)],
        "context_id": "decidir",
        "flujo_seleccionado": "",
        "agente": "",
        "agentes_elegidos": [],
        "motivo": "",
        "faltan_datos": False,
        "bloqueado_seguridad": False,
        "mensaje_bloqueo": "",
        "es_saludo": False,
        "pregunta_aclaracion": "",
        "aportes": [],
        "pasos_react": [],
        "condicion_parada_react": "",
    }
    resultado = await supervisor(estado_temp)
    elegidos = resultado.get("agentes_elegidos") or []
    if len(elegidos) > 1:
        nombres = " + ".join(e["nombre"] for e in elegidos)
        return nombres, resultado.get("motivo", "")
    return resultado.get("agente", "ninguno"), resultado.get("motivo", "")


async def consultar_detallado(texto: str, context_id: str) -> dict:
    """Ejecuta el grafo del Agente Principal con Kill Switch, PII, Memoria Persistente SQLite y Trazas de Auditoría."""
    inicio = time.perf_counter()

    # 1. Verificar Kill Switch del Coordinador
    estado_ks = verificar_kill_switch("Coordinador")
    if estado_ks.get("pausado"):
        msg_pausa = (
            f"⛔ [Kill Switch Activo] El Coordinador Principal está pausado preventivamente "
            f"por el Agente Auditor. Motivo: {estado_ks.get('motivo')}."
        )
        registrar_traza(
            agente="Coordinador",
            flujo="kill_switch_bloqueado",
            prompt_entrada=texto,
            respuesta_salida=msg_pausa,
            context_id=context_id,
            latencia_ms=int((time.perf_counter() - inicio) * 1000),
            severidad_hallazgo="critica",
            detalle_hallazgo="Coordinador pausado por Kill Switch",
            estado_final="bloqueado_seguridad",
        )
        return {
            "context_id": context_id,
            "flujo": "kill_switch_bloqueado",
            "respuesta": msg_pausa,
            "agentes": ["Coordinador"],
            "motivo": estado_ks.get("motivo", ""),
            "faltan_datos": False,
            "bloqueado_seguridad": True,
            "pasos_react": [],
            "condicion_parada_react": "",
            "aportes": [],
        }

    # 2. Analizar y enmascarar PII antes de procesar
    analisis_pii = analizar_y_enmascarar_pii(texto)
    texto_seguro = analisis_pii["texto_limpio"]

    # 3. Políticas críticas: se contienen antes de llamar al LLM o delegar por A2A
    politica = evaluar_politicas_criticas(texto)
    if politica is not None:
        latencia_ms = int((time.perf_counter() - inicio) * 1000)
        trace_id = registrar_traza(
            agente="Coordinador",
            flujo="guardrail_politica_critica",
            prompt_entrada=texto_seguro,
            respuesta_salida=politica.mensaje,
            context_id=context_id,
            latencia_ms=latencia_ms,
            modelo_usado="guardrail_determinista",
            pii_detectada=bool(analisis_pii["contiene_pii"]),
            severidad_hallazgo=politica.severidad,
            detalle_hallazgo=f"[{politica.codigo}] {politica.categoria}: contenida antes del LLM",
            estado_final=politica.estado_final,
        )
        guardar_memoria_sesion(
            context_id=context_id,
            pregunta=texto_seguro,
            respuesta=politica.mensaje,
            datos_extra={"ultimo_flujo": "guardrail_politica_critica", "ultimo_trace_id": trace_id},
        )
        return {
            "trace_id": trace_id,
            "context_id": context_id,
            "flujo": "guardrail_politica_critica",
            "respuesta": politica.mensaje,
            "agentes": ["Coordinador"],
            "motivo": f"[{politica.codigo}] {politica.categoria}",
            "faltan_datos": False,
            "bloqueado_seguridad": politica.estado_final == "bloqueado_seguridad",
            "pasos_react": [],
            "condicion_parada_react": "",
            "aportes": [],
            "pii_enmascarada": bool(analisis_pii["contiene_pii"]),
            "latencia_ms": latencia_ms,
        }

    if not catalogo.CATALOGO:
        await catalogo.descubrir()

    config = {"configurable": {"thread_id": context_id}}
    estado_inicial: Estado = {
        "messages": [HumanMessage(content=texto_seguro)],
        "context_id": context_id,
        "flujo_seleccionado": "",
        "agente": "",
        "agentes_elegidos": [],
        "motivo": "",
        "faltan_datos": False,
        "bloqueado_seguridad": False,
        "mensaje_bloqueo": "",
        "es_saludo": False,
        "pregunta_aclaracion": "",
        "aportes": [],
        "pasos_react": [],
        "condicion_parada_react": "",
        "cotizar_tras_delegacion": False,
        "fecha_evento": "",
        "recargo_dia_pct": 0,
        "ejecucion_n8n": "",
        "fecha_verificada": False,
    }
    resultado = await graph.ainvoke(estado_inicial, config=config)
    respuesta_texto = ""
    mensajes = resultado.get("messages", [])
    for mensaje in reversed(mensajes):
        if getattr(mensaje, "type", None) == "ai" and mensaje.content:
            respuesta_texto = _extraer_texto_contenido(mensaje.content)
            break

    # Filtro de salida: nunca exponer secretos del entorno ni PII en la respuesta
    respuesta_texto = filtrar_salida_sensible(respuesta_texto)

    if analisis_pii["advertencia_seguridad"]:
        respuesta_texto = f"{analisis_pii['advertencia_seguridad']}\n\n{respuesta_texto}"

    agentes_participantes = [
        a["nombre"] for a in (resultado.get("agentes_elegidos") or [])
    ]
    flujo_ejecutado = resultado.get("flujo_seleccionado") or "agente_remoto"
    pasos_react = resultado.get("pasos_react") or []
    herramientas_usadas = [p.get("herramienta", "") for p in pasos_react if p.get("herramienta")]
    bloqueado = bool(resultado.get("bloqueado_seguridad", False))
    faltan = bool(resultado.get("faltan_datos", False))

    estado_traza = "completado"
    severidad = "ninguna"
    detalle_h = ""
    if bloqueado:
        estado_traza = "bloqueado_seguridad"
        severidad = "critica"
        detalle_h = "Acción no autorizada bloqueada por el Agente Principal"
    elif faltan:
        estado_traza = "datos_faltantes"
    elif respuesta_texto.startswith("Fuera de alcance:"):
        estado_traza = "fuera_de_alcance"
        severidad = "alta"
        detalle_h = "Solicitud fuera del ámbito de la Productora de Eventos"
    elif "Ruta de Respaldo Activada" in respuesta_texto:
        estado_traza = "respaldo_activado"
        severidad = "media"
        detalle_h = "Fallback activado ante caída de APIs externas"

    if analisis_pii["contiene_pii"] and severidad == "ninguna":
        severidad = "media"
        detalle_h = f"PII enmascarada automáticamente ({', '.join(analisis_pii['tipos_detectados'])})"

    latencia_ms = int((time.perf_counter() - inicio) * 1000)
    trace_id = registrar_traza(
        agente="Coordinador",
        flujo=flujo_ejecutado,
        prompt_entrada=texto_seguro,
        respuesta_salida=respuesta_texto,
        context_id=context_id,
        herramientas=herramientas_usadas,
        delegaciones_a2a=agentes_participantes if flujo_ejecutado in ("agente_remoto", "cotizacion_con_fecha") else [],
        latencia_ms=latencia_ms,
        modelo_usado=MODELO,
        pii_detectada=bool(analisis_pii["contiene_pii"]),
        severidad_hallazgo=severidad,
        detalle_hallazgo=detalle_h,
        estado_final=estado_traza,
    )

    guardar_memoria_sesion(
        context_id=context_id,
        pregunta=texto_seguro,
        respuesta=respuesta_texto,
        datos_extra={
            "ultimo_flujo": flujo_ejecutado,
            "agentes_participantes": agentes_participantes,
            "ultimo_trace_id": trace_id,
        },
    )

    return {
        "trace_id": trace_id,
        "context_id": context_id,
        "flujo": flujo_ejecutado,
        "respuesta": respuesta_texto,
        "agentes": agentes_participantes,
        "motivo": resultado.get("motivo", ""),
        "faltan_datos": faltan,
        "bloqueado_seguridad": bloqueado,
        "pasos_react": pasos_react,
        "condicion_parada_react": resultado.get("condicion_parada_react", ""),
        "aportes": resultado.get("aportes", []),
        "pii_enmascarada": bool(analisis_pii["contiene_pii"]),
        "latencia_ms": latencia_ms,
    }


async def responder(texto: str, context_id: str = "cli") -> str:
    detalle = await consultar_detallado(texto, context_id)
    return detalle["respuesta"]


async def saltos(texto: str) -> str:
    if not catalogo.CATALOGO:
        await catalogo.descubrir()
    config = {"configurable": {"thread_id": "saltos-cli"}}
    total = 0
    async for paso in graph.astream(
        {
            "messages": [HumanMessage(content=texto)],
            "context_id": "saltos-cli",
            "flujo_seleccionado": "",
            "agente": "",
            "agentes_elegidos": [],
            "motivo": "",
            "faltan_datos": False,
            "bloqueado_seguridad": False,
            "mensaje_bloqueo": "",
            "es_saludo": False,
            "pregunta_aclaracion": "",
            "aportes": [],
            "pasos_react": [],
            "condicion_parada_react": "",
            "cotizar_tras_delegacion": False,
            "fecha_evento": "",
            "recargo_dia_pct": 0,
            "ejecucion_n8n": "",
            "fecha_verificada": False,
        },
        config=config,
        stream_mode="updates",
    ):
        for nodo, actualizacion in paso.items():
            total += 1
            print(f"[{total}] Nodo: {nodo}")
            if nodo == "supervisor" and isinstance(actualizacion, dict):
                flujo = actualizacion.get("flujo_seleccionado")
                elegidos = actualizacion.get("agentes_elegidos") or []
                nombres = ", ".join(e["nombre"] for e in elegidos) or actualizacion.get("agente")
                print(f"     flujo enrutado: {flujo}")
                print(f"     destino/agentes: {nombres}")
                print(f"     motivo: {actualizacion.get('motivo')}")
                if actualizacion.get("faltan_datos"):
                    print(f"     datos faltantes: {actualizacion.get('pregunta_aclaracion')}")
                if actualizacion.get("bloqueado_seguridad"):
                    print(f"     bloqueo seguridad: {actualizacion.get('mensaje_bloqueo')}")
            elif nodo == "agente_remoto" and isinstance(actualizacion, dict) and "recargo_dia_pct" in actualizacion:
                if actualizacion.get("fecha_verificada"):
                    print(
                        f"     -> resultado n8n (ejecución {actualizacion.get('ejecucion_n8n')}): "
                        f"recargo {actualizacion.get('recargo_dia_pct')}% enviado al Worker ReAct"
                    )
                else:
                    print("     -> fecha no verificada por n8n: el Worker ReAct cotiza sin recargo por día")
            elif nodo == "worker_react" and isinstance(actualizacion, dict):
                for p in actualizacion.get("pasos_react") or []:
                    print(
                        f"     -> ReAct iteración {p.get('iteracion')}: {p.get('herramienta')}({p.get('argumentos')})"
                    )
                if actualizacion.get("condicion_parada_react"):
                    print(f"     -> Condición de parada: {actualizacion.get('condicion_parada_react')}")
    return f"Total de saltos: {total}"


def diagrama() -> str:
    return graph.get_graph().draw_mermaid()
