# Bot de vuelos baratos a Brasil ✈️

Busca vuelos Buenos Aires → Nordeste de Brasil que entren en tus vacaciones y te avisa por Telegram y/o WhatsApp. Corre gratis en GitHub Actions cada 3 horas.

## Qué busca

- **Origen:** EZE y AEP.
- **Destinos:** Maceió, Recife, Natal, Salvador y Porto Seguro (se cambian en `config.json`).
- **Regla de vacaciones:** 14 días corridos de lunes a domingo. El viaje tiene que entrar entre el **viernes anterior desde las 21:00** y el **domingo antes de volver a trabajar**. Se prueban varios lunes de inicio posibles (`lunes_de_inicio_posibles`).
- **Mínimo 8 días de viaje.** Cada aviso dice "X de 16 días" para que veas cuántos días de vacaciones aprovechás.
- **Directo o con 1 escala**, máximo 14 h por tramo.

## Fuentes

| Fuente | Qué aporta | Costo | Qué necesita |
|---|---|---|---|
| Google Flights (faster-flights) | Precios en vivo, la fuente principal | Gratis | Nada |
| Aviasales (Travelpayouts Data API) | Precios en caché de otros usuarios (últimas 48 h) + links de afiliado | Gratis | Secret `TRAVELPAYOUTS_TOKEN` (y opcional `TRAVELPAYOUTS_MARKER`) |
| RSS de promociones-aereas.com.ar | Promos de bancos, ventas flash, paquetes | Gratis | Nada |
| Ignav | Verifica las ofertas como ida y vuelta real antes de avisarte | 1.000 consultas gratis (el bot usa muy pocas) | Secret `IGNAV_API_KEY` |

Las fuentes que no configures se saltean solas. Se pueden apagar en `config.json` → `fuentes`.

## Avisos

- **✈️ Ofertas:** combinaciones bajo el umbral (US$400 directo / US$380 con escala, por persona). La más barata de cada destino, separando las ⭐ (salida viernes o sábado a la noche). No repite salvo que baje US$15 o pasen 7 días.
- **📉 Bajó el mínimo:** si el mejor precio de un destino baja 5% o más respecto del mínimo que vio, aunque no llegue al umbral.
- **🏷️ Promos:** publicaciones nuevas del RSS que mencionan Brasil o tus destinos.
- **📊 Resumen diario:** después de las 8 de la mañana, el mejor precio por destino con tendencia contra ayer (▲▼) y el estado de cada fuente.
- **⚠️ Errores:** si Google bloquea la mayoría de las búsquedas.

## Configurar las fuentes opcionales

### Aviasales / Travelpayouts (gratis)
1. Registrate en travelpayouts.com.
2. Conectate al programa **Aviasales**.
3. En tu perfil, copiá el **API token** y tu **marker** (ID de afiliado).
4. En GitHub → Settings → Secrets and variables → Actions, creá `TRAVELPAYOUTS_TOKEN` y `TRAVELPAYOUTS_MARKER`.

### Ignav (gratis hasta 1.000 consultas)
1. Creá una cuenta en ignav.com (no pide tarjeta).
2. Copiá tu API key y creá el secret `IGNAV_API_KEY`.
3. El bot solo lo usa para verificar hasta 3 ofertas por corrida, y únicamente cuando hay algo bajo el umbral.

### WhatsApp (CallMeBot, gratis para uso personal)
1. Agendá el número de CallMeBot (está en callmebot.com) y mandale: `I allow callmebot to send me messages`.
2. Te responde con tu APIKEY.
3. Creá los secrets `WHATSAPP_PHONE` (ej. `+5491123456789`) y `CALLMEBOT_APIKEY`.

## Probar en tu compu

```bash
python -m venv .venv
source .venv/Scripts/activate     # Git Bash en Windows (en Linux/WSL: source .venv/bin/activate)
pip install -r requirements.txt
python buscador.py --dry-run      # busca e imprime; no manda nada ni guarda estado
python buscador.py --test         # manda un mensaje de prueba por los canales configurados
```

Para `--test` y las fuentes opcionales, exportá antes las variables (`export TELEGRAM_BOT_TOKEN=...`, etc.).

## Limitaciones

- `faster-flights` es un scraper **no oficial** de Google Flights: sirve para uso personal, pero puede dejar de andar si Google cambia algo.
- El precio de Google es la **suma de dos tramos de solo ida** en USD. Con low cost es fiel; con LATAM o Aerolíneas el ida y vuelta real puede variar (para eso está la verificación de Ignav).
- Aviasales muestra precios **en caché**: pueden haber cambiado. Siempre abrí el link antes de comprar.
- Ningún precio incluye equipaje.
- Antes de editar archivos en tu compu, hacé siempre `git pull` (el bot guarda `state.json` en el repo).
