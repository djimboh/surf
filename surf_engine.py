import itertools
import json
import logging
import math
import os
import shutil
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
try:
    from zoneinfo import ZoneInfo  # Python 3.9+
except ImportError:  # Python 3.7/3.8: pip install backports.zoneinfo
    from backports.zoneinfo import ZoneInfo

import requests

log = logging.getLogger("surf_engine")

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------
# North Devon coordinates (offshore point just outside Baggy Point)
LAT, LON = 51.135, -4.265
UK_TZ = ZoneInfo("Europe/London")

SCRIPT_DIR = Path(__file__).resolve().parent
LOGO_FILES = ("jsf_logo.png", "jsf_logo_white.png")

# Environment Agency tide gauge for the area
EA_STATION_ID = "E72439"
HALF_TIDE_MIN = 372.5  # half a lunar semi-diurnal cycle, used if observed intervals are unusable

OPTIMUM_SWELL_DIR = 285

# Komar-Gaughan style breaking height coefficient. The textbook value is 0.39,
# but 0.32 was calibrated against Surfline, where 0.39 overestimated heights.
BREAKER_COEFF = 0.32

# Wind bands (degrees the wind blows FROM). Beaches here face roughly west, so
# offshore is easterly. Tune these to match your own reading of each spot.
OFFSHORE_RANGE = (60, 130)
ONSHORE_RANGE = (240, 320)
LIGHT_WIND_MPH = 5


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------
def get_uk_time():
    """Current time in the UK, DST handled by the tz database."""
    return datetime.now(UK_TZ)


def time_to_mins(t_str):
    try:
        parts = t_str.split(":")
        return int(parts[0]) * 60 + int(parts[1])
    except Exception:
        return 0


def format_12hr(time_str):
    try:
        parts = time_str.split(":")
        h = int(parts[0])
        m = parts[1]
        suffix = "am" if h < 12 else "pm"
        h12 = h % 12
        if h12 == 0:
            h12 = 12
        if m == "00":
            return f"{h12}{suffix}"
        return f"{h12}:{m}{suffix}"
    except Exception:
        return time_str


def angular_diff(a, b):
    return abs((a - b + 180) % 360 - 180)


def in_range(deg, lo, hi):
    """True if deg lies in the clockwise arc lo..hi (handles wrap past 360)."""
    return (deg - lo) % 360 <= (hi - lo) % 360


def get_wind_alignment(wind_dir):
    if in_range(wind_dir, *OFFSHORE_RANGE):
        return "Offshore"
    if in_range(wind_dir, *ONSHORE_RANGE):
        return "Onshore"
    return "Crosswind"


COMPASS_POINTS = ["N", "NNE", "NE", "ENE", "E", "ESE", "SE", "SSE",
                  "S", "SSW", "SW", "WSW", "W", "WNW", "NW", "NNW"]


def deg_to_compass(deg):
    return COMPASS_POINTS[int((deg % 360) / 22.5 + 0.5) % 16]


def cleanliness_only(desc):
    """'Ankle–Knee • Clean' -> 'Clean' (the 'Flat' description has no bullet)."""
    return desc.split(" • ")[-1]


def direction_factor(swell_dir):
    """Smooth penalty for swell angles away from the optimum, instead of a hard step."""
    diff = angular_diff(swell_dir, OPTIMUM_SWELL_DIR)
    if diff <= 30:
        return 1.0
    if diff >= 75:
        return 0.6
    return 1.0 - 0.4 * (diff - 30) / 45


def breaking_height_ft(swell_ft, period_s, swell_dir):
    if swell_ft <= 0.2 or period_s <= 0:
        return 0.0
    g = 9.81
    h0_m = swell_ft * 0.3048
    hb_m = BREAKER_COEFF * (g ** 0.2) * ((period_s * (h0_m ** 2)) ** 0.4)
    return (hb_m / 0.3048) * direction_factor(swell_dir)


def wave_power_kw(swell_ft, period_s):
    """Deep-water wave power in kW per metre of crest: ~0.49 * Hs^2 * T (Hs in metres)."""
    return round(0.49 * (swell_ft * 0.3048) ** 2 * period_s, 1)


def calculate_projected_surf(swell_ft, period_s, swell_dir, wind_mph, wind_dir):
    hb_ft = breaking_height_ft(swell_ft, period_s, swell_dir)
    if hb_ft < 1.0:
        return "0–1 ft", "Flat"

    low_ft = max(1, math.floor(hb_ft * 0.85))
    high_ft = max(low_ft + 1, math.ceil(hb_ft * 1.05))

    alignment = get_wind_alignment(wind_dir)

    if wind_mph < LIGHT_WIND_MPH:
        cleanliness = "Glassy"
    elif alignment == "Offshore":
        cleanliness = "Clean" if wind_mph < 12 else "Clean-ish"
    elif alignment == "Crosswind":
        if wind_mph < 8:
            cleanliness = "Clean-ish"
        elif wind_mph < 15:
            cleanliness = "Choppy"
        else:
            cleanliness = "Messy"
    else:  # Onshore
        if wind_mph < 10:
            cleanliness = "Choppy"
        elif wind_mph < 18:
            cleanliness = "Messy"
        else:
            cleanliness = "Blown-out"

    avg_ft = (low_ft + high_ft) / 2
    if avg_ft < 2.0:
        desc = f"Ankle–Knee • {cleanliness}"
    elif avg_ft < 3.2:
        desc = f"Waist–Chest • {cleanliness}"
    elif avg_ft < 4.5:
        desc = f"Chest–Head • {cleanliness}"
    elif avg_ft < 6.0:
        desc = f"Head High+ • {cleanliness}"
    else:
        desc = f"Overhead • {cleanliness}"

    return f"{low_ft}–{high_ft} ft", desc


_star_ids = itertools.count()


def score_to_stars_html(score_10, size=14):
    # Half-up rounding (Python's round() would send 6.5 down and 7.5 up)
    stars_val = math.floor(score_10 + 0.5) / 2
    full_stars = int(stars_val)
    has_half = (stars_val - full_stars) >= 0.5
    empty_stars = 5 - full_stars - (1 if has_half else 0)

    path = "M12 2l3.09 6.26L22 9.27l-5 4.87 1.18 6.88L12 17.77l-6.18 3.25L7 14.14 2 9.27l6.91-1.01L12 2z"
    base_style = 'style="display:inline-block; vertical-align:-1px; margin-right:1px;"'
    star_svg_full = f'<svg width="{size}" height="{size}" viewBox="0 0 24 24" fill="currentColor" {base_style}><path d="{path}"/></svg>'
    star_svg_empty = f'<svg width="{size}" height="{size}" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" {base_style}><path d="{path}"/></svg>'

    star_svg_half = ""
    if has_half:
        gid = f"half-star-{next(_star_ids)}"  # unique per star so ids are never duplicated
        star_svg_half = (
            f'<svg width="{size}" height="{size}" viewBox="0 0 24 24" {base_style}>'
            f'<defs><linearGradient id="{gid}"><stop offset="50%" stop-color="currentColor"/>'
            f'<stop offset="50%" stop-color="transparent"/></linearGradient></defs>'
            f'<path fill="url(#{gid})" stroke="currentColor" stroke-width="1.5" d="{path}"/></svg>'
        )

    return (star_svg_full * full_stars) + star_svg_half + (star_svg_empty * empty_stars)


# WMO weather interpretation codes as used by Open-Meteo
WMO_CONDITIONS = {
    0: ("Clear", "☀"), 1: ("Mainly Clear", "🌤"), 2: ("Partly Cloudy", "⛅"), 3: ("Overcast", "☁"),
    45: ("Fog", "🌫"), 48: ("Rime Fog", "🌫"),
    51: ("Light Drizzle", "🌧"), 53: ("Drizzle", "🌧"), 55: ("Heavy Drizzle", "🌧"),
    56: ("Freezing Drizzle", "🌧"), 57: ("Freezing Drizzle", "🌧"),
    61: ("Light Rain", "🌧"), 63: ("Rain", "🌧"), 65: ("Heavy Rain", "🌧"),
    66: ("Freezing Rain", "🌧"), 67: ("Freezing Rain", "🌧"),
    71: ("Light Snow", "❄"), 73: ("Snow", "❄"), 75: ("Heavy Snow", "❄"), 77: ("Snow Grains", "❄"),
    80: ("Light Showers", "🌧"), 81: ("Showers", "🌧"), 82: ("Heavy Showers", "🌧"),
    85: ("Snow Showers", "❄"), 86: ("Heavy Snow Showers", "❄"),
    95: ("Thunder", "⚡"), 96: ("Thunder & Hail", "⚡"), 99: ("Thunder & Hail", "⚡"),
}


def wmo_to_monochrome_condition(code):
    if code is None:
        return "n/a"
    name, icon = WMO_CONDITIONS.get(int(code), ("Unsettled", ""))
    return f"{name} {icon}".strip()


def wmo_icon(code):
    if code is None:
        return ""
    return WMO_CONDITIONS.get(int(code), ("", ""))[1]


_CLOUD = '<path d="M4 14.9A7 7 0 1 1 15.71 8h1.79a4.5 4.5 0 0 1 2.5 8.2"/>'
ICONS = {
    "sun": '<circle cx="12" cy="12" r="4"/><path d="M12 2v2M12 20v2M4.93 4.93l1.41 1.41M17.66 17.66l1.41 1.41M2 12h2M20 12h2M6.34 17.66l-1.41 1.41M19.07 4.93l-1.41 1.41"/>',
    "partly": '<path d="M12 2v2M4.93 4.93l1.41 1.41M20 12h2M19.07 4.93l-1.41 1.41M15.95 12.65a4 4 0 0 0-5.93-4.13"/><path d="M13 22H7a5 5 0 1 1 4.9-6H13a3 3 0 0 1 0 6Z"/>',
    "cloud": '<path d="M17.5 19H9a7 7 0 1 1 6.71-9h1.79a4.5 4.5 0 1 1 0 9Z"/>',
    "fog": _CLOUD + '<path d="M16 17H7M17 21H9"/>',
    "drizzle": _CLOUD + '<path d="M8 19v1M8 14v1M16 19v1M16 14v1M12 21v1M12 16v1"/>',
    "rain": _CLOUD + '<path d="M16 14v6M8 14v6M12 16v6"/>',
    "snow": _CLOUD + '<path d="M8 15h.01M8 19h.01M12 17h.01M12 21h.01M16 15h.01M16 19h.01"/>',
    "thunder": '<path d="M6 16.33A7 7 0 1 1 15.71 8h1.79a4.5 4.5 0 0 1 .5 8.97"/><path d="m13 12-3 5h4l-3 5"/>',
    "thermometer": '<path d="M14 4v10.54a4 4 0 1 1-4 0V4a2 2 0 0 1 4 0Z"/>',
    "waves": '<path d="M2 6c.6.5 1.2 1 2.5 1C7 7 7 5 9.5 5c2.6 0 2.4 2 5 2 2.5 0 2.5-2 5-2 1.3 0 1.9.5 2.5 1"/><path d="M2 12c.6.5 1.2 1 2.5 1 2.5 0 2.5-2 5-2 2.6 0 2.4 2 5 2 2.5 0 2.5-2 5-2 1.3 0 1.9.5 2.5 1"/><path d="M2 18c.6.5 1.2 1 2.5 1 2.5 0 2.5-2 5-2 2.6 0 2.4 2 5 2 2.5 0 2.5-2 5-2 1.3 0 1.9.5 2.5 1"/>',
    "moon": '<path d="M12 3a6 6 0 0 0 9 9 9 9 0 1 1-9-9Z"/>',
    "sunrise": '<path d="M12 2v8"/><path d="m4.93 10.93 1.41 1.41"/><path d="M2 18h2"/><path d="M20 18h2"/><path d="m19.07 10.93-1.41 1.41"/><path d="M22 22H2"/><path d="m8 6 4-4 4 4"/><path d="M16 18a4 4 0 0 0-8 0"/>',
    "sunset": '<path d="M12 10V2"/><path d="m4.93 10.93 1.41 1.41"/><path d="M2 18h2"/><path d="M20 18h2"/><path d="m19.07 10.93-1.41 1.41"/><path d="M22 22H2"/><path d="m16 6-4 4-4-4"/><path d="M16 18a4 4 0 0 0-8 0"/>',
}


def svg_icon(name, size=16):
    """Monochrome line icon that takes its colour from the surrounding text (works in dark mode)."""
    return (f'<svg width="{size}" height="{size}" viewBox="0 0 24 24" fill="none" stroke="currentColor" '
            f'stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" '
            f'style="display:inline-block; vertical-align:-3px; flex-shrink:0;">{ICONS[name]}</svg>')


TIDE_ARROWS = {
    "↓": '<path d="M12 4v16"/><path d="m6 14 6 6 6-6"/>',
    "↑": '<path d="M12 20V4"/><path d="m6 10 6-6 6 6"/>',
    "↗": '<path d="M6 18 18 6"/><path d="M8 6h10v10"/>',
    "↘": '<path d="M6 6 18 18"/><path d="M8 18h10V8"/>',
}


def tide_arrow_svg(arrow, size=16):
    """Tide arrow drawn with the same line style and box as the other icons, so sizes match."""
    return (f'<svg width="{size}" height="{size}" viewBox="0 0 24 24" fill="none" stroke="currentColor" '
            f'stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" '
            f'style="display:inline-block; vertical-align:-3px; flex-shrink:0;">{TIDE_ARROWS[arrow]}</svg>')


LOGO_CREST = "M6 40C7 24 20 10 36 10c11 0 19 7 19 16 0 7-5 11-10 10-5-1-7-7-2-10"
LOGO_WATER = "M6 51q6.5-6 13 0t13 0 13 0 13 0"


def wave_logo(size=40):
    """Bold stylised wave for the e-ink title: a curling crest over two lines of water."""
    return (f'<svg width="{size}" height="{size}" viewBox="0 0 64 64" fill="none" stroke="currentColor" '
            f'stroke-width="5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" '
            f'style="display:inline-block; flex-shrink:0;">'
            f'<path d="{LOGO_CREST}"/>'
            f'<path d="{LOGO_WATER}"/>'
            f'</svg>')


def write_logo_svg():
    """Plain black logo for render_eink.py to turn into the widget logo and touch icon PNGs."""
    svg = ('<svg xmlns="http://www.w3.org/2000/svg" width="256" height="256" viewBox="0 0 64 64" fill="none" '
           'stroke="#000" stroke-width="5" stroke-linecap="round" stroke-linejoin="round">'
           f'<path d="{LOGO_CREST}"/><path d="{LOGO_WATER}"/></svg>')
    try:
        (Path("dist") / "logo.svg").write_text(svg, encoding="utf-8")
    except Exception as exc:
        log.warning("Could not write logo.svg: %s", exc)


def wmo_icon_name(code):
    if code is None:
        return "cloud"
    c = int(code)
    if c in (0, 1):
        return "sun"
    if c == 2:
        return "partly"
    if c in (45, 48):
        return "fog"
    if 51 <= c <= 57:
        return "drizzle"
    if 61 <= c <= 67 or 80 <= c <= 82:
        return "rain"
    if 71 <= c <= 77 or c in (85, 86):
        return "snow"
    if c >= 95:
        return "thunder"
    return "cloud"


def wmo_svg(code, size=16):
    return svg_icon(wmo_icon_name(code), size)


def wmo_name(code):
    if code is None:
        return "n/a"
    return WMO_CONDITIONS.get(int(code), ("Unsettled", ""))[0]


# ---------------------------------------------------------------------------
# Fetching
# ---------------------------------------------------------------------------
def get_json(url, params=None, retries=3):
    last_err = None
    for attempt in range(retries):
        try:
            res = requests.get(url, params=params, timeout=15)
            res.raise_for_status()
            return res.json()
        except (requests.RequestException, ValueError) as err:
            last_err = err
            log.warning("Request failed (%s/%s): %s", attempt + 1, retries, err)
            if attempt < retries - 1:
                time.sleep(2 ** attempt)
    raise RuntimeError(f"Request to {url} failed after {retries} attempts: {last_err}")


class Series:
    """Hourly Open-Meteo data, looked up by local time instead of list position."""

    def __init__(self, hourly):
        self.data = hourly
        self.index = {t: i for i, t in enumerate(hourly.get("time", []))}

    def get(self, var, when, window=2):
        """Value at the local hour of `when`, or the nearest non-null hour within `window`."""
        idx = self.index.get(when.strftime("%Y-%m-%dT%H:00"))
        values = self.data.get(var)
        if idx is None or values is None:
            return None
        for offset in sorted(range(-window, window + 1), key=abs):
            j = idx + offset
            if 0 <= j < len(values) and values[j] is not None:
                return values[j]
        return None


def fetch_forecast():
    marine = get_json("https://marine-api.open-meteo.com/v1/marine", params={
        "latitude": LAT,
        "longitude": LON,
        "hourly": "swell_wave_height,swell_wave_direction,swell_wave_period,sea_surface_temperature",
        "length_unit": "imperial",
        "timezone": "Europe/London",
        "forecast_days": 4,
    })
    weather = get_json("https://api.open-meteo.com/v1/forecast", params={
        "latitude": LAT,
        "longitude": LON,
        "hourly": "temperature_2m,wind_speed_10m,wind_direction_10m,wind_gusts_10m,weather_code",
        "daily": "sunrise,sunset",
        "wind_speed_unit": "mph",
        "timezone": "Europe/London",
        "forecast_days": 4,
    })
    for name, payload in (("marine", marine), ("weather", weather)):
        if "hourly" not in payload:
            raise RuntimeError(f"Open-Meteo {name} response had no hourly data: {payload.get('reason', payload)}")
    return Series(marine["hourly"]), Series(weather["hourly"]), weather.get("daily", {})


def read_conditions(marine, weather, when):
    """All conditions for one local hour, or None if the core values are missing."""
    swell_ft = marine.get("swell_wave_height", when)
    period = marine.get("swell_wave_period", when)
    swell_dir = marine.get("swell_wave_direction", when)
    wind = weather.get("wind_speed_10m", when)
    wind_dir = weather.get("wind_direction_10m", when)
    if None in (swell_ft, period, swell_dir, wind, wind_dir):
        return None
    gust = weather.get("wind_gusts_10m", when)
    return {
        "swell_ft": swell_ft,
        "period": period,
        "swell_dir": swell_dir,
        "wind": wind,
        "gust": max(gust, wind) if gust is not None else wind,
        "wind_dir": wind_dir,
        "air_temp": weather.get("temperature_2m", when),
        "code": weather.get("weather_code", when, window=0),
        "water_temp": marine.get("sea_surface_temperature", when),
    }


# ---------------------------------------------------------------------------
# Sun times
# ---------------------------------------------------------------------------
def solar_times(day, zenith):
    """Morning and evening time (UK local) the sun crosses `zenith` degrees (NOAA approximation)."""
    n = day.timetuple().tm_yday
    g = 2 * math.pi / 365 * (n - 1)
    eqtime = 229.18 * (0.000075 + 0.001868 * math.cos(g) - 0.032077 * math.sin(g)
                       - 0.014615 * math.cos(2 * g) - 0.040849 * math.sin(2 * g))
    decl = (0.006918 - 0.399912 * math.cos(g) + 0.070257 * math.sin(g)
            - 0.006758 * math.cos(2 * g) + 0.000907 * math.sin(2 * g)
            - 0.002697 * math.cos(3 * g) + 0.00148 * math.sin(3 * g))
    lat = math.radians(LAT)
    cos_ha = math.cos(math.radians(zenith)) / (math.cos(lat) * math.cos(decl)) - math.tan(lat) * math.tan(decl)
    if abs(cos_ha) > 1:
        return None, None
    ha = math.degrees(math.acos(cos_ha))
    base = datetime(day.year, day.month, day.day, tzinfo=timezone.utc)
    rise = base + timedelta(minutes=720 - 4 * (LON + ha) - eqtime)
    sett = base + timedelta(minutes=720 - 4 * (LON - ha) - eqtime)
    return rise.astimezone(UK_TZ), sett.astimezone(UK_TZ)


def get_sun_times(daily, day):
    """Sunrise/sunset from Open-Meteo (already local time) with a calculated fallback.
    First and last light are civil twilight (sun 6 degrees below the horizon)."""

    def from_api(key):
        try:
            idx = daily["time"].index(day.isoformat())
            return datetime.fromisoformat(daily[key][idx]).strftime("%H:%M")
        except (KeyError, ValueError, IndexError, TypeError):
            return None

    def fmt(dt):
        return dt.strftime("%H:%M") if dt else None

    calc_rise, calc_set = solar_times(day, 90.833)
    dawn, dusk = solar_times(day, 96.0)
    sunrise = from_api("sunrise") or fmt(calc_rise)
    sunset = from_api("sunset") or fmt(calc_set)
    first_light = fmt(dawn)
    last_light = fmt(dusk)
    if not all((sunrise, sunset, first_light, last_light)):
        raise RuntimeError("Could not determine sun times")
    return {"sunrise": sunrise, "sunset": sunset, "first_light": first_light, "last_light": last_light}


# ---------------------------------------------------------------------------
# Tides
# ---------------------------------------------------------------------------
def _parse_tide_readings(items):
    by_measure = {}
    for it in items:
        try:
            raw = it["value"]
            if isinstance(raw, list):
                raw = raw[0]
            val = float(raw)
            dt = datetime.fromisoformat(it["dateTime"].replace("Z", "+00:00"))
        except (KeyError, TypeError, ValueError, IndexError):
            continue
        by_measure.setdefault(str(it.get("measure", "")), {})[dt] = val
    level = {m: r for m, r in by_measure.items() if "level" in m.lower()} or by_measure
    if not level:
        return []
    best = max(level.values(), key=len)
    return sorted(best.items())


def detect_extremes(readings, window_min=150):
    """High and low water from time-sorted (datetime, level) readings.
    Plateaus are collapsed to their midpoint and the edges of the data are ignored."""
    if len(readings) < 8:
        return []
    margin = timedelta(minutes=window_min)
    start, end = readings[0][0], readings[-1][0]

    cands = []
    for t, v in readings:
        if t - start < margin or end - t < margin:
            continue
        window = [x for tt, x in readings if abs(tt - t) <= margin]
        if max(window) - min(window) < 1.0:
            continue
        if v >= max(window):
            cands.append((t, v, "High"))
        elif v <= min(window):
            cands.append((t, v, "Low"))

    groups = []
    for c in cands:
        if groups and groups[-1][-1][2] == c[2] and c[0] - groups[-1][-1][0] <= timedelta(minutes=90):
            groups[-1].append(c)
        else:
            groups.append([c])

    extremes = []
    for g in groups:
        t0, t1 = g[0][0], g[-1][0]
        extremes.append({"dt": t0 + (t1 - t0) / 2, "type": g[0][2], "val": g[0][1]})

    cleaned = []
    for e in extremes:
        if cleaned and cleaned[-1]["type"] == e["type"]:
            pick = max if e["type"] == "High" else min
            cleaned[-1] = pick(cleaned[-1], e, key=lambda x: x["val"])
        else:
            cleaned.append(e)
    return cleaned


def project_extremes(extremes, until):
    """Extend observed tides forward using the intervals seen in the last cycle."""
    lh, hl = [], []
    for a, b in zip(extremes, extremes[1:]):
        mins = (b["dt"] - a["dt"]).total_seconds() / 60
        if 300 <= mins <= 450:
            (lh if a["type"] == "Low" else hl).append(mins)

    def avg(values):
        return sum(values[-2:]) / len(values[-2:]) if values else HALF_TIDE_MIN

    step = {"Low": avg(lh), "High": avg(hl)}  # time from this type to the next extreme
    out = [dict(e, projected=False) for e in extremes]
    while out[-1]["dt"] < until:
        last = out[-1]
        nxt_type = "Low" if last["type"] == "High" else "High"
        prev_same = out[-2]["val"] if len(out) >= 2 else last["val"]
        out.append({
            "dt": last["dt"] + timedelta(minutes=step[last["type"]]),
            "type": nxt_type,
            "val": prev_same,
            "projected": True,
        })
    return out


def fetch_tide_extremes(now):
    """Recent observed highs and lows from the EA gauge, projected forward. Empty list on failure."""
    since = (now.astimezone(timezone.utc) - timedelta(hours=36)).strftime("%Y-%m-%dT%H:%M:%SZ")
    url = f"https://environment.data.gov.uk/flood-monitoring/id/stations/{EA_STATION_ID}/readings"
    try:
        items = get_json(url, params={"since": since, "_limit": 2000}).get("items", [])
        extremes = detect_extremes(_parse_tide_readings(items))
        if len(extremes) < 2:
            raise ValueError(f"only {len(extremes)} tide extremes found in {len(items)} readings")
        return project_extremes(extremes, now.astimezone(timezone.utc) + timedelta(hours=30))
    except Exception as err:
        log.warning("Tide data unavailable: %s", err)
        return []


def tide_timeline_for_day(extremes, day, start_min, end_min):
    """Highs, lows and the midpoints between them that fall on `day` within the window."""
    seq = []
    for i, e in enumerate(extremes):
        seq.append({"dt": e["dt"], "type": e["type"]})
        if i + 1 < len(extremes):
            nxt = extremes[i + 1]
            seq.append({
                "dt": e["dt"] + (nxt["dt"] - e["dt"]) / 2,
                "type": "Mid Pushing" if e["type"] == "Low" else "Mid Dropping",
            })

    arrows = {"Low": "↓", "High": "↑", "Mid Pushing": "↗", "Mid Dropping": "↘"}
    tide_data = []
    for item in seq:
        local = item["dt"].astimezone(UK_TZ)
        mins = local.hour * 60 + local.minute
        if local.date() != day or not (start_min <= mins <= end_min):
            continue
        raw = local.strftime("%H:%M")
        tide_data.append({"time": format_12hr(raw), "raw_time": raw, "arrow": arrows[item["type"]], "mins": mins})
    return sorted(tide_data, key=lambda x: x["mins"])


# ---------------------------------------------------------------------------
# Spot commentary
# ---------------------------------------------------------------------------
SPOTS = [
    "Baggy Point (Croyde North)",
    "Down End (Croyde South)",
    "Putsborough",
    "Saunton Sands",
    "Woolacombe",
]


def _wind_state(alignment, wind_mph):
    if wind_mph < LIGHT_WIND_MPH:
        return "light"
    if alignment == "Offshore":
        return "offshore"
    if alignment == "Onshore":
        return "onshore_strong" if wind_mph >= 12 else "onshore_light"
    return "cross"


def _spot_result(score, notes):
    score_10 = round(max(0, min(10, score)), 1)
    return {"score_10": score_10, "stars_html": score_to_stars_html(score_10), "text": " ".join(notes)}


def _wind_effect(state, adjustments, sentences, notes):
    if state in sentences:
        notes.append(sentences[state])
    return adjustments.get(state, 0.0)


def generate_spot_commentary(swell_ft, swell_dir, period, wind_mph, wind_dir):
    if breaking_height_ft(swell_ft, period, swell_dir) < 1.0:
        return {name: _spot_result(1.0, ["Practically flat, nothing worth paddling out for."]) for name in SPOTS}

    state = _wind_state(get_wind_alignment(wind_dir), wind_mph)

    period_adj, period_note = 0.0, []
    if period < 7:
        period_adj = -1.0
        period_note = ["Short-period windswell is limiting the power."]
    elif period >= 11:
        period_adj = 0.5

    commentary = {}

    # 1. Baggy Point (Croyde North)
    score, notes = 6.0 + period_adj, []
    if 260 <= swell_dir <= 310:
        notes.append("The NW swell angle is wrapping cleanly around the point, setting up quality lefts.")
        score += 1.5
    else:
        notes.append("Swell direction is a bit straight/west, making it sectiony.")
        score -= 1.0
    score += _wind_effect(
        state,
        {"offshore": 2.0, "light": 0.5, "onshore_light": -1.0, "onshore_strong": -2.5},
        {
            "offshore": "Offshore winds are grooming clean, hollow faces.",
            "light": "Light winds are keeping the faces clean.",
            "onshore_light": "A light onshore breeze is adding some texture.",
            "onshore_strong": "Onshore winds are blowing out the faces.",
        },
        notes,
    )
    commentary[SPOTS[0]] = _spot_result(score, notes + period_note)

    # 2. Down End (Croyde South)
    score, notes = 6.5 + period_adj, []
    if swell_ft <= 4.0:
        notes.append("Providing playful, spilling left and right corners with manageable entry.")
        score += 1.5
    else:
        notes.append("Heavy, draining sections on lower stages requiring quick positioning.")
        score -= 1.5
    score += _wind_effect(
        state,
        {"offshore": 1.5, "light": 0.5, "onshore_light": -0.8, "onshore_strong": -2.0},
        {
            "offshore": "Clean conditions helping sections peel nicely.",
            "light": "Light winds are keeping the sections clean.",
            "onshore_light": "A light onshore is adding some chop.",
            "onshore_strong": "Choppy and disorganized due to onshore texture.",
        },
        notes,
    )
    commentary[SPOTS[1]] = _spot_result(score, notes + period_note)

    # 3. Putsborough (Baggy Point shelters it from northerly winds)
    score, notes = 6.0 + period_adj, []
    if in_range(wind_dir, 310, 20) and state != "light":
        notes.append("Baggy Point is sheltering the beach from the northerly wind, keeping the surface clean.")
        score += 2.5
    elif state == "light":
        notes.append("Light winds are keeping the surface clean.")
        score += 0.5
    elif state == "offshore":
        notes.append("Offshore winds are keeping the surface clean.")
        score += 1.5
    elif state == "onshore_strong":
        notes.append("Exposed to the onshore wind, so the surface is rough.")
        score -= 2.0
    else:
        notes.append("Exposed to some wind chop.")
        score -= 1.0
    if swell_ft >= 3.0:
        notes.append("Rolling shoulders peeling down the bank.")
        score += 1.0
    else:
        notes.append("Waves are feeling soft and slow right now.")
        score -= 1.0
    commentary[SPOTS[2]] = _spot_result(score, notes + period_note)

    # 4. Saunton Sands
    score, notes = 6.5 + period_adj, []
    if swell_ft <= 3.0:
        notes.append("Waves are currently slow and peely; great for longboards or high-volume cruisers.")
        score -= 0.5
    else:
        notes.append("The current swell has enough push to make the long peelers fun.")
        score += 1.5
    score += _wind_effect(
        state,
        {"offshore": 1.5, "light": 0.5, "onshore_light": -0.5, "onshore_strong": -1.5},
        {
            "offshore": "Clean offshore lines making long rides very inviting.",
            "light": "Light winds leaving the surface clean for long rides.",
            "onshore_light": "A light onshore is roughing up the surface.",
            "onshore_strong": "Choppy surface making long paddles fatiguing.",
        },
        notes,
    )
    commentary[SPOTS[3]] = _spot_result(score, notes + period_note)

    # 5. Woolacombe
    score, notes = 6.0 + period_adj, []
    if swell_ft <= 4.0 and state in ("offshore", "light"):
        notes.append("Clean, punchy peaky waves with fun left and right corners.")
        score += 2.0
    else:
        notes.append("Conditions are currently shifting or walled-up across the banks.")
        score -= 1.0
    commentary[SPOTS[4]] = _spot_result(score, notes + period_note)

    return commentary


# ---------------------------------------------------------------------------
# Extended forecast
# ---------------------------------------------------------------------------
DAY_SLOT_HOURS = {0: [7, 10, 13, 16, 19], 1: [7, 10, 13, 16, 19], 2: [7, 11, 15], 3: [7, 11, 15]}
HIDE_TODAY_FROM_HOUR = 20  # from 8pm today has no slots left worth showing


def build_extended_forecast(marine, weather, now):
    days_data = []
    first_offset = 1 if now.hour >= HIDE_TODAY_FROM_HOUR else 0
    for day_offset in range(first_offset, first_offset + 3):
        day = (now + timedelta(days=day_offset)).date()
        date_str = day.strftime("%A, %d %b")
        if day_offset == 0:
            date_str += " (Today)"

        slots = []
        hours = DAY_SLOT_HOURS[day_offset]
        if day_offset == 0:
            # keep the slot we are currently in, so you can see how conditions are changing
            earlier = [h for h in hours if h <= now.hour]
            hours = [h for h in hours if h >= (earlier[-1] if earlier else hours[0])]

        for h in hours:
            when = datetime(day.year, day.month, day.day, h)
            c = read_conditions(marine, weather, when)
            if c is None:
                continue

            surf_r, surf_d = calculate_projected_surf(
                c["swell_ft"], c["period"], c["swell_dir"], c["wind"], c["wind_dir"])
            icon = wmo_svg(c["code"], 14)
            temp = f"{round(c['air_temp'])}°C" if c["air_temp"] is not None else ""
            s_dir = round(c["swell_dir"])

            slots.append({
                "label": format_12hr(f"{h:02d}:00"),
                "sub_info": f"{temp} {icon}".strip(),
                "swell": f"{round(c['swell_ft'], 1)}ft, {round(c['period'])}s",
                "swell_meta": f"{wave_power_kw(c['swell_ft'], c['period'])} kW",
                "swell_deg": s_dir,
                "surf_range": surf_r.replace(" ft", "ft"),
                "surf_desc": cleanliness_only(surf_d),
                "wind_val": f"{round(c['wind'])}–{round(c['gust'])}",
                "wind_desc": get_wind_alignment(c["wind_dir"]),
                "wind_dir": round(c["wind_dir"]),
                "wind_compass": deg_to_compass(c["wind_dir"]),
                "temp_val": round(c["air_temp"]) if c["air_temp"] is not None else None,
                "code": c["code"],
            })

        if slots:
            days_data.append({"date": date_str, "slots": slots})

    return days_data


def generate_microsite(swell_data, surf_proj, wind_data, tide_timeline, weather_env, spot_commentary, extended_forecast, update_timestamp):
    os.makedirs("dist", exist_ok=True)
    for logo in LOGO_FILES:
        src = next((p for p in (SCRIPT_DIR / logo, Path(logo)) if p.exists()), None)
        if src:
            shutil.copyfile(src, Path("dist") / logo)
        elif not (Path("dist") / logo).exists():
            log.warning("%s not found, the logo will be missing from dist/", logo)

    wind_alignment_live = get_wind_alignment(wind_data['dir'])

    # First/Last Light (Twilight) calculation or estimation
    def subtract_mins(t_str, mins):
        m = time_to_mins(t_str) - mins
        return f"{(m // 60) % 24:02d}:{m % 60:02d}"

    def add_mins(t_str, mins):
        m = time_to_mins(t_str) + mins
        return f"{(m // 60) % 24:02d}:{m % 60:02d}"

    first_light = weather_env.get('first_light') or subtract_mins(weather_env['sunrise'], 45)
    last_light = weather_env.get('last_light') or add_mins(weather_env['sunset'], 45)

    timeline_events = [
        {"label": weather_env['sunrise'], "icon": svg_icon("sunrise", 20), "type": "sun", "mins": time_to_mins(weather_env['sunrise'])},
        {"label": weather_env['sunset'], "icon": svg_icon("sunset", 20), "type": "sun", "mins": time_to_mins(weather_env['sunset'])},
    ]
    for t in tide_timeline:
        timeline_events.append({
            "label": t['raw_time'],
            "icon": tide_arrow_svg(t['arrow'], 20),
            "type": "tide",
            "mins": time_to_mins(t['raw_time'])
        })

    timeline_events = sorted(timeline_events, key=lambda x: x['mins'])

    timeline_nodes_html = ""
    for ev in timeline_events:
        node_color = "var(--text-main)" if ev['type'] == 'tide' else "var(--text-muted)"
        font_w = "800" if ev['type'] == 'tide' else "600"
        timeline_nodes_html += f"""
        <div style="flex: 1; min-width: 0; text-align: center; padding: 4px 0;">
          <div style="font-size: min(12.5px, calc(100cqw / (var(--n) * 3.0))); font-weight: {font_w}; color: {node_color}; white-space: nowrap;">{ev['label']}</div>
          <div class="tide-ic" style="font-size: min(22px, calc(100cqw / (var(--n) * 1.55))); line-height: 1; margin-top: 4px; color: {node_color};">{ev['icon']}</div>
        </div>
        """

    if not tide_timeline:
        timeline_nodes_html += """
        <div style="flex: 1; text-align: center; padding: 4px 2px;">
          <div style="font-size: 11px; font-weight: 600; color: var(--text-muted);">Tide data unavailable</div>
        </div>
        """

    weather_icon_html = wmo_svg(weather_env.get('code'), 30)
    weather_name = wmo_name(weather_env.get('code'))
    air_icon = svg_icon("thermometer", 14)
    water_icon = svg_icon("waves", 14)

    forecast_html = ""
    for day in extended_forecast:
        slots_html = ""
        for s in day['slots']:
            slots_html += f"""
            <div class="forecast-grid forecast-row">
              <div style="display: flex; flex-direction: column; line-height: 1.2;">
                <span style="font-size: 14.5px; font-weight: 600; color: var(--text-main);">{s['label']}</span>
                <span style="font-size: 11px; color: var(--text-muted); font-weight: 500;">{s['sub_info']}</span>
              </div>
              <div style="display: flex; flex-direction: column; line-height: 1.2;">
                <span style="font-size: 14.5px; font-weight: 700; color: var(--text-main);">{s['surf_range']}</span>
                <span style="font-size: 11px; color: var(--text-muted); font-weight: 500;">{s['surf_desc']}</span>
              </div>
              <div style="display: flex; flex-direction: column; line-height: 1.2;">
                <span style="font-size: 14.5px; font-weight: 700; color: var(--text-main); white-space: nowrap;">{s['swell']}</span>
                <span style="font-size: 11px; color: var(--text-muted); font-weight: 500;">{s['swell_meta']} {s['swell_deg']}°</span>
              </div>
              <div style="display: flex; align-items: center; justify-content: space-between; gap: 6px;">
                <div style="display: flex; flex-direction: column; text-align: left; line-height: 1.2;">
                  <span style="font-size: 14.5px; font-weight: 700; color: var(--text-main);">{s['wind_val']}</span>
                  <span style="font-size: 11px; color: var(--text-muted); font-weight: 500;">{s['wind_desc']}</span>
                </div>
                <div style="display: flex; flex-direction: column; align-items: center; line-height: 1; min-width: 24px;">
                  <span class="arrow-lg" style="--deg: {s['wind_dir']}deg;">↓</span>
                  <span style="font-size: 9px; font-weight: 600; color: var(--text-muted); margin-top: 3px;">{s['wind_compass']}</span>
                </div>
              </div>
            </div>
            """
        forecast_html += f"""
        <div style="margin-bottom: 18px;">
          <h2 style="font-size: 12px; text-transform: uppercase; letter-spacing: 1px; color: var(--text-muted); margin: 0 0 2px 0;">{day['date']}</h2>
          <div class="forecast-grid forecast-header">
            <span>Time</span>
            <span>Surf</span>
            <span>Swell</span>
            <span>Wind</span>
          </div>
          {slots_html}
        </div>
        """

    sorted_spots = sorted(spot_commentary.items(), key=lambda x: x[1]['score_10'], reverse=True)

    commentary_html = ""
    for spot, data in sorted_spots:
        commentary_html += f"""
        <div style="padding: 12px 0; border-bottom: 1px solid var(--border-color);">
          <div style="display: flex; justify-content: space-between; align-items: center; margin-bottom: 4px;">
            <strong style="font-size: 15px; color: var(--text-main);">{spot}</strong>
            <span style="color: var(--text-main); line-height: 1;">{data['stars_html']}</span>
          </div>
          <p style="margin: 0; font-size: 13px; color: var(--text-secondary); line-height: 1.4;">{data['text']}</p>
        </div>
        """

    shared_css = """
  :root {
    --bg-color: #f8fafc;
    --card-bg: #ffffff;
    --text-main: #0f172a;
    --text-secondary: #334155;
    --text-muted: #64748b;
    --border-color: #e2e8f0;
    --shadow-color: #0f172a;
  }
  html[data-theme="dark"] {
    --bg-color: #000000;
    --card-bg: #121212;
    --text-main: #f8fafc;
    --text-secondary: #cbd5e1;
    --text-muted: #94a3b8;
    --border-color: #27272a;
    --shadow-color: #27272a;
  }
  * { box-sizing: border-box; }
  body { 
    font-family: 'DM Sans', -apple-system, sans-serif; 
    background: var(--bg-color); 
    color: var(--text-main); 
    margin: 0; 
    padding: 16px; 
    -webkit-font-smoothing: antialiased;
    transition: background-color 0.2s ease, color 0.2s ease;
  }
  .container { max-width: 650px; margin: 0 auto; }
  .top-bar { display: flex; justify-content: flex-end; align-items: center; margin-bottom: 4px; }
  .theme-switch-wrapper { display: flex; align-items: center; gap: 8px; font-size: 11px; font-weight: 700; text-transform: uppercase; letter-spacing: 0.5px; color: var(--text-muted); }
  .theme-switch { position: relative; display: inline-block; width: 40px; height: 22px; }
  .theme-switch input { opacity: 0; width: 0; height: 0; }
  .slider { position: absolute; cursor: pointer; top: 0; left: 0; right: 0; bottom: 0; background-color: #cbd5e1; transition: 0.2s; border-radius: 22px; border: 1.5px solid var(--text-main); }
  .slider:before { position: absolute; content: ""; height: 14px; width: 14px; left: 3px; bottom: 2.5px; background-color: #0f172a; transition: 0.2s; border-radius: 50%; }
  input:checked + .slider { background-color: #27272a; }
  input:checked + .slider:before { transform: translateX(17px); background-color: #f8fafc; }
  .logo-container { text-align: center; padding: 0; margin-bottom: 10px; }
  .logo-container img { width: 100%; max-height: 95px; object-fit: contain; margin: 0 auto; }
  .logo-light { display: block; }
  .logo-dark { display: none; }
  html[data-theme="dark"] .logo-light { display: none; }
  html[data-theme="dark"] .logo-dark { display: block; }
  .card { background: var(--card-bg); border: 2px solid var(--text-main); border-radius: 12px; padding: 16px 20px; margin-bottom: 16px; box-shadow: 4px 4px 0px var(--shadow-color); }
  h1 { font-size: 14px; margin-top: 0; margin-bottom: 12px; text-transform: uppercase; letter-spacing: 1.5px; font-weight: 700; color: var(--text-muted); }
  .metrics-4 { display: grid; grid-template-columns: repeat(2, 1fr); gap: 12px; }
  @media(min-width: 520px) { .metrics-4 { grid-template-columns: repeat(4, 1fr); } }
  .metric-box { background: var(--bg-color); border: 1.5px solid var(--border-color); padding: 14px 8px; border-radius: 8px; text-align: center; display: flex; flex-direction: column; justify-content: space-between; }
  .metric-box span.lbl { font-size: 11px; text-transform: uppercase; letter-spacing: 0.5px; color: var(--text-muted); font-weight: 700; }
  .metric-box .val { font-size: 17px; font-weight: 800; margin-top: 6px; color: var(--text-main); line-height: 1.2; }
  .metric-box .sub { font-size: 11px; font-weight: 600; color: var(--text-muted); margin-top: 3px; }
  .arrow { display: inline-block; font-size: 14px; margin-left: 2px; transform: rotate(var(--deg)); }
  .arrow-lg { display: inline-block; font-size: 22px; line-height: 1; transform: rotate(var(--deg)); }
  .tide-ic svg { width: 1em; height: 1em; vertical-align: top; }
  .forecast-grid { display: grid; grid-template-columns: 0.8fr 1fr 1.3fr minmax(88px, 0.8fr); align-items: center; gap: 6px; padding: 8px 4px; }
  .forecast-header { font-size: 10px; text-transform: uppercase; letter-spacing: 0.5px; color: var(--text-muted); font-weight: 700; padding-bottom: 4px; border-bottom: 1px solid var(--border-color); }
  .forecast-row { border-bottom: 1px solid var(--border-color); font-size: 13px; }
  .forecast-row:last-child { border-bottom: none; }
  .weather-grid { display: grid; grid-template-columns: repeat(3, 1fr); gap: 8px; }
  .weather-box { background: var(--bg-color); border: 1.5px solid var(--border-color); padding: 12px 10px; border-radius: 8px; font-size: 14px; }
  .weather-box > span { display: block; font-size: 11px; color: var(--text-muted); text-transform: uppercase; font-weight: 600; margin-bottom: 2px; }
  .weather-box strong { font-size: 14px; color: var(--text-main); }
    """

    # --- 1. DETAILED VIEW (dist/index.html) ---
    html_detailed = f"""<!DOCTYPE html>
<html lang="en" data-theme="light">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>North Devon Surf Conditions</title>
<link rel="icon" type="image/svg+xml" href="data:image/svg+xml,<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 64 64'><rect width='64' height='64' rx='14' fill='white'/><g fill='none' stroke='%230f172a' stroke-width='6' stroke-linecap='round' stroke-linejoin='round'><path d='{LOGO_CREST}'/><path d='{LOGO_WATER}'/></g></svg>">
<link rel="apple-touch-icon" href="apple-touch-icon.png">
<link href="https://fonts.googleapis.com/css2?family=DM+Sans:ital,opsz,wght@0,9..40,100..1000;1,9..40,100..1000&display=swap" rel="stylesheet">
<script>
  (function () {{
    var t = null;
    try {{ t = localStorage.getItem('jsf-theme'); }} catch (e) {{}}
    if (!t) t = (window.matchMedia && window.matchMedia('(prefers-color-scheme: dark)').matches) ? 'dark' : 'light';
    document.documentElement.setAttribute('data-theme', t);
  }})();
</script>
<style>{shared_css}</style>
</head>
<body>
  <div class="container">
    <div class="top-bar">
      <div class="theme-switch-wrapper">
        <span title="Light mode">{svg_icon("sun", 16)}</span>
        <label class="theme-switch" aria-label="Toggle Dark Mode">
          <input type="checkbox" id="theme-toggle">
          <span class="slider"></span>
        </label>
        <span title="Dark mode">{svg_icon("moon", 16)}</span>
      </div>
    </div>

    <div class="logo-container">
      <img src="jsf_logo.png" alt="Jimbo's Surf Forecast" class="logo-light">
      <img src="jsf_logo_white.png" alt="Jimbo's Surf Forecast" class="logo-dark">
    </div>

    <div class="card">
      <div style="display: flex; justify-content: space-between; align-items: baseline;">
        <h1>Live Surf Report</h1>
        <span style="font-size: 11px; color: var(--text-muted); font-weight: 500;">as of {update_timestamp}</span>
      </div>
      <div class="metrics-4">
        <div class="metric-box">
          <span class="lbl">Primary Swell</span>
          <div class="val">{swell_data['height']}ft @ {swell_data['period']}s</div>
          <div class="sub">{swell_data['energy']} kW/m</div>
        </div>
        <div class="metric-box">
          <span class="lbl">Predicted Surf</span>
          <div class="val">{surf_proj['range']}</div>
          <div class="sub">{surf_proj['desc']}</div>
        </div>
        <div class="metric-box">
          <span class="lbl">Swell Direction</span>
          <div class="val">{swell_data['dir']}° <span class="arrow" style="--deg: {swell_data['dir']}deg; font-size: 19px; vertical-align: -1px;">↓</span></div>
          <div class="sub">Optimum: {OPTIMUM_SWELL_DIR}°</div>
        </div>
        <div class="metric-box">
          <span class="lbl">Wind <span style="text-transform: none;">(mph)</span></span>
          <div class="val">{wind_data['speed']}–{wind_data['gust']} <span class="arrow" style="--deg: {wind_data['dir']}deg; font-size: 19px; vertical-align: -1px;">↓</span></div>
          <div class="sub">{wind_alignment_live}</div>
        </div>
      </div>
    </div>

    <div class="card">
      <h1>Weather & Tide</h1>
      <div class="weather-grid" style="margin-bottom: 12px;">
        <div class="weather-box">
          <span>Weather</span>
          <strong title="{weather_name}" aria-label="{weather_name}" style="display: block; line-height: 1;">{weather_icon_html}</strong>
        </div>
        <div class="weather-box">
          <span>Temps</span>
          <strong style="white-space: nowrap; display: block; margin-top: 5px;"><span title="Air">{air_icon} {weather_env['air_temp']}°</span> <span title="Water" style="margin-left: 6px;">{water_icon} {weather_env['water_temp']}°</span></strong>
        </div>
        <div class="weather-box">
          <span>Daylight</span>
          <strong style="white-space: nowrap; display: block; margin-top: 5px;">{first_light} / {last_light}</strong>
        </div>
      </div>
      <div class="weather-box" style="width: 100%;">
        <span>Tides &amp; Sunset</span>
        <div style="display: flex; justify-content: space-between; margin-top: 8px; gap: 0; container-type: inline-size; --n: {len(timeline_events) or 1};">
          {timeline_nodes_html}
        </div>
      </div>
    </div>

    <div class="card">
      <h1>3-day forecast</h1>
      {forecast_html}
    </div>

    <div class="card">
      <h1>Recommended Break</h1>
      {commentary_html}
    </div>
  </div>

  <script>
    const toggle = document.getElementById('theme-toggle');
    const htmlEl = document.documentElement;
    toggle.checked = (htmlEl.getAttribute('data-theme') === 'dark');

    toggle.addEventListener('change', () => {{
      const nextTheme = toggle.checked ? 'dark' : 'light';
      htmlEl.setAttribute('data-theme', nextTheme);
      try {{ localStorage.setItem('jsf-theme', nextTheme); }} catch (e) {{}}
    }});
  </script>
</body>
</html>"""
    
    with open("dist/index.html", "w", encoding="utf-8") as f:
        f.write(html_detailed)


EINK_W, EINK_H = 1448, 1072  # Paperwhite 4 screen (300 ppi) in landscape

EINK_CSS = """
* { box-sizing: border-box; margin: 0; padding: 0; }
html, body { width: 1448px; height: 1072px; overflow: hidden; background: #fff; color: #000;
  font-family: 'DM Sans', Helvetica, Arial, sans-serif; -webkit-font-smoothing: antialiased; }
.frame { width: 1448px; height: 1072px; padding: 20px 24px; display: grid;
  grid-template-rows: 214px 168px 1fr; gap: 14px; }
.sec-head { display: flex; justify-content: space-between; align-items: center; height: 46px; padding-bottom: 6px; }
.sec-head h1 { font-size: 36px; font-weight: 900; letter-spacing: 2px; text-transform: uppercase; display: flex; align-items: center; gap: 12px; }
.sec-head span { font-size: 26px; font-weight: 700; }
.box { border: 3px solid #000; border-radius: 16px; padding: 12px 16px; box-shadow: 6px 6px 0 #000; background: #fff; }
.lbl { font-size: 22px; font-weight: 900; letter-spacing: 1.5px; text-transform: uppercase; }
.live { display: grid; grid-template-columns: repeat(4, 1fr); gap: 14px; }
.live .box { text-align: center; display: flex; flex-direction: column; justify-content: center; gap: 4px; height: 168px; }
.live .val { font-size: 54px; font-weight: 900; line-height: 1.05; white-space: nowrap; }
.live .sub { font-size: 25px; font-weight: 700; color: #222; }
.ar { display: inline-block; transform: rotate(var(--deg)); line-height: 1; }
.wt { display: grid; grid-template-columns: 560px 1fr; gap: 14px; }
.wx { display: grid; grid-template-columns: 1fr 1.25fr 1.35fr; padding: 0; }
.wx > div { padding: 12px 10px; text-align: center; display: flex; flex-direction: column; align-items: center; }
.wx .vals { flex: 1; display: flex; flex-direction: column; justify-content: center; align-items: flex-start; gap: 4px; }
.wx > div + div { border-left: 3px solid #000; }
.wx .v { font-size: 40px; font-weight: 900; white-space: nowrap; display: flex; align-items: center; gap: 8px; line-height: 1.1; }
.tide { display: flex; flex-direction: column; }
.tide .row { display: flex; justify-content: space-between; margin-top: 4px; }
.tn { flex: 1; text-align: center; }
.tn .tt { font-size: var(--tfs, 36px); font-weight: 900; white-space: nowrap; line-height: 1.1; }
.tn .ti { line-height: 1; margin-top: 4px; }
.tn.sun .tt { font-weight: 700; color: #222; }
.bottom { display: grid; grid-template-columns: 930px 1fr; gap: 14px; min-height: 0; }
.fc { display: flex; flex-direction: column; }
.fc .grp { display: flex; flex-direction: column; flex-basis: 0; min-height: 0; }
.fc .rows { flex: 1; display: flex; flex-direction: column; }
.fc .day { align-self: flex-start; background: #000; color: #fff; font-size: 22px; font-weight: 900; letter-spacing: 1.5px; text-transform: uppercase; padding: 3px 16px; border-radius: 20px; margin: 8px 0 2px; }
.fr { display: grid; grid-template-columns: 90px 118px 1fr 125px 175px 168px; align-items: center; gap: 8px;
  padding: 2px 0; border-top: 2px solid #ccc; font-size: var(--fs, 28px); flex: 1; }
.rows .fr:first-child { border-top: none; }
.fr .wc { display: flex; align-items: center; gap: 6px; }
.fr .wd { display: flex; align-items: center; gap: 12px; white-space: nowrap; }
.fr.hdr { flex: none; border-top: none; font-size: 20px; font-weight: 900; letter-spacing: 1.5px; text-transform: uppercase; padding: 2px 0 0; }
.fr b { font-weight: 900; }
.fr b.ft { font-weight: 500; font-size: calc(var(--fs, 28px) * 0.86); color: #444; }
.fr i { font-style: normal; font-weight: 700; font-size: calc(var(--fs, 28px) * 0.82); color: #222; }
.rec { display: flex; flex-direction: column; }
.rec .spot { flex: 1 1 auto; display: flex; flex-direction: column; justify-content: center; padding: 10px 0; border-top: 2px solid #ccc; }
.rec .srow { display: flex; justify-content: space-between; align-items: center; }
.rec .desc { margin-top: 8px; font-size: 22px; font-weight: 500; line-height: 1.28; color: #111;
  display: -webkit-box; -webkit-line-clamp: 7; -webkit-box-orient: vertical; overflow: hidden; }
.rec .spot:first-of-type { border-top: none; }
.rec .name { font-size: 32px; font-weight: 900; line-height: 1.1; }
.rec .stars { white-space: nowrap; }
"""


def generate_eink(swell_data, surf_proj, wind_data, tide_timeline, weather_env, spot_commentary,
                  extended_forecast, update_timestamp):
    """Fixed-size landscape page for the e-ink frame. Rendered to a PNG for the Kindle."""
    os.makedirs("dist", exist_ok=True)

    def arrow(deg, size):
        return f'<span class="ar" style="--deg: {deg}deg; font-size: {size}px;">↓</span>'

    # tide row: the icon size steps down when a long day has more nodes
    n_nodes = len(tide_timeline) + 2
    isz = 56 if n_nodes <= 7 else 50 if n_nodes == 8 else 44
    events = [
        {"label": weather_env["sunrise"], "icon": svg_icon("sunrise", isz), "tide": False, "mins": time_to_mins(weather_env["sunrise"])},
        {"label": weather_env["sunset"], "icon": svg_icon("sunset", isz), "tide": False, "mins": time_to_mins(weather_env["sunset"])},
    ]
    for t in tide_timeline:
        events.append({"label": t["raw_time"], "icon": tide_arrow_svg(t["arrow"], isz), "tide": True, "mins": t["mins"]})
    events.sort(key=lambda e: e["mins"])
    tfs = 36 if len(events) <= 7 else 34 if len(events) == 8 else 32  # time size steps down with more nodes
    nodes = "".join(
        f'<div class="tn{"" if e["tide"] else " sun"}"><div class="tt">{e["label"]}</div><div class="ti">{e["icon"]}</div></div>'
        for e in events
    )
    if not tide_timeline:
        nodes += '<div class="tn"><div class="tt" style="font-size: 24px;">Tide data unavailable</div></div>'

    def temp_txt(slot):
        return f'{slot["temp_val"]}°' if slot.get("temp_val") is not None else "–"

    # forecast: first two days. The row count changes through the day (6 to 10), so the
    # rows stretch to fill the box and the text size steps down as the table gets longer.
    days = extended_forecast[:2]
    n_rows = sum(len(d["slots"]) for d in days) or 1
    fs = 34 if n_rows <= 6 else 31 if n_rows <= 8 else 29 if n_rows == 9 else 27
    fc = ""
    for day in days:
        rows = "".join(
            f'<div class="fr"><b class="ft">{s["label"]}</b>'
            f'<b>{s["surf_range"]}</b><i>{s["surf_desc"]}</i>'
            f'<span class="wc"><b>{temp_txt(s)}</b>{wmo_svg(s["code"], round(fs * 1.2))}</span>'
            f'<b>{s["swell"]}</b>'
            f'<span class="wd"><b>{s["wind_val"]}</b>{arrow(s["wind_dir"], fs + 2)}</span></div>'
            for s in day["slots"]
        )
        fc += (f'<div class="grp" style="flex-grow: {len(day["slots"]) + 0.9};">'
               f'<div class="day">{day["date"]}</div><div class="rows">{rows}</div></div>')

    spots = sorted(spot_commentary.items(), key=lambda x: x[1]["score_10"], reverse=True)
    # Descriptions for the top picks, as many as fit in the box (max 3). Heights are estimated
    # from the text length (about 38 characters per line) and always include the top pick.
    budget = 205
    with_desc, shown = set(), set()
    for i, (name, d) in enumerate(spots[:3]):
        text = d.get("text") or ""
        cost = 8 + math.ceil(len(text) / 38) * 28.5 if text else 0
        if text and text not in shown and (i == 0 or cost <= budget):
            with_desc.add(i)
            shown.add(text)
            budget -= cost
        elif i > 0:
            break  # keep descriptions to an unbroken run from the top
    rec = ""
    for i, (name, d) in enumerate(spots):
        desc = f'<div class="desc">{d["text"]}</div>' if i in with_desc else ""
        rec += (f'<div class="spot"><div class="srow"><div class="name">{name.split(" (")[0]}</div>'
                f'<div class="stars">{score_to_stars_html(d["score_10"], 30)}</div></div>{desc}</div>')

    wind_text = f'{get_wind_alignment(wind_data["dir"])} · {deg_to_compass(wind_data["dir"])}'
    html = f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="UTF-8">
<title>E-Ink Surf Frame, North Devon</title>
<link href="https://fonts.googleapis.com/css2?family=DM+Sans:wght@500;700;900&display=swap" rel="stylesheet">
<style>{EINK_CSS}</style></head>
<body><div class="frame">
  <div>
    <div class="sec-head"><h1>{wave_logo(44)} Jimbo's Surf Forecast</h1><span>updated {update_timestamp}</span></div>
    <div class="live">
      <div class="box"><span class="lbl">Predicted Surf</span>
        <div class="val">{surf_proj['range']}</div><div class="sub">{surf_proj['desc']}</div></div>
      <div class="box"><span class="lbl">Primary Swell</span>
        <div class="val">{swell_data['height']}ft @ {swell_data['period']}s</div><div class="sub">{swell_data['energy']} kW/m</div></div>
      <div class="box"><span class="lbl">Swell Direction</span>
        <div class="val">{swell_data['dir']}° {arrow(swell_data['dir'], 54)}</div><div class="sub">Optimum: {OPTIMUM_SWELL_DIR}°</div></div>
      <div class="box"><span class="lbl">Wind (mph)</span>
        <div class="val">{wind_data['speed']}–{wind_data['gust']} {arrow(wind_data['dir'], 54)}</div><div class="sub">{wind_text}</div></div>
    </div>
  </div>
  <div class="wt">
    <div class="box wx">
      <div><span class="lbl">Weather</span><div class="vals" style="align-items: center;">{wmo_svg(weather_env.get('code'), 84)}</div></div>
      <div><span class="lbl">Temps</span><div class="vals">
        <span class="v">{svg_icon('thermometer', 38)}{weather_env['air_temp']}°</span>
        <span class="v">{svg_icon('waves', 38)}{weather_env['water_temp']}°</span></div></div>
      <div><span class="lbl">Daylight</span><div class="vals">
        <span class="v">{svg_icon('sun', 38)}{weather_env['first_light']}</span>
        <span class="v">{svg_icon('moon', 38)}{weather_env['last_light']}</span></div></div>
    </div>
    <div class="box tide" style="--tfs: {tfs}px;"><span class="lbl">Tides &amp; Sunset</span><div class="row">{nodes}</div></div>
  </div>
  <div class="bottom">
    <div class="box fc" style="--fs: {fs}px;"><div class="fr hdr"><span>Time</span><span>Surf</span><span>Quality</span><span>Weather</span><span>Swell</span><span>Wind</span></div>{fc}</div>
    <div class="box rec"><div class="lbl" style="margin-bottom: 6px;">Recommended Break</div>{rec}</div>
  </div>
</div></body></html>"""
    with open("dist/eink.html", "w", encoding="utf-8") as f:
        f.write(html)


def write_forecast_json(now, swell, surf_proj, wind, tide_timeline, weather_env, spot_commentary, extended_forecast, update_timestamp):
    """Compact data file for phone widgets (dist/forecast.json). Never breaks the main build."""
    try:
        tide_types = {"↑": "High", "↓": "Low", "↗": "Rising", "↘": "Falling"}
        slots = []
        for day in extended_forecast:
            for sl in day["slots"]:
                slots.append({
                    "day": day["date"].split(",")[0][:3],
                    "time": sl["label"],
                    "surf": sl["surf_range"],
                    "quality": sl["surf_desc"],
                    "swell": sl["swell"],
                    "wind": sl["wind_val"],
                    "wind_compass": sl["wind_compass"],
                    "wind_alignment": sl["wind_desc"],
                    "temp": sl["temp_val"],
                })
        spots = sorted(
            ({"name": name.split(" (")[0], "score": res["score_10"], "text": res["text"]}
             for name, res in spot_commentary.items()),
            key=lambda x: -x["score"],
        )
        data = {
            "updated": update_timestamp,
            "updated_iso": now.isoformat(),
            "now": {
                "surf": surf_proj["range"],
                "quality": surf_proj["desc"],
                "swell_ft": swell["height"],
                "swell_period": swell["period"],
                "swell_dir": swell["dir"],
                "swell_kw": swell["energy"],
                "wind_speed": wind["speed"],
                "wind_gust": wind["gust"],
                "wind_dir": wind["dir"],
                "wind_compass": deg_to_compass(wind["dir"]),
                "wind_alignment": get_wind_alignment(wind["dir"]),
                "weather": weather_env["condition"],
                "air_temp": weather_env["air_temp"],
                "water_temp": weather_env["water_temp"],
            },
            "sun": {k: weather_env.get(k) for k in ("sunrise", "sunset", "first_light", "last_light")},
            "tides": [{"time": t["raw_time"], "type": tide_types.get(t["arrow"], "")} for t in tide_timeline],
            "forecast": slots,
            "spots": spots,
        }
        with open(Path("dist") / "forecast.json", "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=1)
    except Exception as exc:  # the widget file is a bonus, never fail the site over it
        log.warning("Could not write forecast.json: %s", exc)


def main():
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    now = get_uk_time()

    marine, weather, daily = fetch_forecast()
    cond = read_conditions(marine, weather, now)
    if cond is None:
        raise RuntimeError("Forecast has no usable values for the current hour; keeping the previous page.")

    sun = get_sun_times(daily, now.date())
    extremes = fetch_tide_extremes(now)
    tide_timeline = tide_timeline_for_day(
        extremes, now.date(), max(0, time_to_mins(sun["first_light"]) - 60), min(1439, time_to_mins(sun["last_light"]) + 60)
    )
    extended_forecast = build_extended_forecast(marine, weather, now)

    swell_ft = round(cond["swell_ft"], 1)
    swell_dir = round(cond["swell_dir"])
    swell_period = round(cond["period"])
    wind_spd = round(cond["wind"])
    wind_gust = round(cond["gust"])
    wind_dir = round(cond["wind_dir"])

    surf_range, surf_desc = calculate_projected_surf(swell_ft, swell_period, swell_dir, wind_spd, wind_dir)

    swell = {
        "height": swell_ft,
        "dir": swell_dir,
        "period": swell_period,
        "energy": wave_power_kw(swell_ft, swell_period),
    }
    # Top box shows the cleanliness rating only ("Ankle–Knee • Clean" -> "Clean")
    surf_proj = {"range": surf_range, "desc": cleanliness_only(surf_desc)}
    wind = {"speed": wind_spd, "gust": wind_gust, "dir": wind_dir}
    weather_env = {
        "condition": wmo_name(cond["code"]),
        "code": cond["code"],
        "air_temp": round(cond["air_temp"]) if cond["air_temp"] is not None else "–",
        "water_temp": round(cond["water_temp"]) if cond["water_temp"] is not None else "–",
        **sun,
    }

    spot_commentary = generate_spot_commentary(swell_ft, swell_dir, swell_period, wind_spd, wind_dir)
    update_timestamp = now.strftime("%d %b %H:%M")

    generate_microsite(swell, surf_proj, wind, tide_timeline, weather_env, spot_commentary, extended_forecast, update_timestamp)
    generate_eink(swell, surf_proj, wind, tide_timeline, weather_env, spot_commentary, extended_forecast, update_timestamp)
    write_logo_svg()
    write_forecast_json(now, swell, surf_proj, wind, tide_timeline, weather_env, spot_commentary, extended_forecast, update_timestamp)
    log.info("Generated dist/index.html, dist/eink.html and dist/forecast.json (%s)", update_timestamp)


if __name__ == "__main__":
    main()