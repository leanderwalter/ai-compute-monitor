# AI Compute Monitor

Daily dashboard of the AI compute market, installable as a phone app (PWA):

- **Tokens & spend on OpenRouter** – weekly tokens, open-weight share, implied spend per model (tokens × list price).
- **Nebius Token Factory** – daily tokens per model on OpenRouter and annualized spend at Nebius' own prices.
- **GPU rental prices** – $/GPU-hour for H100, H200, B200, B300, GB200, GB300 across hyperscalers, neoclouds, marketplaces and the Silicon Data index.
- **DRAM / HBM** – TrendForce spot and contract prices, Taiwan memory makers' monthly revenue, Micron quarterly revenue and margin.

## How it works

`run.sh` runs once a day (cron, 07:15 Europe/Berlin): the collectors in `collect/` fetch public sources into `data/*.csv`, `build.py` renders `docs/index.html`, and the result is pushed here. GitHub Pages serves `docs/`.

```
python3 -m collect.openrouter   # OpenRouter + Nebius
python3 -m collect.gpu          # GPU rental prices
python3 -m collect.dram         # DRAM spot/contract, memory-maker revenue
python3 build.py                # -> docs/index.html
```

Stdlib Python only. Sources and caveats are listed at the bottom of the dashboard. Spend figures are estimates at list price, not reported revenue.

## Add to home screen

Open the Pages URL on the phone → iPhone: Share → *Add to Home Screen*; Android/Chrome: menu → *Install app*.
