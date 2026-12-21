# EnergyZero NL Price Provider (`energyzero_nl`)

- **Support Tier:** Core
- **Market:** Netherlands EPEX SPOT day-ahead (15-minute MTU, 96 quarters/day)
- **Authentication:** None (public API)
- **Fallback:** Automatically falls back to the legacy hourly endpoint (expanded 4×15m) if the primary 15-minute endpoint is unreachable.

```yaml
prices:
  type: "energyzero_nl"
  tariff:
    type: "nl_dynamic_2027"
    vat_rate: 0.21
    buy_markup_eur_kwh: 0.0200
    energy_tax_eur_kwh: 0.1065
    sell_bonus_eur_kwh: 0.0200
```
