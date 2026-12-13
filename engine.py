"""
Smart Irrigation Decision Engine for smallholder farms
NodeMCU ESP8266 (soil moisture + DHT11)  --WiFi-->  this server  -->  decision JSON  -->  pump

Rules-based by default (deterministic, works offline-ish). Add --llm to let Claude write the
decision; the rules still act as a safety check, so the AI can never over-water.

Run the server:   python engine.py --serve --crop tomato --stage fruiting --baseline 500
Try it, no board: python engine.py --demo
"""
import argparse, json, os, re
import requests

# ---------------- Crop targets: (min %, max %) soil moisture per growth stage ----------------
CROPS = {
    "tomato":  {"seedling": (30, 40), "vegetative": (30, 40), "flowering": (35, 45), "fruiting": (35, 45)},
    "maize":   {"seedling": (25, 35), "vegetative": (30, 40), "flowering": (35, 45), "fruiting": (25, 35)},
    "wheat":   {"seedling": (25, 35), "vegetative": (28, 38), "flowering": (30, 40), "fruiting": (22, 32)},
    "potato":  {"seedling": (30, 40), "vegetative": (32, 42), "flowering": (35, 45), "fruiting": (30, 40)},
    "cabbage": {"seedling": (30, 40), "vegetative": (32, 42), "flowering": (30, 40), "fruiting": (30, 40)},
    "beans":   {"seedling": (28, 38), "vegetative": (30, 40), "flowering": (33, 43), "fruiting": (28, 38)},
}

# ---------------- Sensor calibration (NodeMCU A0 = 10-bit, 0-1023) ----------------
RAW_DRY = 780    # capacitive sensor in dry air  -> measure yours
RAW_WET = 380    # sensor in a glass of water    -> measure yours

LAT, LON = 27.7172, 85.3240   # change to your field's location

# Spec says "rain probability under 50% OR rainfall under 2 mm". Set True to require BOTH.
STRICT_RAIN_RULE = False


def raw_to_pct(raw: float) -> float:
    pct = (RAW_DRY - raw) / (RAW_DRY - RAW_WET) * 100
    return round(max(0.0, min(100.0, pct)), 1)


def clamp(x, lo, hi):
    return max(lo, min(hi, x))


# ---------------- Live 6-hour forecast (Open-Meteo, free, no key) ----------------
def get_forecast_6h() -> dict:
    try:
        r = requests.get(
            "https://api.open-meteo.com/v1/forecast",
            params={"latitude": LAT, "longitude": LON, "timezone": "auto", "forecast_hours": 6,
                    "hourly": "precipitation_probability,precipitation,temperature_2m"},
            timeout=10,
        )
        h = r.json()["hourly"]
        return {
            "rain_prob_6h": max(x or 0 for x in h["precipitation_probability"]),
            "rain_mm_6h": round(sum(x or 0 for x in h["precipitation"]), 1),
            "max_temp_6h": max(h["temperature_2m"]),
            "forecast_ok": True,
        }
    except Exception as e:
        print(f"[forecast] unavailable: {e}")
        return {"rain_prob_6h": 0, "rain_mm_6h": 0.0, "max_temp_6h": 30.0, "forecast_ok": False}


# ---------------- The rules ----------------
def rule_decision(i: dict) -> dict:
    cur, lo, hi = i["soil_moisture_pct"], i["min_moisture"], i["max_moisture"]
    mid = (lo + hi) / 2
    base = i["baseline_water_ml"]
    hot = i["max_temp_6h"] >= 35 or i["temp_c"] >= 33 or (i["temp_c"] >= 30 and i["humidity_pct"] < 40)

    if STRICT_RAIN_RULE:
        rain_light = i["rain_prob_6h"] < 50 and i["rain_mm_6h"] < 2
    else:
        rain_light = i["rain_prob_6h"] < 50 or i["rain_mm_6h"] < 2

    wx = (f"rain chance {i['rain_prob_6h']}% / {i['rain_mm_6h']} mm in next 6h, "
          f"max {i['max_temp_6h']}°C")
    if not i.get("forecast_ok", True):
        wx = "forecast unavailable (assuming dry), " + wx

    # Rule 1: dry soil + little rain coming -> IRRIGATE proportional to deficit
    if cur < lo and rain_light:
        frac = clamp((mid - cur) / mid, 0.2, 1.0)
        ml = base * frac * (1.15 if hot else 1.0)
        if not i.get("forecast_ok", True):
            ml *= 0.5                      # be careful when we can't see the forecast
        ml = int(clamp(ml, 0, base))
        severe = cur < lo * 0.7
        urgency = "high" if severe or (hot and lo - cur > 5) else ("medium" if lo - cur >= 3 else "low")
        return {
            "decision": "IRRIGATE", "urgency": urgency,
            "recommended_action": f"Run the pump to apply about {ml} ml now.",
            "reasoning": (f"Soil moisture {cur}% is below the {lo}% minimum for {i['crop_type']} "
                          f"({i['growth_stage']}) and {wx}, so rain is unlikely to help."
                          + (f" Hot, dry air ({i['temp_c']}°C, {i['humidity_pct']}% RH) raises the dose." if hot else "")),
            "recommended_water_ml": ml,
            "estimated_water_saved_liters": round((base - ml) / 1000, 2),
            "next_check_minutes": 30,      # let the water soak in before re-checking
        }

    # Rule 2: dry soil but meaningful rain coming -> HOLD and save water
    if cur < lo:
        severe = cur < lo * 0.7
        return {
            "decision": "HOLD", "urgency": "medium" if severe else "low",
            "recommended_action": "Do not irrigate; wait for the forecast rain and re-check soon.",
            "reasoning": f"Soil moisture {cur}% is below the {lo}% minimum, but {wx} should refill it.",
            "recommended_water_ml": 0,
            "estimated_water_saved_liters": round(base / 1000, 2),
            "next_check_minutes": 60 if severe else 120,
        }

    # Rule 3: soil too wet -> HOLD
    if cur > hi:
        return {
            "decision": "HOLD", "urgency": "low",
            "recommended_action": "Do not irrigate; soil is above the target range.",
            "reasoning": f"Soil moisture {cur}% is above the {hi}% maximum, so more water risks waterlogging. {wx}.",
            "recommended_water_ml": 0,
            "estimated_water_saved_liters": round(base / 1000, 2),
            "next_check_minutes": 180,
        }

    # Rule 4: inside the target range -> MONITOR
    near_low = cur - lo < 3
    return {
        "decision": "MONITOR", "urgency": "medium" if (hot and near_low) else "low",
        "recommended_action": "No watering needed; keep monitoring the sensor.",
        "reasoning": f"Soil moisture {cur}% is within the {lo}-{hi}% target. {wx}.",
        "recommended_water_ml": 0,
        "estimated_water_saved_liters": 0,
        "next_check_minutes": 30 if hot else 60,
    }


# ---------------- Optional AI layer (Claude) ----------------
SYSTEM_PROMPT = """You are an agronomic smart-irrigation AI decision engine for smallholder farms adapting to climate change.
Combine live field sensor readings (NodeMCU ESP8266 soil moisture + DHT11) with a 6-hour forecast to decide whether to water or hold.

Rules:
1. Soil moisture below target minimum AND (rain probability in next 6h < 50% OR expected rainfall < 2 mm) -> "IRRIGATE";
   recommended_water_ml proportional to the moisture deficit, never above the max dose per cycle. Increase the dose slightly in hot, dry air.
2. Soil moisture below target minimum BUT significant rain expected -> "HOLD"; recommended_water_ml = 0; report the saved water.
3. Soil moisture above target maximum -> "HOLD".
4. Soil moisture within the target range -> "MONITOR".
Urgency: high if moisture is far below minimum or heat stress is likely, medium if moderately low, else low.

Reply with ONLY JSON, no markdown, with exactly these keys:
{"decision": "IRRIGATE"|"HOLD"|"MONITOR", "urgency": "low"|"medium"|"high",
 "recommended_action": "1-sentence instruction for the farmer or pump controller",
 "reasoning": "1-2 sentences combining soil moisture, temp/humidity and the forecast",
 "recommended_water_ml": number, "estimated_water_saved_liters": number, "next_check_minutes": number}"""

REQUIRED = {"decision", "urgency", "recommended_action", "reasoning",
            "recommended_water_ml", "estimated_water_saved_liters", "next_check_minutes"}


def llm_decision(i: dict) -> dict:
    import anthropic
    client = anthropic.Anthropic()   # reads ANTHROPIC_API_KEY
    live = (f"Crop & growth stage: {i['crop_type']} ({i['growth_stage']})\n"
            f"Target soil moisture range: {i['min_moisture']}% - {i['max_moisture']}%\n"
            f"Current soil moisture: {i['soil_moisture_pct']}%\n"
            f"Temperature: {i['temp_c']}°C\nHumidity: {i['humidity_pct']}%\n"
            f"Next 6h rain probability: {i['rain_prob_6h']}%\n"
            f"Next 6h expected rainfall: {i['rain_mm_6h']} mm\n"
            f"Next 6h max temperature: {i['max_temp_6h']}°C\n"
            f"Max watering dose per cycle: {i['baseline_water_ml']} ml")
    msg = client.messages.create(model="claude-sonnet-4-6", max_tokens=500,
                                 system=SYSTEM_PROMPT, messages=[{"role": "user", "content": live}])
    return json.loads(re.sub(r"```json|```", "", msg.content[0].text).strip())


def decide(i: dict, use_llm: bool = False) -> dict:
    rules = rule_decision(i)
    if not use_llm:
        return rules
    try:
        out = llm_decision(i)
        ok = REQUIRED <= out.keys() and out["decision"] == rules["decision"]   # rules are the safety net
        if not ok:
            print("[llm] output failed validation, using rules")
            return rules
        out["recommended_water_ml"] = int(clamp(out["recommended_water_ml"], 0, i["baseline_water_ml"]))
        return out
    except Exception as e:
        print(f"[llm] failed ({e}), using rules")
        return rules


# ---------------- Build inputs from a board reading ----------------
def build_inputs(args, soil_pct, temp_c, hum):
    lo, hi = args.min or CROPS[args.crop][args.stage][0], args.max or CROPS[args.crop][args.stage][1]
    return {"crop_type": args.crop, "growth_stage": args.stage, "min_moisture": lo, "max_moisture": hi,
            "soil_moisture_pct": soil_pct, "temp_c": temp_c, "humidity_pct": hum,
            "baseline_water_ml": args.baseline, **get_forecast_6h()}


def serve(args):
    from flask import Flask, request, jsonify
    app = Flask(__name__)

    @app.post("/reading")
    def reading():
        d = request.get_json(force=True)
        soil = raw_to_pct(d["soil_raw"])
        temp = d.get("temp_c") if d.get("temp_c") is not None else 25.0   # DHT11 can fail; use a neutral default
        hum = d.get("humidity") if d.get("humidity") is not None else 60.0
        inputs = build_inputs(args, soil, temp, hum)
        out = decide(inputs, args.llm)
        print(json.dumps({"in": inputs, "out": out}, indent=2, ensure_ascii=False))
        return jsonify(out)

    app.run(host="0.0.0.0", port=args.port)


def demo(args):
    samples = [
        ("dry, no rain",      dict(soil_moisture_pct=22, temp_c=34, humidity_pct=35, rain_prob_6h=10, rain_mm_6h=0.0, max_temp_6h=37)),
        ("dry, rain coming",  dict(soil_moisture_pct=24, temp_c=26, humidity_pct=70, rain_prob_6h=85, rain_mm_6h=6.0, max_temp_6h=28)),
        ("in range",          dict(soil_moisture_pct=40, temp_c=24, humidity_pct=60, rain_prob_6h=20, rain_mm_6h=0.5, max_temp_6h=27)),
        ("too wet",           dict(soil_moisture_pct=55, temp_c=22, humidity_pct=80, rain_prob_6h=30, rain_mm_6h=1.0, max_temp_6h=25)),
    ]
    lo, hi = CROPS[args.crop][args.stage]
    for name, s in samples:
        i = {"crop_type": args.crop, "growth_stage": args.stage, "min_moisture": lo, "max_moisture": hi,
             "baseline_water_ml": args.baseline, "forecast_ok": True, **s}
        print(f"\n=== {name} ===")
        print(json.dumps(decide(i, args.llm), indent=2, ensure_ascii=False))


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--serve", action="store_true", help="start the server the NodeMCU talks to")
    p.add_argument("--demo", action="store_true", help="run 4 sample situations, no hardware")
    p.add_argument("--crop", default="tomato", choices=CROPS.keys())
    p.add_argument("--stage", default="vegetative", choices=["seedling", "vegetative", "flowering", "fruiting"])
    p.add_argument("--min", type=float, help="override target min moisture (percent)")
    p.add_argument("--max", type=float, help="override target max moisture (percent)")
    p.add_argument("--baseline", type=int, default=500, help="max watering dose per cycle (ml)")
    p.add_argument("--port", type=int, default=5000)
    p.add_argument("--llm", action="store_true", help="let Claude write the decision (needs ANTHROPIC_API_KEY)")
    a = p.parse_args()
    serve(a) if a.serve else demo(a)
