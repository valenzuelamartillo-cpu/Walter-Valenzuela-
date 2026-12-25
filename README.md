# Escáner Cripto v2 — Práctica de Mercados

Escáner en tiempo real y bitácora de práctica basados en las reglas del **Prompt Limpio v2**, hecho **solo con la biblioteca estándar de Python 3** (sin instalar paquetes, sin claves API, sin dinero real).

## Qué incluye
- **Ranking vivo** de los contratos perpetuos `USDT-SWAP` de **OKX v5** (sin techo, con búsqueda y filtro de liquidez/spread).
- **Análisis multi-temporal en vivo** para cualquier par: `4H` (`MA 20`, `MA 40`, `ATR(14)`, pisos/techos), `1H` (`VWAP` del día, Perfil de Volumen `VAL/POC/VAH`, volumen relativo), `15m` (vela de giro), `1D` (niveles diarios/semanales y alerta de vela colgante).
- **Flujo agresor real (OKX Rubik `taker-volume`)**: Delta 1H, ratio compra/venta 6H, CVD 24H y detección de divergencias, además de `funding rate`, `open interest` y ratio `L/S`.
- **Honestidad de datos**: los flujos on-chain de ballenas (`▲/▼`), flujos de ETF y calendario macro rojo aparecen marcados explícitamente como **`SIN DATO VERIFICADO`** (con interruptor manual para bloquear entradas en ventana roja).
- **Calculadora y semáforo v2**:
  - 🟢 **Verde completo:** `10X`, riesgo máx. `$10` (1%), margen máx. `$200`.
  - 🟡 **Amarilla fuerte:** `5X`, riesgo máx. `$5` (0.5%), margen máx. `$200`.
  - 🟡 **Amarilla débil:** `5X`, riesgo máx. `$2.50` (0.25%), margen máx. `$200`.
  - 🔴 **ESPERA / ROJO:** bloquea entradas si falta alguna puerta obligatoria.
  - Tamaño neto de costos (comisión taker + deslizamiento + spread real), liquidación aproximada (`≥ 1.5×` más lejos que el stop), R:B neto a TP1 y ponderado (`1/3 + 1/3 + 1/3`).
- **Bitácora de práctica en R** (`practica.json`):
  - Saldo inicial `$1,000` imaginarios.
  - Cortacircuitos automáticos: `$20/día`, `$50/semana`, `5` posiciones máx., `2` por grupo de correlación, `3` amarillas máx., y riesgo abierto combinado `≤ $20`.
  - Salidas escalonadas (`TP1`: cierra 1/3 y mueve stop a *break-even* neto; `TP2`: cierra 1/3 y mueve stop a TP1; `TP3` / `STOP` / `TIME-STOP 24H`).
  - **Expectativa en R** separada por Verde, Amarilla fuerte y Amarilla débil (con aviso de revisión a las **20 prácticas**).

## Ejecutar en local
```bash
python3 app.py
```
Abre `http://localhost:8080` en tu navegador.

## Despliegue en Render
Incluye `render.yaml` listo para Blueprint / Web Service (`startCommand: python app.py`).
*(Nota: `practica.json` se guarda en el disco del contenedor; en el plan gratuito de Render puede reiniciarse cuando el servicio se duerme o redespliega.)*

> Solo para práctica y análisis educativo con `$1,000` imaginarios. No es asesoría financiera.
