# Bot de vuelos baratos a Brasil ✈️

Busca en Google Flights vuelos Buenos Aires → Nordeste de Brasil y te avisa por Telegram cuando hay algo bajo el umbral. Corre gratis en GitHub Actions, 4 veces por día.

## Archivos

| Archivo | Qué hace |
|---|---|
| `buscador.py` | La lógica: busca tramos de ida y de vuelta, arma combinaciones, filtra por umbral y avisa |
| `config.json` | Destinos, fechas, umbrales. Todo lo que querés tocar está acá |
| `requirements.txt` | Dependencias (`faster-flights`) |
| `state.json` | Lo que ya te avisó, para no repetir (lo actualiza el bot solo) |
| `.github/workflows/vuelos.yml` | El cron de GitHub Actions |

## 1. Crear el bot de Telegram (5 min)

1. Instalá Telegram en el celu y creá tu cuenta.
2. Buscá **@BotFather**, mandale `/newbot`, elegí un nombre (ej. `Vuelos Brasil Piero`) y un usuario que termine en `bot` (ej. `vuelos_piero_bot`).
3. BotFather te da un **token** tipo `123456789:AAH...`. Guardalo: es tu `TELEGRAM_BOT_TOKEN`.
4. Abrí el chat con tu bot nuevo y mandale cualquier mensaje (ej. `hola`). Esto es obligatorio: un bot no puede escribirte si vos no le escribiste primero.
5. En el navegador abrí `https://api.telegram.org/bot<TU_TOKEN>/getUpdates` (reemplazá `<TU_TOKEN>`).
6. Buscá `"chat":{"id":123456789` → ese número es tu `TELEGRAM_CHAT_ID`.

## 2. Probarlo en tu compu (Windows, PowerShell)

```powershell
cd ruta\a\bot-vuelos-brasil
python -m venv .venv
.venv\Scripts\Activate.ps1
pip install -r requirements.txt

# Prueba rápida sin Telegram: busca e imprime en pantalla
python buscador.py --dry-run

# Prueba de Telegram
$env:TELEGRAM_BOT_TOKEN="123456789:AAH..."
$env:TELEGRAM_CHAT_ID="123456789"
python buscador.py --test-telegram
```

Tip: para una prueba rápida, en `config.json` dejá un solo destino (ej. `"MCZ": "Maceió"`) y un solo origen (`["EZE"]`). La búsqueda completa hace ~500 consultas y tarda 15–20 min.

Si `--dry-run` imprime `MCZ: 0 idas, 0 vueltas` o muchos `BLOQUEADO`, avisame: puede que Google haya cambiado algo y haya que actualizar la librería.

## 3. Subirlo a GitHub para que corra solo

1. Creá un repo nuevo en GitHub (ej. `bot-vuelos-brasil`). Recomiendo **público**: en repos públicos GitHub Actions es gratis sin límite de minutos; en privados tenés 2.000 min/mes y este bot usa ~1.500–2.000. Los tokens NO quedan públicos (van como Secrets).
2. Subí los archivos:
   ```powershell
   git init
   git add .
   git commit -m "Bot de vuelos"
   git branch -M main
   git remote add origin https://github.com/<tu-usuario>/bot-vuelos-brasil.git
   git push -u origin main
   ```
3. En el repo: **Settings → Secrets and variables → Actions → New repository secret**. Creá dos:
   - `TELEGRAM_BOT_TOKEN`
   - `TELEGRAM_CHAT_ID`
4. Pestaña **Actions** → elegí "Buscar vuelos baratos a Brasil" → **Run workflow** para probarlo a mano.
5. Desde ahí corre solo 4 veces por día (00:17, 06:17, 12:17 y 18:17 hora argentina).

Si el repo es privado, cambiá el cron en `vuelos.yml` a 2 veces por día para no pasarte de los minutos gratis: `cron: "17 9,21 * * *"`.

## Qué te va a llegar

- **✈️ Ofertas a Brasil**: cuando una combinación ida + vuelta queda bajo el umbral. Te manda la más barata de cada destino, y aparte la mejor que sale viernes o sábado a la noche (marcada con ⭐). No repite la misma oferta salvo que baje US$15 o más, o que pasen 7 días.
- **📊 Resumen del día**: una vez por día, si no hubo nada bajo el umbral, te dice lo más barato que vio. Sirve para saber que el bot está vivo y ver cómo se mueven los precios. Lo apagás con `"resumen_diario": false`.
- **⚠️ Bloqueo**: si Google bloquea la mayoría de las búsquedas.

## Ajustes en `config.json`

- `umbral_usd_por_persona_directo` / `..._con_escala`: precio ida y vuelta por persona en USD.
- `ida_desde`, `ida_hasta`, `vuelta_hasta`, `estadia_min_dias`, `estadia_max_dias`: fechas.
- `destinos`: agregá `"JPA": "João Pessoa"`, `"FOR": "Fortaleza"`, etc. Cada destino suma ~120 búsquedas por corrida.
- `origenes`: `["EZE", "AEP"]`.

## Limitaciones (para que sepas qué esperar)

- Usa `faster-flights`, un scraper **no oficial** de Google Flights. Si Google cambia su web, puede dejar de andar hasta que la librería se actualice (`pip install -U faster-flights`).
- El precio es la **suma de dos tramos de solo ida**, en USD y visto desde los servidores de GitHub (EE. UU.). Con low cost (JetSMART, GOL) es fiel; con LATAM/Aerolíneas el ida y vuelta real puede variar. Por eso cada aviso trae el link para verificar.
- El precio no incluye equipaje: JetSMART suele incluir solo objeto personal.
- GitHub puede pausar los workflows programados de un repo sin actividad por 60 días; si pasa, se reactiva con un clic en la pestaña Actions.
