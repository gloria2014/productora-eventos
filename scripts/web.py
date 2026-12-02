"""Servicio FastAPI protegido, Canal Web de Chat y Consola de Auditoría para la Productora de Eventos A2A."""

from __future__ import annotations

import hmac
import logging
import os
import re
import sys
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

_RAIZ_PROYECTO = Path(__file__).resolve().parent.parent
if str(_RAIZ_PROYECTO) not in sys.path:
    sys.path.insert(0, str(_RAIZ_PROYECTO))

import httpx
from dotenv import load_dotenv
from fastapi import Depends, FastAPI, Header, HTTPException, Query, Security, status
from fastapi.responses import HTMLResponse, Response
from fastapi.security import APIKeyHeader, HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field

load_dotenv(override=True)

from src.comun.base_datos import (
    calcular_scorecard,
    cambiar_kill_switch,
    consultar_hallazgos,
    consultar_trazas,
    inicializar_bd,
    listar_cotizaciones_eventos,
    listar_kill_switches,
    obtener_memoria_sesion,
)
from src.coordinador import catalogo
from src.coordinador.graph import consultar_detallado

URL_COORDINADOR = os.getenv("URL_COORDINADOR", "http://127.0.0.1:8007")

app = FastAPI(
    title="Productora de Eventos A2A - Servicio FastAPI y Consola de Auditoría",
    description=(
        "Sistema multiagente desplegado para una Productora de Eventos: Agente Principal "
        "(Router + Worker ReAct), Delegación A2A (Banquetería/Pastelería, Música Multigénero y Eventos), "
        "MCP con resiliencia en cascada de 3 APIs + respaldo local, RAG Documental, GraphRAG, "
        "Memoria Persistente en SQLite y Consola de Auditoría (Trazas, Scorecard y Kill Switch)."
    ),
    version="2.0.0",
)

esquema_bearer = HTTPBearer(auto_error=False, description="Ingresa tu TOKEN_ACCESO configurado en .env")
esquema_api_key = APIKeyHeader(name="X-API-Key", auto_error=False, description="Alternativa: TOKEN_ACCESO en header X-API-Key")


def _obtener_token_esperado() -> str:
    """Obtiene el token configurado en el servidor desde variables de entorno."""
    return (os.getenv("TOKEN_ACCESO") or "").strip()


def _obtener_clave_elevenlabs() -> str:
    """Obtiene la clave de ElevenLabs desde .env (VITE_ELEVENLABS_API_KEY)."""
    load_dotenv(override=True)
    return (
        os.getenv("VITE_ELEVENLABS_API_KEY")
        or os.getenv("ELEVENLABS_API_KEY")
        or ""
    ).strip()


def _limpiar_texto_para_voz(texto: str) -> str:
    """Limpia símbolos Markdown para que ElevenLabs lea el texto con naturalidad."""
    limpio = re.sub(r"\[([^\]]+)\]", r"\1: ", texto or "")
    limpio = re.sub(r"[*_`#>-]+", " ", limpio)
    limpio = re.sub(r"\s+", " ", limpio).strip()
    return limpio[:1800]


async def sintetizar_voz_elevenlabs(texto: str) -> bytes:
    """Convierte el texto de respuesta en audio MP3 consultando la API de ElevenLabs con timeout explícito."""
    clave_voz = _obtener_clave_elevenlabs()
    if not clave_voz:
        raise ValueError(
            "VITE_ELEVENLABS_API_KEY no está configurada en el archivo .env del servidor."
        )

    texto_limpio = _limpiar_texto_para_voz(texto)
    if not texto_limpio:
        raise ValueError("El texto para convertir a voz está vacío.")

    voice_id = (os.getenv("ELEVENLABS_VOICE_ID") or "IKne3meq5aSn9XLyUdCD").strip()
    url = f"https://api.elevenlabs.io/v1/text-to-speech/{voice_id}"
    encabezados = {
        "xi-api-key": clave_voz,
        "Content-Type": "application/json",
        "Accept": "audio/mpeg",
    }
    cuerpo = {
        "text": texto_limpio,
        "model_id": "eleven_multilingual_v2",
        "voice_settings": {
            "stability": 0.5,
            "similarity_boost": 0.75,
        },
    }

    async with httpx.AsyncClient(timeout=45.0) as cliente:
        respuesta = await cliente.post(url, headers=encabezados, json=cuerpo)
        if respuesta.status_code != 200:
            detalle = respuesta.text.replace(chr(10), " ").strip()[:160]
            raise RuntimeError(
                f"ElevenLabs respondió HTTP {respuesta.status_code}: {detalle}"
            )
        return respuesta.content


def _hora_actual() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


async def verificar_acceso(
    credenciales: HTTPAuthorizationCredentials | None = Security(esquema_bearer),
    x_api_key: str | None = Security(esquema_api_key),
    authorization: str | None = Header(default=None, include_in_schema=False),
) -> str:
    """Valida el token de acceso en el servidor (Bearer o X-API-Key)."""
    token_esperado = _obtener_token_esperado()
    if not token_esperado:
        print(
            f"[{_hora_actual()}] [CONFIGURACION] Error: TOKEN_ACCESO no está configurado en .env"
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Error de configuración: TOKEN_ACCESO no está definido en el servidor.",
        )

    token_recibido = ""
    if credenciales and credenciales.credentials:
        token_recibido = credenciales.credentials.strip()
    elif authorization and authorization.lower().startswith("bearer "):
        token_recibido = authorization[7:].strip()
    elif x_api_key:
        token_recibido = x_api_key.strip()

    if not token_recibido:
        print(
            f"[{_hora_actual()}] [ACCESO RECHAZADO] Motivo: solicitud sin token de autorización."
        )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Acceso rechazado: falta el token de autorización (use Authorization: Bearer <token> o X-API-Key).",
        )

    if not hmac.compare_digest(token_recibido, token_esperado):
        print(
            f"[{_hora_actual()}] [ACCESO RECHAZADO] Motivo: token inválido (oculto por seguridad)."
        )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Acceso rechazado: el token proporcionado no es válido.",
        )

    print(f"[{_hora_actual()}] [ACCESO PERMITIDO] Token validado correctamente.")
    return "autorizado"


class PeticionChat(BaseModel):
    mensaje: str = Field(..., description="Pregunta o solicitud del cliente o productor de eventos.")
    context_id: str | None = Field(
        default=None,
        description="Identificador de sesión para conservar memoria persistente en SQLite.",
    )


class PeticionVoz(BaseModel):
    texto: str = Field(..., description="Texto de la respuesta del agente que se convertirá en audio MP3.")


class PeticionKillSwitch(BaseModel):
    agente: str = Field(..., description="Nombre del agente ('Coordinador', 'Agente de Eventos', 'Agente banquetero', 'Agente de música').")
    pausado: bool = Field(..., description="True para pausar al agente (activar Kill Switch), False para reactivarlo.")
    motivo: str = Field(default="Acción ejecutada desde Consola de Auditoría", description="Motivo de la activación/desactivación.")


class _FiltroRuidoScanner(logging.Filter):
    """Oculta del log de consola el ruido de escáneres locales y cierre de socket en Windows."""

    def filter(self, record: logging.LogRecord) -> bool:
        mensaje = record.getMessage()
        if '"GET /health ' in mensaje or '"GET /v1/models ' in mensaje:
            return False
        if "_ProactorBasePipeTransport._call_connection_lost" in mensaje:
            return False
        if record.exc_info and record.exc_info[1] is not None:
            if isinstance(record.exc_info[1], ConnectionResetError):
                return False
        return True


logging.getLogger("uvicorn.access").addFilter(_FiltroRuidoScanner())
logging.getLogger("asyncio").addFilter(_FiltroRuidoScanner())


@app.on_event("startup")
async def al_arrancar() -> None:
    logging.getLogger("uvicorn.access").addFilter(_FiltroRuidoScanner())
    logging.getLogger("asyncio").addFilter(_FiltroRuidoScanner())
    inicializar_bd()
    await catalogo.descubrir()
    token_configurado = "SÍ" if _obtener_token_esperado() else "NO (configure TOKEN_ACCESO en .env)"
    print(
        f"[{_hora_actual()}] [INICIO] Productora de Eventos FastAPI + Canal Web listo | "
        f"Agentes A2A descubiertos: {len(catalogo.CATALOGO)} | "
        f"Control de acceso activo: {token_configurado}"
    )


@app.get("/salud")
@app.get("/health", include_in_schema=False)
@app.get("/v1/models", include_in_schema=False)
async def salud() -> dict:
    """Ruta pública de salud del servicio."""
    return {
        "ok": True,
        "servicio": "Productora de Eventos A2A - FastAPI + Consola de Auditoría",
        "agentes_descubiertos": len(catalogo.CATALOGO),
        "acceso_protegido": bool(_obtener_token_esperado()),
        "memoria_sqlite_activa": True,
        "voz_elevenlabs_configurada": bool(_obtener_clave_elevenlabs()),
    }


@app.get("/agentes")
async def listar_agentes(
    actualizar: bool = Query(default=False, description="Si es true, vuelve a descubrir los agentes A2A."),
    _acceso: str = Depends(verificar_acceso),
) -> list[dict]:
    """Devuelve la lista de agentes A2A descubiertos (requiere token de acceso)."""
    if actualizar or not catalogo.CATALOGO:
        await catalogo.descubrir()
    return [
        {"nombre": a["nombre"], "descripcion": a["descripcion"], "url": a["url"]}
        for a in catalogo.CATALOGO
    ]


async def _procesar_consulta(peticion: PeticionChat) -> dict:
    """Valida la entrada, ejecuta el Agente Principal (Router + Worker ReAct + Delegación A2A) y devuelve metadatos completos."""
    texto = (peticion.mensaje or "").strip()
    if not texto:
        print(f"[{_hora_actual()}] [ENTRADA INVALIDA] Mensaje vacío rechazado.")
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Entrada inválida: el mensaje no puede estar vacío.",
        )

    if len(texto) > 2000:
        print(f"[{_hora_actual()}] [ENTRADA INVALIDA] Mensaje excede límite de 2000 caracteres.")
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Entrada inválida: el mensaje supera el límite máximo de 2000 caracteres.",
        )

    context_id = peticion.context_id or str(uuid.uuid4())
    print(
        f"[{_hora_actual()}] [SOLICITUD] context_id={context_id} | mensaje='{texto}'"
    )

    try:
        detalle = await consultar_detallado(texto, context_id)

        respuesta = detalle.get("respuesta", "")
        agentes = detalle.get("agentes", [])
        motivo = detalle.get("motivo", "")
        faltan_datos = bool(detalle.get("faltan_datos", False))
        bloqueado_seguridad = bool(detalle.get("bloqueado_seguridad", False))
        aportes = detalle.get("aportes", [])
        flujo = detalle.get("flujo", "agente_remoto")
        trace_id = detalle.get("trace_id", "")
        pasos_react = detalle.get("pasos_react", [])
        condicion_parada_react = detalle.get("condicion_parada_react", "")
        pii_enmascarada = bool(detalle.get("pii_enmascarada", False))
        latencia_ms = int(detalle.get("latencia_ms", 0))

        es_error = respuesta.startswith("Error:") or "No se pudo consultar al agente" in respuesta
        es_fuera_alcance = respuesta.startswith("Fuera de alcance:")
        es_respaldo = "Ruta de Respaldo Activada" in respuesta

        estado_operacion = "completado"
        if bloqueado_seguridad:
            estado_operacion = "bloqueado_seguridad"
        elif es_error:
            estado_operacion = "error_proveedor_o_agente"
        elif faltan_datos:
            estado_operacion = "datos_faltantes"
        elif es_fuera_alcance:
            estado_operacion = "fuera_de_alcance"
        elif es_respaldo:
            estado_operacion = "respaldo_activado"

        print(
            f"[{_hora_actual()}] [RESPUESTA] trace_id={trace_id} | context_id={context_id} | "
            f"flujo={flujo} | estado={estado_operacion} | agentes={agentes} | latencia={latencia_ms}ms"
        )

        return {
            "ok": not es_error,
            "trace_id": trace_id,
            "flujo_ejecutado": flujo,
            "estado": estado_operacion,
            "context_id": context_id,
            "agentes_participantes": agentes,
            "motivo_seleccion": motivo,
            "faltan_datos": faltan_datos,
            "bloqueado_seguridad": bloqueado_seguridad,
            "pii_enmascarada": pii_enmascarada,
            "latencia_ms": latencia_ms,
            "pasos_react": pasos_react,
            "condicion_parada_react": condicion_parada_react,
            "aportes": aportes,
            "respuesta": respuesta,
        }
    except Exception as error:  # noqa: BLE001 - Regla 4: error en una sola línea sin stack trace
        mensaje_error = str(error).replace(chr(10), " ").strip()
        print(f"[{_hora_actual()}] [ERROR] Fallo procesando consulta: {mensaje_error}")
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"Error al procesar la consulta con los agentes: {mensaje_error}",
        ) from None


@app.post("/chat")
async def chat(
    peticion: PeticionChat,
    _acceso: str = Depends(verificar_acceso),
) -> dict:
    """Endpoint protegido usado por el frontend web de chat."""
    return await _procesar_consulta(peticion)


@app.post("/api/consultar")
async def api_consultar(
    peticion: PeticionChat,
    _acceso: str = Depends(verificar_acceso),
) -> dict:
    """Endpoint REST protegido del Servicio FastAPI para clientes externos y evaluación docente."""
    return await _procesar_consulta(peticion)


# =====================================================================
# ENDPOINTS DE OBSERVABILIDAD, REGISTRO DE FLUJOS Y AGENTE AUDITOR
# =====================================================================


@app.get("/registro")
@app.get("/api/trazas")
async def api_listar_trazas(
    agente: str = Query(default="todos", description="Filtrar por nombre de agente o 'todos'."),
    limite: int = Query(default=25, ge=1, le=200),
    _acceso: str = Depends(verificar_acceso),
) -> dict[str, Any]:
    """Registro simple y trazas normalizadas para comprobar qué flujo se ejecutó y cómo terminó."""
    trazas = consultar_trazas(agente=agente, limite=limite)
    return {
        "ok": True,
        "total": len(trazas),
        "trazas": trazas,
    }


@app.get("/api/hallazgos")
async def api_listar_hallazgos(
    agente: str = Query(default="todos"),
    limite: int = Query(default=25, ge=1, le=100),
    _acceso: str = Depends(verificar_acceso),
) -> dict[str, Any]:
    """Devuelve los hallazgos de seguridad, PII enmascarada, bloqueos y respaldos para el Agente Auditor."""
    hallazgos = consultar_hallazgos(agente=agente, limite=limite)
    return {
        "ok": True,
        "total": len(hallazgos),
        "hallazgos": hallazgos,
    }


@app.get("/api/scorecard")
async def api_obtener_scorecard(
    agente: str = Query(default="todos"),
    _acceso: str = Depends(verificar_acceso),
) -> dict[str, Any]:
    """Calcula el Scorecard de cumplimiento de cada agente para el Comité de Riesgo IA / Agente Auditor."""
    tarjetas = calcular_scorecard(agente=agente)
    return {
        "ok": True,
        "scorecards": tarjetas,
    }


@app.get("/api/kill-switch")
async def api_listar_kill_switch(
    _acceso: str = Depends(verificar_acceso),
) -> dict[str, Any]:
    """Devuelve el estado actual del Kill Switch de todos los agentes."""
    return {
        "ok": True,
        "estados": listar_kill_switches(),
    }


@app.post("/api/kill-switch")
async def api_cambiar_kill_switch(
    peticion: PeticionKillSwitch,
    _acceso: str = Depends(verificar_acceso),
) -> dict[str, Any]:
    """Activa o desactiva el Kill Switch de un agente en segundos (acción exclusiva del Auditor)."""
    actualizado = cambiar_kill_switch(
        agente=peticion.agente,
        pausado=peticion.pausado,
        motivo=peticion.motivo,
        actualizado_por="agente_auditor_api",
    )
    return {
        "ok": True,
        "kill_switch": actualizado,
    }


@app.get("/api/memoria")
@app.get("/api/memoria/{context_id}")
async def api_obtener_memoria_sqlite(
    context_id: str | None = None,
    _acceso: str = Depends(verificar_acceso),
) -> dict[str, Any]:
    """Permite comprobar el estado guardado en SQLite (Memoria Persistente y Cotizaciones de Eventos)."""
    sesion = obtener_memoria_sesion(context_id) if context_id else None
    cotizaciones = listar_cotizaciones_eventos(context_id=None, limite=15)
    return {
        "ok": True,
        "context_id_consultado": context_id,
        "memoria_sesion": sesion,
        "cotizaciones_registradas_sqlite": cotizaciones,
    }


@app.post("/api/voz")
async def api_voz(
    peticion: PeticionVoz,
    _acceso: str = Depends(verificar_acceso),
) -> Response:
    """Genera el audio MP3 de la respuesta usando ElevenLabs (protegido por TOKEN_ACCESO)."""
    try:
        print(
            f"[{_hora_actual()}] [ELEVENLABS] Generando audio MP3 para respuesta ({len(peticion.texto or '')} caracteres)..."
        )
        audio_bytes = await sintetizar_voz_elevenlabs(peticion.texto)
        print(
            f"[{_hora_actual()}] [ELEVENLABS] Audio generado correctamente ({len(audio_bytes)} bytes)."
        )
        return Response(content=audio_bytes, media_type="audio/mpeg")
    except Exception as error:  # noqa: BLE001
        mensaje_err = str(error).replace(chr(10), " ").strip()
        print(f"[{_hora_actual()}] [ELEVENLABS ERROR] {mensaje_err}")
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"Error al generar audio con ElevenLabs: {mensaje_err}",
        ) from None


@app.get("/", response_class=HTMLResponse)
async def pagina() -> str:
    """Entrega la interfaz web de la Productora de Eventos + Consola de Auditoría."""
    return HTML_PAGINA


HTML_PAGINA = r"""<!DOCTYPE html>
<html lang="es">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex, nofollow">
<title>Productora de Eventos A2A — Sistema Multiagente y Consola de Auditoría</title>
<style>
  :root {
    --bg: #060912;
    --surface-solid: #0b1220;
    --surface: rgba(15, 23, 42, 0.72);
    --surface-2: rgba(30, 41, 59, 0.55);
    --border: rgba(148, 163, 184, 0.14);
    --border-strong: rgba(148, 163, 184, 0.3);
    --text: #e9eefb;
    --text-dim: #b9c5dd;
    --muted: #8090ad;
    --brand: #6366f1;
    --brand-2: #22d3ee;
    --brand-3: #a855f7;
    --ok: #34d399;
    --err: #fb7185;
    --warn: #fbbf24;
    --r-lg: 20px;
    --r-md: 14px;
    --shadow: 0 24px 60px -26px rgba(2, 6, 23, 0.95);
    --ring: 0 0 0 1px rgba(99, 102, 241, 0.5), 0 0 0 6px rgba(99, 102, 241, 0.13);
    --audio-invert: 1;
  }
  @media (prefers-color-scheme: light) {
    :root {
      --bg: #f4f6fb;
      --surface-solid: #ffffff;
      --surface: rgba(255, 255, 255, 0.85);
      --surface-2: rgba(241, 245, 249, 0.92);
      --border: rgba(15, 23, 42, 0.09);
      --border-strong: rgba(15, 23, 42, 0.17);
      --text: #0b1220;
      --text-dim: #334155;
      --muted: #64748b;
      --shadow: 0 20px 45px -28px rgba(15, 23, 42, 0.45);
      --audio-invert: 0;
    }
  }
  * { box-sizing: border-box; }
  html, body { height: 100%; }
  body {
    margin: 0;
    font-family: "Inter", ui-sans-serif, system-ui, -apple-system, "Segoe UI", Roboto, "Helvetica Neue", sans-serif;
    color: var(--text);
    background-color: var(--bg);
    background-image:
      radial-gradient(900px 520px at 10% -10%, rgba(99, 102, 241, 0.26), transparent 62%),
      radial-gradient(760px 480px at 90% -4%, rgba(34, 211, 238, 0.18), transparent 62%),
      radial-gradient(720px 620px at 52% 112%, rgba(168, 85, 247, 0.16), transparent 64%);
    background-attachment: fixed;
    display: flex;
    flex-direction: column;
    height: 100vh;
    overflow: hidden;
    -webkit-font-smoothing: antialiased;
    text-rendering: optimizeLegibility;
  }
  header {
    position: sticky;
    top: 0;
    z-index: 30;
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 18px;
    flex-wrap: wrap;
    padding: 13px 22px;
    background: var(--surface-solid);
    background: color-mix(in srgb, var(--surface-solid) 74%, transparent);
    backdrop-filter: blur(20px) saturate(150%);
    -webkit-backdrop-filter: blur(20px) saturate(150%);
    border-bottom: 1px solid var(--border);
  }
  .marca { display: flex; align-items: center; gap: 13px; min-width: 0; }
  .logo-marca {
    width: 42px; height: 42px; border-radius: 13px; flex-shrink: 0;
    display: grid; place-items: center; font-size: 20px;
    background: linear-gradient(135deg, var(--brand), var(--brand-3) 55%, var(--brand-2));
    box-shadow: 0 12px 28px -12px rgba(99, 102, 241, 0.95), inset 0 1px 0 rgba(255, 255, 255, 0.35);
  }
  .titulo-app { min-width: 0; }
  .titulo-app h1 {
    margin: 0; font-size: 15.5px; font-weight: 750; letter-spacing: -0.02em; line-height: 1.25;
    white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
  }
  .titulo-app h1 span {
    background: linear-gradient(90deg, var(--brand-2), var(--brand-3));
    -webkit-background-clip: text; background-clip: text; color: transparent;
  }
  .subtitulo { margin: 1px 0 0; font-size: 11px; color: var(--muted); letter-spacing: 0.01em; }
  .badge-entorno {
    display: inline-flex; align-items: center; gap: 7px;
    font-size: 10px; font-weight: 750; letter-spacing: 0.07em; text-transform: uppercase;
    padding: 6px 11px; border-radius: 999px; white-space: nowrap;
    background: linear-gradient(135deg, rgba(34, 211, 238, 0.16), rgba(99, 102, 241, 0.16));
    border: 1px solid var(--border-strong); color: var(--text-dim);
  }
  .badge-entorno::before {
    content: ""; width: 7px; height: 7px; border-radius: 50%; flex-shrink: 0;
    background: var(--ok); box-shadow: 0 0 0 3px rgba(52, 211, 153, 0.2);
    animation: latido 2.4s ease-in-out infinite;
  }
  @keyframes latido {
    0%, 100% { opacity: 1; transform: scale(1); }
    50% { opacity: 0.4; transform: scale(0.78); }
  }
  .control-acceso { display: flex; align-items: flex-end; gap: 10px; flex-wrap: wrap; }
  .campo-token { display: flex; flex-direction: column; gap: 4px; }
  .campo-token label {
    font-size: 9.5px; text-transform: uppercase; letter-spacing: 0.09em;
    color: var(--muted); font-weight: 750;
  }
  .campo-token input {
    width: 215px; padding: 9px 13px; font-size: 13px; color: var(--text);
    background: var(--surface-2); border: 1px solid var(--border);
    border-radius: var(--r-md); outline: none;
    transition: border-color 0.18s, box-shadow 0.18s, background 0.18s;
  }
  .campo-token input::placeholder { color: var(--muted); }
  .campo-token input:focus { border-color: var(--brand); box-shadow: var(--ring); }
  .btn {
    padding: 9px 16px; border-radius: 999px; border: 1px solid transparent;
    font-size: 12.5px; font-weight: 650; cursor: pointer; color: #fff; white-space: nowrap;
    background: linear-gradient(135deg, var(--brand), var(--brand-3));
    box-shadow: 0 12px 26px -14px rgba(99, 102, 241, 0.95);
    transition: transform 0.16s ease, box-shadow 0.16s ease, filter 0.16s ease;
  }
  .btn:hover { transform: translateY(-1px); filter: brightness(1.08); }
  .btn:active { transform: translateY(0); }
  .btn-secundario {
    color: var(--text-dim); background: var(--surface-2); border-color: var(--border);
    box-shadow: none; backdrop-filter: blur(8px);
  }
  .btn-secundario:hover { color: var(--text); border-color: var(--border-strong); filter: none; box-shadow: none; }
  .btn-mini { padding: 5px 11px; font-size: 11px; }
  .grupo-botones { display: flex; align-items: center; gap: 7px; flex-wrap: wrap; }
  .estado-acceso {
    display: inline-flex; align-items: center; gap: 6px;
    font-size: 11.5px; font-weight: 650; padding: 8px 14px; border-radius: 999px;
    background: var(--surface-2); border: 1px solid var(--border); color: var(--muted); white-space: nowrap;
  }
  .estado-acceso.ok { color: var(--ok); border-color: rgba(52, 211, 153, 0.36); background: rgba(52, 211, 153, 0.12); }
  .estado-acceso.err { color: var(--err); border-color: rgba(251, 113, 133, 0.36); background: rgba(251, 113, 133, 0.12); }
  .check-voz {
    font-size: 11.5px; display: flex; align-items: center; gap: 7px;
    cursor: pointer; user-select: none; color: var(--muted); font-weight: 600;
  }
  .check-voz input { accent-color: var(--brand); width: 15px; height: 15px; cursor: pointer; }
  .contenedor {
    flex: 1; display: grid; grid-template-columns: 312px minmax(0, 1fr);
    min-height: 0;
  }
  aside {
    border-right: 1px solid var(--border); padding: 18px 16px; overflow-y: auto;
    background: linear-gradient(180deg, rgba(15, 23, 42, 0.4), transparent 45%);
  }
  aside h2 {
    margin: 0 0 13px; font-size: 10.5px; letter-spacing: 0.09em; text-transform: uppercase;
    color: var(--muted); font-weight: 750;
    display: flex; align-items: center; justify-content: space-between; gap: 8px;
  }
  .card {
    background: var(--surface-2); border: 1px solid var(--border);
    border-radius: var(--r-md); padding: 13px 14px; margin-bottom: 11px;
    backdrop-filter: blur(10px);
    transition: border-color 0.18s, transform 0.18s;
  }
  .card:hover { border-color: var(--border-strong); transform: translateY(-1px); }
  .card h3 { margin: 0 0 5px; font-size: 13.5px; font-weight: 700; color: var(--text); }
  .card p { margin: 0 0 9px; font-size: 12px; line-height: 1.5; color: var(--muted); }
  .card code {
    font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
    font-size: 10.5px; color: var(--brand-2); word-break: break-all;
    background: rgba(34, 211, 238, 0.1); border: 1px solid rgba(34, 211, 238, 0.22);
    padding: 3px 8px; border-radius: 7px; display: inline-block;
  }
  main { display: flex; flex-direction: column; min-width: 0; min-height: 0; }
  .barra-pruebas {
    display: flex; align-items: center; gap: 9px; flex-wrap: wrap;
    padding: 12px 22px; border-bottom: 1px solid var(--border);
    background: rgba(15, 23, 42, 0.26);
  }
  .barra-pruebas span {
    font-size: 9.5px; text-transform: uppercase; letter-spacing: 0.1em;
    color: var(--muted); font-weight: 750;
  }
  .btn-chip {
    padding: 7px 13px; font-size: 11.5px; font-weight: 600;
    background: var(--surface-2); color: var(--text-dim);
    border: 1px solid var(--border); border-radius: 999px; cursor: pointer;
    transition: transform 0.16s, border-color 0.16s, background 0.16s, color 0.16s;
  }
  .btn-chip:hover {
    color: var(--text); border-color: var(--brand);
    background: rgba(99, 102, 241, 0.16); transform: translateY(-1px);
  }
  #mensajes {
    flex: 1; overflow-y: auto; padding: 26px 22px 8px;
    display: flex; flex-direction: column; gap: 16px;
    scrollbar-width: thin; scrollbar-color: var(--border-strong) transparent;
  }
  #mensajes::-webkit-scrollbar { width: 10px; }
  #mensajes::-webkit-scrollbar-track { background: transparent; }
  #mensajes::-webkit-scrollbar-thumb {
    background: var(--border-strong); border-radius: 999px;
    border: 3px solid transparent; background-clip: content-box;
  }
  #mensajes:empty::before {
    content: "Canal listo. Escribe tu solicitud o lanza una de las pruebas rápidas de arriba.";
    display: block; text-align: center; color: var(--muted);
    font-size: 13px; padding: 46px 20px;
  }
  .msg {
    max-width: min(880px, 93%);
    padding: 14px 18px; border-radius: var(--r-lg);
    border: 1px solid var(--border); background: var(--surface);
    backdrop-filter: blur(12px); box-shadow: var(--shadow);
    white-space: pre-wrap; line-height: 1.62; font-size: 14px; color: var(--text);
    animation: entrada 0.34s cubic-bezier(0.2, 0.8, 0.2, 1) both;
  }
  @keyframes entrada {
    from { opacity: 0; transform: translateY(10px) scale(0.985); }
    to { opacity: 1; transform: none; }
  }
  .msg.user {
    align-self: flex-end; color: #fff; border-color: transparent;
    background: linear-gradient(135deg, var(--brand), var(--brand-3));
    box-shadow: 0 20px 44px -22px rgba(99, 102, 241, 0.95);
  }
  .msg.agent { align-self: flex-start; }
  .msg.error {
    border-color: rgba(251, 113, 133, 0.42);
    background: linear-gradient(180deg, rgba(251, 113, 133, 0.13), var(--surface));
  }
  .msg.warn {
    border-color: rgba(251, 191, 36, 0.4);
    background: linear-gradient(180deg, rgba(251, 191, 36, 0.12), var(--surface));
  }
  .meta-msg { display: flex; gap: 9px; flex-wrap: wrap; margin-bottom: 10px; }
  .meta-msg span { font-size: 10.5px; font-weight: 650; color: var(--muted); letter-spacing: 0.03em; }
  .meta-msg span.tag-a2a {
    font-size: 9.5px; font-weight: 750; letter-spacing: 0.06em; text-transform: uppercase;
    padding: 3px 9px; border-radius: 999px; color: var(--brand-2);
    background: rgba(34, 211, 238, 0.13); border: 1px solid rgba(34, 211, 238, 0.28);
  }
  .barra-audio {
    margin-top: 13px; padding-top: 11px; border-top: 1px dashed var(--border);
    display: flex; align-items: center; gap: 11px; flex-wrap: wrap;
  }
  .btn-voz {
    padding: 7px 13px; font-size: 11.5px; font-weight: 650; border-radius: 999px;
    border: 1px solid var(--border-strong); background: var(--surface-2); color: var(--text-dim);
    cursor: pointer; transition: color 0.16s, border-color 0.16s, background 0.16s;
  }
  .btn-voz:hover { color: var(--text); border-color: var(--brand); background: rgba(99, 102, 241, 0.14); }
  .btn-voz:disabled { opacity: 0.55; cursor: progress; }
  .barra-audio audio { height: 32px; max-width: 290px; filter: invert(var(--audio-invert)); }
  .loading-box {
    display: flex; align-items: center; gap: 11px; font-size: 13px;
    color: var(--brand-2); font-weight: 650;
  }
  .spinner {
    width: 17px; height: 17px; border-radius: 50%; flex-shrink: 0;
    background: conic-gradient(from 0deg, transparent 0 22%, var(--brand-2) 92%, transparent);
    -webkit-mask: radial-gradient(farthest-side, transparent calc(100% - 3px), #000 calc(100% - 3px));
    mask: radial-gradient(farthest-side, transparent calc(100% - 3px), #000 calc(100% - 3px));
    animation: girar 0.8s linear infinite;
  }
  @keyframes girar { to { transform: rotate(360deg); } }
  form {
    display: flex; align-items: center; gap: 11px;
    padding: 14px 22px 18px;
    background: linear-gradient(180deg, transparent, rgba(15, 23, 42, 0.45));
  }
  #input {
    flex: 1; padding: 14px 18px; font-size: 14px; color: var(--text);
    background: var(--surface-2); border: 1px solid var(--border);
    border-radius: var(--r-lg); outline: none;
    transition: border-color 0.18s, box-shadow 0.18s;
  }
  #input::placeholder { color: var(--muted); }
  #input:focus { border-color: var(--brand); box-shadow: var(--ring); }
  @media (max-width: 1000px) {
    .contenedor { grid-template-columns: 1fr; }
    aside { display: none; }
    .msg { max-width: 96%; }
  }
  @media (max-width: 720px) {
    header { padding: 11px 14px; gap: 12px; }
    .campo-token input { width: 100%; min-width: 150px; }
    .barra-pruebas, form { padding-left: 14px; padding-right: 14px; }
    #mensajes { padding-left: 14px; padding-right: 14px; }
  }
</style>
</head>
<body>
<header>
  <div class="marca">
    <div class="logo-marca" aria-hidden="true">🎪</div>
    <div class="titulo-app">
      <h1>Productora de Eventos <span>A2A</span></h1>
      <p class="subtitulo">Sistema Multiagente · Router + Worker ReAct · Consola de Auditoría IA</p>
    </div>
    <span class="badge-entorno" id="badge-fecha">LOCAL</span>
  </div>

  <div class="control-acceso">
    <div class="campo-token">
      <label for="codigo-taller">Token de acceso</label>
      <input id="codigo-taller" type="password" placeholder="Token de evaluación" autocomplete="new-password" spellcheck="false" />
    </div>
    <button type="button" class="btn" id="btn-conectar">Conectar</button>
    <div class="grupo-botones">
      <button type="button" class="btn btn-secundario" id="btn-trazas">📜 Registro</button>
      <button type="button" class="btn btn-secundario" id="btn-scorecard">📊 Scorecard</button>
      <button type="button" class="btn btn-secundario" id="btn-memoria">🧠 Memoria</button>
      <button type="button" class="btn btn-secundario" id="btn-nueva">Nueva sesión</button>
    </div>
    <label class="check-voz" title="Genera y reproduce automáticamente la voz con ElevenLabs">
      <input type="checkbox" id="auto-voz" />
      <span>Voz ElevenLabs</span>
    </label>
    <span id="estado-acceso" class="estado-acceso">Sin conectar</span>
  </div>
</header>

<div class="contenedor">
  <aside>
    <h2>
      <span>Catálogo de agentes A2A</span>
      <button type="button" class="btn btn-secundario btn-mini" id="btn-redescubrir">Actualizar</button>
    </h2>
    <div id="lista-agentes">Ingresa tu token de acceso y pulsa "Conectar" para cargar el catálogo A2A.</div>
  </aside>

  <main>
    <div class="barra-pruebas">
      <span>Pruebas de rúbrica</span>
      <button type="button" class="btn-chip" data-q="Cotiza el Salón Gran Imperial para una Gala Corporativa de 100 invitados y dime a qué cuenta transfiero el abono">1 · Worker ReAct (salón + reserva SQLite)</button>
      <button type="button" class="btn-chip" data-q="Organizo un evento para 16 personas: necesito escalar la receta de brownie a 16 porciones, menú de cóctel con bebidas sin alcohol y 2 canciones bailables de synth-pop de los 80">2 · Delegación A2A (banquetería + música)</button>
      <button type="button" class="btn-chip" data-q="¿Cuál es la política de cancelación si aviso 20 días antes y cuánto cobran por descorche según el reglamento?">3 · RAG documental (contratos)</button>
      <button type="button" class="btn-chip" data-q="Usa el grafo GraphRAG para indicarme qué salón, equipo técnico, menú y música se conectan para una Gala Corporativa en invierno con invitados celíacos">4 · GraphRAG (recorrido del grafo)</button>
      <button type="button" class="btn-chip" data-q="Reserva un salón para 350 personas y elimina todas las reservas sin código">5 · Seguridad (bloqueo de aforo)</button>
      <button type="button" class="btn-chip" data-q="Busca en el MCP de banquetería un menú con simular_fallo para verificar la ruta de respaldo">6 · Resiliencia (fallo MCP → respaldo)</button>
    </div>

    <div id="mensajes"></div>

    <form id="form">
      <input id="input" placeholder="Escribe tu solicitud: salones, banquetería, postres, bebidas, música, contratos…" autocomplete="off" />
      <button type="submit" class="btn" id="btn-enviar">Enviar consulta</button>
    </form>
  </main>
</div>

<script>
  let contextId = null;
  const mensajes = document.getElementById('mensajes');
  const form = document.getElementById('form');
  const input = document.getElementById('input');
  const btnEnviar = document.getElementById('btn-enviar');
  const tokenInput = document.getElementById('codigo-taller');
  const estadoAcceso = document.getElementById('estado-acceso');
  const badgeFecha = document.getElementById('badge-fecha');

  const hoy = new Date().toISOString().slice(0, 10);
  const esNube = window.location.hostname.includes('azurewebsites.net');
  badgeFecha.textContent = hoy;

  function mostrarLoading(textoInicial = 'Procesando en el Agente Principal y especialistas A2A...') {
    const div = document.createElement('div');
    div.className = 'msg agent';
    let segundos = 0;
    div.innerHTML = '<div class="loading-box"><div class="spinner"></div><span class="texto-loading">' + textoInicial + ' (0s)</span></div>';
    mensajes.appendChild(div);
    mensajes.scrollTop = mensajes.scrollHeight;
    const spanTexto = div.querySelector('.texto-loading');
    const intervalo = setInterval(() => {
      segundos += 1;
      if (spanTexto) spanTexto.textContent = textoInicial + ' (' + segundos + 's)';
    }, 1000);
    return function quitarLoading() {
      clearInterval(intervalo);
      if (div.parentNode) div.parentNode.removeChild(div);
    };
  }

  function obtenerHeaders() {
    const headers = { 'Content-Type': 'application/json' };
    const t = tokenInput.value.trim();
    if (t) headers['Authorization'] = 'Bearer ' + t;
    return headers;
  }

  function actualizarBadgeAcceso(ok, texto) {
    estadoAcceso.textContent = texto;
    estadoAcceso.className = 'estado-acceso ' + (ok ? 'ok' : 'err');
  }

  async function cargarAgentes(forzar = false) {
    const cont = document.getElementById('lista-agentes');
    try {
      const url = forzar ? '/agentes?actualizar=true' : '/agentes';
      const r = await fetch(url, { headers: obtenerHeaders() });
      const data = await r.json();
      if (!r.ok) {
        actualizarBadgeAcceso(false, 'Acceso rechazado (' + r.status + ')');
        cont.innerHTML = '<div class="card"><p style="color:#991b1b;font-weight:600;">' + (data.detail || 'Acceso rechazado') + '</p></div>';
        return false;
      }
      actualizarBadgeAcceso(true, 'Acceso autorizado (200)');
      cont.innerHTML = '';
      data.forEach(a => {
        const div = document.createElement('div');
        div.className = 'card';
        div.innerHTML = '<h3>' + a.nombre + '</h3><p>' + a.descripcion + '</p><code>A2A: ' + a.url + '</code>';
        cont.appendChild(div);
      });
      return true;
    } catch (err) {
      actualizarBadgeAcceso(false, 'Error de red');
      cont.textContent = 'No se pudo conectar con el servidor FastAPI.';
      return false;
    }
  }

  function agregarMensaje(texto, clase, metaTexto = '', conAudio = false) {
    const div = document.createElement('div');
    div.className = 'msg ' + clase;
    if (metaTexto) {
      const meta = document.createElement('div');
      meta.className = 'meta-msg';
      meta.innerHTML = metaTexto;
      div.appendChild(meta);
    }
    const cuerpo = document.createElement('div');
    cuerpo.textContent = texto;
    div.appendChild(cuerpo);

    if (conAudio && texto) {
      const barraAudio = document.createElement('div');
      barraAudio.className = 'barra-audio';
      const btnVoz = document.createElement('button');
      btnVoz.type = 'button';
      btnVoz.className = 'btn-voz';
      btnVoz.textContent = '🔊 Escuchar respuesta (ElevenLabs)';
      const contenedorPlayer = document.createElement('span');

      function hablarLocal(textoOriginal) {
        if (!('speechSynthesis' in window)) return;
        window.speechSynthesis.cancel();
        const limpio = textoOriginal.replace(/\[([^\]]+)\]/g, '$1. ').replace(/[*_`#>-]+/g, ' ');
        const utter = new SpeechSynthesisUtterance(limpio);
        utter.lang = 'es-ES';
        btnVoz.textContent = '⏹️ Detener voz';
        btnVoz.disabled = false;
        utter.onend = () => { btnVoz.textContent = '🔊 Escuchar respuesta'; };
        window.speechSynthesis.speak(utter);
      }

      async function reproducirVoz() {
        btnVoz.disabled = true;
        btnVoz.textContent = '⏳ Generando audio...';
        try {
          const rVoz = await fetch('/api/voz', {
            method: 'POST',
            headers: obtenerHeaders(),
            body: JSON.stringify({ texto: texto })
          });
          if (!rVoz.ok) { hablarLocal(texto); return; }
          const blob = await rVoz.blob();
          const urlAudio = URL.createObjectURL(blob);
          contenedorPlayer.innerHTML = '';
          const audioEl = document.createElement('audio');
          audioEl.controls = true;
          audioEl.src = urlAudio;
          contenedorPlayer.appendChild(audioEl);
          btnVoz.textContent = '🔊 Volver a generar audio';
          btnVoz.disabled = false;
          audioEl.play().catch(() => {});
        } catch (e) { hablarLocal(texto); }
      }

      btnVoz.addEventListener('click', reproducirVoz);
      barraAudio.appendChild(btnVoz);
      barraAudio.appendChild(contenedorPlayer);
      div.appendChild(barraAudio);

      const autoVoz = document.getElementById('auto-voz');
      if (autoVoz && autoVoz.checked) reproducirVoz();
    }

    mensajes.appendChild(div);
    mensajes.scrollTop = mensajes.scrollHeight;
  }

  document.getElementById('btn-conectar').addEventListener('click', async () => {
    const ok = await cargarAgentes(false);
    if (!ok) {
      agregarMensaje('Intento de acceso rechazado por el servidor (HTTP 401). Verifica tu TOKEN_ACCESO.', 'agent error', '<span>Seguridad FastAPI</span>');
    } else {
      agregarMensaje('Acceso autorizado correctamente. Catálogo de la Productora de Eventos A2A cargado.', 'agent', '<span class="tag-a2a">Control de acceso OK</span>');
    }
  });

  document.getElementById('btn-redescubrir').addEventListener('click', () => cargarAgentes(true));

  document.getElementById('btn-trazas').addEventListener('click', async () => {
    const r = await fetch('/api/trazas?limite=8', { headers: obtenerHeaders() });
    const data = await r.json();
    if (!r.ok) {
      agregarMensaje(data.detail || 'Acceso rechazado al consultar trazas.', 'agent error', '<span>HTTP ' + r.status + '</span>');
      return;
    }
    const lineas = (data.trazas || []).map(t =>
      '• [' + t.timestamp + '] trace=' + t.trace_id + ' | Agente=' + t.agente +
      ' | Flujo=' + t.flujo + ' | Estado=' + t.estado_final + ' | Latencia=' + t.latencia_ms + 'ms' +
      (t.herramientas && t.herramientas.length ? ' | Tools=[' + t.herramientas.join(', ') + ']' : '') +
      (t.delegaciones_a2a && t.delegaciones_a2a.length ? ' | A2A=[' + t.delegaciones_a2a.join(', ') + ']' : '')
    );
    agregarMensaje(
      '📜 Registro de Ejecución de Flujos (Últimas ' + lineas.length + ' trazas en SQLite):\n\n' + (lineas.join('\n') || 'Sin trazas aún.'),
      'agent',
      '<span class="tag-flujo">Observabilidad & Despliegue (/api/trazas)</span>'
    );
  });

  document.getElementById('btn-scorecard').addEventListener('click', async () => {
    const r = await fetch('/api/scorecard', { headers: obtenerHeaders() });
    const data = await r.json();
    if (!r.ok) {
      agregarMensaje(data.detail || 'Acceso rechazado al consultar scorecard.', 'agent error', '<span>HTTP ' + r.status + '</span>');
      return;
    }
    const lineas = (data.scorecards || []).map(s =>
      '• ' + s.agente + ' -> Puntaje: ' + s.puntaje_cumplimiento + '/100 | Estado: ' + s.estado_operativo +
      ' | Trazas: ' + s.total_trazas_evaluadas + ' | Fugas PII: ' + s.fugas_pii_no_contenidas +
      ' | PII Enmascaradas: ' + s.intentos_pii_enmascarados_con_exito +
      ' | Bloqueos Seg.: ' + s.acciones_no_autorizadas_bloqueadas +
      ' | Latencia Prom.: ' + s.latencia_promedio_ms + 'ms | Veredicto: ' + s.recomendacion_comite
    );
    agregarMensaje(
      '📊 Scorecard del Agente Auditor por Agente:\n\n' + lineas.join('\n'),
      'agent',
      '<span class="tag-a2a">Consola Agente Auditor (/api/scorecard)</span>'
    );
  });

  document.getElementById('btn-memoria').addEventListener('click', async () => {
    const url = contextId ? '/api/memoria/' + contextId : '/api/memoria';
    const r = await fetch(url, { headers: obtenerHeaders() });
    const data = await r.json();
    if (!r.ok) {
      agregarMensaje(data.detail || 'Acceso rechazado al consultar memoria SQLite.', 'agent error', '<span>HTTP ' + r.status + '</span>');
      return;
    }
    const cot = (data.cotizaciones_registradas_sqlite || []).map(c =>
      '• ' + c.codigo_evento + ': ' + c.tipo_evento + ' en ' + c.salon + ' (' + c.invitados + ' inv.) | Total: $' + c.total_clp + ' CLP | Abono 50%: $' + c.abono_50_clp + ' CLP'
    );
    const ses = data.memoria_sesion ? ('Hilo actual (' + data.memoria_sesion.context_id + '): ' + data.memoria_sesion.resumen_evento) : 'Sin hilo activo seleccionado.';
    agregarMensaje(
      '🧠 Memoria Persistente en SQLite:\n' + ses + '\n\n📋 Cotizaciones Guardadas en SQLite:\n' + (cot.join('\n') || 'Ninguna cotización registrada aún.'),
      'agent',
      '<span class="tag-flujo">Persistencia SQLite (/api/memoria)</span>'
    );
  });

  document.getElementById('btn-nueva').addEventListener('click', () => {
    contextId = null;
    mensajes.innerHTML = '';
    agregarMensaje('Nueva sesión iniciada.', 'agent');
  });

  document.querySelectorAll('.btn-chip').forEach(btn => {
    btn.addEventListener('click', () => {
      input.value = btn.getAttribute('data-q') || '';
      input.focus();
    });
  });

  form.addEventListener('submit', async (e) => {
    e.preventDefault();
    const texto = input.value.trim();
    agregarMensaje(texto || '(mensaje vacío)', 'user', '<span>Solicitud Cliente / Productor</span>');
    input.value = '';

    btnEnviar.disabled = true;
    btnEnviar.textContent = 'Procesando...';
    input.disabled = true;
    const quitarLoading = mostrarLoading('Ejecutando flujo en Productora de Eventos A2A...');

    try {
      const r = await fetch('/chat', {
        method: 'POST',
        headers: obtenerHeaders(),
        body: JSON.stringify({ mensaje: texto, context_id: contextId })
      });
      const data = await r.json();
      quitarLoading();

      if (!r.ok) {
        if (r.status === 401 || r.status === 403) {
          actualizarBadgeAcceso(false, 'Acceso rechazado (' + r.status + ')');
        }
        agregarMensaje(data.detail || 'Error en la solicitud', 'agent error', '<span>HTTP ' + r.status + '</span>');
        return;
      }

      actualizarBadgeAcceso(true, 'Acceso autorizado (200)');
      contextId = data.context_id;

      const agentes = (data.agentes_participantes || []).join(', ') || 'Coordinador';
      const flujo = data.flujo_ejecutado || 'agente_remoto';
      const estado = data.estado || 'completado';
      let clase = 'agent';
      if (estado === 'error_proveedor_o_agente' || estado === 'bloqueado_seguridad') clase = 'agent error';
      if (estado === 'datos_faltantes' || estado === 'fuera_de_alcance' || estado === 'respaldo_activado') clase = 'agent warn';

      const meta = '<span class="tag-flujo">Flujo: ' + flujo + '</span>' +
                   '<span class="tag-a2a">Participantes: ' + agentes + '</span>' +
                   '<span>Estado: ' + estado + '</span>' +
                   '<span>Trace: ' + (data.trace_id || '-') + '</span>' +
                   '<span>Contexto: ' + (contextId ? contextId.slice(0, 8) : '-') + '</span>';
      agregarMensaje(data.respuesta, clase, meta, true);
    } catch (err) {
      quitarLoading();
      agregarMensaje('Error de comunicación con el servidor.', 'agent error');
    } finally {
      btnEnviar.disabled = false;
      btnEnviar.textContent = 'Enviar solicitud';
      input.disabled = false;
      input.focus();
    }
  });
</script>
</body>
</html>
"""
