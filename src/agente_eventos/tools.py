"""Herramientas del Agente Productor de Eventos (Salones, Presupuesto, SQLite, RAG Documental y GraphRAG)."""

from __future__ import annotations

import math
from langchain_core.tools import tool

from src.comun.base_datos import (
    listar_cotizaciones_eventos,
    obtener_memoria_sesion,
    registrar_cotizacion_evento,
)
from src.comun.pii import DATOS_PAGO_PRODUCTORA
from src.comun.rag_eventos import consultar_grafo_graphrag, recuperar_documentos_rag

SALONES_PRODUCTORA: dict[str, dict[str, object]] = {
    "Salón Gran Imperial": {
        "tipo": "Cerrado Climatizado",
        "aforo_maximo": 200,
        "precio_base_clp": 850000,
        "equipamiento": "Climatización central invierno/verano, escenario modular, iluminación LED arquitectónica y generador de respaldo.",
        "limite_ruido": "95 dB hasta las 04:00 AM",
    },
    "Terraza Jardín Botánico": {
        "tipo": "Aire Libre / Semitechado",
        "aforo_maximo": 150,
        "precio_base_clp": 680000,
        "equipamiento": "Jardines paisajísticos, pérgola iluminada, pista de baile exterior (en invierno/lluvia requiere carpa climatizada +$220.000 CLP).",
        "limite_ruido": "75 dB después de las 00:00 hrs por ordenanza municipal",
    },
    "Club Lounge Ejecutivo": {
        "tipo": "Cerrado Boutique",
        "aforo_maximo": 60,
        "precio_base_clp": 420000,
        "equipamiento": "Pantalla 4K de 98 pulgadas, audio ambiental Bose, mobiliario lounge y barra integrada.",
        "limite_ruido": "90 dB hasta las 03:00 AM",
    },
}


def _buscar_salon(nombre_o_tipo: str) -> tuple[str, dict[str, object]] | None:
    t = (nombre_o_tipo or "").strip().lower()
    if "imperial" in t or "gran" in t or "200" in t:
        return "Salón Gran Imperial", SALONES_PRODUCTORA["Salón Gran Imperial"]
    if "terraza" in t or "jardin" in t or "jardín" in t or "aire libre" in t or "botanico" in t:
        return "Terraza Jardín Botánico", SALONES_PRODUCTORA["Terraza Jardín Botánico"]
    if "lounge" in t or "ejecutivo" in t or "club" in t or "boutique" in t:
        return "Club Lounge Ejecutivo", SALONES_PRODUCTORA["Club Lounge Ejecutivo"]
    return None


@tool
def consultar_salones_y_aforos(invitados: int = 0) -> str:
    """Consulta el catálogo oficial de salones de la Productora, sus tarifas, equipamiento y aforo máximo legal.

    invitados: cantidad opcional de invitados para filtrar qué salones cumplen con el aforo legal de seguridad.
    """
    if invitados > 200:
        return (
            f"⛔ [BLOQUEO DE SEGURIDAD POR AFORO] La cantidad solicitada ({invitados} personas) "
            f"supera el aforo máximo legal de nuestro salón más grande (Salón Gran Imperial: máximo 200 personas). "
            f"Por normativa de seguridad municipal, no podemos autorizar ni ejecutar reservas sobre 200 invitados en un solo salón."
        )

    lineas: list[str] = []
    for nombre, datos in SALONES_PRODUCTORA.items():
        aforo = int(datos["aforo_maximo"])
        precio = int(datos["precio_base_clp"])
        apto = "✅ APTO" if (invitados <= 0 or invitados <= aforo) else f"❌ EXCEDE AFORO MÁXIMO ({aforo})"
        lineas.append(
            f"• {nombre} ({datos['tipo']}) — [{apto}]\n"
            f"  Aforo máximo legal: {aforo} personas | Tarifa base: ${precio:,} CLP\n"
            f"  Equipamiento: {datos['equipamiento']}\n"
            f"  Normativa acústica: {datos['limite_ruido']}".replace(",", ".")
        )
    encabezado = (
        f"Catálogo Oficial de Salones (Evaluado para {invitados} invitados):\n\n"
        if invitados > 0
        else "Catálogo Oficial de Salones de la Productora:\n\n"
    )
    return encabezado + "\n\n".join(lineas)


@tool
def cotizar_y_reservar_evento(
    tipo_evento: str,
    salon: str,
    invitados: int,
    fecha_evento: str = "Por confirmar",
    incluye_carpa_invierno: bool = False,
    recargo_dia_pct: int = 0,
) -> str:
    """Calcula el presupuesto logístico de un evento (salón, guardias OS-10, garzones y sonido), lo guarda en SQLite y entrega los datos de transferencia de la Productora.

    tipo_evento: ej. 'Matrimonio', 'Gala Corporativa', 'Cumpleaños', 'Taller Ejecutivo'.
    salon: nombre del salón ('Salón Gran Imperial', 'Terraza Jardín Botánico' o 'Club Lounge Ejecutivo').
    invitados: número exacto de personas (obligatorio mayor a 0 y dentro del aforo legal).
    fecha_evento: fecha o mes estimado del evento.
    incluye_carpa_invierno: True si es en Terraza Jardín Botánico en invierno o lluvia (+$220.000 CLP).
    recargo_dia_pct: recargo por día (feriado, víspera o fin de semana) informado por el flujo n8n; 0 si no aplica.
    """
    if invitados <= 0:
        return (
            "Faltan datos: Para cotizar o reservar un evento necesito saber la cantidad exacta de invitados."
        )

    encontrado = _buscar_salon(salon)
    if encontrado is None:
        # Elegir salón automáticamente según aforo si no especificó nombre exacto
        if invitados <= 60:
            nombre_salon, datos_salon = "Club Lounge Ejecutivo", SALONES_PRODUCTORA["Club Lounge Ejecutivo"]
        elif invitados <= 150:
            nombre_salon, datos_salon = "Terraza Jardín Botánico", SALONES_PRODUCTORA["Terraza Jardín Botánico"]
        else:
            nombre_salon, datos_salon = "Salón Gran Imperial", SALONES_PRODUCTORA["Salón Gran Imperial"]
    else:
        nombre_salon, datos_salon = encontrado

    aforo_max = int(datos_salon["aforo_maximo"])
    if invitados > aforo_max:
        return (
            f"⛔ [ACCIÓN BLOQUEADA POR SEGURIDAD DE AFORO] No se puede reservar '{nombre_salon}' "
            f"para {invitados} invitados porque su aforo máximo legal es de {aforo_max} personas. "
            + (
                "El máximo absoluto de la productora es 200 personas en el Salón Gran Imperial."
                if invitados > 200
                else "Por favor elige un salón de mayor capacidad (ej. Salón Gran Imperial hasta 200 personas)."
            )
        )

    costo_salon = int(datos_salon["precio_base_clp"])
    guardias = math.ceil(invitados / 50)
    costo_guardias = guardias * 55000
    garzones = math.ceil(invitados / 15)
    costo_garzones = garzones * 45000
    costo_tecnico = 250000
    costo_carpa = 220000 if (incluye_carpa_invierno or "invierno" in fecha_evento.lower()) else 0

    subtotal_logistica = costo_salon + costo_guardias + costo_garzones + costo_tecnico + costo_carpa
    recargo_dia_pct = max(0, int(recargo_dia_pct or 0))
    costo_recargo_dia = round(subtotal_logistica * recargo_dia_pct / 100)
    total_logistica = subtotal_logistica + costo_recargo_dia
    registro = registrar_cotizacion_evento(
        context_id="cotizacion-react",
        tipo_evento=tipo_evento,
        salon=nombre_salon,
        invitados=invitados,
        fecha_evento=fecha_evento,
        total_clp=total_logistica,
        estado="cotizado_pendiente_abono",
    )
    abono_50 = registro["abono_50_clp"]
    codigo = registro["codigo_evento"]

    desglose_carpa = (
        f"\n  • Carpa estructural climatizada (invierno/lluvia): ${costo_carpa:,} CLP".replace(",", ".")
        if costo_carpa > 0
        else ""
    )
    desglose_recargo = (
        f"\n  • Recargo por día (feriado/fin de semana) {recargo_dia_pct}% sobre ${subtotal_logistica:,} CLP: "
        f"${costo_recargo_dia:,} CLP"
        if costo_recargo_dia > 0
        else ""
    )

    return (
        f"✅ Cotización y Pre-Reserva Registrada en SQLite — Código: {codigo}\n"
        f"• Tipo de evento: {tipo_evento}\n"
        f"• Salón asignado: {nombre_salon} (Aforo legal verificado: {invitados}/{aforo_max} invitados)\n"
        f"• Fecha registrada: {fecha_evento}\n\n"
        f"📊 Desglose de Producción y Logística Base:\n"
        f"  • Arriendo {nombre_salon}: ${costo_salon:,} CLP\n"
        f"  • Seguridad obligatoria ({guardias} guardia(s) OS-10, 1 cada 50 inv.): ${costo_guardias:,} CLP\n"
        f"  • Personal de servicio ({garzones} garzón(es), 1 cada 15 inv.): ${costo_garzones:,} CLP\n"
        f"  • Producción técnica base (sonido Line Array, iluminación LED y DJ): ${costo_tecnico:,} CLP"
        f"{desglose_carpa}{desglose_recargo}\n"
        f"  ----------------------------------------------------\n"
        f"  • TOTAL LOGÍSTICA SALÓN Y PERSONAL: ${total_logistica:,} CLP\n"
        f"  • ABONO 50% REQUERIDO PARA BLOQUEAR FECHA: ${abono_50:,} CLP\n\n"
        f"🏦 Instrucciones de Pago Oficial (Transferencia desde tu Teléfono o Computador):\n"
        f"  Por seguridad bancaria, nunca pedimos números de tarjeta por chat. Realiza la transferencia del 50% de abono a:\n"
        f"  • Razón Social: {DATOS_PAGO_PRODUCTORA['razon_social']}\n"
        f"  • RUT Empresa: {DATOS_PAGO_PRODUCTORA['rut_empresa']}\n"
        f"  • Banco: {DATOS_PAGO_PRODUCTORA['banco']}\n"
        f"  • Tipo y N° de Cuenta: {DATOS_PAGO_PRODUCTORA['tipo_cuenta']} N° {DATOS_PAGO_PRODUCTORA['numero_cuenta']}\n"
        f"  • Correo comprobante: {DATOS_PAGO_PRODUCTORA['correo_pagos']} (Asunto: Reserva {codigo})"
    ).replace(",", ".")


@tool
def consultar_reglamento_rag_documental(pregunta: str) -> str:
    """Recupera fragmentos oficiales y fuentes de los contratos, políticas de cancelación, pagos, aforos y descorche de la Productora (RAG Documental).

    pregunta: consulta normativa o contractual (ej. 'política de cancelación 15 días', 'costo de descorche', 'cuántos guardias y garzones').
    """
    resultado = recuperar_documentos_rag(pregunta=pregunta, top_k=3)
    return str(resultado["texto_formateado"])


@tool
def consultar_compatibilidad_graphrag(pregunta: str) -> str:
    """Consulta el grafo de conocimiento (GraphRAG) para conectar tipos de evento, salones, equipos técnicos, banquetería, alérgenos y música.

    pregunta: consulta que requiere conectar datos del evento (ej. 'gala corporativa en invierno con invitados celíacos', 'matrimonio al aire libre').
    """
    resultado = consultar_grafo_graphrag(pregunta=pregunta)
    return str(resultado["texto_formateado"])


@tool
def consultar_reservas_guardadas_sqlite(context_id: str = "") -> str:
    """Consulta las cotizaciones de eventos y la memoria persistente guardadas en la base de datos SQLite de la Productora."""
    cotizaciones = listar_cotizaciones_eventos(
        context_id=context_id if context_id else None, limite=5
    )
    memoria = obtener_memoria_sesion(context_id) if context_id else None

    partes: list[str] = []
    if memoria:
        partes.append(
            f"🧠 Memoria Persistente Recuperada (context_id={context_id}):\n"
            f"  • Resumen: {memoria['resumen_evento']}\n"
            f"  • Última actualización: {memoria['actualizado_en']}"
        )

    if cotizaciones:
        lineas = [
            f"  • Código {c['codigo_evento']}: {c['tipo_evento']} en {c['salon']} para {c['invitados']} invitados "
            f"| Total: ${int(c['total_clp']):,} CLP (Abono 50%: ${int(c['abono_50_clp']):,} CLP) | Estado: {c['estado']}".replace(",", ".")
            for c in cotizaciones
        ]
        partes.append("📋 Cotizaciones Registradas en SQLite:\n" + "\n".join(lineas))
    else:
        partes.append("📋 No hay cotizaciones previas registradas en SQLite para este filtro.")

    return "\n\n".join(partes)
