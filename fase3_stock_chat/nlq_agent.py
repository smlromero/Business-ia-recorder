"""Orquestador NLQ con *function calling* read-only sobre Gemini Free-only."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import json
import logging
import sqlite3
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from .analytics import (
    comparativa_periodos,
    estado_stock,
    resumen_caja_y_compras,
    top_y_peores_productos,
    ventas_por_franja_horaria,
    ventas_total_rango,
)
from .config import Phase3Config
from .gemini_free import (
    FreeChatTurnResult,
    FreeChatUnavailableError,
    FreeOnlyPolicyError,
    call_chat_tools_free,
)
from .stock_engine import normalize_now, resolve_timezone


logger = logging.getLogger(__name__)

ALLOWED_READ_ONLY_TOOLS = frozenset(
    {
        "ventas_total_rango",
        "ventas_por_franja_horaria",
        "top_y_peores_productos",
        "estado_stock",
        "comparativa_periodos",
        "resumen_caja_y_compras",
    }
)

_TOOL_ALLOWED_ARGS: Dict[str, frozenset[str]] = {
    "ventas_total_rango": frozenset({"fecha_inicio", "fecha_fin", "metodo_pago"}),
    "ventas_por_franja_horaria": frozenset({"fecha", "hora_inicio", "hora_fin"}),
    "top_y_peores_productos": frozenset({"fecha_inicio", "fecha_fin", "ordenar_por", "limite"}),
    "estado_stock": frozenset({"filtro_producto", "cuadrante"}),
    "comparativa_periodos": frozenset({"fecha_base", "fecha_comp"}),
    "resumen_caja_y_compras": frozenset({"fecha_inicio", "fecha_fin"}),
}

READ_ONLY_TOOL_SPECS: List[Dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "ventas_total_rango",
            "description": "Calcula ventas totales, cantidad de ventas, unidades y desglose por metodo_pago en un rango YYYY-MM-DD (America/Lima).",
            "parameters": {
                "type": "object",
                "properties": {
                    "fecha_inicio": {"type": "string", "description": "Fecha inicio YYYY-MM-DD"},
                    "fecha_fin": {"type": "string", "description": "Fecha fin YYYY-MM-DD"},
                    "metodo_pago": {
                        "type": ["string", "null"],
                        "enum": ["EFECTIVO", "DIGITAL", "NO_VISIBLE", None],
                    },
                },
                "required": ["fecha_inicio", "fecha_fin"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "ventas_por_franja_horaria",
            "description": "Calcula ventas en un día YYYY-MM-DD dentro de una franja horaria [hora_inicio, hora_fin] (HH:MM o HH:MM:SS).",
            "parameters": {
                "type": "object",
                "properties": {
                    "fecha": {"type": "string", "description": "Fecha YYYY-MM-DD"},
                    "hora_inicio": {"type": "string", "description": "Hora inicio HH:MM o HH:MM:SS"},
                    "hora_fin": {"type": "string", "description": "Hora fin HH:MM o HH:MM:SS"},
                },
                "required": ["fecha", "hora_inicio", "hora_fin"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "top_y_peores_productos",
            "description": "Ranking de productos más y menos vendidos en un rango. peores solo incluye productos vendidos en el periodo.",
            "parameters": {
                "type": "object",
                "properties": {
                    "fecha_inicio": {"type": "string", "description": "Fecha inicio YYYY-MM-DD"},
                    "fecha_fin": {"type": "string", "description": "Fecha fin YYYY-MM-DD"},
                    "ordenar_por": {
                        "type": "string",
                        "enum": ["unidades", "monto", "margen"],
                    },
                    "limite": {"type": "integer", "minimum": 1, "maximum": 25},
                },
                "required": ["fecha_inicio", "fecha_fin"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "estado_stock",
            "description": "Consulta de solo lectura del stock actual y cuadrante Eisenhower (Q1..Q4).",
            "parameters": {
                "type": "object",
                "properties": {
                    "filtro_producto": {"type": ["string", "null"]},
                    "cuadrante": {
                        "type": ["string", "null"],
                        "enum": ["Q1", "Q2", "Q3", "Q4", None],
                    },
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "comparativa_periodos",
            "description": "Compara ventas, egresos de caja y neto entre fecha_base y fecha_comp (YYYY-MM-DD).",
            "parameters": {
                "type": "object",
                "properties": {
                    "fecha_base": {"type": "string", "description": "Fecha base YYYY-MM-DD"},
                    "fecha_comp": {"type": "string", "description": "Fecha a comparar YYYY-MM-DD"},
                },
                "required": ["fecha_base", "fecha_comp"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "resumen_caja_y_compras",
            "description": "Resume caja física (Ventas - Egresos de caja) y compras confirmadas (separando PAGO_EXTERNO_O_CREDITO).",
            "parameters": {
                "type": "object",
                "properties": {
                    "fecha_inicio": {"type": "string", "description": "Fecha inicio YYYY-MM-DD"},
                    "fecha_fin": {"type": "string", "description": "Fecha fin YYYY-MM-DD"},
                },
                "required": ["fecha_inicio", "fecha_fin"],
            },
        },
    },
]


@dataclass(frozen=True)
class NlqResponse:
    """Respuesta final del agente NLQ de solo lectura."""

    text: str
    degraded: bool = False
    model_used: Optional[str] = None
    tool_calls_executed: int = 0
    rounds_used: int = 0
    freshness_text: Optional[str] = None


ChatFn = Callable[..., FreeChatTurnResult]


def build_degraded_nlq_message() -> str:
    """Mensaje determinístico cuando la cuota Free está agotada o Gemini no responde."""
    return (
        "La consulta IA no está disponible en este momento (cuota Free agotada o servicio temporalmente caído). "
        "Puedes usar los comandos determinísticos de 0 IA:\n"
        "- /ventas [YYYY-MM-DD]\n"
        "- /caja [YYYY-MM-DD]\n"
        "- /stock [filtro]\n"
        "- /compras\n"
        "- /pendientes\n"
        "- /ayuda"
    )


def _parse_tool_args(raw_args: Any) -> Dict[str, Any]:
    if isinstance(raw_args, dict):
        return dict(raw_args)
    if raw_args is None or str(raw_args).strip() == "":
        return {}
    parsed = json.loads(str(raw_args))
    if not isinstance(parsed, dict):
        raise ValueError("Los argumentos de la herramienta deben ser un objeto JSON.")
    return parsed


def execute_read_only_tool(
    conn: sqlite3.Connection,
    cfg: Phase3Config,
    tool_name: str,
    raw_args: Any,
    *,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Valida y ejecuta de forma segura una herramienta de solo lectura."""
    name = str(tool_name or "").strip()
    if name not in ALLOWED_READ_ONLY_TOOLS:
        return {"error": f"Herramienta no permitida o inexistente: '{name}'."}

    try:
        args = _parse_tool_args(raw_args)
    except (ValueError, json.JSONDecodeError) as exc:
        return {"error": f"Argumentos JSON inválidos para '{name}': {exc}"}

    allowed_keys = _TOOL_ALLOWED_ARGS[name]
    extra_keys = sorted(set(args.keys()) - allowed_keys)
    if extra_keys:
        return {"error": f"Argumentos no permitidos en '{name}': {', '.join(extra_keys)}."}

    try:
        if name == "ventas_total_rango":
            return ventas_total_rango(
                conn,
                cfg,
                fecha_inicio=args.get("fecha_inicio", ""),
                fecha_fin=args.get("fecha_fin", ""),
                metodo_pago=args.get("metodo_pago"),
                now=now,
            )
        if name == "ventas_por_franja_horaria":
            return ventas_por_franja_horaria(
                conn,
                cfg,
                fecha=args.get("fecha", ""),
                hora_inicio=args.get("hora_inicio", ""),
                hora_fin=args.get("hora_fin", ""),
                now=now,
            )
        if name == "top_y_peores_productos":
            return top_y_peores_productos(
                conn,
                cfg,
                fecha_inicio=args.get("fecha_inicio", ""),
                fecha_fin=args.get("fecha_fin", ""),
                ordenar_por=str(args.get("ordenar_por") or "unidades"),
                limite=args.get("limite", 10),
                max_limit=cfg.chat_ia.max_result_limit,
                now=now,
            )
        if name == "estado_stock":
            return estado_stock(
                conn,
                cfg,
                filtro_producto=args.get("filtro_producto"),
                cuadrante=args.get("cuadrante"),
                now=now,
            )
        if name == "comparativa_periodos":
            return comparativa_periodos(
                conn,
                cfg,
                fecha_base=args.get("fecha_base", ""),
                fecha_comp=args.get("fecha_comp", ""),
                now=now,
            )
        if name == "resumen_caja_y_compras":
            return resumen_caja_y_compras(
                conn,
                cfg,
                fecha_inicio=args.get("fecha_inicio", ""),
                fecha_fin=args.get("fecha_fin", ""),
                now=now,
            )
    except ValueError as exc:
        return {"error": str(exc)}

    return {"error": f"Herramienta no implementada: '{name}'."}


def _build_system_prompt(now_local: datetime, currency: str) -> str:
    return (
        f"Eres un asistente analítico de solo lectura para una tienda en Perú (moneda {currency}, zona horaria America/Lima). "
        f"Fecha y hora actual local: {now_local.strftime('%Y-%m-%d %H:%M')} (America/Lima). "
        "Usa esta referencia para resolver 'hoy', 'ayer' o rangos relativos.\n"
        "Reglas estrictas:\n"
        "1. NUNCA inventes cifras ni hagas cálculos matemáticos propios; usa EXCLUSIVAMENTE los valores devueltos por las herramientas.\n"
        "2. Las consultas de ventas usan día calendario America/Lima (00:00–23:59).\n"
        "3. PAGO_EXTERNO_O_CREDITO nunca modifica la caja física (Ventas - Egresos de caja).\n"
        "4. En rankings, 'peores' incluye solo productos vendidos en el periodo y costo_unitario_ref incluye IGV.\n"
        "5. Incluye SIEMPRE la marca de agua de frescura devuelta por las herramientas ('Actualizado hasta bloque ...').\n"
        "6. Responde en español claro, breve y natural."
    )


def _canonical_call_signature(name: str, raw_args: str) -> str:
    try:
        parsed = _parse_tool_args(raw_args)
        args_canon = json.dumps(parsed, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    except (ValueError, json.JSONDecodeError):
        args_canon = str(raw_args or "").strip()
    return f"{name}|{args_canon}"


def answer_natural_language_query(
    conn: sqlite3.Connection,
    cfg: Phase3Config,
    question: str,
    *,
    chat_fn: Optional[ChatFn] = None,
    now: Optional[datetime] = None,
) -> NlqResponse:
    """Responde preguntas libres usando *function calling* read-only y Gemini Free-only."""
    tz = resolve_timezone(cfg.timezone)
    now_local = normalize_now(now, tz)

    clean_q = str(question or "").strip()
    if not clean_q:
        return NlqResponse(
            text="Escribe una consulta o usa /ayuda para ver los comandos disponibles.",
            degraded=False,
        )

    max_chars = int(cfg.chat_ia.max_question_chars)
    if len(clean_q) > max_chars:
        clean_q = clean_q[:max_chars]

    messages: List[Dict[str, Any]] = [
        {"role": "system", "content": _build_system_prompt(now_local, cfg.currency)},
        {"role": "user", "content": clean_q},
    ]

    caller = chat_fn or call_chat_tools_free
    max_rounds = int(cfg.chat_ia.max_tool_rounds)
    max_parallel = int(cfg.chat_ia.max_parallel_tool_calls)
    seen_calls: Dict[str, Dict[str, Any]] = {}
    tool_calls_executed = 0
    last_model: Optional[str] = None
    last_freshness: Optional[str] = None

    for round_idx in range(1, max_rounds + 1):
        # Nunca sostener transacciones abiertas antes de salir a HTTP.
        if conn.in_transaction:
            conn.commit()
        try:
            turn = caller(
                messages=messages,
                settings=cfg.chat_ia,
                tools=READ_ONLY_TOOL_SPECS,
                now_dt=now_local,
            )
        except FreeOnlyPolicyError:
            raise
        except FreeChatUnavailableError as exc:
            logger.warning("NLQ degradado por indisponibilidad Free: %s", exc)
            return NlqResponse(
                text=build_degraded_nlq_message(),
                degraded=True,
                model_used=last_model,
                tool_calls_executed=tool_calls_executed,
                rounds_used=round_idx,
                freshness_text=last_freshness,
            )

        last_model = turn.model_used

        if not turn.tool_calls:
            final_text = (turn.content or "").strip()
            if not final_text:
                final_text = build_degraded_nlq_message()
                return NlqResponse(
                    text=final_text,
                    degraded=True,
                    model_used=last_model,
                    tool_calls_executed=tool_calls_executed,
                    rounds_used=round_idx,
                    freshness_text=last_freshness,
                )
            if last_freshness and last_freshness not in final_text:
                final_text = f"{final_text}\n{last_freshness}"
            return NlqResponse(
                text=final_text,
                degraded=False,
                model_used=last_model,
                tool_calls_executed=tool_calls_executed,
                rounds_used=round_idx,
                freshness_text=last_freshness,
            )

        limited_calls = turn.tool_calls[:max_parallel]
        assistant_tool_calls_payload = [
            {
                "id": tc.id,
                "type": "function",
                "function": {"name": tc.name, "arguments": tc.arguments_raw},
            }
            for tc in limited_calls
        ]
        messages.append(
            {
                "role": "assistant",
                "content": turn.content or "",
                "tool_calls": assistant_tool_calls_payload,
            }
        )

        new_calls_in_round = 0
        for tc in limited_calls:
            sig = _canonical_call_signature(tc.name, tc.arguments_raw)
            if sig in seen_calls:
                result = seen_calls[sig]
            else:
                result = execute_read_only_tool(
                    conn,
                    cfg,
                    tc.name,
                    tc.arguments_raw,
                    now=now_local,
                )
                seen_calls[sig] = result
                tool_calls_executed += 1
                new_calls_in_round += 1

            frescura = result.get("frescura")
            if isinstance(frescura, dict) and frescura.get("texto"):
                last_freshness = str(frescura["texto"])

            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": tc.id,
                    "content": json.dumps(result, ensure_ascii=False),
                }
            )

        if new_calls_in_round == 0:
            # Todas las llamadas de esta ronda fueron duplicadas; evitar bucle sin progreso.
            break

    # Se alcanzó el máximo de rondas o solo hubo llamadas repetidas.
    fallback_lines = [
        "No pude completar la respuesta dentro del límite de pasos de consulta IA.",
        "Usa /ventas, /caja, /stock, /compras o /pendientes para ver cifras exactas.",
    ]
    if last_freshness:
        fallback_lines.append(last_freshness)
    return NlqResponse(
        text="\n".join(fallback_lines),
        degraded=True,
        model_used=last_model,
        tool_calls_executed=tool_calls_executed,
        rounds_used=min(max_rounds, round_idx),
        freshness_text=last_freshness,
    )
