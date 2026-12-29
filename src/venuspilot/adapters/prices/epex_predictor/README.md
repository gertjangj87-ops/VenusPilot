# EpexPredictor Forecast-Tail Price Adapter (`epex_predictor`)

Optional integration with [`b3nn0/EpexPredictor`](https://github.com/b3nn0/EpexPredictor) (self-hosted LightGBM 2-stage EPEX Day-Ahead price predictor).

## How It Works

Instead of replacing your official Day-Ahead provider (e.g. `energyzero_nl`), VenusPilot uses a **hybrid "Official First, Forecast Tail"** chain when `prices.forecast.enabled: true`:

1. Official 15-minute Day-Ahead prices are fetched first from `prices.type` (`energyzero_nl`).
2. `EpexPredictor` (`GET /prices?region=NL&unit=EUR_PER_KWH&hours=168`) is queried only for quarters **strictly after** the last official EPEX quarter, converted through your configured `TariffConfig`, and tagged with `is_predicted=True`.
3. Official EPEX prices **always win** — as soon as tomorrow's official auction clears around `13:05 CET`, predicted quarters are seamlessly replaced by official prices.
4. In the LP planner, predicted quarters apply `prices.forecast.uncertainty_eur_kwh` (default `€ 0.015/kWh`, ~1× NL MAE) so the battery reacts to major weather swings (Dunkelflaute / storm nights) without chasing 1–2 ct ML noise.
5. If `epexpredictor` is offline or retraining, VenusPilot logs a warning and falls back cleanly to official slots only.

## Configuration (`config/config.yaml`)

```yaml
prices:
  type: energyzero_nl
  forecast:
    enabled: true
    type: epex_predictor
    url: "http://epexpredictor"   # Internal Docker Compose port 80
    region: "NL"
    hours: 168                    # Up to 7 days (672 quarters)
    uncertainty_eur_kwh: 0.015
    timeout_s: 10.0

planner:
  horizon_quarters: 672           # Use full 7-day forecast range
```

Enable the optional sidecar in `.env`:

```dotenv
COMPOSE_PROFILES=p1-bridge,astrameter,predictor
EPEXPREDICTOR_ENTSOE_API_KEY=your-entsoe-transparency-token
```
