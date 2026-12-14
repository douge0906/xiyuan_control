"""Single-campus collector. Run python -m app.campus_weather once per minute."""
from contextlib import closing
import json
import math
import re
import sqlite3
from datetime import datetime, timedelta

import httpx

from . import weather
from .config import Config

INTERVALS = {"current": 5, "rain": 5, "hourly": 60, "daily": 180, "air": 60, "alerts": 3}
BASE = "/weather/v1/{}/31.59/120.47?localTime=true&lang=zh"
PATHS = {
    "air": "/airquality/v1/current/31.59/120.47?lang=zh",
    "alerts": "/weatheralert/v1/current/31.59/120.47?lang=zh&localTime=true",
    "current": BASE.format("current"),
    "hourly": BASE.format("hourly") + "&hours=36",
    "daily": BASE.format("daily") + "&days=7",
    "rain": "/v7/minutely/5m?location=120.47,31.59&lang=zh",
}


def local(value):
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        raise ValueError("offset missing")
    return dt.astimezone(weather.TZ)


def stamp(value):
    return local(value).strftime("%Y-%m-%dT%H:%M")


def number(value, lo, hi):
    v = float(value)
    if not math.isfinite(v) or not lo <= v <= hi:
        raise ValueError("outside range")
    return v


def degrees(item):
    if item["unit"] != "°C":
        raise ValueError("unit")
    return number(item["value"], -90, 80)


def code(row):
    c = int(row["condition"]["code"])
    if c in (100, 150):
        return 0
    if c in (101, 102, 103, 151, 152, 153):
        return 2
    if c == 104:
        return 3
    if c in (302, 303, 304):
        return 95 if c != 304 else 96
    if 300 <= c < 400:
        return 80 if c in (300, 301, 350, 351) else 63
    if 400 <= c < 500:
        return 73
    if c in (500, 501, 509, 510, 514, 515):
        return 45
    return -1


def day_probability(day, night=False):
    periods = ("nighttime",) if night else ("daytime", "nighttime")
    values = [(day.get(k) or {}).get("precipitation", {}).get("probability") for k in periods]
    valid = [round(number(v, 0, 1) * 100) for v in values if v is not None]
    return max(valid, default=None)


def normalize(parts, now):
    c, hours, days = parts["current"], parts["hourly"]["hours"], parts["daily"]["days"]
    at = local(c["validTime"])
    if at.date() != now.date() or not -300 <= (now - at).total_seconds() < 3600:
        raise ValueError("old current")
    speed = c["wind"]["speed"]
    wind = number(speed["value"], 0, 500) * {"m/s": 3.6, "km/h": 1}[speed["unit"]]
    ht = [stamp(h["forecastTime"]) for h in hours]
    dt = [stamp(d["forecastStartTime"])[:10] for d in days]
    if not ht or ht != sorted(set(ht)) or dt != sorted(set(dt)) or now.date().isoformat() not in dt:
        raise ValueError("forecast range")
    if local(hours[-1]["forecastTime"]) < now + timedelta(hours=12):
        raise ValueError("short forecast")
    today = now.date().isoformat()
    astro = days[dt.index(today)]["astro"]
    night = now >= local(astro["sunset"])
    sun = {d: row.get("astro") for d, row in zip(dt, days)}
    def daylight(h):
        t = local(h["forecastTime"])
        a = sun.get(t.date().isoformat())
        return int(local(a["sunrise"]) <= t < local(a["sunset"])) if a else None
    result = {
        "source": "和风天气",
        "sourceMode": parts.get("mode", "current"),
        "current": {
            "time": stamp(c["validTime"]), "weather_code": code(c),
            "temperature_2m": degrees(c["temperature"]),
            "apparent_temperature": degrees(c["feelsLike"]),
            "relative_humidity_2m": round(100 * number(c["humidity"], 0, 1)),
            "wind_speed_10m": round(wind, 1),
            "is_day": int(local(astro["sunrise"]) <= at < local(astro["sunset"])),
        },
        "hourly": {
            "time": ht, "weather_code": [code(h) for h in hours],
            "is_day": [daylight(h) for h in hours],
            "temperature_2m": [degrees(h["temperature"]) for h in hours],
            "precipitation_probability": [
                None if p is None else round(number(p, 0, 1) * 100)
                for p in (h["precipitation"].get("probability") for h in hours)
            ],
        },
        "daily": {
            "time": dt,
            "weather_code": [code((d.get("nighttime") if night and date == today else None)
                                  or d["daytime"]) for date, d in zip(dt, days)],
            "precipitation_probability_max": [
                day_probability(d, night and date == today) for date, d in zip(dt, days)
            ],
            "temperature_2m_max": [degrees(d["temperatureMax"]) for d in days],
            "temperature_2m_min": [degrees(d["temperatureMin"]) for d in days],
        },
    }
    refs = [s for k in ("current", "hourly", "daily")
            for s in parts[k]["metadata"]["attributions"]]
    rain = parts.get("rain")
    if rain:
        try:
            age = (now - local(rain["updateTime"])).total_seconds()
            if rain["code"] == "200" and -300 <= age < 900:
                points = [{"time": stamp(r["fxTime"]), "mm": number(r["precip"], 0, 500),
                           "type": r.get("type")} for r in rain["minutely"]]
                result.update(rain=points, step=5, rainTime=stamp(rain["updateTime"]))
                for key in ("sources", "license"):
                    refs.extend((rain.get("refer") or {}).get(key) or [])
        except (TypeError, KeyError, ValueError):
            pass
    result["credits"] = list(dict.fromkeys(refs))
    return result


def extras(parts, now):
    """Optional segments have independent expiry and attribution."""
    result = {}
    if "air" in parts:
        try:
            air = parts["air"]
            index = next(x for x in air["indexes"] if x["code"] == "cn-mee")
            result["air"] = {
                "aqi": int(number(index["aqi"], 0, 1000)),
                "category": index.get("category", ""),
                "credits": air["metadata"]["attributions"],
                "pm25": next((x["concentration"] for x in air.get("pollutants", [])
                               if x["code"] == "pm2p5"), None),
            }
        except (KeyError, TypeError, ValueError, StopIteration):
            pass
    if "alerts" in parts:
        try:
            batch = parts["alerts"]
            replaced = {old for a in batch["alerts"]
                        for old in (a["messageType"].get("supersedes") or [])}
            active = []
            for item in batch["alerts"]:
                if item["id"] in replaced or item["messageType"]["code"] == "cancel":
                    continue
                if item.get("expireTime") and local(item["expireTime"]) <= now:
                    continue
                if not all(item.get(k) for k in ("senderName","issuedTime","description")):
                    raise ValueError("incomplete bulletin")
                active.append(item)
            result["bulletins"] = {"items": active, "credits": batch["metadata"]["attributions"]}
        except (KeyError, TypeError, ValueError):
            pass
    return result


def primary(parts, now):
    """Try the current observation, then the matching hour of the same provider."""
    try:
        return normalize(parts, now)
    except (KeyError, TypeError, ValueError, IndexError):
        hourly = parts["hourly"]
        for row in hourly["hours"]:
            at = local(row["forecastTime"])
            if at <= now < at + timedelta(hours=1):
                estimate = dict(row, validTime=row["forecastTime"], metadata=hourly["metadata"])
                return normalize(dict(parts, current=estimate, mode="hourly"), now)
        raise


def reusable(old, now, age):
    if not old or age < 0 or old["daily"]["time"][0] != str(now.date()):
        return False
    if old["source"] == "Open-Meteo":
        return age < 10
    at = datetime.fromisoformat(old["current"]["time"]).replace(tzinfo=weather.TZ)
    return age < 15 and at.date() == now.date() and 0 <= (now - at).total_seconds() < 3600


def fallback():
    raw = weather.fetch()
    if raw.get("stale"):
        raise weather.WeatherError("expired fallback")
    minutes = raw.get("minutely_15") or {}
    raw = {k: raw[k] for k in ("current", "hourly", "daily")}
    return {**raw, "source": "Open-Meteo", "sourceMode": "fallback", "credits": [], "step": 15,
            "rainTime": raw["current"]["time"],
            "rain": [{"time": t, "mm": v} for t, v in zip(
                minutes.get("time", []), minutes.get("precipitation", [])) if v is not None]}


def collect(cfg, now):
    path = cfg.data_dir / "campus-weather.sqlite"
    opts = cfg.weather_options
    key, host = opts.get("QWEATHER_KEY"), opts.get("QWEATHER_HOST", "")
    enabled = bool(key and re.fullmatch(r"[a-z0-9]+\.[a-z0-9]+\.qweatherapi\.com", host))
    month = now.strftime("%Y-%m")
    minute = int(now.timestamp() // 60)
    with closing(sqlite3.connect(path)) as db:
        db.execute("CREATE TABLE IF NOT EXISTS slots (k TEXT PRIMARY KEY,t INTEGER,v TEXT)")
        db.execute("CREATE TABLE IF NOT EXISTS usage (month TEXT PRIMARY KEY,n INTEGER)")
        db.execute("INSERT OR IGNORE INTO usage VALUES (?,0)", (month,))
        db.commit()
        def used():
            return db.execute("SELECT n FROM usage WHERE month=?", (month,)).fetchone()[0]
        def save(k, t, v):
            db.execute("INSERT OR REPLACE INTO slots VALUES(?,?,?)", (k,t,json.dumps(v)))
            db.commit()
        def read(k):
            row = db.execute("SELECT t,v FROM slots WHERE k=?", (k,)).fetchone()
            return (row[0], json.loads(row[1])) if row else (-1, None)
        last, old = read("result")
        if last == minute:
            return
        parts, errors = {}, []
        if enabled:
            try:
                cap = min(48000, max(0, int(opts.get("QWEATHER_CAP", "40000"))))
            except ValueError:
                cap = 0
            if used() >= cap:
                errors.append("quota")
            for k, step in INTERVALS.items():
                if k == "alerts" and opts.get("QWEATHER_ALERTS") != "1":
                    continue
                if k == "air" and (used() >= 40000 or opts.get("QWEATHER_AIR", "1") != "1"):
                    continue
                if k == "current" and used() >= 45000:
                    step = 10
                t, value = read(k)
                if t // step != minute // step and used() < cap and minute >= max(read("pause")[0], read("retry_" + k)[0]):
                    db.execute("UPDATE usage SET n=n+1 WHERE month=?", (month,))
                    db.commit()
                    try:
                        r = httpx.get("https://" + host + PATHS[k],
                                      headers={"X-QW-Api-Key": key}, timeout=5)
                        if r.status_code in (401, 402, 403, 429):
                            save("pause", minute + (15 if r.status_code == 429 else 60), None)
                        r.raise_for_status()
                        item = r.json()
                        if not isinstance(item, dict) or item.get("code", "200") != "200":
                            raise ValueError()
                        if k == "hourly" and value and 0 <= minute - t < 180:
                            # The next response normally starts at the following hour.
                            first = local(item["hours"][0]["forecastTime"])
                            keep = [row for row in value["hours"]
                                    if local(row["forecastTime"]) == now.replace(minute=0, second=0, microsecond=0)
                                    and local(row["forecastTime"]) < first]
                            if keep:
                                item["hours"] = keep + item["hours"]
                                item["metadata"]["attributions"] = list(dict.fromkeys(
                                    value["metadata"]["attributions"] + item["metadata"]["attributions"]))
                        save(k, minute, item)
                        value, t = item, minute
                    except Exception as exc:
                        errors.append(k + ":" + type(exc).__name__)
                        save("retry_" + k, minute + min(30, step), None)
                if value and 0 <= minute - t < (step if k == "alerts" else step * 3):
                    parts[k] = value
        try:
            data = primary(parts, now)
            if old and old.get("source") == data["source"] and data["current"]["time"] < old["current"]["time"]:
                raise ValueError("time regression")
        except (KeyError, TypeError, ValueError, IndexError):
            if enabled:
                errors.append("incomplete")
            if reusable(old, now, minute - last):
                data = old
            else:
                data = fallback()
        # Preserve the base snapshot timestamp when only auxiliary data changes.
        base_time = last if data is old else minute
        for k in ("air", "bulletins"):
            data.pop(k, None)
        for k, segment in extras(parts, now).items():
            t = read("alerts" if k == "bulletins" else "air")[0]
            segment["checkedAt"] = t * 60
            data[k] = segment
        save("status", minute, dict(configured=enabled, used=used(), month=month,
                                    limit=cap if enabled else 0,
                                    feeds={k: read(k)[0] * 60 for k in parts},
                                    source=data["source"], mode=data.get("sourceMode"),
                                    validTime=data.get("current", {}).get("time"),
                                    rainStep=data.get("step") if data.get("rain") else None,
                                    hasAir="air" in data, errors=errors, checked=now.isoformat()))
        if data is not old:
            data.update(updatedAt=now.isoformat(), stale=False)
        save("result", base_time, data)


def snapshot(cfg, status=False):
    path = cfg.data_dir / "campus-weather.sqlite"
    if not path.exists():
        return None
    with closing(sqlite3.connect(path.as_uri()+"?mode=ro", uri=True)) as db:
        row = db.execute("SELECT t,v FROM slots WHERE k=?", ("status" if status else "result",)).fetchone()
    if not row:
        return None
    data = json.loads(row[1])
    age = datetime.now(weather.TZ).timestamp() / 60 - row[0]
    if not status:
        current = datetime.now(weather.TZ).timestamp()
        for k, ttl in (("air", 7200), ("bulletins", 240)):
            if k in data and current - data[k]["checkedAt"] >= ttl:
                del data[k]
    if not status and age > 30:
        return None
    data["stale"] = age > 15 if not status else age > 3
    return data


if __name__ == "__main__":
    import fcntl
    cfg = Config()
    with (cfg.data_dir / "campus-weather.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        collect(cfg, datetime.now(weather.TZ))
