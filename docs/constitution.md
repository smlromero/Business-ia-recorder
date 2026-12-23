# Constitución — Negocio-IA

Principios innegociables (contrato con `DRIVE-grabador`: `docs/CONTRATO_ARCHIVOS.md`).

1. **Simplicidad y cuota Free:** Python ligero y dependencias mínimas; prohibido sumar otro lenguaje o framework sin cuello de botella medido. Priorizar siempre cuota Free y cero tokens innecesarios (fallback pago solo explícito y acotado).
2. **Spec y código sincronizados:** Capacidades nuevas (Fase 3) nacen con spec previa (*Spec-First*); cambios sobre lógica existente actualizan su spec y `docs/CONTRATO_ARCHIVOS.md` en el mismo commit (*Spec-Anchored*).
3. **Lógica separada de interfaz e IA:** Cálculos de caja, Kardex, Matriz de Eisenhower, validaciones y conciliación viven en Python determinístico; la IA solo extrae datos o interpreta consultas, y el chat usa siempre `MessagingAdapter` (Telegram v1 → WhatsApp v2).
4. **Política de tests:** Todo cambio funcional exige pruebas unitarias offline en verde (`python -m unittest discover -s tests -v`) con SQLite temporal y adaptadores simulados, sin red ni APIs reales.
5. **Persistencia única e idempotente:** Desde Fase 3, SQLite (WAL + Kardex *append-only*) es la única fuente de verdad con respaldo diario; `Control_Negocio_IA` es espejo unidireccional. Cada evento usa `evento_uid` idempotente e `INGRESO_MERCADERIA` de cámara nunca suma stock.
6. **Idioma del código y los mensajes:** Identificadores técnicos (módulos, clases, funciones y métodos) en inglés; dominio de negocio (tablas/campos SQL y JSON, docstrings, logs y mensajes al usuario) en español claro.
