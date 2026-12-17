# HS Cards — Bot de alertas de stock (Walmart + Mercado Libre + Amazon México)

Bot gratis que revisa cada 5 minutos si aparece Pokémon TCG sellado en
inglés a precio de tienda (o cerca) y te avisa por Telegram **solo
cuando aparece una oferta nueva** que cumple tu precio objetivo. El
mensaje trae producto, precio, tienda, margen estimado, hora y link
directo. Si la oferta sigue ahí, no te repite el aviso.

Fuentes:

- **Walmart México** — páginas de producto, pickup en Mexicali.
- **Mercado Libre México** — API oficial de búsqueda (requiere un paso
  extra gratuito, ver abajo).
- **Amazon México (amazon.com.mx)** — resultados de búsqueda.
  **No** vigila amazon.com de EE. UU.: ese stock muchas veces no envía
  a Mexicali y solo genera avisos inútiles. Todo lo que avisa este bot
  es de tiendas mexicanas. Aun así, confirma el envío en el checkout
  antes de pagar, porque algún listado de amazon.com.mx puede ser de
  importación con envío caro.

No necesitas la laptop prendida: corre en GitHub Actions (gratis). El
bot solo avisa; la compra la haces tú.

---

## ⚠️ Límites honestos (léelo antes de instalar)

Verificado el 17 de diciembre de 2026:

- **Amazon México sí se puede leer** y el bot detecta precios reales
  (ese día vio la Tin Sylveon ex a $489 en amazon.com.mx, y el Booster
  Bundle a $1,479 de reventa, que correctamente NO alerta). Pero si se
  le consulta mucho seguido, Amazon puede responder con captcha un
  rato. Cuando pasa, el bot lo registra, se salta Amazon en esa
  corrida y sigue con las demás fuentes. Nunca intenta evadir captchas.
- **Mercado Libre bloquea sin token.** Su API de búsqueda ahora exige
  credenciales (sin ellas devuelve 403) y su página web manda muro de
  captcha. La vía oficial es crear una app gratuita en Mercado Libre
  Developers (paso opcional abajo, 10 minutos). Sin eso, esa fuente
  simplemente no avisa; Walmart y Amazon siguen funcionando.
- **Walmart México** sigue devolviendo a veces su muro anti-bots
  "Verifica tu identidad". Si una petición logra pasar, el bot avisa
  normal; si no, registra el bloqueo y no inventa stock.
- **Retraso real:** GitHub Actions mínimo revisa cada 5 minutos y a
  veces retrasa las corridas programadas. Espera avisos típicamente
  **5 a 15 minutos** después de que aparece la oferta. Es más rápido y
  más útil que una app pública que avisa a todos con retraso (y de
  tiendas de EE. UU. que no envían acá), pero no es instantáneo.
  ¿Quieres 1–2 minutos? Corre el bot en tu laptop con `run_local.sh`
  (abajo), con la laptop prendida.

Regla de oro del bot: si no pudo leer una tienda, **nunca** dice "sin
stock" ni borra lo que ya sabía. Solo avisa con señal clara.

---

## Productos vigilados y precios objetivo

Todo se edita en **`products.json`** (un solo archivo). Precios que
disparan alerta:

| Producto | Walmart | Mercado Libre | Amazon MX | Venta |
|---|---|---|---|---|
| Booster Bundle 30th Celebration | ≤ $473 | ≤ $500 | ≤ $500 | $850 |
| Binder Collection 30th Celebration | ≤ $553 | ≤ $600 | ≤ $600 | $950 |
| Mini Tin 30th Celebration | ≤ $204 | ≤ $250 | ≤ $250 | $420 |
| Tin Sylveon ex / Greninja ex 30th | — | ≤ $550 | ≤ $550 | $800 |
| Figure Collection Mew 30th | — | ≤ $700 | ≤ $700 | $1,100 |
| Elite Trainer Box 30th Celebration | — | ≤ $1,250 | ≤ $1,250 | $1,950 |
| First Partner S2 | < $306 | ≤ $300 | ≤ $300 | $550 |
| First Partner S3 | < $329 | ≤ $320 | ≤ $320 | $550 |
| Pitch Black Elite Trainer Box | ≤ $1,079 | ≤ $1,100 | ≤ $1,100 | $1,300 |
| Pitch Black 3-Pack Blister | ≤ $297 | ≤ $320 | ≤ $320 | $450 |
| Flowing Fists Booster Bundle (6 feb 2027) | — | ≤ $500 | ≤ $500 | $850 |
| Flowing Fists Elite Trainer Box (6 feb 2027) | — | ≤ $1,100 | ≤ $1,100 | $1,400 |

El bot filtra publicaciones en español, preventas, apartados, lotes,
displays, cajas vacías y producto abierto/usado. Revisa siempre el
link antes de pagar: el filtro es bueno, no perfecto.

---

## Instalación (20–30 minutos)

### 1. Crea el bot de Telegram (5 min)

1. En Telegram busca **@BotFather** y ábrelo.
2. Manda `/newbot`, ponle nombre (ej. `HS Cards Stock`) y usuario
   (ej. `hscards_stock_bot`).
3. BotFather te da un **token** largo. Es la contraseña del bot:
   **no lo pegues en ningún chat (ni con una IA) ni en el código.**
   Solo va en GitHub Secrets (paso 4).

### 2. Consigue tu chat ID (2 min)

1. En Telegram busca **@userinfobot**, ábrelo y te da tu **id**
   numérico. Ese es tu `TELEGRAM_CHAT_ID`.
2. Mándale un mensaje a tu bot nuevo (ej. `hola`). Si no, Telegram no
   le deja escribirte.

### 3. Crea el repo en GitHub y sube los archivos (10 min)

1. Cuenta gratis en <https://github.com> si no tienes.
2. Repo nuevo, nombre sugerido: `hs-cards-stock-bot`.
3. **Hazlo PÚBLICO**: en repos públicos GitHub Actions es gratis sin
   límite de minutos. En privado, cada 5 minutos se pasa del plan
   gratis (2,000 min/mes); si lo quieres privado, cambia el cron en
   `.github/workflows/check.yml` a `*/30 * * * *`. El repo no contiene
   secretos, solo estado de stock: público es seguro.
4. Sube TODOS los archivos de esta carpeta, incluida la carpeta
   `.github/workflows/` (`Add file` → `Upload files` y arrastra todo;
   si la carpeta oculta no sube, crea los archivos a mano con
   `Add file` → `Create new file` escribiendo la ruta completa).

### 4. Agrega los secrets (3 min)

En el repo: `Settings` → `Secrets and variables` → `Actions` →
`New repository secret`. Crea:

- **`TELEGRAM_BOT_TOKEN`** — el token de BotFather.
- **`TELEGRAM_CHAT_ID`** — tu id numérico.

### 5. Activa y prueba (5 min)

1. Pestaña `Actions` → si pide, `I understand my workflows, go ahead
   and enable them`.
2. Workflow `Revisar stock HS Cards` → `Run workflow` → `Run workflow`.
3. En 1–2 minutos revisa la corrida: verde = bien. En los logs verás
   qué respondió cada tienda (`blocked` en Walmart o Mercado Libre es
   normal según los límites de arriba; Amazon debería decir `ok`).
4. De ahí corre solo cada 5 minutos. Si hay una oferta que cumple tu
   precio, te llega el Telegram.

---

## Opcional pero recomendado: activar Mercado Libre (10 min)

Sin esto, la fuente de Mercado Libre no avisa (su API exige token).

1. Entra a <https://developers.mercadolibre.com.mx> con tu cuenta de
   Mercado Libre y crea una aplicación nueva (nombre: `HS Cards Stock`;
   los demás campos pueden ser básicos).
2. La app te da un **Client ID** y un **Client Secret**.
3. Agrégalos como secrets en GitHub igual que en el paso 4:
   **`ML_CLIENT_ID`** y **`ML_CLIENT_SECRET`**. No los pegues en chats
   ni en el código.
4. Corre el workflow a mano una vez: en los logs debe decir
   `mercadolibre: token de aplicación obtenido`.

---

## Opción rápida: correrlo en tu laptop (cada 90 segundos)

Para bajar el retraso a 1–2 minutos mientras la laptop esté prendida:

1. Crea un archivo `.env` en esta carpeta (no se sube a GitHub):

   ```
   TELEGRAM_BOT_TOKEN=tu_token
   TELEGRAM_CHAT_ID=tu_id
   ML_CLIENT_ID=...        (opcional)
   ML_CLIENT_SECRET=...    (opcional)
   ```

2. Corre `./run_local.sh` (Ctrl+C para parar). No bajes de 60 segundos
   entre revisiones: no ayuda y aumenta bloqueos.

Puedes usar laptop y GitHub a la vez, pero te podrían llegar avisos
duplicados (cada uno lleva su propio estado). Elige uno como principal.

---

## Probar sin activar nada

```bash
python3 check_stock.py --self-test   # lógica con datos simulados
python3 check_stock.py --dry-run     # corrida real, sin mandar Telegram
python3 check_stock.py --dry-run --source amazon
```

## Archivos

- `check_stock.py` — el bot completo (3 fuentes, filtros, dedupe,
  Telegram).
- `products.json` — **el único archivo que editas**: productos,
  búsquedas, URLs y precios objetivo por tienda.
- `state.json` — último estado conocido por producto y tienda. Lo
  actualiza el workflow; no lo edites a mano.
- `.github/workflows/check.yml` — revisión cada 5 minutos.
- `.github/workflows/keepalive.yml` — evita que GitHub pause los
  workflows por 60 días sin actividad.
- `run_local.sh` — modo laptop cada 90 segundos.
- `.gitignore` — evita subir `.env` y temporales.

## Preguntas frecuentes

**¿Me va a spamear?** No: un aviso por oferta nueva. Vuelve a avisar
solo si aparece otra publicación distinta o el precio baja 5% o más.

**¿El bot compra solo?** No. Solo lee páginas públicas y te avisa. La
compra la haces tú, revisando envío y vendedor en el link.

**¿Cuánto cuesta?** $0 con repo público.

**¿Cómo agrego un producto?** Copia un bloque en `products.json`,
cambia `key`, nombre, palabras de búsqueda y precios objetivo.
