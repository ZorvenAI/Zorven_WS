# Peltier atmospheric water generator in a clay pot: 15 L/day design

## Problem
Collect 15 L/day of water from humid air using Peltier (TEC) cooling, with the water stored in a clay pot.

## Sizing (source: `sizing_calc.py`; design point 30 °C / 60 % RH)
| Item | Value |
|---|---|
| Water rate | 15 L/day = 0.625 L/h |
| Dew point of intake air | 21.4 °C |
| Cold fin surface | 8 °C (TEC cold junction about 3 °C) |
| Water removed per kg of air | 5.5 g/kg (35 % coil bypass assumed) |
| Process airflow (cold core) | about 100 m³/h |
| Cooling load (sensible + latent) | about 870 W |
| TEC modules (TEC1-12706 class, 40×40 mm) | **48** at about 3 A each (COP about 0.63) |
| Minimum count if driven hard | 27 (needs more power: lower COP) |
| Electrical power | about 1.4 kW for the TECs + about 60 W for the fans |
| Heat rejected by the hot sinks | about 2.3 kW |
| Energy | about 35 kWh/day, so about **2.3 kWh per litre** |

Sensitivity at other climates (same script):

| Climate | Modules | kW | kWh/L |
|---|---|---|---|
| 30 °C / 70 % | 48 | 1.2 | 2.0 |
| 30 °C / 60 % (design) | 58 at best COP, 48 used | 1.4 | 2.3 |
| 35 °C / 40 % | 75 | 2.2 | 3.6 |
| 25 °C / 50 % | 109 | 2.1 | 3.5 |

With a 60 %-effective air-to-air recuperator (the cold exhaust pre-cools the intake), the design point drops to about 43 modules and **1.7 kWh/L**.

## Architecture (the model)
- **Cold core:** a 150×150×220 mm aluminium square tube with 15 vertical internal fins. The top 140 mm fan pushes humid air down through it. The fins are vertical so condensate drains by gravity.
- **48 TECs:** 12 per face (3×4) on the 4 faces of the core, with a closed-cell foam gasket around them as a thermal break.
- **4 hot-side sinks:** each is an 8 mm base with 29 fins of 70 mm. Each sink has two 120 mm fans that exhaust out through the housing windows. Each face must reject about 570 W with a temperature rise of 12 K or less, so it needs **0.02 K/W or better**. That is heat-pipe or vapor-chamber territory: these sinks are the hardest part of the build.
- **Cold exhaust reuse:** the cold, dry air leaving the core enters the housing plenum and is pulled through the hot sinks. This lowers the hot-side temperature, which raises the COP.
- **Collection:** a stainless funnel, then a mesh filter, then a drain tube into the pot. The pot (about 40 L) has a brass tap.
- **Power:** a 24 V supply drives the 12 V modules as pairs in series, 24 strings at about 3 A, about 72 A in total. The controller (shown on the housing) runs the TECs from a humidity/dew-point sensor and stops them if the cold side reaches 0 °C or below (frost).

## About the clay pot
- **Unglazed terracotta loses water.** It cools by sweating water through its walls and evaporating it. That is the opposite of collecting. Glaze the interior or line it with a food-grade liner.
- **It does not add measurable condensation.** A passively cooled pot surface stays above the dew point in the conditions where this machine is useful. If you keep it wet to cool it, it uses water instead of producing it.
- **What it does well:** it keeps the stored water cool and it is the product's look.

## Assumptions to test before sharing
1. The TEC parameters (S = 0.053 V/K, R = 1.98 Ω, K = 0.51 W/K) are datasheet-class values. Measure real modules: cheap TECs vary by ±20 %.
2. The coil bypass factor of 35 % and the 8 °C fin surface need checking on a 1-face prototype (12 TECs). It should give about 3.5–4 L/day at the design point.
3. 2.3 kWh/L is about 4–6× a small compressor dehumidifier (about 0.4–0.6 kWh/L). Decide whether Peltier is a deliberate choice (silent, no refrigerant, modular) or whether a compressor plus clay-pot storage serves the user better.
4. Drinking water needs filtration and UV after collection: the coil and the air carry dust and microbes.

## Files
- `awg_peltier_claypot.glb`: 3D model (28 named parts) for viewers and the web.
- `awg_peltier_claypot.step`: CAD (multi-solid).
- `awg_iso.png`, `awg_cutaway.png`: renders.
- `awg_peltier_claypot.sp`: Sculta-Pipe source. `generate_model.py` regenerates it.
- `sizing_calc.py`: psychrometric and TEC sizing.
