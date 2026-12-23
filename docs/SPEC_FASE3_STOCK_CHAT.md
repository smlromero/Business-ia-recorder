# SPEC Fase 3 - Inventario (Matriz de Eisenhower), Boletas y Chat Desacoplado

**Proyecto:** `Negocio-IA` (integrado con `DRIVE-grabador` via `docs/CONTRATO_ARCHIVOS.md`)
**Estado:** v1.1 - Lista para Fase 3.0 (parametros operativos confirmados)
**Canal inicial:** Telegram (Bot API en modo *long polling*) con adaptador preparado para migrar a WhatsApp Cloud API.
**Almacenamiento principal:** SQLite local (espejo unidireccional de solo lectura en Google Sheets `Control_Negocio_IA`).

---

## 1. Objetivo y alcance

Convertir los eventos detectados por la Fase 2 en un sistema operativo de control de stock y consultas bajo demanda desde el celular, manteniendo el costo de IA al minimo.

**Incluye:**
- Base de datos SQLite como fuente de verdad con modelo Kardex (registro de movimientos).
- Alertas automaticas de stock basadas en la Matriz de Eisenhower (sin IA, 100% deterministico).
- Operaciones rapidas por chat (ingresos, ajustes, mermas, lista de compras).
- Carga de mercaderia mediante fotos de boletas/facturas peruanas con auto-confirmacion condicional y conciliacion asincrona contra `EGRESO_CAJA`.
- Consultas conversacionales de ventas y margenes **solo bajo demanda** usando *function calling* sobre funciones exactas en Python.
- Capa de mensajeria desacoplada (`TelegramAdapter` en v1; preparacion estructural para `WhatsAppCloudAdapter` en v2).

**No incluye (fuera de alcance en v1):**
- Reportes automaticos diarios de ventas al cierre.
- Sincronizacion bidireccional entre Google Sheets y SQLite.
- Refactorizacion de `DRIVE-grabador` (C#) o migracion de lenguaje de la Fase 2.
- Facturacion electronica SUNAT ni multi-sucursal.

---

## 2. Arquitectura y frontera entre sistemas

El modulo nuevo vive aislado (`fase3_stock_chat/`) para no depender de como se organice o refactorice `fase2_analizador/` en el futuro.

~~~text
[Fase 2: Analizador]
        |  (escribe eventos con evento_uid idempotente)
        v
[SQLite: negocio.db]  --(exportacion unidireccional)--> [Google Sheets: Control_Negocio_IA]
        ^                                                  (solo lectura / auditoria)
        |  (lee y escribe transacciones)
[fase3_stock_chat/]
  |-- stock_engine.py       (Kardex + Eisenhower + arranque en frio + anti-spam)
  |-- gemini_free.py        (OCR multimodal estrictamente Free-only + reset diario LA)
  |-- receipts.py           (boletas: SHA-256 + 3 candados + alias_proveedor + Deshacer)
  |-- reconciliation.py     (conciliacion movil +/- 24 h contra EGRESO_CAJA)
  |-- commands.py           (whitelist ADMIN, comandos deterministicos, callbacks, 2 pasos)
  |-- runner.py / __main__.py (CLI --check y bucle continuo con SIGINT/SIGTERM)
  |-- analytics.py          (Fase 3.3: consultas determinísticas de solo lectura)
  |-- nlq_agent.py          (Fase 3.3: *function calling* read-only Gemini Free)
  |-- messaging/
        |-- base.py         (interfaz MessagingAdapter + DTOs + plantillas)
        |-- telegram.py     (v1: Bot API long polling)
        |-- whatsapp.py     (v2 futuro: Cloud API webhook)
~~~

### Regla de fuente de verdad
- **SQLite** es la unica base donde se realizan escrituras de negocio (catalogo operativo, movimientos de stock, comprobantes, alertas).
- **Google Sheets (`Control_Negocio_IA`)** recibe actualizaciones en **un solo sentido** desde SQLite para visualizacion, graficos o respaldo tabular. Los cambios manuales operativos (conteos, ingresos, clasificacion `importancia`) se ejecutan via chat o comando CLI de administracion.
- **Respaldo:** copia diaria automatica de `negocio.db` hacia Google Drive usando la API de backup de SQLite (evitar copiar el archivo en caliente).

### Configuracion recomendada de SQLite
~~~sql
PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;
PRAGMA busy_timeout = 5000;
~~~

---

## 3. Contrato minimo con la Fase 2

Para evitar redisenos al limpiar `fase2_analizador/`, la Fase 3 solo exige cuatro reglas en la frontera de ingestion:

1. **Idempotencia (`evento_uid`):** cada evento generado por Fase 2 debe incluir un identificador unico estable (`ev_<sha256[:32]>`, normalizando `-0.0` a `0`) construido sobre:
   `v1|{archivo_norm}|{fecha}|{tipo_movimiento}|{ancla_tiempo}|{producto_key}|{cantidad_norm}|{monto_norm}|{occurrence_index}`
   donde `ancla_tiempo` es `sec:{segundos}` (o `hms:{HH:MM:SS}` como respaldo). De este modo, reprocesar un video no duplica ventas ni descuenta stock dos veces.
2. **Descuento por `cantidad` real:** toda `VENTA` se contabiliza multiplicando por el campo `cantidad` extraido (no sumando `+1` por transaccion como ocurria en el conteo heredado de `sheets_store.py`). Si `cantidad` llega nula, `<= 0` o invalida, se conserva `tipo_movimiento = 'VENTA'` (para no perder `monto_detectado` en totales de ventas), queda con `stock_aplicado = 0` y se marca `[REVISAR_CANTIDAD]` en `notas` sin descontar stock. Si una `VENTA` tiene `cantidad > 0` pero el producto no existe en `productos`, esta `INACTIVO` o tiene `controla_stock = 0`, se guarda igualmente como `VENTA` con `stock_aplicado = 0` y sin movimiento en `movimientos_stock`.
3. **Prioridad de catalogo `OFICIAL`:** al serializar el catalogo para el prompt de analisis (limite de 250 items), los productos `OFICIAL` deben ordenarse antes que los `AUTO_DETECTADO` para evitar que entradas provisionales desplacen productos activos.
4. **Regla de `INGRESO_MERCADERIA`:** el evento `INGRESO_MERCADERIA` detectado por la camara **no suma stock**. Se almacena en `eventos_caja` solo como registro de auditoria y puede emitir un recordatorio breve en el chat (*"Se detecto llegada de mercaderia a las HH:MM. Envia foto de la boleta cuando puedas"*).

---

## 4. Modelo de datos SQLite (Fase 3.0)

### 4.1 `productos`
Catalogo maestro de productos (evolucion de `Catalogo_Detectado`).

| Columna | Tipo | Descripcion |
| :--- | :--- | :--- |
| `id_producto` | `TEXT PK` | Formato `PROD-0001` (heredable del catalogo actual). |
| `nombre_estandar` | `TEXT NOT NULL` | Nombre oficial (`Categoria + Marca + Presentacion`). |
| `nombre_key` | `TEXT UNIQUE NOT NULL` | Clave normalizada (`normalize_product_key`). |
| `categoria` | `TEXT` | Ej. `Gaseosas`, `Cervezas`, `Abarrotes`, `Granel`. |
| `presentacion` | `TEXT` | Ej. `500ml`, `Lata 355ml`, `Bolsa`. |
| `precio_venta_ref` | `REAL` | Precio de venta unitario referencial (`S/`). |
| `costo_unitario_ref` | `REAL` | Ultimo costo unitario total desembolsado de compra con IGV incluido obtenido de boleta (`S/`). Si `precios_incluyen_igv = false`, se prorratea `monto_total` entre unidades. |
| `estado` | `TEXT NOT NULL` | `AUTO_DETECTADO`, `OFICIAL`, `INACTIVO`. |
| `controla_stock` | `INTEGER NOT NULL DEFAULT 0` | `1` = entra a Matriz Eisenhower; `0` = excluido (ej. `Granel`/`Verdura`/`Fruta` sin peso exacto). |
| `importancia` | `TEXT NOT NULL DEFAULT 'BAJA'` | Eje Y de Eisenhower: `ALTA` o `BAJA`. |
| `lead_time_dias` | `REAL NOT NULL DEFAULT 1` | Dias que tarda el proveedor en reponer. |
| `margen_seguridad_dias` | `REAL NOT NULL DEFAULT 1` | Colchon adicional sobre el lead time. |
| `ventana_pedido_dias` | `REAL NOT NULL DEFAULT 3` | Dias antes de urgencia en que un item Q2 entra a lista de proximo pedido. |
| `stock_minimo_manual` | `REAL NOT NULL DEFAULT 0` | Umbral Q1/Q3 en modo arranque en frio y piso de seguridad en modo automatico. |
| `stock_alerta_manual` | `REAL NOT NULL DEFAULT 0` | Umbral de planificacion Q2 en modo arranque en frio. |
| `stock_objetivo` | `REAL` | Nivel sugerido tras compra (opcional; para sugerir cantidad de pedido). |
| `fecha_inicio_stock` | `TEXT` | ISO-8601 del primer `INVENTARIO_INICIAL` (base para contar dias de historial). |
| `ultima_verificacion_fisica` | `TEXT` | ISO-8601 del ultimo conteo o confirmacion humana. |

### 4.2 `alias_productos`
- `alias_key` (`TEXT PK`, normalizado)
- `id_producto` (`TEXT FK -> productos`)
- `origen` (`TEXT`: `MANUAL`, `AUTO_MAPEO`)
- `creado_en` (`TEXT`)

### 4.3 `alias_proveedor`
Resuelve bultos/paquetes en boletas y facturas peruanas hacia unidades de venta.
- `id` (`INTEGER PK`)
- `ruc_proveedor` (`TEXT NOT NULL DEFAULT ''`, vacio si aplica de forma generica)
- `texto_boleta_key` (`TEXT NOT NULL`, descripcion normalizada tal como figura en comprobante)
- `id_producto` (`TEXT NOT NULL FK -> productos`)
- `factor_conversion` (`REAL NOT NULL`, ej. `12` para `PQT X12`, `6` para `SIXPACK`)
- `aprobado_por` (`TEXT`)
- `aprobado_en` (`TEXT NOT NULL`)
- `UNIQUE(ruc_proveedor, texto_boleta_key)`

### 4.4 `eventos_caja`
Espejo estructurado de eventos provenientes de la Fase 2.
- `id` (`INTEGER PK`)
- `evento_uid` (`TEXT UNIQUE NOT NULL`)
- `archivo_video` (`TEXT`)
- `fecha` (`TEXT NOT NULL`, `YYYY-MM-DD`)
- `hora` (`TEXT NOT NULL`, `HH:MM:SS`)
- `tipo_movimiento` (`TEXT NOT NULL`: `VENTA`, `INGRESO_MERCADERIA`, `EGRESO_CAJA`, `REVISAR`)
- `id_producto` (`TEXT FK -> productos`, nullable)
- `producto_raw` (`TEXT`)
- `cantidad` (`REAL`)
- `monto_detectado` (`REAL`, nullable)
- `metodo_pago` (`TEXT`: `EFECTIVO`, `DIGITAL`, `NO_VISIBLE`)
- `confianza` (`TEXT`: `ALTA`, `MEDIA`, `BAJA`)
- `notas` (`TEXT`)
- `estado_conciliacion` (`TEXT`: `NO_APLICA`, `PENDIENTE`, `CONCILIADO`, `AMBIGUO`)
- `stock_aplicado` (`INTEGER NOT NULL DEFAULT 0`)
- `creado_en` (`TEXT NOT NULL`)

### 4.5 `movimientos_stock` (Kardex append-only)
El stock actual de un producto **siempre** se calcula como `SELECT COALESCE(SUM(delta_unidades), 0) FROM movimientos_stock WHERE id_producto = ?`. Nunca se sobrescribe ni se borran filas (las correcciones o reversiones insertan filas compensatorias); esta invariante se protege a nivel SQLite mediante triggers `BEFORE UPDATE` y `BEFORE DELETE`.

- `id` (`INTEGER PK`)
- `id_producto` (`TEXT NOT NULL FK -> productos`)
- `tipo` (`TEXT NOT NULL`: `INVENTARIO_INICIAL`, `VENTA_IA`, `INGRESO_COMPRA`, `AJUSTE_CONTEO`, `MERMA`, `REVERSION`)
- `delta_unidades` (`REAL NOT NULL`, positivo suma / negativo resta)
- `costo_unitario` (`REAL`, nullable)
- `referencia_tipo` (`TEXT`: `evento_caja`, `comprobante`, `chat_cmd`, `micro_verif`, `reversion`)
- `referencia_id` (`TEXT`)
- `usuario_id` (`TEXT`, nullable)
- `nota` (`TEXT`)
- `creado_en` (`TEXT NOT NULL`)

### 4.6 `comprobantes_compra`
Registro de boletas/facturas enviadas por chat.
- `id` (`INTEGER PK`)
- `ruc_proveedor` (`TEXT`)
- `razon_social` (`TEXT`)
- `serie_numero` (`TEXT`)
- `fecha_emision` (`TEXT`)
- `moneda` (`TEXT DEFAULT 'PEN'`)
- `monto_total` (`REAL`)
- `items_json` (`TEXT NOT NULL DEFAULT '[]'`, detalle extraido + conversiones aplicadas)
- `estado_stock` (`TEXT NOT NULL`: `PENDIENTE_OCR`, `PENDIENTE_CONFIRMAR`, `AUTO_CONFIRMADO`, `CONFIRMADO_MANUAL`, `REVERTIDO`, `RECHAZADO`)
- `estado_conciliacion` (`TEXT NOT NULL`: `PENDIENTE_CONCILIAR_CAJA`, `CONCILIADO`, `AMBIGUO_CAJA`, `PAGO_EXTERNO_O_CREDITO`, `NO_APLICA`)
- `egreso_evento_id` (`INTEGER FK -> eventos_caja(id)`, nullable)
- `hash_imagen` (`TEXT NOT NULL`)
- `ruta_imagen_local` (`TEXT`, ruta segura construida solo desde `<hash_imagen>.<ext>`)
- `caption_texto` (`TEXT`, texto original recibido junto a la foto)
- `cargado_en` (`TEXT`, ISO-8601 *aware* del envio de la boleta; base de expiracion 24 h)
- `motivo_pendiente` (`TEXT`, detalle legible de cola OCR o candados fallidos)
- `canal_origen` (`TEXT`)
- `usuario_id` (`TEXT`)
- `creado_en` (`TEXT NOT NULL`)
- Indice unico parcial sobre `(ruc_proveedor, serie_numero)` cuando ambos no esten vacios y `estado_stock IN ('AUTO_CONFIRMADO', 'CONFIRMADO_MANUAL')`, permitiendo registrar intentos duplicados en `PENDIENTE_CONFIRMAR` segun el Candado 3.

### 4.7 `estado_alertas`
Control de cuadrante y anti-spam.
- `id_producto` (`TEXT PK FK -> productos`)
- `cuadrante_actual` (`TEXT NOT NULL`: `Q1`, `Q2`, `Q3`, `Q4`)
- `en_lista_compra` (`INTEGER NOT NULL DEFAULT 0`)
- `modo_calculo` (`TEXT NOT NULL`: `MANUAL`, `AUTO`)
- `dias_cobertura_calc` (`REAL`, nullable)
- `estado_operativo` (`TEXT NOT NULL`: `NORMAL`, `ALERTADO`, `PEDIDO_EN_CAMINO`, `POSPUESTO_24H`)
- `ultima_alerta_en` (`TEXT`)
- `silenciado_hasta` (`TEXT`)
- `stock_en_ultima_alerta` (`REAL`)
- `ultima_micro_verif_en` (`TEXT`)

### 4.8 `usuarios_autorizados`, `interacciones_pendientes` y `estado_sistema`
- `usuarios_autorizados`: `canal`, `usuario_externo_id`, `nombre`, `rol` (`ADMIN`, `OPERADOR`, `SOLO_LECTURA`), `activo`. PK `(canal, usuario_externo_id)`.
- `interacciones_pendientes`: `token` (`TEXT PK` corto), `tipo` (`CONFIRMAR_BOLETA`, `DESHACER_BOLETA`, `PEDIDO_EN_CAMINO`, `POSPONER_ALERTA`, `MICRO_VERIF`, `ELEGIR_EGRESO`, `CORREGIR_STOCK`), `payload_json`, `expira_en`, `resuelto` (`INTEGER DEFAULT 0`).
- `estado_sistema`: `clave` (`TEXT PK`), `valor` (`TEXT NOT NULL`), `actualizado_en` (`TEXT NOT NULL`). Persiste metadatos operativos entre reinicios: `q3_ultimo_digest_en` (ultimo envio del resumen agrupado Q3), `pedido_desde:<id_producto>` (marca temporal exacta de `PEDIDO_EN_CAMINO` para detectar `INGRESO_COMPRA` posterior), `telegram_update_offset` (ultimo `update_id` procesado) y `esperando_conteo:<canal>:<chat_id>:<user_id>` (token pendiente del flujo de 2 pasos de `Corregir`).

*(Indices recomendados: `movimientos_stock(id_producto, creado_en)`, `eventos_caja(fecha, tipo_movimiento)`, `eventos_caja(estado_conciliacion)`, `comprobantes_compra(hash_imagen)`, `comprobantes_compra(estado_conciliacion)`.)*

---

## 5. Fase 3.1 - Motor de stock (Matriz de Eisenhower)

Ejecucion **100% deterministica en Python** (cero llamadas a IA). Se dispara tras cada ingestion de eventos de Fase 2 y mediante un chequeo periodico configurable (ej. cada 60 min). Evalua unicamente productos con `estado = 'OFICIAL'` y `controla_stock = 1`.

### 5.1 Arranque en frio (*Cold Start*) en dos etapas

1. **Modo `MANUAL`:** aplica mientras el producto tenga menos de `min_dias_historial` (default: 14-21 dias) desde `fecha_inicio_stock` **o** cuando la venta diaria efectiva calculada sea `0`.
   - `ALTA`: `stock <= stock_minimo_manual` (o `<= 0`) -> **Q1**; `stock <= stock_alerta_manual` -> **Q2** (`en_lista_compra = 1`); resto -> **Q2** (`en_lista_compra = 0`).
   - `BAJA`: `stock <= stock_minimo_manual` (o `<= 0`) -> **Q3** (`en_lista_compra = 1`); resto -> **Q4**.

2. **Modo `AUTO`:** aplica cuando existen `>= min_dias_historial` dias registrados y demanda `> 0`.
   - Ventana movil: ultimos `ventana_demanda_dias` (default: 28 dias, minimo 14) de dias calendario cerrados en `America/Lima` (todos los timestamps se normalizan a `datetime` *aware* en `America/Lima` antes de agrupar o comparar).
   - Se excluyen dias con `stock_cierre <= 0` para que los quiebres no bajen artificialmente el promedio real.
   - Se usa **media recortada** (*trimmed mean*, descartando el dia mas alto y el mas bajo cuando existen `>= 5` muestras validas con `stock_cierre > 0`; con `1..4` muestras se usa media aritmetica simple) para evitar que una compra atipica dispare falsas alarmas.
   - `dias_cobertura = stock_actual / venta_diaria_efectiva`
   - **Piso de seguridad:** aunque el calculo por cobertura diga "hay dias", si `stock_actual <= stock_minimo_manual` (o `<= 0`), se fuerza estado urgente (**Q1** si `ALTA`, **Q3** si `BAJA`).
   - Umbrales dinamicos:
     - `umbral_urgente = lead_time_dias + margen_seguridad_dias`
     - `umbral_planificar = umbral_urgente + ventana_pedido_dias`
     - `ALTA` + `dias_cobertura <= umbral_urgente` -> **Q1** (`en_lista_compra = 1`)
     - `ALTA` + `umbral_urgente < dias_cobertura <= umbral_planificar` -> **Q2** (`en_lista_compra = 1`)
     - `ALTA` + `dias_cobertura > umbral_planificar` -> **Q2** (`en_lista_compra = 0`)
     - `BAJA` + `dias_cobertura <= umbral_urgente` -> **Q3** (`en_lista_compra = 1`)
     - `BAJA` + `dias_cobertura > umbral_urgente` -> **Q4** (`en_lista_compra = 0`)

### 5.2 Politicas de notificacion por cuadrante
- **Q1 (Importante + Urgente):** notificacion inmediata con stock actual, cobertura/modo, cantidad sugerida (`max(0, stock_objetivo - stock)` si esta definida) y acciones rapidas: `Ya lo pedi`, `Corregir stock`, `Posponer 24h`.
- **Q2 (Importante + No urgente):** sin interrupcion. Se muestra en `/compras` y en resumenes de planificacion cuando `en_lista_compra = 1`.
- **Q3 (No importante + Urgente):** sin alarma individual. Se envia en un unico resumen agrupado (`send_template('q3_resumen_stock', ...)`) respetando `q3_digest_hora` (`21:00`, `America/Lima`) y `q3_digest_cadencia_horas` (`48`), **solo si existen items en Q3**. Cuando `q3_digest_cadencia_horas` es multiplo de `24`, la cadencia se evalua por dias calendario en `America/Lima` (`(hoy_local - ultimo_digest_local.date()).days >= cadencia // 24`) para evitar desfase (*drift*) entre envios. Si no es multiplo de `24`, se compara por diferencia exacta en horas.
- **Q4 (No importante + No urgente):** silencio.

### 5.3 Anti-spam y ciclo de vida de alerta
- *Cooldown* configurable (default: 24h) para no repetir alertas del mismo producto, salvo que el stock caiga de `> 0` a `<= 0` (transicion a quiebre real).
- `PEDIDO_EN_CAMINO`: silencia el producto durante `lead_time_dias + 1` o hasta que se registre un `INGRESO_COMPRA` con `datetime` *aware* posterior a `pedido_desde:<id_producto>` (lo que ocurra primero). Al salir de `PEDIDO_EN_CAMINO`, se elimina `pedido_desde:<id_producto>` de `estado_sistema`; si el producto continua en **Q1**, se limpia `ultima_alerta_en` para avisar de inmediato iniciando un nuevo *cooldown* de 24h.
- `POSPUESTO_24H`: silencia durante 24h exactas.
- Al volver `stock_actual` por encima del umbral urgente, el estado regresa a `NORMAL`.
- **No consumir cooldowns sin envio efectivo:** si falta `adapter` o `chat_id`, o si `send_template()` lanza excepcion, no se actualizan `ultima_alerta_en`, `ultima_micro_verif_en` ni `q3_ultimo_digest_en` ni se dejan tokens huerfanos en `interacciones_pendientes`.

### 5.4 Micro-verificacion de desfase (*Inventory Drift*)
Cuando un producto `ALTA` se aproxima al limite entre Q2 y Q1 (`AUTO`: `dias_cobertura <= umbral_urgente + micro_verif_margen_dias`; `MANUAL`: `stock_actual <= max(0, stock_minimo_manual) + micro_verif_margen_unidades`) y han pasado `>= micro_verif_cooldown_dias` (default: 7) desde `ultima_verificacion_fisica` y `ultima_micro_verif_en`, el bot envia una consulta breve:
> *"Calculo: X und de [Producto]. Es correcto?"* - Botones: `Si` | `Corregir`

- `Si`: actualiza `ultima_verificacion_fisica` y resuelve el token de forma atomica.
- `Corregir`: solicita conteo real (rechaza valores negativos, `NaN` o infinitos sin quemar el token). Si `delta != 0`, inserta `AJUSTE_CONTEO` en el Kardex; si `delta == 0`, actualiza `ultima_verificacion_fisica` y resuelve el token limpiamente sin insertar fila `0` en `movimientos_stock`. Luego recalcula el cuadrante inmediatamente.

---

## 6. Fase 3.2 - Gestion agil y fotos de boletas

### 6.1 Comandos deterministicos (sin IA)
- `/ventas [YYYY-MM-DD]` - resumen de ventas del dia calendario `America/Lima` (por defecto hoy, 0 tokens).
- `/caja [YYYY-MM-DD]` - resumen de caja fisica (`Ventas - Egresos de caja`) y compras confirmadas del dia (por defecto hoy, 0 tokens).
- `/stock [filtro]` - muestra stock actual, cuadrante, modo (`MANUAL`/`AUTO`) y cobertura.
- `/compras` - lista consolidada ordenada por prioridad: **Q1 -> Q2 (en ventana) -> Q3**.
- `/ingreso <producto> <cantidad>` - carga manual rapida (`INGRESO_COMPRA`).
- `/ajuste <producto> <conteo_real>` - calcula diferencia y guarda `AJUSTE_CONTEO`.
- `/merma <producto> <cantidad> [motivo]` - resta por merma/consumo interno (`MERMA`).
- `/pendientes` - lista boletas pendientes de confirmar y egresos/boletas pendientes de conciliar.

### 6.2 Flujo de ingreso por foto de boleta / factura
1. Usuario autorizado envia imagen (opcional: texto adicional con proveedor o medio de pago).
2. El sistema calcula `hash_imagen` (SHA-256) y valida si la imagen ya fue procesada.
3. Llama al cliente Gemini multimodal **solo con cuota Free** (`GEMINI_FREE_API_KEY`, rotacion multi-modelo Free, sin fallback pago) entregando la imagen + lista de productos `OFICIAL` + `alias_proveedor` conocidos, pidiendo JSON estructurado. Si la cuota se agota o hay `503` persistente, la foto queda guardada en cola (`PENDIENTE_OCR`) para reprocesar tras reinicio de cuota o permitir carga manual:
   - Cabecera: `ruc_proveedor`, `razon_social`, `serie_numero`, `fecha_emision`, `moneda`, `subtotal`, `igv`, `monto_total`, `precios_incluyen_igv` (boolean).
   - Items: `texto_crudo`, `id_producto_sugerido`, `cantidad_bulto`, `factor_conversion_sugerido`, `unidades_totales`, `precio_linea`, `precio_unitario_neto`.
4. **Python** evalua los **3 candados de auto-confirmacion** (sin delegar validaciones al LLM):
   - **Candado 1 (Aritmetico):** exige `precios_incluyen_igv` como booleano estricto (`true`/`false`), rechaza `bool`/`NaN`/`inf` en montos y cantidades, y verifica que la suma de `precio_linea` (o `subtotal + igv` si la factura desglosa IGV) coincida con `monto_total` dentro de `tolerancia_redondeo` (default: `S/ 0.20`).
   - **Candado 2 (Catalogo y factor conocidos):** el 100% de las lineas coincide con un `alias_proveedor` ya aprobado manualmente (`id_producto` + `factor_conversion`).
   - **Candado 3 (Anti-duplicado):** `(ruc_proveedor, serie_numero)` y `hash_imagen` no existen previamente en `comprobantes_compra` (ignorando `RECHAZADO`/`REVERTIDO`).
5. **Resultado:**
   - **Si pasan los 3 candados:** guarda `estado_stock = 'AUTO_CONFIRMADO'`, inserta `INGRESO_COMPRA` por cada linea en una sola transaccion SQLite, actualiza `costo_unitario_ref` (costo total desembolsado con IGV incluido por unidad; prorrateando `monto_total` si `precios_incluyen_igv = false`) y envia aviso corto con boton `Deshacer`. (`Deshacer` inserta movimientos `REVERSION`, pasa el comprobante a `REVERTIDO` / `NO_APLICA` y, si estaba `CONCILIADO`, libera el `EGRESO_CAJA` vinculado a `estado_conciliacion = 'PENDIENTE'`.)
   - **Si falla cualquier candado:** guarda `estado_stock = 'PENDIENTE_CONFIRMAR'`, muestra que candado fallo con botones `Confirmar`, `Corregir`, `Cancelar`. Al confirmar un item nuevo o su factor de empaque, se guarda en `alias_proveedor` para futuros comprobantes.

### 6.3 Conciliacion asincrona con `EGRESO_CAJA` (no bloqueante)
La conciliacion **no bloquea** la carga de stock y corre en dos momentos:
1. Inmediatamente despues de que una boleta pasa a `AUTO_CONFIRMADO` o `CONFIRMADO_MANUAL`.
2. Cada vez que Fase 2 inserta nuevos eventos `EGRESO_CAJA`.

**Reglas deterministicas:**
- Buscar `EGRESO_CAJA` con `estado_conciliacion = 'PENDIENTE'` dentro de `+/- 24h` (configurable) de `fecha_emision` / carga, tal que `abs(monto_detectado - monto_total) <= tolerancia_egreso` (default: `S/ 1.00`, priorizando coincidencia exacta).
- **1 coincidencia clara:** enlazar `egreso_evento_id`, marcar ambos como `CONCILIADO` y notificar de forma concisa (*"Conciliado con egreso de caja de las HH:MM"*).
- **2+ coincidencias:** marcar `AMBIGUO_CAJA` y pedir seleccion manual por chat (mostrando hora y notas de cada egreso).
- **Cierre inmediato por texto:** si el mensaje de la foto contiene palabra clave de pago externo (`yape`, `transferencia`, `credito`, `personal`, configurable), marcar directo como `PAGO_EXTERNO_O_CREDITO` sin esperar video.
- **0 coincidencias:** mantener `PENDIENTE_CONCILIAR_CAJA` durante una ventana movil de `24 h` desde la carga de la boleta (`expiracion_conciliacion_horas`); al cumplirse sin egreso coincidente, pasar a `PAGO_EXTERNO_O_CREDITO`.
- **Invariante contable:** `PAGO_EXTERNO_O_CREDITO` actualiza stock y costos, pero **no modifica** el calculo de caja fisica (`Ventas - Egresos de caja`).

---

## 7. Fase 3.3 - Consultas de ventas bajo demanda (IA)

- **Principio de exactitud:** el LLM nunca recibe tablas crudas ni calcula sumas/promedios. Solo interpreta la pregunta, invoca herramientas (*function calling*) en Python (`analytics.py` + `nlq_agent.py`) sobre SQLite y redacta la respuesta usando el JSON exacto devuelto.
- **Corte temporal:** las consultas de ventas y caja usan **dia calendario `America/Lima` (`00:00–23:59`)**, distinto del corte nocturno `03:45` de Fase 2. Todos los timestamps se convierten a `America/Lima` mediante `parse_aware_datetime` en Python.
- **Herramientas de solo lectura:**
  - `ventas_total_rango(fecha_inicio, fecha_fin, metodo_pago=None)`
  - `ventas_por_franja_horaria(fecha, hora_inicio, hora_fin)` (`HH:MM` inicializa a `:00` y final a `:59`)
  - `top_y_peores_productos(fecha_inicio, fecha_fin, ordenar_por='unidades'|'monto'|'margen', limite=10)` — ignora ventas con `cantidad` invalida o `<= 0`; `peores` incluye unicamente productos vendidos en el periodo; `costo_unitario_ref` incluye IGV (convencion Fase 3.2) y nunca se trata `NULL` como `0` (productos sin costo se excluyen del ranking por margen y se reportan aparte en `sin_costo_registrado`).
  - `estado_stock(filtro_producto=None, cuadrante=None)` — estrictamente *read-only* (no modifica `estado_alertas`, `ultima_alerta_en` ni `interacciones_pendientes`).
  - `comparativa_periodos(fecha_base, fecha_comp)`
  - `resumen_caja_y_compras(fecha_inicio, fecha_fin)` — separa `EGRESO_CAJA` de `PAGO_EXTERNO_O_CREDITO` (que no modifica caja fisica); excluye `PENDIENTE_OCR`, `PENDIENTE_CONFIRMAR`, `REVERTIDO` y `RECHAZADO` de compras confirmadas (reportando los pendientes de revision aparte). Filtra `comprobantes_compra` por `fecha_emision` (`YYYY-MM-DD`) con fallback a `cargado_en`/`creado_en` en `America/Lima`.
- **Frescura visible:** toda respuesta numerica de ventas debe incluir la marca de agua de datos (*"Actualizado hasta bloque HH:MM"* si el ultimo evento es de hoy, o *"Actualizado hasta bloque YYYY-MM-DD HH:MM"* si es de otro dia; mensaje explicito si `eventos_caja` esta vacia).
- **Solo cuota Free y acotamiento RPD:** usa `GEMINI_FREE_API_KEY` con rotacion multi-modelo Free (`modelos_nlq_free`), sin fallback pago, con `max_tool_rounds` (default `3`), limite de llamadas paralelas por ronda (`max_parallel_tool_calls`, default `4`), deduplicacion de `tool_calls` identicos dentro de la misma pregunta y truncado de preguntas largas (`max_question_chars`, default `800`). Si un modelo devuelve HTTP `400` por no soportar `tools` o `reasoning_effort`, rota limpiamente al siguiente modelo Free. Si la cuota diaria se agota o persiste `503`, responde avisando la falta de cuota y sugiere los comandos deterministicos (`/ventas`, `/caja`, `/stock`, `/compras`, `/pendientes`, `/ayuda`).

---

## 8. Adaptador de mensajeria (Telegram v1 -> WhatsApp v2)

Toda la logica (`chat_router`, `stock_engine`, `receipt_service`, `analytics_service`) depende unicamente de `MessagingAdapter` y DTOs normalizados.

### Interfaz `MessagingAdapter`
~~~python
@dataclass
class ActionButton:
    id_token: str   # token corto almacenado en interacciones_pendientes
    label: str      # etiqueta breve (compatible con movil/WhatsApp)

@dataclass
class IncomingEvent:
    channel: str            # "telegram" | "whatsapp"
    user_id: str
    chat_id: str
    text: str | None
    media_ref: str | None   # file_id / media_id
    action_token: str | None
    timestamp: str

class MessagingAdapter(Protocol):
    def send_message(self, chat_id: str, text: str, actions: list[ActionButton] | None = None) -> str: ...
    def send_template(self, chat_id: str, template_name: str, params: dict, actions: list[ActionButton] | None = None) -> str: ...
    def edit_message(self, chat_id: str, message_id: str, text: str, actions: list[ActionButton] | None = None) -> None: ...
    def download_media(self, media_ref: str) -> bytes: ...
    def ack_action(self, event: IncomingEvent, notice: str = "") -> None: ...
    def run_forever(self, handler: Callable[[IncomingEvent], None]) -> None: ...
~~~

### Reglas de portabilidad para migrar a WhatsApp sin reescribir logica
1. **Plantillas nombradas para mensajes proactivos:** las alertas enviadas sin mensaje previo del usuario (`q1_stock_critico`, `q3_resumen_stock`, `micro_verificacion_stock`, `recordatorio_boleta`, `conciliacion_ambigua`) siempre se emiten mediante `send_template(template_name, params, actions)`. En Telegram se renderizan localmente; en WhatsApp Cloud API se mapean a plantillas preaprobadas de Meta fuera de la ventana de atencion.
2. **Acciones cortas y tokens:** nunca codificar JSON o nombres largos en el callback del boton; guardar el payload en `interacciones_pendientes` y enviar solo un `id_token` opaco con `len(id_token.encode("utf-8")) <= 64` (limite real en bytes UTF-8). La resolucion se ejecuta con actualizacion atomica condicional (`WHERE token = ? AND resuelto = 0`) dentro de la misma transaccion que modifica stock o estados.
3. **Texto estructurado neutral:** cada adaptador aplica su propio formateo seguro (`Markdown`/texto plano).
4. **TelegramAdapter (v1):** usa Bot API con *long polling* (solo conexiones salientes HTTPS, sin dominio publico ni puertos entrantes en OCI).
5. **WhatsAppCloudAdapter (v2 futuro):** reemplaza el transporte agregando endpoint HTTPS webhook y el mapeo de `template_name`; **no requiere modificar** `stock_engine.py`, `receipt_service.py` ni `analytics_service.py`. *(Revisar limites vigentes de Meta Cloud API y Telegram Bot API al implementar cada adaptador.)*

---

## 9. Seguridad, configuracion y observabilidad

- **Lista blanca obligatoria:** verificar `(channel, user_id)` en `usuarios_autorizados` **antes** de consultar SQLite, invocar Gemini o ejecutar comandos/callbacks. Usuarios no autorizados se descartan registrando evento de seguridad en logs.
- **Secretos:** `TELEGRAM_BOT_TOKEN` y claves de Gemini unicamente por variables de entorno (nunca en Git ni en logs).
- **Observabilidad minima:** logs estructurados, comando `/estado` o aviso operativo si no ingresan eventos de Fase 2 durante un lapso configurable en horario comercial, y respaldo diario de `negocio.db` hacia Drive (retencion rotativa 14-30 dias).

### Ejemplo de configuracion (`fase3_config.example.json`)
~~~json
{
  "db_path": "data/negocio.db",
  "channel": "telegram",
  "timezone": "America/Lima",
  "currency": "PEN",
  "stock": {
    "min_dias_historial_auto": 14,
    "ventana_demanda_dias": 28,
    "alert_cooldown_horas": 24,
    "micro_verif_cooldown_dias": 7,
    "q3_digest_hora": "21:00",
    "q3_digest_cadencia_horas": 48,
    "check_interval_min": 60,
    "micro_verif_margen_dias": 1.0,
    "micro_verif_margen_unidades": 2.0,
    "token_ttl_horas": 72
  },
  "boletas": {
    "tolerancia_redondeo_soles": 0.20,
    "tolerancia_egreso_soles": 1.00,
    "ventana_conciliacion_horas": 24,
    "expiracion_conciliacion_horas": 24,
    "palabras_pago_externo": ["yape", "transferencia", "credito", "personal"],
    "solo_free": true,
    "api_key_env": "GEMINI_FREE_API_KEY",
    "modelo_ocr": "CONFIGURABLE_GEMINI_MULTIMODAL",
    "modelos_ocr_free": [
      "gemini-3.8-flash",
      "gemini-3.6-flash",
      "gemini-4-helium",
      "gemini-4-hydrogen",
      "gemini-3.5-flash-lite"
    ],
    "comprobantes_dir": "data/comprobantes",
    "max_imagen_mb": 10.0
  },
  "chat_ia": {
    "modelo_consultas": "CONFIGURABLE_GEMINI_FAST",
    "solo_free": true,
    "api_key_env": "GEMINI_FREE_API_KEY",
    "modelos_nlq_free": [
      "gemini-3.8-flash",
      "gemini-3.6-flash",
      "gemini-4-helium",
      "gemini-4-hydrogen",
      "gemini-3.5-flash-lite"
    ],
    "max_tool_rounds": 3,
    "max_result_limit": 25
  },
  "backup": {
    "drive_folder": "Backups_Fase3_DB",
    "retencion_dias": 30
  }
}
~~~

---

## 10. Entregas y criterios de aceptacion verificables

Todos los modulos deben cubrirse con pruebas unitarias automatizadas (`tests/test_fase3_*.py`) usando SQLite en memoria/temporal y un `FakeMessagingAdapter` (sin red).

### Fase 3.0 - Cimiento SQLite y catalogo
- [ ] Reprocesar el mismo evento (`evento_uid` duplicado) **no** duplica filas en `eventos_caja` ni descuenta stock dos veces.
- [ ] Una `VENTA` con `cantidad = 6` genera `delta_unidades = -6` en `movimientos_stock`.
- [ ] Un `INGRESO_MERCADERIA` proveniente de camara queda en `eventos_caja` con `stock_aplicado = 0` y no altera el stock.
- [ ] El prompt de catalogo prioriza `OFICIAL` antes del limite de 250 items.
- [ ] Backup diario de SQLite genera un archivo integro restaurable.

### Fase 3.1 - Motor Eisenhower y alertas
- [ ] Producto `ALTA` con `< 14` dias de historial usa `stock_minimo_manual` (sin division por cero ni panico ante un dia atipico).
- [ ] En modo `AUTO`, dias con stock `<= 0` no reducen la venta diaria promedio y un dia pico aislado es recortado.
- [ ] Producto `ALTA` que cae a **Q1** emite exactamente 1 alerta por `send_template('q1_stock_critico', ...)` y respeta `cooldown`, `PEDIDO_EN_CAMINO` y `POSPUESTO_24H`.
- [ ] Un `INGRESO_COMPRA` reactiva automaticamente un producto que estaba en `PEDIDO_EN_CAMINO`.
- [ ] Items **Q3** nunca disparan alerta individual; se agrupan en un solo mensaje periodico (y no se envia nada si Q3 esta vacio).
- [ ] Micro-verificacion inserta `AJUSTE_CONTEO` exacto cuando el usuario corrige stock.

### Fase 3.2 - Chat operativo, boletas y conciliacion
- [ ] Usuario fuera de whitelist es rechazado en mensajes y callbacks sin leer datos ni llamar a Gemini.
- [ ] Boleta que cumple los 3 candados entra en `AUTO_CONFIRMADO`, suma `cantidad_bulto * factor_conversion`, actualiza `costo_unitario_ref` y `Deshacer` genera filas `REVERSION` exactas.
- [ ] Boleta con diferencia aritmetica, item sin alias aprobado o `(ruc, serie_numero)` duplicado cae obligatoriamente a `PENDIENTE_CONFIRMAR`.
- [ ] Boleta enviada **antes** del video se concilia automaticamente cuando Fase 2 inserta el `EGRESO_CAJA` coincidente.
- [ ] Dos egresos del mismo monto en la ventana marcan `AMBIGUO_CAJA` y piden eleccion manual.
- [ ] Boleta sin egreso pasa a `PAGO_EXTERNO_O_CREDITO` al barrido sin afectar el calculo de caja fisica.

### Fase 3.3 - Consultas IA bajo demanda
- [ ] Preguntas de totales, rangos horarios, top/peores productos y margenes devuelven cifras identicas a las funciones SQLite.
- [ ] Toda respuesta incluye la hora del ultimo bloque procesado.
- [ ] Ningun mensaje automatico de resumen de ventas es enviado sin solicitud del usuario.

---

## 11. Parametros operativos confirmados (v1.1)

1. **Expiracion a `PAGO_EXTERNO_O_CREDITO`:** ventana movil de `24 h` desde que se envia la foto de la boleta + cierre inmediato si el texto incluye `yape`, `transferencia`, `credito` o `personal`.
2. **Resumen agrupado Q3:** cada `48 h` a las `21:00` (solo se envia si existen productos en Q3; `/compras` siempre disponible en vivo).
3. **Lista inicial de productos (`controla_stock = 1`, `importancia = 'ALTA'`):** sin lista fija en esta spec; se cargara despues desde archivo semilla externo (CSV/JSON) o desde `Catalogo_Detectado` / comando de chat.
4. **Acceso en Telegram:** unicamente cuenta `ADMIN` mediante ID numerico de Telegram (en variables de entorno / SQLite, nunca en Git). Tabla `usuarios_autorizados` preparada para sumar `OPERADOR` o `SOLO_LECTURA` mas adelante.
5. **Claves Gemini para Fase 3:** solo cuota Free (`GEMINI_FREE_API_KEY`, rotacion multi-modelo Free, sin fallback pago a `GEMINI_PAID_KEY_V2`). Ante agotamiento de RPD o `503` persistente, consultas libres avisan sin gastar y boletas quedan en cola (`PENDIENTE_OCR`) o para carga manual.

---

## 12. Puente Fase 2 -> SQLite (*opt-in*) y backup rotativo

### 12.1 Puente *opt-in* (`fase2_analizador/sqlite_bridge.py`)
- **Activacion explicita:** desactivado por defecto (`sqliteBridgeEnabled: false` / `FASE2_SQLITE_BRIDGE_ENABLED=false`). Cuando esta en `false`, Fase 2 no importa `fase3_stock_chat` ni abre/crea `negocio.db`.
- **Ruta estable:** `sqliteDbPath` (`data/negocio.db` por defecto, override `FASE2_SQLITE_DB_PATH`). Las rutas relativas se resuelven contra la raiz del repositorio.
- **Reutilizacion y `evento_uid`:** reutiliza `fase3_stock_chat/db.py` y `ledger.py` preservando el `evento_uid` (incluido `occurrence_index`) calculado por `attach_event_uids`, sin filtrarlo a Google Sheets.
- **Aislamiento y cero locks en I/O:** se ejecuta despues de guardar en Google Sheets y Drive, con transacciones cortas y `conn.close()` en `finally`. Si SQLite falla (`database is locked`, ruta sin permisos, etc.), registra log de error sin revertir Sheets ni detener `--watch`.
- **Reglas de dominio:** solo productos `OFICIAL` con `controla_stock = 1` descuentan stock en `VENTA_IA`; `INGRESO_MERCADERIA` nunca suma stock; `EGRESO_CAJA` entra en `PENDIENTE`; cantidades invalidas conservan la `VENTA` con `[REVISAR_CANTIDAD]` y `stock_aplicado = 0`; productos nuevos (con nombre no vacio) se insertan unicamente como `AUTO_DETECTADO` sin sobrescribir `OFICIAL`, `controla_stock` ni umbrales manuales.

### 12.2 Backup rotativo WAL-safe (`fase3_stock_chat/backup.py`)
- **CLI:** `python3 -m fase3_stock_chat --backup` (soporta `--no-upload` y `--dry-run`).
- **Atomicidad:** usa `backup_database()` hacia un archivo `.tmp` dentro de `data/backups/`, valida `PRAGMA integrity_check` (descomprimiendo a temporal si `compress_gzip = true`), y solo entonces renombra a `negocio_YYYYMMDD_HHMMSSZ.db[.gz]`. Ante cualquier fallo elimina el `.tmp` sin tocar backups previos.
- **Retencion local:** aplica sobre `negocio_YYYYMMDD_HHMMSSZ.db[.gz]`, protege siempre el snapshot recien creado y conserva al menos `min_keep_backups` (default `3`) copias mas recientes aunque superen `retencion_dias` (default `14`). `min_keep_backups` aplica unicamente al almacen local.
- **Subida y retencion remota (`rclone`):** si `rclone_remote` esta configurado (o `FASE3_BACKUP_RCLONE_REMOTE`), copia unicamente el archivo recien creado con `rclone copy <archivo_snapshot> <remote:carpeta>` (`shell=False`, timeout configurable) validando que exista una subcarpeta no vacia (rechaza raices `remote:` / `remote:/`). Solo si `rclone copy` termina con codigo `0` y `retencion_dias >= 1`, ejecuta `rclone delete <destino> --min-age <N>d --include "negocio_*.db" --include "negocio_*.db.gz" --max-depth 1`.
- **Plantillas de despliegue (`deploy/`):** `fase3-backup.service` y `fase3-backup.timer` se entregan solo como ejemplo (programados a las `09:15 UTC` / `04:15 America/Lima`, fuera de `03:20–03:45`).

### 12.3 Restauracion segura (manual)
1. Detener temporalmente el bot y el puente si estan activos.
2. Copiar el respaldo elegido a un archivo temporal (descomprimir con `gzip -dc` si es `.db.gz`).
3. Ejecutar `PRAGMA integrity_check;` sobre el temporal y verificar que devuelva `ok`.
4. Respaldar el `negocio.db` actual como `.bak` y reemplazarlo atomicamente con el archivo verificado (eliminando `-wal`/`-shm` antiguos si corresponden).
