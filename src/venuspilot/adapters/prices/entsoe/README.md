# ENTSO-E Transparency Platform Price Adapter (`entsoe`)

Official European Day-Ahead wholesale electricity prices (`documentType=A44`) directly from the [ENTSO-E Transparency Platform](https://transparency.entsoe.eu/), supporting 15-minute (`PT15M`) and hourly (`PT60M`) resolutions across European bidding zones (`NL`, `DE_LU`, `BE`, `FR`, `AT`, `DK_1`, `DK_2`, `SE_1`–`SE_4`, `ES`, `PT`, `NO_1`–`NO_5`, `PL`, `CZ`, or any 16-character EIC code).

## Configuration

Set your free ENTSO-E token in `.env` (never commit tokens to `config.yaml`):

```dotenv
ENTSOE_API_KEY=your-entsoe-transparency-token
```

In `config/config.yaml`, use `entsoe` as primary with optional `energyzero_nl` fallback (recommended in the Netherlands for sub-100ms resilience when ENTSO-E occasionally returns HTTP 599):

```yaml
prices:
  type: "entsoe"
  fallback_type: "energyzero_nl"
  options:
    bidding_zone: "NL"
    timeout_s: 45.0
```
