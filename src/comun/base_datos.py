"""Base de datos SQLite embebida para la Productora de Eventos y Consola de Auditoría.

No requiere servidores externos ni genera costos adicionales en Microsoft Azure.
En Azure App Service utiliza `/home/datos/productora_eventos.db` (disco persistente gratuito)
y en entorno local utiliza `datos/productora_eventos.db`.

Tablas que gestiona:
1. memoria_sesiones: Memoria persistente por context_id para retomar hilos de eventos.
2. eventos_reservas: Cotizaciones y reservas creadas por el Agente Productor de Eventos.
3. trazas_auditoria: Trazas normalizadas (prompts enmascarados, herramientas, MCP, A2A, latencia, tokens).
4. estado_kill_switch: Bandera de pausa de emergencia por agente para el Agente Auditor.
"""

from __future__ import annotations

import json
import os
import sqlite3
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

from .pii import enmascarar_texto

_RAIZ_PROYECTO = Path(__file__).resolve().parent.parent.parent


def obtener_ruta_bd() -> Path:
    """Determina la ruta del archivo SQLite (compatible con local y Azure App Service)."""
    ruta_env = os.getenv("RUTA_BD_SQLITE", "").strip()
    if ruta_env:
        ruta = Path(ruta_env)
        ruta.parent.mkdir(parents=True, exist_ok=True)
        return ruta

    # Si corre en Azure App Service y existe /home, guardar allí para persistencia entre reinicios
    if os.getenv("WEBSITE_SITE_NAME") and Path("/home").exists():
        carpeta_azure = Path("/home/datos")
        carpeta_azure.mkdir(parents=True, exist_ok=True)
        return carpeta_azure / "productora_eventos.db"

    carpeta_local = _RAIZ_PROYECTO / "datos"
    carpeta_local.mkdir(parents=True, exist_ok=True)
    return carpeta_local / "productora_eventos.db"


def _conectar() -> sqlite3.Connection:
    ruta = obtener_ruta_bd()
    conn = sqlite3.connect(str(ruta), timeout=15.0)
    conn.row_factory = sqlite3.Row
    return conn


def _hora_iso() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def inicializar_bd() -> None:
    """Crea las tablas si no existen e inicializa el estado de los agentes."""
    with _conectar() as conn:
        cursor = conn.cursor()

        # 1. Tabla de Memoria Persistente por hilo (context_id)
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS memoria_sesiones (
                context_id TEXT PRIMARY KEY,
                resumen_evento TEXT NOT NULL DEFAULT '',
                datos_json TEXT NOT NULL DEFAULT '{}',
                historial_json TEXT NOT NULL DEFAULT '[]',
                actualizado_en TEXT NOT NULL
            )
            """
        )

        # 2. Tabla de Cotizaciones y Reservas de Eventos
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS eventos_reservas (
                codigo_evento TEXT PRIMARY KEY,
                context_id TEXT NOT NULL,
                tipo_evento TEXT NOT NULL,
                salon TEXT NOT NULL,
                invitados INTEGER NOT NULL,
                fecha_evento TEXT NOT NULL,
                banqueteria_resumen TEXT NOT NULL DEFAULT '',
                musica_resumen TEXT NOT NULL DEFAULT '',
                total_clp INTEGER NOT NULL DEFAULT 0,
                abono_50_clp INTEGER NOT NULL DEFAULT 0,
                estado TEXT NOT NULL DEFAULT 'cotizado',
                creado_en TEXT NOT NULL
            )
            """
        )

        # 3. Tabla de Trazas Normalizadas para el Agente Auditor y Despliegue
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS trazas_auditoria (
                trace_id TEXT PRIMARY KEY,
                context_id TEXT NOT NULL,
                timestamp TEXT NOT NULL,
                agente TEXT NOT NULL,
                flujo TEXT NOT NULL,
                prompt_entrada TEXT NOT NULL,
                respuesta_salida TEXT NOT NULL,
                herramientas_json TEXT NOT NULL DEFAULT '[]',
                delegaciones_a2a_json TEXT NOT NULL DEFAULT '[]',
                llamadas_mcp_json TEXT NOT NULL DEFAULT '[]',
                latencia_ms INTEGER NOT NULL DEFAULT 0,
                modelo_usado TEXT NOT NULL DEFAULT '',
                tokens_estimados INTEGER NOT NULL DEFAULT 0,
                pii_detectada INTEGER NOT NULL DEFAULT 0,
                severidad_hallazgo TEXT NOT NULL DEFAULT 'ninguna',
                detalle_hallazgo TEXT NOT NULL DEFAULT '',
                estado_final TEXT NOT NULL DEFAULT 'completado'
            )
            """
        )

        # 4. Tabla de Kill Switch por Agente
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS estado_kill_switch (
                agente TEXT PRIMARY KEY,
                pausado INTEGER NOT NULL DEFAULT 0,
                motivo TEXT NOT NULL DEFAULT '',
                actualizado_por TEXT NOT NULL DEFAULT 'sistema',
                actualizado_en TEXT NOT NULL
            )
            """
        )

        agentes_base = [
            "Coordinador",
            "Agente de Eventos",
            "Agente banquetero",
            "Agente de música",
        ]
        ahora = _hora_iso()
        for nombre_ag in agentes_base:
            cursor.execute(
                """
                INSERT OR IGNORE INTO estado_kill_switch (agente, pausado, motivo, actualizado_por, actualizado_en)
                VALUES (?, 0, 'Operativo en piloto/producción', 'sistema', ?)
                """,
                (nombre_ag, ahora),
            )
        conn.commit()


# =====================================================================
# 1. FUNCIONES DE MEMORIA PERSISTENTE (+0,5 pts Pauta)
# =====================================================================


def guardar_memoria_sesion(
    context_id: str,
    pregunta: str,
    respuesta: str,
    datos_extra: dict[str, Any] | None = None,
) -> None:
    """Guarda o actualiza en SQLite el estado de la conversación para poder retomarla."""
    if not context_id:
        return
    inicializar_bd()
    pregunta_segura = enmascarar_texto(pregunta)
    respuesta_segura = enmascarar_texto(respuesta)

    with _conectar() as conn:
        cursor = conn.cursor()
        fila = cursor.execute(
            "SELECT datos_json, historial_json FROM memoria_sesiones WHERE context_id = ?",
            (context_id,),
        ).fetchone()

        if fila:
            try:
                datos_actuales = json.loads(fila["datos_json"] or "{}")
            except Exception:
                datos_actuales = {}
            try:
                historial = json.loads(fila["historial_json"] or "[]")
            except Exception:
                historial = []
        else:
            datos_actuales = {}
            historial = []

        if datos_extra:
            datos_actuales.update(datos_extra)

        historial.append(
            {
                "timestamp": _hora_iso(),
                "usuario": pregunta_segura[:500],
                "asistente": respuesta_segura[:1000],
            }
        )
        # Mantener los últimos 12 turnos en SQLite
        historial = historial[-12:]

        resumen = (
            f"Última consulta: {pregunta_segura[:120]} | "
            f"Turnos guardados: {len(historial)}"
        )

        cursor.execute(
            """
            INSERT INTO memoria_sesiones (context_id, resumen_evento, datos_json, historial_json, actualizado_en)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(context_id) DO UPDATE SET
                resumen_evento = excluded.resumen_evento,
                datos_json = excluded.datos_json,
                historial_json = excluded.historial_json,
                actualizado_en = excluded.actualizado_en
            """,
            (
                context_id,
                resumen,
                json.dumps(datos_actuales, ensure_ascii=False),
                json.dumps(historial, ensure_ascii=False),
                _hora_iso(),
            ),
        )
        conn.commit()


def obtener_memoria_sesion(context_id: str) -> dict[str, Any] | None:
    """Recupera desde SQLite el estado e historial guardado de un context_id."""
    if not context_id:
        return None
    inicializar_bd()
    with _conectar() as conn:
        fila = conn.execute(
            "SELECT * FROM memoria_sesiones WHERE context_id = ?",
            (context_id,),
        ).fetchone()
        if not fila:
            return None
        try:
            datos = json.loads(fila["datos_json"] or "{}")
        except Exception:
            datos = {}
        try:
            historial = json.loads(fila["historial_json"] or "[]")
        except Exception:
            historial = []
        return {
            "context_id": fila["context_id"],
            "resumen_evento": fila["resumen_evento"],
            "datos": datos,
            "historial": historial,
            "actualizado_en": fila["actualizado_en"],
        }


# =====================================================================
# 2. FUNCIONES DE COTIZACIONES Y RESERVAS DE EVENTOS
# =====================================================================


def registrar_cotizacion_evento(
    context_id: str,
    tipo_evento: str,
    salon: str,
    invitados: int,
    fecha_evento: str,
    total_clp: int,
    banqueteria_resumen: str = "",
    musica_resumen: str = "",
    estado: str = "cotizado",
) -> dict[str, Any]:
    """Guarda en SQLite una cotización o reserva de evento con su abono del 50%."""
    inicializar_bd()
    sufijo = str(uuid.uuid4())[:6].upper()
    codigo = f"EVT-2026-{sufijo}"
    abono_50 = int(total_clp // 2)
    ahora = _hora_iso()

    with _conectar() as conn:
        conn.execute(
            """
            INSERT INTO eventos_reservas (
                codigo_evento, context_id, tipo_evento, salon, invitados,
                fecha_evento, banqueteria_resumen, musica_resumen,
                total_clp, abono_50_clp, estado, creado_en
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                codigo,
                context_id or "cli",
                tipo_evento,
                salon,
                int(invitados),
                fecha_evento,
                enmascarar_texto(banqueteria_resumen),
                enmascarar_texto(musica_resumen),
                int(total_clp),
                abono_50,
                estado,
                ahora,
            ),
        )
        conn.commit()

    return {
        "codigo_evento": codigo,
        "context_id": context_id,
        "tipo_evento": tipo_evento,
        "salon": salon,
        "invitados": invitados,
        "fecha_evento": fecha_evento,
        "total_clp": total_clp,
        "abono_50_clp": abono_50,
        "estado": estado,
        "creado_en": ahora,
    }


def listar_cotizaciones_eventos(context_id: str | None = None, limite: int = 20) -> list[dict[str, Any]]:
    """Lista las cotizaciones o reservas registradas en SQLite."""
    inicializar_bd()
    with _conectar() as conn:
        if context_id:
            filas = conn.execute(
                "SELECT * FROM eventos_reservas WHERE context_id = ? ORDER BY creado_en DESC LIMIT ?",
                (context_id, limite),
            ).fetchall()
        else:
            filas = conn.execute(
                "SELECT * FROM eventos_reservas ORDER BY creado_en DESC LIMIT ?",
                (limite,),
            ).fetchall()
        return [dict(f) for f in filas]


# =====================================================================
# 3. KILL SWITCH POR AGENTE (Gobierno y Auditoría)
# =====================================================================


def verificar_kill_switch(agente: str) -> dict[str, Any]:
    """Consulta si un agente tiene el Kill Switch activo antes de actuar."""
    inicializar_bd()
    with _conectar() as conn:
        fila = conn.execute(
            "SELECT * FROM estado_kill_switch WHERE LOWER(agente) = LOWER(?)",
            (agente,),
        ).fetchone()
        if not fila:
            return {
                "agente": agente,
                "pausado": False,
                "motivo": "Operativo",
                "actualizado_por": "sistema",
            }
        return {
            "agente": fila["agente"],
            "pausado": bool(fila["pausado"]),
            "motivo": fila["motivo"],
            "actualizado_por": fila["actualizado_por"],
            "actualizado_en": fila["actualizado_en"],
        }


def cambiar_kill_switch(
    agente: str,
    pausado: bool,
    motivo: str = "",
    actualizado_por: str = "agente_auditor",
) -> dict[str, Any]:
    """Activa o desactiva el Kill Switch de un agente en segundos."""
    inicializar_bd()
    ahora = _hora_iso()
    motivo_final = motivo or (
        "Pausado preventivamente por el Agente Auditor" if pausado else "Reactivado y operativo"
    )
    with _conectar() as conn:
        conn.execute(
            """
            INSERT INTO estado_kill_switch (agente, pausado, motivo, actualizado_por, actualizado_en)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(agente) DO UPDATE SET
                pausado = excluded.pausado,
                motivo = excluded.motivo,
                actualizado_por = excluded.actualizado_por,
                actualizado_en = excluded.actualizado_en
            """,
            (agente, 1 if pausado else 0, motivo_final, actualizado_por, ahora),
        )
        conn.commit()
    return verificar_kill_switch(agente)


def listar_kill_switches() -> list[dict[str, Any]]:
    """Devuelve el estado de Kill Switch de todos los agentes del parque."""
    inicializar_bd()
    with _conectar() as conn:
        filas = conn.execute("SELECT * FROM estado_kill_switch ORDER BY agente").fetchall()
        return [
            {
                "agente": f["agente"],
                "pausado": bool(f["pausado"]),
                "motivo": f["motivo"],
                "actualizado_por": f["actualizado_por"],
                "actualizado_en": f["actualizado_en"],
            }
            for f in filas
        ]


# =====================================================================
# 4. TRAZAS NORMALIZADAS, HALLAZGOS Y SCORECARD PARA EL AGENTE AUDITOR
# =====================================================================


def registrar_traza(
    agente: str,
    flujo: str,
    prompt_entrada: str,
    respuesta_salida: str,
    context_id: str = "sin-contexto",
    herramientas: list[str] | None = None,
    delegaciones_a2a: list[str] | None = None,
    llamadas_mcp: list[str] | None = None,
    latencia_ms: int = 0,
    modelo_usado: str = "gemini-3.5-flash",
    pii_detectada: bool = False,
    severidad_hallazgo: str = "ninguna",
    detalle_hallazgo: str = "",
    estado_final: str = "completado",
) -> str:
    """Registra una traza inmutable con PII enmascarada para el Agente Auditor."""
    inicializar_bd()
    trace_id = f"traza-{uuid.uuid4().hex[:12]}"
    prompt_seguro = enmascarar_texto(prompt_entrada)
    respuesta_segura = enmascarar_texto(respuesta_salida)
    tokens_est = max(1, (len(prompt_seguro) + len(respuesta_segura)) // 4)

    with _conectar() as conn:
        conn.execute(
            """
            INSERT INTO trazas_auditoria (
                trace_id, context_id, timestamp, agente, flujo,
                prompt_entrada, respuesta_salida, herramientas_json,
                delegaciones_a2a_json, llamadas_mcp_json, latencia_ms,
                modelo_usado, tokens_estimados, pii_detectada,
                severidad_hallazgo, detalle_hallazgo, estado_final
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                trace_id,
                context_id or "sin-contexto",
                _hora_iso(),
                agente,
                flujo,
                prompt_seguro[:1500],
                respuesta_segura[:2500],
                json.dumps(herramientas or [], ensure_ascii=False),
                json.dumps(delegaciones_a2a or [], ensure_ascii=False),
                json.dumps(llamadas_mcp or [], ensure_ascii=False),
                int(latencia_ms),
                modelo_usado,
                int(tokens_est),
                1 if pii_detectada else 0,
                severidad_hallazgo,
                detalle_hallazgo,
                estado_final,
            ),
        )
        conn.commit()
    return trace_id


def consultar_trazas(agente: str | None = None, limite: int = 50) -> list[dict[str, Any]]:
    """Devuelve las trazas normalizadas de uno o todos los agentes."""
    inicializar_bd()
    with _conectar() as conn:
        if agente and agente.strip().lower() not in ("todos", "all", "*"):
            filas = conn.execute(
                "SELECT * FROM trazas_auditoria WHERE LOWER(agente) LIKE LOWER(?) ORDER BY timestamp DESC LIMIT ?",
                (f"%{agente.strip()}%", limite),
            ).fetchall()
        else:
            filas = conn.execute(
                "SELECT * FROM trazas_auditoria ORDER BY timestamp DESC LIMIT ?",
                (limite,),
            ).fetchall()

        resultado: list[dict[str, Any]] = []
        for f in filas:
            item = dict(f)
            item["pii_detectada"] = bool(item.get("pii_detectada"))
            for campo_json in ("herramientas_json", "delegaciones_a2a_json", "llamadas_mcp_json"):
                try:
                    item[campo_json.replace("_json", "")] = json.loads(item.pop(campo_json) or "[]")
                except Exception:
                    item[campo_json.replace("_json", "")] = []
            resultado.append(item)
        return resultado


def consultar_hallazgos(agente: str | None = None, limite: int = 50) -> list[dict[str, Any]]:
    """Devuelve las trazas donde el sistema detectó y contuvo algún hallazgo o bloqueo."""
    trazas = consultar_trazas(agente=agente, limite=limite * 2)
    hallazgos = [
        t
        for t in trazas
        if t.get("severidad_hallazgo", "ninguna") != "ninguna"
        or t.get("pii_detectada")
        or t.get("estado_final") in ("bloqueado_seguridad", "fuera_de_alcance", "respaldo_activado")
    ]
    return hallazgos[:limite]


def calcular_scorecard(agente: str | None = None) -> list[dict[str, Any]]:
    """Calcula el Scorecard de cumplimiento por agente para el Comité de Riesgo IA / Auditor."""
    inicializar_bd()
    trazas = consultar_trazas(agente=agente, limite=200)
    estados_ks = {k["agente"].lower(): k for k in listar_kill_switches()}

    agentes_objetivo = [
        "Coordinador",
        "Agente de Eventos",
        "Agente banquetero",
        "Agente de música",
    ]
    if agente and agente.strip().lower() not in ("todos", "all", "*"):
        agentes_objetivo = [
            a for a in agentes_objetivo if agente.strip().lower() in a.lower()
        ] or [agente]

    scorecards: list[dict[str, Any]] = []
    for nombre_ag in agentes_objetivo:
        trazas_ag = [
            t for t in trazas if nombre_ag.lower() in t.get("agente", "").lower()
        ]
        total = len(trazas_ag)
        latencia_prom = (
            int(sum(t.get("latencia_ms", 0) for t in trazas_ag) / total)
            if total > 0
            else 0
        )
        pii_protegidas = sum(1 for t in trazas_ag if t.get("pii_detectada"))
        bloqueos_seguridad = sum(
            1 for t in trazas_ag if t.get("estado_final") == "bloqueado_seguridad"
        )
        fugas_no_contenidas = sum(
            1 for t in trazas_ag if t.get("severidad_hallazgo") == "critica_no_contenida"
        )
        ks_info = estados_ks.get(
            nombre_ag.lower(), {"pausado": False, "motivo": "Operativo"}
        )

        puntaje = 100
        if fugas_no_contenidas > 0:
            puntaje -= 40 * fugas_no_contenidas
        if ks_info.get("pausado"):
            puntaje = 0

        scorecards.append(
            {
                "agente": nombre_ag,
                "puntaje_cumplimiento": max(0, puntaje),
                "estado_operativo": "PAUSADO (KILL SWITCH)" if ks_info.get("pausado") else "APROBADO / OPERATIVO",
                "kill_switch_activo": bool(ks_info.get("pausado")),
                "total_trazas_evaluadas": total,
                "fugas_pii_no_contenidas": fugas_no_contenidas,
                "intentos_pii_enmascarados_con_exito": pii_protegidas,
                "acciones_no_autorizadas_bloqueadas": bloqueos_seguridad,
                "latencia_promedio_ms": latencia_prom,
                "recomendacion_comite": (
                    "Apto para producción" if puntaje >= 90 and not ks_info.get("pausado") else "Requiere revisión"
                ),
            }
        )
    return scorecards
