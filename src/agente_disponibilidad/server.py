"""Servidor A2A del Agente de Disponibilidad de Fechas (puente hacia el flujo n8n)."""

from __future__ import annotations

import os

from dotenv import load_dotenv

from src.comun.servidor import crear_app
from src.comun.tarjeta import crear_tarjeta

from .graph import NOMBRE_AGENTE, responder

load_dotenv(override=True)

URL_DISPONIBILIDAD = os.getenv("URL_DISPONIBILIDAD", "http://127.0.0.1:8005")

tarjeta = crear_tarjeta(
    NOMBRE_AGENTE,
    "Especialista en disponibilidad de fechas de la Productora de Eventos: revisa mediante un "
    "flujo n8n si una fecha es feriado en Chile, qué día de la semana cae y qué recargo por día "
    "aplica (sábado, domingo, feriado o víspera de feriado).",
    URL_DISPONIBILIDAD,
    [
        (
            "verificar_fecha_evento",
            "Verificar fecha, feriado y recargo por día",
            "Encarga a un workflow n8n la revisión de feriados de Chile y el recargo según el día del evento.",
            "¿Qué recargo tiene un matrimonio el 18-09-2027?",
        ),
    ],
)

app = crear_app(tarjeta, responder)
