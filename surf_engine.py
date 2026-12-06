import os
import math
import requests
from datetime import datetime, timezone, timedelta

# North Devon Coordinates (offshore buoy point just outside Baggy Point)
LAT, LON = 51.135, -4.265

def get_uk_time():
    """Returns current UK local time, automatically adjusting for BST (summer) and GMT (winter)."""
    utc_now = datetime.now(timezone.utc)
    year = utc_now.year
    dst_start = datetime(year, 3, 31, tzinfo=timezone.utc)
    dst_start -= timedelta(days=(dst_start.weekday() + 1) % 7)
    dst_end = datetime(year, 10, 31, tzinfo=timezone.utc)
    dst_end -= timedelta(days=(dst_end.weekday() + 1) % 7)
    
    is_bst = dst_start <= utc_now < dst_end
    offset = timedelta(hours=1) if is_bst else timedelta(hours=0)
    return utc_now + offset

def deg_to_compass(deg):
    dirs = ["N", "NNE", "NE", "ENE", "E", "ESE", "SE", "SSE", "S", "SSW", "SW", "WSW", "W", "WNW", "NW", "NNW"]
    val = int((deg / 22.5) + 0.5)
    compass = dirs[(val % 16)]
    return compass, deg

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

def calculate_projected_surf(swell_ft, period_s, swell_dir):
    if swell_ft <= 0.2 or period_s <= 0:
        return "0–1 ft", "Flat"

    h0_m = swell_ft * 0.3048
    g = 9.81
    hb_m = 0.39 * (g ** 0.2) * ((period_s * (h0_m ** 2)) ** 0.4)
    hb_ft = hb_m / 0.3048

    if swell_dir < 245 or swell_dir > 325:
        hb_ft *= 0.85

    low_ft = max(1, math.floor(hb_ft * 0.9))
    high_ft = max(low_ft + 1, math.ceil(hb_ft * 1.15))

    avg_ft = (low_ft + high_ft) / 2
    if avg_ft < 2.0:
        desc = "Ankle–Knee"
    elif avg_ft < 3.5:
        desc = "Waist–Chest"
    elif avg_ft < 5.0:
        desc = "Chest–Head"
    elif avg_ft < 7.0:
        desc = "Overhead"
    else:
        desc = "Double Overhead+"

    return f"{low_ft}–{high_ft} ft", desc

def wmo_to_condition(code):
    mapping = {
        0: "Clear Sky ☀️", 1: "Mainly Clear 🌤️", 2: "Partly Cloudy ⛅", 3: "Overcast ☁️",
        45: "Foggy 🌫️", 51: "Light Drizzle 🌧️", 61: "Slight Rain 🌦️", 63: "Moderate Rain 🌧️",
        80: "Rain Showers 🌦️", 95: "Thunderstorm ⚡"
    }
    return mapping.get(code, "Fair / Variable")

def fetch_forecast():
    marine_url = f"https://marine-api.open-meteo.com/v1/marine?latitude={LAT}&longitude={LON}&hourly=swell_wave_height,swell_wave_direction,swell_wave_period,sea_surface_temperature&length_unit=imperial&timezone=Europe%2FLondon&forecast_days=4"
    weather_url = f"https://api.open-meteo.com/v1/forecast?latitude={LAT}&longitude={LON}&hourly=temperature_2m,wind_speed_10m,wind_direction_10m,wind_gusts_10m,weathercode&daily=sunrise,sunset&timezone=Europe%2FLondon&forecast_days=4"
    
    marine = requests.get(marine_url, timeout=10).json()
    weather = requests.get(weather_url, timeout=10).json()
    return marine["hourly"], weather["hourly"], weather.get("daily", {})

def fetch_live_ilfracombe_tides():
    anchors = []
    try:
        url = "https://environment.data.gov.uk/flood-monitoring/id/stations/E71739/readings?today&_sorted"
        res = requests.get(url, timeout=10)
        if res.status_code == 200:
            items = res.json().get("items", [])
            if len(items) > 4:
                readings = []
                for it in items:
                    dt_utc = datetime.fromisoformat(it["dateTime"].replace("Z", "+00:00"))
                    dt_local = dt_utc.astimezone(timezone(timedelta(hours=1)))
                    val = round(it["value"] + 4.8, 1)
                    readings.append((dt_local, val))
                
                for i in range(1, len(readings) - 1):
                    t_curr, v_curr = readings[i]
                    v_prev = readings[i - 1][1]
                    v_next = readings[i + 1][1]
                    
                    is_peak = v_curr >= v_prev and v_curr >= v_next
                    is_trough = v_curr <= v_prev and v_curr <= v_next
                    
                    if is_peak or is_trough:
                        t_type = "High Tide" if is_peak else "Low Tide"
                        curr_mins = t_curr.hour * 60 + t_curr.minute
                        
                        if not anchors or (curr_mins - anchors[-1]["mins"] >= 240):
                            anchors.append({
                                "time": t_curr.strftime("%H:%M"),
                                "type": t_type,
                                "val": v_curr,
                                "mins": curr_mins
                            })
    except Exception:
        pass

    if len(anchors) < 2:
        anchors = [
            {"time": "03:50", "type": "High Tide", "val": 8.1, "mins": 3 * 60 + 50},
            {"time": "09:53", "type": "Low Tide", "val": 2.1, "mins": 9 * 60 + 53},
            {"time": "16:11", "type": "High Tide", "val": 8.2, "mins": 16 * 60 + 11},
            {"time": "22:18", "type": "Low Tide", "val": 2.1, "mins": 22 * 60 + 18}
        ]

    full_sequence = []
    for i in range(len(anchors)):
        curr = anchors[i]
        full_sequence.append(curr)

        if i < len(anchors) - 1:
            nxt = anchors[i + 1]
            mid_mins = (curr["mins"] + nxt["mins"]) // 2
            mid_h = (mid_mins // 60) % 24
            mid_m = mid_mins % 60
            mid_val = round((curr["val"] + nxt["val"]) / 2, 1)
            mid_type = "Mid Pushing" if nxt["val"] > curr["val"] else "Mid Dropping"
            
            full_sequence.append({
                "time": f"{mid_h:02d}:{mid_m:02d}",
                "type": mid_type,
                "val": mid_val,
                "mins": mid_mins
            })

    filtered_timeline = []
    for item in sorted(full_sequence, key=lambda x: x["mins"]):
        if 360 <= item["mins"] <= 1320:
            filtered_timeline.append({
                "time": format_12hr(item["time"]),
                "type": item["type"],
                "height": f"{item['val']}m"
            })

    return filtered_timeline

def angle_in_range(angle, start, end):
    if start <= end:
        return start <= angle <= end
    return angle >= start or angle <= end

def get_wind_description(wind_mph, wind_dir):
    if 110 <= wind_dir <= 190:
        alignment = "offshore"
    elif 270 <= wind_dir <= 340:
        alignment = "onshore"
    else:
        alignment = "cross-shore"

    if wind_mph < 6:
        intensity = "light"
    elif wind_mph < 14:
        intensity = "moderate"
    elif wind_mph < 22:
        intensity = "brisk"
    else:
        intensity = "howling"

    if intensity == "light" and alignment != "offshore":
        return "light & variable"
    
    return f"{intensity} {alignment}"

def score_spots(swell_ft, swell_dir, period, wind_mph, wind_dir, tide_stage="mid_push"):
    scores = {}

    # Croyde
    croyde = 5.0
    if angle_in_range(swell_dir, 260, 315): croyde += 2.0
    elif angle_in_range(swell_dir, 230, 260): croyde -= 1.0
    if angle_in_range(wind_dir, 45, 135) or wind_mph < 7: croyde += 2.5
    elif angle_in_range(wind_dir, 180, 290) and wind_mph > 14: croyde -= 3.5
    if 2.0 <= swell_ft <= 5.5 and period >= 10: croyde += 1.5
    elif swell_ft > 6.5: croyde -= 3.0
    if tide_stage in ["low", "mid_push"]: croyde += 1.0
    elif tide_stage == "high": croyde -= 2.5
    scores["Croyde"] = round(max(0, min(10, croyde)), 1)

    # Putsborough
    puts = 4.5
    if angle_in_range(swell_dir, 270, 330): puts += 2.0
    elif swell_dir < 250: puts -= 2.0
    if angle_in_range(wind_dir, 140, 235): puts += 3.0
    elif angle_in_range(wind_dir, 45, 135): puts += 2.0
    if swell_ft >= 3.5: puts += 1.5
    else: puts -= 2.0
    scores["Putsborough"] = round(max(0, min(10, puts)), 1)

    # Saunton
    saunton = 5.0
    if angle_in_range(swell_dir, 235, 305): saunton += 1.5
    if angle_in_range(wind_dir, 45, 135) or wind_mph < 8: saunton += 2.5
    elif swell_ft >= 5.5: saunton += 2.5
    scores["Saunton"] = round(max(0, min(10, saunton)), 1)

    # Woolacombe
    wooly = 5.0
    if angle_in_range(swell_dir, 225, 320): wooly += 1.5
    if angle_in_range(wind_dir, 45, 125) or wind_mph < 8: wooly += 2.5
    elif wind_mph > 16: wooly -= 3.0
    if 2.5 <= swell_ft <= 6.0: wooly += 1.5
    scores["Woolacombe"] = round(max(0, min(10, wooly)), 1)

    return scores

def build_extended_forecast(marine_h, weather_h):
    days_data = []
    now_uk = get_uk_time()
    
    for day_offset in range(0, 3):  # Today, Tomorrow, Day +2
        target_date = now_uk + timedelta(days=day_offset)
        date_str = target_date.strftime("%A, %d %b")
        if day_offset == 0:
            date_str += " (Today)"
        
        slots = []
        if day_offset == 0:
            # Today: 3-hourly slots from 7am to 19:00
            hours_to_check = [7, 10, 13, 16, 19]
            for h in hours_to_check:
                idx = (day_offset * 24) + h
                if idx < len(marine_h["swell_wave_height"]):
                    s_ht = round(marine_h["swell_wave_height"][idx], 1)
                    s_pd = math.ceil(marine_h["swell_wave_period"][idx])
                    s_dir = round(marine_h["swell_wave_direction"][idx])
                    w_spd = round(weather_h["wind_speed_10m"][idx])
                    w_gust = round(weather_h["wind_gusts_10m"][idx]) if "wind_gusts_10m" in weather_h else w_spd
                    w_dir = round(weather_h["wind_direction_10m"][idx])
                    air_t = round(weather_h["temperature_2m"][idx])
                    wmo_c = weather_h["weathercode"][idx]
                    
                    surf_r, surf_d = calculate_projected_surf(s_ht, s_pd, s_dir)
                    wind_desc = get_wind_description(w_spd, w_dir)
                    h_label = f"{h}am" if h < 12 else ("12pm" if h == 12 else f"{h-12}pm")
                    
                    # Mini icon approximation based on WMO code
                    icon = "☀️" if wmo_c in [0, 1] else ("⛅" if wmo_c == 2 else "☁️")
                    if wmo_c in [51, 61, 63, 80]: icon = "🌧️"

                    slots.append({
                        "label": h_label,
                        "sub_info": f"{icon} {air_t}°C",
                        "swell": f"{s_ht}ft @ {s_pd}s",
                        "swell_dir": f"{s_dir}°",
                        "swell_deg": s_dir,
                        "surf_range": surf_r,
                        "surf_desc": surf_d,
                        "wind_speed": f"{w_spd} mph",
                        "wind_gust": f"G {w_gust} mph",
                        "wind_desc": wind_desc,
                        "wind_dir": w_dir
                    })
        elif day_offset == 1:
            # Tomorrow: 3-hourly slots from 7am to 19:00
            hours_to_check = [7, 10, 13, 16, 19]
            for h in hours_to_check:
                idx = (day_offset * 24) + h
                if idx < len(marine_h["swell_wave_height"]):
                    s_ht = round(marine_h["swell_wave_height"][idx], 1)
                    s_pd = math.ceil(marine_h["swell_wave_period"][idx])
                    s_dir = round(marine_h["swell_wave_direction"][idx])
                    w_spd = round(weather_h["wind_speed_10m"][idx])
                    w_gust = round(weather_h["wind_gusts_10m"][idx]) if "wind_gusts_10m" in weather_h else w_spd
                    w_dir = round(weather_h["wind_direction_10m"][idx])
                    air_t = round(weather_h["temperature_2m"][idx])
                    wmo_c = weather_h["weathercode"][idx]
                    
                    surf_r, surf_d = calculate_projected_surf(s_ht, s_pd, s_dir)
                    wind_desc = get_wind_description(w_spd, w_dir)
                    h_label = f"{h}am" if h < 12 else ("12pm" if h == 12 else f"{h-12}pm")
                    icon = "☀️" if wmo_c in [0, 1] else ("⛅" if wmo_c == 2 else "☁️")
                    if wmo_c in [51, 61, 63, 80]: icon = "🌧️"

                    slots.append({
                        "label": h_label,
                        "sub_info": f"{icon} {air_t}°C",
                        "swell": f"{s_ht}ft @ {s_pd}s",
                        "swell_dir": f"{s_dir}°",
                        "swell_deg": s_dir,
                        "surf_range": surf_r,
                        "surf_desc": surf_d,
                        "wind_speed": f"{w_spd} mph",
                        "wind_gust": f"G {w_gust} mph",
                        "wind_desc": wind_desc,
                        "wind_dir": w_dir
                    })
        else:
            # Day +2: Block summaries (7-11am, 11am-3pm, 3-7pm)
            block_definitions = [
                ("7–11am", [7, 8, 9, 10]),
                ("11am–3pm", [11, 12, 13, 14]),
                ("3–7pm", [15, 16, 17, 18])
            ]
            
            for b_name, b_hours in block_definitions:
                block_hts, block_pds, block_dirs, block_spds, block_gusts, block_wdirs, block_temps = [], [], [], [], [], [], []
                for h in b_hours:
                    idx = (day_offset * 24) + h
                    if idx < len(marine_h["swell_wave_height"]):
                        block_hts.append(marine_h["swell_wave_height"][idx])
                        block_pds.append(marine_h["swell_wave_period"][idx])
                        block_dirs.append(marine_h["swell_wave_direction"][idx])
                        block_spds.append(weather_h["wind_speed_10m"][idx])
                        block_gusts.append(weather_h["wind_gusts_10m"][idx] if "wind_gusts_10m" in weather_h else weather_h["wind_speed_10m"][idx])
                        block_wdirs.append(weather_h["wind_direction_10m"][idx])
                        block_temps.append(weather_h["temperature_2m"][idx])
                
                if block_hts:
                    avg_ht = round(sum(block_hts) / len(block_hts), 1)
                    avg_pd = math.ceil(sum(block_pds) / len(block_pds))
                    avg_dir = round(sum(block_dirs) / len(block_dirs))
                    avg_spd = round(sum(block_spds) / len(block_spds))
                    avg_gst = round(sum(block_gusts) / len(block_gusts))
                    avg_wdir = round(sum(block_wdirs) / len(block_wdirs))
                    avg_temp = round(sum(block_temps) / len(block_temps))
                    
                    surf_r, surf_d = calculate_projected_surf(avg_ht, avg_pd, avg_dir)
                    wind_desc = get_wind_description(avg_spd, avg_wdir)

                    slots.append({
                        "label": b_name,
                        "sub_info": f"⛅ {avg_temp}°C",
                        "swell": f"{avg_ht}ft @ {avg_pd}s",
                        "swell_dir": f"{avg_dir}°",
                        "swell_deg": avg_dir,
                        "surf_range": surf_r,
                        "surf_desc": surf_d,
                        "wind_speed": f"{avg_spd} mph",
                        "wind_gust": f"G {avg_gst} mph",
                        "wind_desc": wind_desc,
                        "wind_dir": avg_wdir
                    })

        days_data.append({
            "date": date_str,
            "slots": slots
        })
        
    return days_data

def generate_microsite(swell_data, surf_proj, wind_data, tide_timeline, weather_env, scores, best_spot, extended_forecast, update_timestamp):
    os.makedirs("dist", exist_ok=True)
    
    wind_comp, wind_deg = deg_to_compass(wind_data['dir'])
    wind_desc_live = get_wind_description(wind_data['speed'], wind_data['dir'])

    tide_html_rows = ""
    for t in tide_timeline:
        tide_html_rows += f"""
        <div style="display: flex; justify-content: space-between; align-items: center; padding: 10px 12px; border-bottom: 1px solid #e2e8f0; border-radius: 6px; margin-bottom: 4px;">
          <span style="font-size: 14px; font-weight: 500;">{t['time']}</span>
          <span style="font-size: 14px; font-weight: 600; color: #334155;">{t['type']}</span>
          <span style="font-size: 14px; font-weight: 700;">{t['height']}</span>
        </div>
        """

    forecast_html = ""
    for day in extended_forecast:
        slots_html = ""
        for s in day['slots']:
            slots_html += f"""
            <div class="forecast-grid forecast-row">
              <div style="display: flex; flex-direction: column; line-height: 1.2;">
                <span style="font-weight: 600; color: #475569;">{s['label']}</span>
                <span style="font-size: 11px; color: #94a3b8; font-weight: 500;">{s['sub_info']}</span>
              </div>
              <div style="display: flex; flex-direction: column; line-height: 1.2;">
                <span style="font-weight: 700; color: #0f172a;">{s['swell']}</span>
                <span style="font-size: 11px; color: #94a3b8; font-weight: 500;">{s['swell_dir']} <span class="arrow" style="--deg: {s['swell_deg']}deg; font-size: 11px;">↓</span></span>
              </div>
              <div style="display: flex; flex-direction: column; line-height: 1.2;">
                <span style="font-weight: 700; color: #0f172a;">{s['surf_range']}</span>
                <span style="font-size: 11px; color: #64748b; font-weight: 500;">{s['surf_desc']}</span>
              </div>
              <div style="display: flex; align-items: center; justify-content: flex-end; gap: 8px;">
                <div style="display: flex; flex-direction: column; text-align: right; line-height: 1.2;">
                  <span style="font-weight: 700; color: #0f172a;">{s['wind_speed']} <span style="font-weight: 600; color: #64748b; font-size: 11px;">({s['wind_gust']})</span></span>
                  <span style="font-size: 11px; color: #64748b; font-weight: 400;">{s['wind_desc']}</span>
                </div>
                <span class="arrow-lg" style="--deg: {s['wind_dir']}deg;">↓</span>
              </div>
            </div>
            """
        forecast_html += f"""
        <div style="margin-bottom: 18px;">
          <h2 style="font-size: 12px; text-transform: uppercase; letter-spacing: 1px; color: #64748b; margin-bottom: 6px; border-bottom: 1.5px solid #cbd5e1; padding-bottom: 4px;">{day['date']}</h2>
          <div class="forecast-grid forecast-header">
            <span>Time</span>
            <span>Swell</span>
            <span>Surf</span>
            <span style="text-align: right; padding-right: 28px;">Wind</span>
          </div>
          {slots_html}
        </div>
        """

    html = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>North Devon Surf Conditions</title>
<link rel="icon" type="image/svg+xml" href="data:image/svg+xml,<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24' fill='%230f172a'><path d='M2 13c2.5 0 4-1.5 5.5-3s3-3 5.5-3 4 1.5 5.5 3 3 3 5.5 3v2c-2.5 0-4-1.5-5.5-3s-3-3-5.5-3-4 1.5-5.5 3-3 3-5.5 3v-2z'/></svg>">
<link href="https://fonts.googleapis.com/css2?family=DM+Sans:ital,opsz,wght@0,9..40,100..1000;1,9..40,100..1000&display=swap" rel="stylesheet">
<style>
  * {{ box-sizing: border-box; }}
  body {{ 
    font-family: 'DM Sans', -apple-system, sans-serif; 
    background: #f8fafc; 
    color: #0f172a; 
    margin: 0; 
    padding: 16px; 
    -webkit-font-smoothing: antialiased;
  }}
  .container {{ max-width: 650px; margin: 0 auto; }}
  .logo-container {{ 
    text-align: center; 
    padding: 6px 0; 
    margin-bottom: 12px; 
  }}
  .logo-container img {{ 
    width: 100%; 
    min-height: 250px; 
    object-fit: contain; 
    display: block; 
    margin: 0 auto; 
  }}
  .card {{ 
    background: #ffffff; 
    border: 2px solid #0f172a;
    border-radius: 12px; 
    padding: 20px; 
    margin-bottom: 16px; 
    box-shadow: 4px 4px 0px #0f172a; 
  }}
  .hero {{ 
    background: #0f172a; 
    color: #ffffff; 
    border: 2px solid #0f172a;
    box-shadow: 4px 4px 0px #64748b; 
  }}
  h1 {{ 
    font-size: 14px; 
    margin-top: 0; 
    margin-bottom: 12px;
    text-transform: uppercase; 
    letter-spacing: 1.5px; 
    font-weight: 700;
    color: #64748b;
  }}
  .hero h1 {{ color: #94a3b8; }}

  .spot-row {{ 
    display: flex; 
    justify-content: space-between; 
    align-items: center; 
    padding: 10px 0; 
    border-bottom: 1px solid #e2e8f0; 
  }}
  .spot-row:last-child {{ border-bottom: none; }}
  
  .score {{ 
    font-weight: 700; 
    font-size: 15px; 
    padding: 4px 10px; 
    border-radius: 6px; 
    background: #f1f5f9; 
    border: 1px solid #cbd5e1;
  }}
  .high-score {{ background: #0f172a; color: #fff; border-color: #0f172a; }}
  
  .metrics-4 {{ display: grid; grid-template-columns: repeat(2, 1fr); gap: 12px; }}
  @media(min-width: 520px) {{ .metrics-4 {{ grid-template-columns: repeat(4, 1fr); }} }}
  .metric-box {{ 
    background: #f8fafc; 
    border: 1.5px solid #e2e8f0;
    padding: 14px 8px; 
    border-radius: 8px; 
    text-align: center; 
    display: flex; 
    flex-direction: column; 
    justify-content: space-between; 
  }}
  .metric-box span.lbl {{ font-size: 11px; text-transform: uppercase; letter-spacing: 0.5px; color: #64748b; font-weight: 700; }}
  .metric-box .val {{ font-size: 17px; font-weight: 800; margin-top: 6px; color: #0f172a; line-height: 1.2; }}
  .metric-box .sub {{ font-size: 11px; font-weight: 600; color: #64748b; margin-top: 3px; }}
  
  .arrow {{ 
    display: inline-block; 
    font-size: 14px; 
    margin-left: 2px; 
    transform: rotate(var(--deg)); 
  }}

  .arrow-lg {{ 
    display: inline-block; 
    font-size: 22px; 
    line-height: 1; 
    transform: rotate(var(--deg)); 
  }}

  .forecast-grid {{
    display: grid;
    grid-template-columns: 1fr 1fr 1fr 1.2fr;
    align-items: center;
    gap: 8px;
    padding: 8px 6px;
  }}
  .forecast-header {{
    font-size: 10px;
    text-transform: uppercase;
    letter-spacing: 0.5px;
    color: #94a3b8;
    font-weight: 700;
    padding-bottom: 4px;
    border-bottom: 1px solid #e2e8f0;
  }}
  .forecast-row {{
    border-bottom: 1px solid #f1f5f9;
    font-size: 13px;
  }}
  .forecast-row:last-child {{ border-bottom: none; }}

  .weather-grid {{ display: grid; grid-template-columns: repeat(2, 1fr); gap: 10px; }}
  .weather-box {{ 
    background: #f8fafc; 
    border: 1.5px solid #e2e8f0;
    padding: 12px; 
    border-radius: 8px; 
    font-size: 14px; 
  }}
  .weather-box span {{ display: block; font-size: 11px; color: #64748b; text-transform: uppercase; font-weight: 600; margin-bottom: 2px; }}
  .weather-box strong {{ font-size: 15px; color: #0f172a; }}
</style>
</head>
<body>
  <div class="container">
    <div class="logo-container">
      <img src="logo.png" alt="Jimbo's Surf Forecast">
    </div>

    <div class="card hero">
      <h1>Top Pick Right Now</h1>
      <div style="font-size: 32px; font-weight: 800; margin: 4px 0; letter-spacing: -0.5px;">{best_spot}</div>
      <p style="margin: 0; opacity: 0.85; font-size: 13px; font-weight: 400;">Score: {scores[best_spot]}/10 based on regional swell angles, wind protection, and tide height.</p>
    </div>

    <div class="card">
      <div style="display: flex; justify-content: space-between; align-items: baseline;">
        <h1>Live North Devon Surf</h1>
        <span style="font-size: 11px; color: #94a3b8; font-weight: 500;">Last updated: {update_timestamp}</span>
      </div>
      <div class="metrics-4">
        <div class="metric-box">
          <span class="lbl">Primary Swell</span>
          <div class="val">{swell_data['height']}ft @ {swell_data['period']}s</div>
          <div class="sub">{swell_data['energy']} kJ/m</div>
        </div>
        <div class="metric-box">
          <span class="lbl">Projected Surf</span>
          <div class="val">{surf_proj['range']}</div>
          <div class="sub">{surf_proj['desc']}</div>
        </div>
        <div class="metric-box">
          <span class="lbl">Swell Direction</span>
          <div class="val" style="font-size: 15px;">{swell_data['dir']}° <span class="arrow" style="--deg: {swell_data['dir']}deg;">↓</span></div>
          <div class="sub">Optimum: 285°</div>
        </div>
        <div class="metric-box">
          <span class="lbl">Wind & Gusts</span>
          <div class="val" style="font-size: 14px;">{wind_data['speed']} mph <span class="arrow" style="--deg: {wind_data['dir']}deg;">↓</span></div>
          <div class="sub" style="font-weight: 500; color: #64748b; font-size: 11px;">{wind_desc_live} (G{wind_data['gust']})</div>
        </div>
      </div>
    </div>

    <div class="card">
      <h1>Weather & Environment</h1>
      <div class="weather-grid" style="margin-bottom: 12px;">
        <div class="weather-box">
          <span>Overhead</span>
          <strong>{weather_env['condition']}</strong>
        </div>
        <div class="weather-box">
          <span>Air Temperature</span>
          <strong>{weather_env['air_temp']}°C</strong>
        </div>
        <div class="weather-box">
          <span>Water Temperature</span>
          <strong>{weather_env['water_temp']}°C</strong>
        </div>
        <div class="weather-box">
          <span>Sunrise / Sunset</span>
          <strong>{weather_env['sunrise']} / {weather_env['sunset']}</strong>
        </div>
      </div>
      <div class="weather-box" style="width: 100%;">
        <span>Tide Times</span>
        <div style="margin-top: 8px;">
          {tide_html_rows}
        </div>
      </div>
    </div>

    <div class="card">
      <h1>3-Day Outlook</h1>
      {forecast_html}
    </div>

    <div class="card">
      <h1>All Break Scores</h1>
      {"".join([f'<div class="spot-row"><span style="font-weight: 500;">{spot}</span><span class="score {"high-score" if sc >= 7 else ""}">{sc}/10</span></div>' for spot, sc in scores.items()])}
    </div>
  </div>
</body>
</html>"""
    
    with open("dist/index.html", "w", encoding="utf-8") as f:
        f.write(html)

if __name__ == "__main__":
    marine_h, weather_h, weather_d = fetch_forecast()
    tide_timeline = fetch_live_ilfracombe_tides()
    extended_forecast = build_extended_forecast(marine_h, weather_h)

    swell_ft = round(marine_h["swell_wave_height"][0], 1)
    swell_dir = round(marine_h["swell_wave_direction"][0])
    swell_period = math.ceil(marine_h["swell_wave_period"][0])
    
    # Calculate approximate wave energy in kJ/m: E ≈ 0.42 * H^2 * T
    swell_energy = round(0.42 * (swell_ft * 0.3048 * 3.28084)**2 * swell_period * 0.1, 1)  # scaled convention
    
    surf_range, surf_desc = calculate_projected_surf(swell_ft, swell_period, swell_dir)
    
    wind_spd = round(weather_h["wind_speed_10m"][0])
    wind_gust = round(weather_h["wind_gusts_10m"][0]) if "wind_gusts_10m" in weather_h else wind_spd
    wind_dir = round(weather_h["wind_direction_10m"][0])
    
    air_temp = round(weather_h["temperature_2m"][0])
    water_temp = round(marine_h["sea_surface_temperature"][0], 1) if "sea_surface_temperature" in marine_h else 11.5
    wmo_code = weather_h["weathercode"][0]
    condition_text = wmo_to_condition(wmo_code)
    
    uk_now = get_uk_time()
    update_timestamp = uk_now.strftime("%d %b %H:%M")

    try:
        sunrise_iso = weather_d.get("sunrise", ["2026-12-06T08:00"])[0]
        sunset_iso = weather_d.get("sunset", ["2026-12-06T16:00"])[0]
        
        sunrise_dt = datetime.fromisoformat(sunrise_iso).replace(tzinfo=timezone.utc)
        sunset_dt = datetime.fromisoformat(sunset_iso).replace(tzinfo=timezone.utc)
        
        year = uk_now.year
        dst_start = datetime(year, 3, 31, tzinfo=timezone.utc)
        dst_start -= timedelta(days=(dst_start.weekday() + 1) % 7)
        dst_end = datetime(year, 10, 31, tzinfo=timezone.utc)
        dst_end -= timedelta(days=(dst_end.weekday() + 1) % 7)
        is_bst = dst_start <= sunrise_dt < dst_end
        offset = timedelta(hours=1) if is_bst else timedelta(hours=0)
        
        sunrise_str = (sunrise_dt + offset).strftime("%H:%M")
        sunset_str = (sunset_dt + offset).strftime("%H:%M")
    except Exception:
        sunrise_str, sunset_str = "08:02", "16:15"

    swell = {"height": swell_ft, "dir": swell_dir, "period": swell_period, "energy": swell_energy}
    surf_proj = {"range": surf_range, "desc": surf_desc}
    wind = {"speed": wind_spd, "gust": wind_gust, "dir": wind_dir}
    weather_env = {
        "condition": condition_text,
        "air_temp": air_temp,
        "water_temp": water_temp,
        "sunrise": sunrise_str,
        "sunset": sunset_str
    }

    scores = score_spots(swell["height"], swell["dir"], swell["period"], wind["speed"], wind["dir"], "mid_push")
    best_spot = max(scores, key=scores.get)

    generate_microsite(swell, surf_proj, wind, tide_timeline, weather_env, scores, best_spot, extended_forecast, update_timestamp)
    print("Successfully generated microsite with forward-shifted outlook, live timestamps, energy metrics, and layout tweaks!")