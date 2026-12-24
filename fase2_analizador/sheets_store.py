"""Lectura y escritura incremental en el Google Sheet `Control_Negocio_IA` (`google_api` o `gsheets` CLI)."""

from __future__ import annotations

from collections import Counter
import json
import math
from pathlib import Path
import re
import subprocess
import tempfile
from typing import Any, Dict, List, Optional, Set, Tuple

from .google_backend import GoogleSheetsApiClient, resolve_google_backend, resolve_value_input_option
from .prompt_builder import normalize_product_key


def _coerce_sheet_str(value: Any) -> str:
    """Convierte un valor de celda a `str` limpio sin perder ceros ni formato de fecha/hora."""
    if value is None:
        return ""
    return str(value).strip()


def _coerce_sheet_number(value: Any, *, decimals: Optional[int] = None) -> Any:
    """Convierte a número real (`int`/`float`) para escritura `RAW`, o `""` si está vacío/inválido."""
    if value is None or isinstance(value, bool):
        return ""
    if isinstance(value, str) and not value.strip():
        return ""
    if isinstance(value, int) and decimals is None:
        return value
    try:
        num = float(value)
    except (TypeError, ValueError):
        return ""
    if not math.isfinite(num):
        return ""
    if decimals is not None:
        num = round(num, decimals)
    if num == 0.0:
        return 0
    if abs(num - round(num)) < 1e-9:
        return int(round(num))
    return num


def _normalize_movement_row(row: List[Any]) -> List[Any]:
    """Normaliza una fila de `Movimientos_Caja` (`A:K`) para escritura `RAW`."""
    normalized: List[Any] = []
    for idx, val in enumerate(row):
        if idx == 4:
            normalized.append(_coerce_sheet_number(val, decimals=3))
        elif idx == 5:
            normalized.append(_coerce_sheet_number(val, decimals=2))
        else:
            normalized.append(_coerce_sheet_str(val))
    return normalized


def _normalize_processed_video_row(row: List[Any]) -> List[Any]:
    """Normaliza una fila de `Videos_Procesados` (`A:J`) para escritura `RAW`."""
    normalized: List[Any] = []
    for idx, val in enumerate(row):
        if idx in (3, 4):
            normalized.append(_coerce_sheet_number(val, decimals=2))
        elif idx == 6:
            normalized.append(_coerce_sheet_number(val, decimals=0))
        else:
            normalized.append(_coerce_sheet_str(val))
    return normalized


def parse_catalog_rows(raw_rows: List[List[Any]]) -> List[Dict[str, str]]:
    """Convierte filas de Catalogo_Detectado!A2:H en diccionarios con número de fila en Sheet."""
    catalog: List[Dict[str, str]] = []
    for idx, cols in enumerate(raw_rows, start=2):
        if not cols or not str(cols[0]).strip():
            continue
        padded = [str(c) for c in cols] + [""] * max(0, 8 - len(cols))
        catalog.append(
            {
                "_row": str(idx),
                "id_producto": padded[0].strip(),
                "nombre_estandar": padded[1].strip(),
                "categoria": padded[2].strip(),
                "presentacion": padded[3].strip(),
                "precio_referencia": padded[4].strip(),
                "estado": padded[5].strip() or "AUTO_DETECTADO",
                "primera_vez_visto": padded[6].strip(),
                "veces_vendido": padded[7].strip() or "0",
            }
        )
    return catalog


def _next_product_id(catalog: List[Dict[str, str]]) -> str:
    max_num = 0
    for item in catalog:
        m = re.search(r"(\d+)$", item.get("id_producto", ""))
        if m:
            max_num = max(max_num, int(m.group(1)))
    return f"PROD-{max_num + 1:04d}"


def _parse_valid_sale_quantity(raw_qty: Any) -> Optional[float]:
    """Devuelve cantidad positiva finita o `None` si es nula, no numérica o <= 0."""
    if raw_qty is None or isinstance(raw_qty, bool):
        return None
    if isinstance(raw_qty, str) and not raw_qty.strip():
        return None
    try:
        qty = float(raw_qty)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(qty) or qty <= 0.0:
        return None
    return qty


def _format_sold_count(value: float) -> Any:
    """Devuelve entero si es exacto o flotante redondeado a 3 decimales."""
    rounded = round(max(0.0, float(value)), 3)
    if rounded == 0.0:
        return 0
    if abs(rounded - round(rounded)) < 1e-6:
        return int(round(rounded))
    return rounded


def plan_catalog_updates(
    existing_catalog: List[Dict[str, str]],
    detected_events: List[Dict[str, Any]],
    fecha_video: str,
) -> Tuple[List[Dict[str, Any]], List[List[Any]], List[Dict[str, str]]]:
    """Calcula cambios mínimos en `Catalogo_Detectado` reutilizando existentes y agregando nuevos."""
    snapshot: List[Dict[str, str]] = [dict(item) for item in existing_catalog]
    by_key: Dict[str, int] = {}
    for idx, item in enumerate(snapshot):
        key = normalize_product_key(item.get("nombre_estandar", ""))
        if key:
            by_key[key] = idx

    dirty_existing_indices: Set[int] = set()
    new_rows: List[List[Any]] = []

    for ev in detected_events:
        tipo = str(ev.get("tipo_movimiento", "")).upper()
        if tipo in ("EGRESO_CAJA",):
            continue
        nombre = str(ev.get("producto", "")).strip()
        if not nombre:
            continue
        key = normalize_product_key(nombre)
        if not key:
            continue

        is_sale = tipo == "VENTA"
        monto = ev.get("monto_detectado")
        qty = _parse_valid_sale_quantity(ev.get("cantidad")) if is_sale else None
        sale_units = qty if qty is not None else 0.0
        unit_price_str = ""
        if is_sale and monto is not None and qty is not None and abs(qty - 1.0) < 1e-6:
            try:
                val = float(monto)
                if math.isfinite(val) and val > 0:
                    unit_price_str = f"{val:.2f}"
            except (TypeError, ValueError):
                unit_price_str = ""

        if key in by_key:
            idx = by_key[key]
            item = snapshot[idx]
            if is_sale:
                try:
                    prev_count = float(item.get("veces_vendido", "0") or "0")
                    if not math.isfinite(prev_count) or prev_count < 0:
                        prev_count = 0.0
                except (TypeError, ValueError):
                    prev_count = 0.0
                if sale_units > 0.0:
                    item["veces_vendido"] = str(_format_sold_count(prev_count + sale_units))
                if (
                    not item.get("precio_referencia")
                    and item.get("estado", "").upper() != "OFICIAL"
                    and unit_price_str
                ):
                    item["precio_referencia"] = unit_price_str
                if item.get("_row") and (sale_units > 0.0 or unit_price_str):
                    dirty_existing_indices.add(idx)
        else:
            new_id = _next_product_id(snapshot)
            veces = _format_sold_count(sale_units) if is_sale else 0
            new_item = {
                "_row": "",
                "id_producto": new_id,
                "nombre_estandar": nombre,
                "categoria": str(ev.get("categoria", "")).strip() or "General",
                "presentacion": str(ev.get("presentacion", "")).strip() or "Unidad",
                "precio_referencia": unit_price_str,
                "estado": "AUTO_DETECTADO",
                "primera_vez_visto": fecha_video,
                "veces_vendido": str(veces),
            }
            snapshot.append(new_item)
            by_key[key] = len(snapshot) - 1
            new_rows.append(
                [
                    new_item["id_producto"],
                    new_item["nombre_estandar"],
                    new_item["categoria"],
                    new_item["presentacion"],
                    float(unit_price_str) if unit_price_str else "",
                    new_item["estado"],
                    new_item["primera_vez_visto"],
                    veces,
                ]
            )

    existing_updates: List[Dict[str, Any]] = []
    for idx in sorted(dirty_existing_indices):
        item = snapshot[idx]
        row_num = int(item["_row"])
        precio_val: Any = ""
        if item.get("precio_referencia"):
            try:
                precio_val = float(item["precio_referencia"])
            except ValueError:
                precio_val = item["precio_referencia"]
        try:
            sold_cell = _format_sold_count(float(item["veces_vendido"] or "0"))
        except (TypeError, ValueError):
            sold_cell = 0
        existing_updates.append(
            {
                "op": "write",
                "range": f"Catalogo_Detectado!E{row_num}:H{row_num}",
                "data": [
                    [
                        precio_val,
                        item["estado"],
                        item["primera_vez_visto"],
                        sold_cell,
                    ]
                ],
            }
        )

    # Actualizar new_rows si un producto nuevo apareció varias veces en el mismo video
    for row in new_rows:
        key = normalize_product_key(str(row[1]))
        if key in by_key:
            item = snapshot[by_key[key]]
            try:
                row[7] = _format_sold_count(float(item["veces_vendido"] or "0"))
            except (TypeError, ValueError):
                row[7] = 0
            if item.get("precio_referencia") and row[4] == "":
                try:
                    row[4] = float(item["precio_referencia"])
                except ValueError:
                    pass

    return existing_updates, new_rows, snapshot


def compute_top_products(movimientos_rows: List[List[Any]], fecha_video: str, limit: int = 5) -> str:
    """Resume los productos más vendidos en `Movimientos_Caja` para una fecha dada."""
    counts: Counter[str] = Counter()
    for cols in movimientos_rows:
        if len(cols) < 4:
            continue
        f = str(cols[0]).strip()
        tipo = str(cols[2]).strip().upper()
        prod = str(cols[3]).strip()
        if f == fecha_video and tipo == "VENTA" and prod:
            counts[prod] += 1
    if not counts:
        return "Sin ventas registradas"
    return ", ".join(f"{name} ({cnt})" for name, cnt in counts.most_common(limit))


class SheetsStore:
    """Cliente de alto nivel para las 4 pestañas de `Control_Negocio_IA`."""

    def __init__(self, spreadsheet_id: str, backend: str = "auto", credentials_file: str = ""):
        if not spreadsheet_id:
            raise ValueError("Falta spreadsheetId en la configuración.")
        self.spreadsheet_id = spreadsheet_id
        self.backend = resolve_google_backend(backend, credentials_file)
        self._api_client: Optional[GoogleSheetsApiClient] = (
            GoogleSheetsApiClient(credentials_file) if self.backend == "google_api" else None
        )

    @staticmethod
    def _run_gsheets(args: List[str]) -> str:
        proc = subprocess.run(
            ["gsheets"] + args,
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            raise RuntimeError(
                f"Error ejecutando `gsheets {' '.join(args)}`: {proc.stderr.strip() or proc.stdout.strip()}"
            )
        return proc.stdout

    def read_range(self, range_a1: str) -> List[List[Any]]:
        if self._api_client is not None:
            return self._api_client.read_range(self.spreadsheet_id, range_a1)
        out = self._run_gsheets(["readonly", "read", self.spreadsheet_id, range_a1, "--json"])
        if not out.strip():
            return []
        data = json.loads(out)
        if isinstance(data, dict):
            return list(data.get("values", []))
        if isinstance(data, list):
            return data
        return []

    def batch_ops(
        self,
        ops: List[Dict[str, Any]],
        value_input_option: str = "USER_ENTERED",
    ) -> None:
        if not ops:
            return
        default_opt = resolve_value_input_option(value_input_option)
        if self._api_client is not None:
            self._api_client.batch_ops(
                self.spreadsheet_id,
                ops,
                value_input_option=default_opt,
            )
            return
        cli_ops: List[Dict[str, Any]] = []
        for op in ops:
            op_copy = dict(op)
            explicit_opt = op_copy.pop("valueInputOption", None)
            if explicit_opt is None:
                explicit_opt = op_copy.get("value_input")
            if explicit_opt is not None:
                op_copy["value_input"] = resolve_value_input_option(explicit_opt, default=default_opt)
            cli_ops.append(op_copy)
        with tempfile.NamedTemporaryFile("w", suffix=".json", encoding="utf-8", delete=False) as tf:
            json.dump(cli_ops, tf, ensure_ascii=False, indent=2)
            tmp_path = Path(tf.name)
        try:
            args = ["mutate", "batch", self.spreadsheet_id, "-f", str(tmp_path)]
            if default_opt != "USER_ENTERED":
                args.extend(["--value-input", default_opt])
            self._run_gsheets(args)
        finally:
            try:
                tmp_path.unlink(missing_ok=True)
            except Exception:
                pass

    def load_processed_videos(self) -> Set[str]:
        """Devuelve los nombres de archivo ya registrados en `Videos_Procesados!A2:A` (filtro por presencia de fila: excluye `PROCESADO`, `PROCESADO_PASO1`, `SIN_MOVIMIENTO`, `ERROR_ARCHIVO` y `OMITIDO_HISTORICO`)."""
        rows = self.read_range("Videos_Procesados!A2:A")
        return {str(r[0]).strip() for r in rows if r and str(r[0]).strip()}

    def load_catalog(self) -> List[Dict[str, str]]:
        rows = self.read_range("Catalogo_Detectado!A2:H")
        return parse_catalog_rows(rows)

    def append_movements(self, rows: List[List[Any]]) -> None:
        if not rows:
            return
        normalized_rows = [_normalize_movement_row(row) for row in rows]
        self.batch_ops(
            [
                {
                    "op": "append",
                    "range": "Movimientos_Caja!A1",
                    "data": normalized_rows,
                    "value_input": "RAW",
                }
            ],
            value_input_option="RAW",
        )

    def upsert_catalog(
        self,
        existing_catalog: List[Dict[str, str]],
        detected_events: List[Dict[str, Any]],
        fecha_video: str,
    ) -> List[Dict[str, str]]:
        updates, new_rows, snapshot = plan_catalog_updates(existing_catalog, detected_events, fecha_video)
        ops: List[Dict[str, Any]] = list(updates)
        if new_rows:
            ops.append({"op": "append", "range": "Catalogo_Detectado!A1", "data": new_rows})
        self.batch_ops(ops)
        if new_rows:
            return self.load_catalog()
        return snapshot

    def update_daily_summary(self, fecha_video: str) -> None:
        mov_rows = self.read_range("Movimientos_Caja!A2:H")
        top_products = compute_top_products(mov_rows, fecha_video)

        summary_dates = self.read_range("Resumen_Diario!A2:A")
        existing_row_num: Optional[int] = None
        for idx, cols in enumerate(summary_dates, start=2):
            if cols and str(cols[0]).strip() == fecha_video:
                existing_row_num = idx
                break

        if existing_row_num is not None:
            self.batch_ops(
                [
                    {
                        "op": "write",
                        "range": f"Resumen_Diario!I{existing_row_num}",
                        "data": [[top_products]],
                    }
                ]
            )
            return

        r = len(summary_dates) + 2
        row_data = [
            fecha_video,
            f'=COUNTIFS(Movimientos_Caja!$A:$A, A{r}, Movimientos_Caja!$C:$C, "VENTA")',
            f'=SUMIFS(Movimientos_Caja!$F:$F, Movimientos_Caja!$A:$A, A{r}, Movimientos_Caja!$C:$C, "VENTA")',
            f'=SUMIFS(Movimientos_Caja!$F:$F, Movimientos_Caja!$A:$A, A{r}, Movimientos_Caja!$C:$C, "VENTA", Movimientos_Caja!$G:$G, "EFECTIVO")',
            f'=SUMIFS(Movimientos_Caja!$F:$F, Movimientos_Caja!$A:$A, A{r}, Movimientos_Caja!$C:$C, "VENTA", Movimientos_Caja!$G:$G, "DIGITAL")',
            f'=SUMIFS(Movimientos_Caja!$F:$F, Movimientos_Caja!$A:$A, A{r}, Movimientos_Caja!$C:$C, "EGRESO_CAJA")',
            f"=C{r}-F{r}",
            f'=COUNTIFS(Movimientos_Caja!$A:$A, A{r}, Movimientos_Caja!$C:$C, "REVISAR")+COUNTIFS(Movimientos_Caja!$A:$A, A{r}, Movimientos_Caja!$H:$H, "BAJA")',
            top_products,
        ]
        self.batch_ops([{"op": "write", "range": f"Resumen_Diario!A{r}:I{r}", "data": [row_data]}])

    def record_processed_video(self, row: List[Any]) -> None:
        normalized_row = _normalize_processed_video_row(row)
        self.batch_ops(
            [
                {
                    "op": "append",
                    "range": "Videos_Procesados!A1",
                    "data": [normalized_row],
                    "value_input": "RAW",
                }
            ],
            value_input_option="RAW",
        )
