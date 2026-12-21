# Open-Meteo Solar Provider (`open_meteo`)

- **Support Tier:** Core
- **Source:** `https://api.open-meteo.com/v1/forecast` (`minutely_15=global_tilted_irradiance`, UTC, no API key)
- **Azimuth convention:** `0` = South, `-90` = East, `+90` = West, `±180` = North.

```yaml
solar:
  type: "open_meteo"
  planes:
    - name: "main_roof"
      kwp: 4.0
      tilt: 35.0
      azimuth: 0.0
```
