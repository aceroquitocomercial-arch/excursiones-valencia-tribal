#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
Automated Daily Instagram Reels Publisher using Cloudflare R2
Project: Valencia Tribal (valenciatribal.com)

Features:
- Connects to Cloudflare R2 (S3 API).
- Checks queue/ for the next video and its companion caption file (.txt).
- Resolves a public HTTPS URL (via custom/public domain or presigned S3 URL).
- Creates an Instagram Reels container via Meta Graph API v21.0.
- Polls container processing status until ready.
- Publishes the Reel and retrieves the live Instagram permalink.
- Moves the processed video & caption from queue/ to published/ in R2.
- Supports --dry-run mode for safe local testing.
"""

import os
import sys
import time
import datetime
import json
import argparse
import logging
from typing import Optional, Tuple

# Asegurar codificación UTF-8 en consola de Windows
if sys.platform == "win32":
    import io
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
    sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding="utf-8", errors="replace")

import re
from urllib.parse import urlparse
import requests
import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

# Setup logging
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("reels_publisher")

# -----------------------------------------------------------------------------
# Configuration & Environment Loading
# -----------------------------------------------------------------------------
def load_env():
    """Load variables from .env if present (for local testing)."""
    env_file = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
    if os.path.exists(env_file):
        try:
            from dotenv import load_dotenv
            load_dotenv(env_file)
            logger.debug(f"Loaded environment variables from {env_file}")
        except ImportError:
            # Fallback manual parser
            with open(env_file, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if line and not line.startswith("#") and "=" in line:
                        k, v = line.split("=", 1)
                        if k.strip() not in os.environ:
                            os.environ[k.strip()] = v.strip().strip("\"'")

load_env()

# Cloudflare R2 Settings
R2_ACCOUNT_ID = os.getenv("R2_ACCOUNT_ID")
R2_ACCESS_KEY_ID = os.getenv("R2_ACCESS_KEY_ID")
R2_SECRET_ACCESS_KEY = os.getenv("R2_SECRET_ACCESS_KEY")
R2_BUCKET_NAME = os.getenv("R2_BUCKET_NAME")
R2_PUBLIC_DOMAIN = os.getenv("R2_PUBLIC_DOMAIN", "").strip()

# Instagram Graph API Settings
INSTAGRAM_USER_ID = os.getenv("INSTAGRAM_USER_ID")
INSTAGRAM_ACCESS_TOKEN = os.getenv("INSTAGRAM_ACCESS_TOKEN")
GRAPH_API_VERSION = os.getenv("GRAPH_API_VERSION", "v21.0")

def get_graph_api_base(token: Optional[str] = None) -> str:
    host = os.getenv("GRAPH_API_HOST")
    if host:
        return f"https://{host.replace('https://', '').strip('/')}/{GRAPH_API_VERSION}"
    if token and (token.startswith("IG") or "instagram" in token.lower()):
        return f"https://graph.instagram.com/{GRAPH_API_VERSION}"
    return f"https://graph.facebook.com/{GRAPH_API_VERSION}"

GRAPH_API_BASE = get_graph_api_base(INSTAGRAM_ACCESS_TOKEN)

# Facebook Page Settings (Reels en la página de Facebook)
FACEBOOK_PAGE_ID = (os.getenv("FACEBOOK_PAGE_ID") or "").strip()
FACEBOOK_PAGE_ACCESS_TOKEN = (os.getenv("FACEBOOK_PAGE_ACCESS_TOKEN") or "").strip()
FACEBOOK_GRAPH_BASE = f"https://graph.facebook.com/{GRAPH_API_VERSION}"
FACEBOOK_RUPLOAD_BASE = f"https://rupload.facebook.com/video-upload/{GRAPH_API_VERSION}"

# YouTube Data API Settings (Shorts)
YOUTUBE_CLIENT_ID = os.getenv("YOUTUBE_CLIENT_ID")
YOUTUBE_CLIENT_SECRET = os.getenv("YOUTUBE_CLIENT_SECRET")
YOUTUBE_REFRESH_TOKEN = os.getenv("YOUTUBE_REFRESH_TOKEN")

# Folder prefixes in R2
QUEUE_PREFIX = os.getenv("R2_QUEUE_PREFIX", "queue/")
PUBLISHED_PREFIX = os.getenv("R2_PUBLISHED_PREFIX", "published/")

# -----------------------------------------------------------------------------
# Control de Horarios y Cambio Estacional (España: Península / Madrid)
# -----------------------------------------------------------------------------
def get_spain_datetime(dt_utc: Optional[datetime.datetime] = None) -> Tuple[datetime.datetime, bool]:
    """
    Calcula la fecha/hora en España (Europa/Madrid) y si rige horario de verano (CEST) o invierno (CET).
    Regla oficial de la Unión Europea (Directiva 2000/84/CE):
    - Verano (CEST, UTC+2): Desde el último domingo de marzo (01:00 UTC) hasta el último domingo de octubre (01:00 UTC).
    - Invierno (CET, UTC+1): Resto del año.
    """
    if dt_utc is None:
        dt_utc = datetime.datetime.now(datetime.timezone.utc)
    elif dt_utc.tzinfo is None:
        dt_utc = dt_utc.replace(tzinfo=datetime.timezone.utc)

    year = dt_utc.year
    # Último domingo de marzo (01:00 UTC)
    last_sun_mar = 31 - (datetime.date(year, 3, 31).weekday() + 1) % 7
    start_dst = datetime.datetime(year, 3, last_sun_mar, 1, 0, tzinfo=datetime.timezone.utc)

    # Último domingo de octubre (01:00 UTC)
    last_sun_oct = 31 - (datetime.date(year, 10, 31).weekday() + 1) % 7
    end_dst = datetime.datetime(year, 10, last_sun_oct, 1, 0, tzinfo=datetime.timezone.utc)

    is_summer = start_dst <= dt_utc < end_dst
    offset = datetime.timedelta(hours=2 if is_summer else 1)
    spain_dt = dt_utc + offset
    return spain_dt, is_summer


MAX_DAILY_IG_REELS = 5
MAX_DAILY_YT_SHORTS = 5
# Facebook: 2 Reels al día, en las franjas de las 14:20 y 20:20 (hora de España)
MAX_DAILY_FB_REELS = int(os.getenv("MAX_DAILY_FB_REELS", "2"))
# Ventanas (hora de España, inicio incluido y fin excluido); cubren retrasos de GitHub Actions
FB_WINDOWS = ((14, 18), (20, 24))
FB_MIN_INTERVAL_MINUTES = 110
# Pausa INDEFINIDA de Facebook (decidida el 20/12/2026): no se publica antes de esta fecha.
# Instagram y YouTube no se ven afectados. Para reanudar, poner una fecha real (p. ej. la de hoy).
FB_PAUSED_UNTIL = datetime.date(2099, 12, 31)


def get_facebook_publication_stats(s3_client) -> Tuple[int, Optional[datetime.datetime]]:
    """
    Cuenta los Reels publicados HOY (fecha de España) en la página de Facebook,
    leyendo los .status.json de R2. Retorna (fb_today_count, ultimo_fb_dt_utc).
    """
    now_utc = datetime.datetime.now(datetime.timezone.utc)
    spain_today = get_spain_datetime(now_utc)[0].date()
    fb_dts = []
    try:
        paginator = s3_client.get_paginator("list_objects_v2")
        for page in paginator.paginate(Bucket=R2_BUCKET_NAME, Prefix=""):
            for obj in page.get("Contents", []):
                key = obj["Key"]
                if not key.lower().endswith(".status.json"):
                    continue
                last_mod = obj.get("LastModified")
                if last_mod and (now_utc - last_mod).total_seconds() > 3 * 86400:
                    continue
                try:
                    resp = s3_client.get_object(Bucket=R2_BUCKET_NAME, Key=key)
                    data = json.loads(resp["Body"].read().decode("utf-8"))
                    fb_pub_at = (data.get("facebook") or {}).get("published_at")
                    if fb_pub_at:
                        fb_dts.append(datetime.datetime.fromisoformat(fb_pub_at.replace("Z", "+00:00")))
                except Exception:
                    pass
    except Exception as e:
        logger.debug(f"Aviso al consultar estados de Facebook en R2: {e}")

    fb_today = sum(1 for dt in fb_dts if get_spain_datetime(dt)[0].date() == spain_today)
    return fb_today, (max(fb_dts) if fb_dts else None)


def get_daily_publication_stats(s3_client=None) -> Tuple[Optional[datetime.datetime], int, int, list]:
    """
    Consulta en Cloudflare R2 (raíz, queue/ y published/) y en la Graph API de Instagram:
    - latest_ig_dt: datetime UTC del último Reel publicado en Instagram.
    - ig_today_count: cantidad de Reels publicados HOY (fecha local de España) en Instagram.
    - yt_today_count: cantidad de Shorts publicados HOY (fecha local de España) en YouTube.
    - ig_timestamps_utc: lista de datetimes UTC recientes de Reels en Instagram.
    """
    now_utc = datetime.datetime.now(datetime.timezone.utc)
    spain_now, _ = get_spain_datetime(now_utc)
    spain_today = spain_now.date()

    ig_dts = []
    yt_dts = []
    seen_ig_ids = set()

    # 1. Consultar archivos .status.json en todo el bucket de R2 (raíz, queue/ y published/)
    try:
        if s3_client is None:
            s3_client = get_r2_client()
        paginator = s3_client.get_paginator("list_objects_v2")
        for page in paginator.paginate(Bucket=R2_BUCKET_NAME, Prefix=""):
            for obj in page.get("Contents", []):
                key = obj["Key"]
                if not key.lower().endswith(".status.json"):
                    continue
                last_mod = obj.get("LastModified")
                if last_mod and (now_utc - last_mod).total_seconds() > 3 * 86400:
                    continue
                try:
                    resp = s3_client.get_object(Bucket=R2_BUCKET_NAME, Key=key)
                    data = json.loads(resp["Body"].read().decode("utf-8"))

                    ig_info = data.get("instagram", {})
                    ig_pub_at = ig_info.get("published_at")
                    if ig_pub_at:
                        dt = datetime.datetime.fromisoformat(ig_pub_at.replace("Z", "+00:00"))
                        ig_dts.append(dt)
                        if ig_info.get("media_id"):
                            seen_ig_ids.add(str(ig_info["media_id"]))

                    yt_pub_at = data.get("youtube", {}).get("published_at")
                    if yt_pub_at:
                        yt_dts.append(datetime.datetime.fromisoformat(yt_pub_at.replace("Z", "+00:00")))
                except Exception:
                    pass
    except Exception as e:
        logger.debug(f"Aviso al consultar .status.json en R2: {e}")

    # 2. Respaldo directo con Instagram Graph API para máxima precisión
    try:
        if INSTAGRAM_ACCESS_TOKEN and INSTAGRAM_USER_ID:
            url = f"{GRAPH_API_BASE}/{INSTAGRAM_USER_ID}/media"
            resp = requests.get(
                url,
                params={
                    "fields": "id,media_product_type,timestamp",
                    "limit": 15,
                    "access_token": INSTAGRAM_ACCESS_TOKEN,
                },
                timeout=15,
            )
            if resp.status_code == 200:
                for item in resp.json().get("data", []):
                    if item.get("media_product_type") == "REELS":
                        mid = str(item.get("id", ""))
                        ts_str = item.get("timestamp")
                        if ts_str and mid not in seen_ig_ids:
                            if ts_str.endswith("+0000"):
                                ts_str = ts_str[:-5] + "+00:00"
                            dt = datetime.datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
                            if not any(abs((dt - existing).total_seconds()) < 120 for existing in ig_dts):
                                ig_dts.append(dt)
                                seen_ig_ids.add(mid)
    except Exception as e:
        logger.debug(f"Aviso al consultar historial reciente en Instagram API: {e}")

    latest_ig_dt = max(ig_dts) if ig_dts else None
    ig_today_count = sum(1 for dt in ig_dts if get_spain_datetime(dt)[0].date() == spain_today)
    yt_today_count = sum(1 for dt in yt_dts if get_spain_datetime(dt)[0].date() == spain_today)

    return latest_ig_dt, ig_today_count, yt_today_count, ig_dts


def get_last_published_timestamp(s3_client=None) -> Optional[datetime.datetime]:
    """
    Retorna el datetime UTC del Reel más recientemente publicado en Instagram.
    """
    latest_ig_dt, _, _, _ = get_daily_publication_stats(s3_client)
    return latest_ig_dt


def check_publication_schedule(cron_minute: int = 20, min_interval_minutes: int = 110, tolerance_minutes: int = 115) -> Tuple[bool, Optional[int], bool, bool]:
    """
    Comprueba si la hora actual en España corresponde a los 5 horarios diarios de mayor eficiencia:
    - Instagram (Estrictamente 5 Reels al día todo el año — Verano e Invierno):
      Horarios de máxima eficiencia en España (Europe/Madrid):
      1. 08:20 (Mañana / desplazamientos y primer pico móvil)
      2. 11:20 (Media mañana / pausa de café)
      3. 14:20 (Mediodía / comida y sobremesa - 🔥 Hora Pico 1)
      4. 18:20 (Tarde / salida del trabajo y tiempo libre - 🔥 Hora Pico 2)
      5. 20:20 (Noche / Prime Time en el sofá - máxima intención de reserva y guardados)
    - YouTube Shorts (5 videos al día, en las mismas 5 franjas que Instagram).

    Retorna: (is_valid_slot, matched_spain_hour, is_summer, is_yt_slot)
    """
    dt_utc = datetime.datetime.now(datetime.timezone.utc)
    spain_dt, is_summer = get_spain_datetime(dt_utc)

    season = "Verano (CEST, UTC+2)" if is_summer else "Invierno (CET, UTC+1)"
    offset_hours = 2 if is_summer else 1

    # 5 Franjas de mayor eficiencia en España (mantenemos 5 Reels/día tanto en verano como en invierno)
    target_hours = [8, 11, 14, 18, 20]
    primary_utc_hours = [h - offset_hours for h in target_hours]
    # Incluir también soporte para los disparadores UTC [5, 8, 11, 14, 16] del servicio externo workflow_dispatch
    legacy_dispatch_utc = [5, 8, 11, 14, 16]
    active_utc_hours = sorted(list(set(primary_utc_hours + legacy_dispatch_utc)))

    yt_target_hours = target_hours
    expected_reels = MAX_DAILY_IG_REELS

    formatted_time = spain_dt.strftime('%Y-%m-%d %H:%M:%S')
    schedule_str = ", ".join([f"{h:02d}:{cron_minute:02d}" for h in target_hours])
    yt_schedule_str = ", ".join([f"{h:02d}:{cron_minute:02d}" for h in yt_target_hours])
    logger.info(f"🕒 Hora en España: {formatted_time} ({season})")
    logger.info(f"📅 Horarios de máxima eficiencia Instagram ({expected_reels} Reels/día): [{schedule_str}]")
    logger.info(f"📅 Horarios activos YouTube Shorts ({MAX_DAILY_YT_SHORTS} Shorts/día, mismas franjas que Instagram): [{yt_schedule_str}]")

    # 1. Consultar conteo diario real y último timestamp
    last_pub, ig_today_count, yt_today_count, ig_dts = get_daily_publication_stats()
    logger.info(
        f"📊 Progreso de publicaciones hoy en España ({spain_dt.strftime('%Y-%m-%d')}): "
        f"Instagram {ig_today_count}/{MAX_DAILY_IG_REELS} | "
        f"YouTube {yt_today_count}/{MAX_DAILY_YT_SHORTS}"
    )

    if ig_today_count >= MAX_DAILY_IG_REELS:
        logger.info(
            f"⏸️ Límite diario alcanzado: Ya se han publicado {ig_today_count}/{MAX_DAILY_IG_REELS} Reels hoy en Instagram. "
            f"Finalizando hasta mañana."
        )
        return False, None, is_summer, False

    # 2. Cooldown contra ejecuciones repetidas (ej. workflow_dispatch + schedule retrasado)
    if last_pub is not None:
        elapsed = (dt_utc - last_pub).total_seconds() / 60.0
        if elapsed < min_interval_minutes:
            logger.info(
                f"⏸️ Cooldown activo: El último Reel en Instagram se publicó hace {int(elapsed)} min "
                f"(< {min_interval_minutes} min). Omitiendo ejecución duplicada."
            )
            return False, None, is_summer, False

    # 3. Evaluar franja horaria activa y verificar que la franja no haya sido publicada ya
    matched_target = None
    min_diff = 9999
    for uh in active_utc_hours:
        scheduled_utc = dt_utc.replace(hour=uh, minute=cron_minute, second=0, microsecond=0)
        diff_minutes = (dt_utc - scheduled_utc).total_seconds() / 60.0
        if -15 <= diff_minutes <= tolerance_minutes:
            slot_start = scheduled_utc - datetime.timedelta(minutes=15)
            slot_end = scheduled_utc + datetime.timedelta(minutes=tolerance_minutes)
            already_covered = any(slot_start <= pub_dt <= slot_end for pub_dt in ig_dts)
            if already_covered:
                logger.info(
                    f"⏸️ La franja UTC {uh:02d}:{cron_minute:02d} ya fue cubierta anteriormente. "
                    f"Omitiendo disparo retrasado de GitHub Actions."
                )
                return False, None, is_summer, False
            if abs(diff_minutes) < abs(min_diff):
                matched_target = uh
                min_diff = diff_minutes

    if matched_target is not None:
        target_spain = matched_target + offset_hours
        is_yt_slot = yt_today_count < MAX_DAILY_YT_SHORTS
        status_parts = [f"Instagram ({ig_today_count + 1}/{MAX_DAILY_IG_REELS})"]
        if is_yt_slot:
            status_parts.append(f"YouTube Shorts ({yt_today_count + 1}/{MAX_DAILY_YT_SHORTS})")
        status_txt = " + ".join(status_parts) + " ACTIVOS"
        logger.info(
            f"✅ Franja válida: Slot {target_spain:02d}:{cron_minute:02d} España "
            f"(Trigger UTC {matched_target:02d}:{cron_minute:02d}, desfase: {min_diff:.1f}m) -> 🔥 {status_txt}."
        )
        return True, target_spain, is_summer, is_yt_slot
    else:
        logger.info(f"⏸️ La hora actual no coincide con ningún disparador activo de {season}. Finalizando sin cambios.")
        return False, None, is_summer, False


def is_scheduled_publication_time(cron_minute: int = 20, min_interval_minutes: int = 110, tolerance_minutes: int = 115) -> bool:
    """Wrapper de retrocompatibilidad para verificar si es hora de publicación."""
    is_valid, _, _, _ = check_publication_schedule(cron_minute, min_interval_minutes, tolerance_minutes)
    return is_valid



# -----------------------------------------------------------------------------
# Configuración de Copywriting y SEO
# -----------------------------------------------------------------------------
# -----------------------------------------------------------------------------
# Configuración de Copywriting y SEO
# -----------------------------------------------------------------------------
SEO_HOOKS = [
    "🌊 CALAS Y AGUAS CRISTALINAS | Escapadas de 1 día desde Valencia 🏖️✨",
    "☀️ RINCONES PARADISÍACOS | Los mejores destinos desde Valencia 🏖️✨",
    "🎒 ¿QUÉ HACER ESTE FIN DE SEMANA? | Escapadas organizadas desde Valencia 🚌🌿",
    "🏖️ LAS MEJORES CALAS DE LA COMUNIDAD VALENCIANA | Excursiones de 1 día 🌊✨",
    "🌊 RUTAS Y CALAS SECRETAS | Paraísos naturales saliendo desde Valencia 🏖️✨",
    "✨ DESTINOS DE AGUAS TURQUESAS | Viajes en autobús desde Valencia 🏖️💦",
    "🚌 ESCAPADAS DE 1 DÍA EN GRUPO | Salidas cada fin de semana desde Valencia 🎒✨",
    "📍 LUGARES MÁGICOS QUE DEBES CONOCER | Escapadas con Valencia Tribal 🌲🌊",
    "🌊 EL PARAÍSO MEDITERRÁNEO A UN PASO | Desconecta este fin de semana 🏖️☀️",
    "🏞️ AGUAS TERMALES Y NATURALEZA PURA | Excursiones organizadas desde Valencia 💦🌿",
    "📸 RINCONES DE POSTAL EN EL MEDITERRÁNEO | Tours de fin de semana desde Valencia 🚌💙",
    "🏖️ PLAYAS SECRETAS Y ACANTILADOS | Descubre la costa valenciana y alicantina 🌊✨",
]

DESTINATION_CONFIG = {
    "ALICANTE": {
        "title": "Excursión a las Mejores Calas de Alicante desde Valencia | Valencia Tribal",
        "hashtags": "#calasdealicante #costablanca #turismoalicante #alicantegram #planesalicante #escapadasalicante",
        "url": "https://valenciatribal.com/todos-los-tours/",
        "tagline": "Calas vírgenes, acantilados de aguas cristalinas y pueblos costeros con encanto a un paso de casa.",
    },
    "BENIDORM": {
        "title": "Excursión a Benidorm de 1 Día desde Valencia | Miradores y Playas - Valencia Tribal",
        "hashtags": "#benidorm #visitbenidorm #turismobenidorm #planesbenidorm #costablanca #miradordebenidorm #benidormfans",
        "url": "https://valenciatribal.com/todos-los-tours/",
        "tagline": "El skyline del Mediterráneo, playas de arena dorada y el famoso Balcón del Mediterráneo a un paso de casa.",
    },
    "MONTANEJOS": {
        "title": "Excursión a Montanejos y Aguas Termales desde Valencia | Valencia Tribal",
        "hashtags": "#montanejos #fuentedelosbaños #aguastermales #turismocastellon #senderismocastellon #altomijares",
        "url": "https://valenciatribal.com/product/excursion-montanejos-termal-taller-de-bachata/",
        "tagline": "Piscinas termales naturales a 25°C todo el año, cañones fluviales y naturaleza viva a un paso de casa.",
    },
    "MASCLETA": {
        "title": "Pólvora, Tradición y Emoción en Valencia | Fiestas y Planes - Valencia Tribal",
        "hashtags": "#valencia #valenciagram #turismovalencia #fallas #fallasvalencia #mascleta #planesvalencia",
        "url": "https://valenciatribal.com/todos-los-tours/",
        "tagline": "La emoción y la esencia de las grandes tradiciones valencianas en su máxima expresión.",
    },
}

GENERAL_CONFIG = {
    "title": "Excursiones Organizadas de 1 Día desde Valencia | Valencia Tribal",
    "hashtags": "#comunidadvalenciana #turismoruralvalencia #planesvalencia",
    "url": "https://valenciatribal.com/todos-los-tours/",
    "tagline": "Rincones únicos, calas de ensueño, aguas termales y pueblos con encanto a un paso de casa.",
}

COMMON_SEO_HASHTAGS = "#excursionesvalencia #escapadasvalencia #valenciatribal #quehacerenvalencia #senderismovalencia #planesvalencia #viajesvalencia"


def get_destination_key(video_key: str) -> str:
    key_upper = video_key.upper()
    for dest in DESTINATION_CONFIG:
        if dest in key_upper:
            return dest
    return "GENERAL"


def resolve_location(video_key: str) -> str:
    """
    Extracts the location name directly from the video filename,
    removing sequence numbers (e.g. 'ALICANTE_008.mp4' -> 'Alicante').
    """
    filename = os.path.basename(video_key)
    base = os.path.splitext(filename)[0]
    # Remove digits and sequence separators (_008, -008, etc.)
    clean_name = re.sub(r"[\d_-]+", " ", base).strip()

    if not clean_name:
        clean_name = "Alicante"

    return f"{clean_name.title()} 🏖️"


def build_seo_title(video_key: str) -> str:
    """Generates an SEO-keyword rich title for video indexing."""
    dest_key = get_destination_key(video_key)
    cfg = DESTINATION_CONFIG.get(dest_key, GENERAL_CONFIG)
    location_clean = resolve_location(video_key).replace(" 🏖️", "").strip()
    if dest_key == "GENERAL":
        return f"Excursión a {location_clean} desde Valencia | Escapadas de 1 Día - Valencia Tribal"
    return cfg["title"]


def build_youtube_title(video_key: str, custom_title: Optional[str] = None) -> str:
    """Generates an SEO-optimized title for YouTube Shorts (<= 100 characters) including #Shorts."""
    raw = (custom_title or "").strip()
    if not raw:
        raw = build_seo_title(video_key)
    if "#Shorts" not in raw and "#shorts" not in raw:
        candidate = f"{raw} #Shorts"
    else:
        candidate = raw
    if len(candidate) > 100:
        candidate = candidate[:91].rstrip() + " | #Shorts"
    return candidate


def build_caption(video_key: str, platform: str = "instagram", custom_text: Optional[str] = None) -> str:
    """
    Retorna el pie de foto personalizado si existe.
    El texto genérico predeterminado antiguo ha sido desactivado permanentemente.
    """
    if custom_text and custom_text.strip():
        return custom_text.strip()
    return ""


# -----------------------------------------------------------------------------
# Catálogo de Copys Multiplataforma (textos-reels-solo-marruecos.json)
# -----------------------------------------------------------------------------
_TEXTOS_REELS_CACHE = None

def get_textos_reels_dict(s3_client=None) -> dict:
    """
    Carga el catálogo de textos desde 'textos-reels-solo-marruecos.json' en R2 o localmente.
    Retorna un diccionario mapeando el nombre del archivo de video a sus metadatos de texto.
    """
    global _TEXTOS_REELS_CACHE
    if _TEXTOS_REELS_CACHE is not None:
        return _TEXTOS_REELS_CACHE

    _TEXTOS_REELS_CACHE = {}

    # 1. Intentar cargar desde Cloudflare R2 (combina textos-reels-solo-marruecos.json y cualquier textos-reels*.json)
    if s3_client is not None and R2_BUCKET_NAME:
        json_keys = [
            "textos-reels-solo-marruecos.json",
            f"{QUEUE_PREFIX.rstrip('/')}/textos-reels-solo-marruecos.json" if QUEUE_PREFIX else "textos-reels-solo-marruecos.json",
        ]
        try:
            resp_list = s3_client.list_objects_v2(Bucket=R2_BUCKET_NAME)
            for obj in resp_list.get("Contents", []):
                k = obj["Key"]
                base_k = os.path.basename(k).lower()
                if base_k.startswith("textos-reels") and base_k.endswith(".json") and not base_k.endswith(".status.json"):
                    json_keys.append(k)
        except Exception:
            pass

        # Eliminar duplicados manteniendo orden
        seen = set()
        unique_keys = []
        for k in json_keys:
            if k not in seen:
                seen.add(k)
                unique_keys.append(k)

        loaded_files = []
        for jk in unique_keys:
            try:
                resp = s3_client.get_object(Bucket=R2_BUCKET_NAME, Key=jk)
                content = resp["Body"].read().decode("utf-8")
                data = json.loads(content)
                if isinstance(data, dict):
                    _TEXTOS_REELS_CACHE.update(data)
                    loaded_files.append(jk)
            except ClientError as e:
                if e.response.get("Error", {}).get("Code") not in ("NoSuchKey", "404"):
                    logger.warning(f"Aviso al consultar '{jk}' en R2: {e}")
            except Exception as e:
                logger.warning(f"Error procesando '{jk}' desde R2: {e}")

        if _TEXTOS_REELS_CACHE:
            logger.info(f"📖 Se cargó catálogo de textos desde R2 ({', '.join(loaded_files)}) con {len(_TEXTOS_REELS_CACHE)} entradas.")
            return _TEXTOS_REELS_CACHE

    # 2. Fallback a archivo local si existe
    local_json = os.path.join(os.path.dirname(os.path.abspath(__file__)), "textos-reels-solo-marruecos.json")
    if os.path.exists(local_json):
        try:
            with open(local_json, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, dict):
                    _TEXTOS_REELS_CACHE = data
                    logger.info(f"📖 Se cargó catálogo de textos local ('{local_json}') con {len(data)} entradas.")
                    return _TEXTOS_REELS_CACHE
        except Exception as e:
            logger.warning(f"Error cargando archivo local {local_json}: {e}")

    return _TEXTOS_REELS_CACHE


def get_video_metadata_from_json(s3_client, video_key: str) -> Optional[dict]:
    """Busca y retorna el diccionario de textos del video en textos-reels-solo-marruecos.json si existe."""
    catalog = get_textos_reels_dict(s3_client)
    if not catalog:
        return None

    filename = os.path.basename(video_key)
    # Búsqueda directa por nombre o ruta completa
    if filename in catalog:
        return catalog[filename]
    if video_key in catalog:
        return catalog[video_key]

    # Búsqueda insensible a mayúsculas/minúsculas
    filename_lower = filename.lower()
    for k, v in catalog.items():
        if k.lower() == filename_lower:
            return v

    return None


def get_platform_content(s3_client, video_key: str, platform: str = "instagram", custom_caption_fallback: Optional[str] = None) -> Tuple[str, str]:
    """
    Obtiene el (título, caption) adecuado para la plataforma indicada ('instagram', 'facebook', 'youtube'):
    1. Si está definido en 'textos-reels-solo-marruecos.json', usa el texto específico para esa plataforma.
    2. Si no, usa el custom_caption_fallback (archivo .txt).
    3. Si no existe ninguno, retorna ("", "") (el texto genérico antiguo ha sido desactivado permanentemente).
    """
    meta = get_video_metadata_from_json(s3_client, video_key)

    if platform == "instagram":
        if meta and meta.get("instagram"):
            caption = meta["instagram"].strip()
            logger.info(f"✨ Usando texto de 'textos-reels-solo-marruecos.json' para Instagram: {os.path.basename(video_key)}")
            return "", caption
        if custom_caption_fallback and custom_caption_fallback.strip():
            return "", custom_caption_fallback.strip()
        return "", ""

    elif platform == "facebook":
        if meta and meta.get("facebook"):
            caption = meta["facebook"].strip()
            title = meta.get("facebook_titulo") or meta.get("texto_en_pantalla") or meta.get("youtube_titulo") or ""
            logger.info(f"✨ Usando texto de 'textos-reels-solo-marruecos.json' para Facebook: {os.path.basename(video_key)} (Título: {title})")
            return title, caption
        if meta and meta.get("instagram"):
            logger.info(f"✨ Sin texto específico de Facebook; se usa el de Instagram: {os.path.basename(video_key)}")
            return "", meta["instagram"].strip()
        if custom_caption_fallback and custom_caption_fallback.strip():
            return "", custom_caption_fallback.strip()
        return "", ""

    elif platform == "youtube":
        if meta and (meta.get("youtube_descripcion") or meta.get("youtube_titulo")):
            raw_title = meta.get("youtube_titulo") or ""
            title = build_youtube_title(video_key, custom_title=raw_title)
            caption = (meta.get("youtube_descripcion") or "").strip()
            if caption and "#Shorts" not in caption and "#shorts" not in caption:
                caption = f"{caption}\n\n#Shorts #YouTubeShorts"
            logger.info(f"✨ Usando texto de 'textos-reels-solo-marruecos.json' para YouTube Shorts: {os.path.basename(video_key)} (Título: {title})")
            return title, caption
        if custom_caption_fallback and custom_caption_fallback.strip():
            title = build_youtube_title(video_key)
            caption = custom_caption_fallback.strip()
            if caption and "#Shorts" not in caption and "#shorts" not in caption:
                caption = f"{caption}\n\n#Shorts #YouTubeShorts"
            return title, caption
        return "", ""

    return "", ""
# Cloudflare R2 Client Factory
# -----------------------------------------------------------------------------
def get_r2_client():
    """Initializes and returns a boto3 S3 client configured for Cloudflare R2."""
    if not all([R2_ACCOUNT_ID, R2_ACCESS_KEY_ID, R2_SECRET_ACCESS_KEY, R2_BUCKET_NAME]):
        missing = [
            var for var, val in [
                ("R2_ACCOUNT_ID", R2_ACCOUNT_ID),
                ("R2_ACCESS_KEY_ID", R2_ACCESS_KEY_ID),
                ("R2_SECRET_ACCESS_KEY", R2_SECRET_ACCESS_KEY),
                ("R2_BUCKET_NAME", R2_BUCKET_NAME),
            ] if not val
        ]
        raise ValueError(f"Faltan variables de entorno requeridas para R2: {', '.join(missing)}")

    endpoint_url = f"https://{R2_ACCOUNT_ID}.r2.cloudflarestorage.com"

    s3_client = boto3.client(
        "s3",
        endpoint_url=endpoint_url,
        aws_access_key_id=R2_ACCESS_KEY_ID,
        aws_secret_access_key=R2_SECRET_ACCESS_KEY,
        region_name="auto",
        config=Config(
            signature_version="s3v4",
            retries={"max_attempts": 5, "mode": "standard"}
        ),
    )
    return s3_client


# -----------------------------------------------------------------------------
# Queue Management & State Tracking (Cloudflare R2)
# -----------------------------------------------------------------------------
def get_video_status(s3_client, video_key: str) -> dict:
    """Lee el estado de publicación del video desde su archivo .status.json en R2."""
    base_no_ext, _ = os.path.splitext(video_key)
    status_key = f"{base_no_ext}.status.json"
    default_status = {
        "instagram": {"published": False, "published_at": None, "media_id": None, "permalink": None},
        "facebook": {"published": False, "published_at": None, "video_id": None, "permalink": None},
        "youtube": {"published": False, "published_at": None, "video_id": None, "permalink": None},
    }
    try:
        resp = s3_client.get_object(Bucket=R2_BUCKET_NAME, Key=status_key)
        data = json.loads(resp["Body"].read().decode("utf-8"))
        if not isinstance(data, dict):
            return default_status
        if "instagram" not in data or not isinstance(data["instagram"], dict):
            data["instagram"] = default_status["instagram"]
        if "facebook" not in data or not isinstance(data["facebook"], dict):
            data["facebook"] = default_status["facebook"]
        if "youtube" not in data or not isinstance(data["youtube"], dict):
            data["youtube"] = default_status["youtube"]
        return data
    except ClientError as e:
        if e.response.get("Error", {}).get("Code") in ("NoSuchKey", "404"):
            return default_status
        logger.warning(f"Aviso al leer estado de {status_key}: {e}")
        return default_status
    except Exception as e:
        logger.warning(f"Aviso al parsear JSON de {status_key}: {e}")
        return default_status


def save_video_status(s3_client, video_key: str, status_data: dict) -> None:
    """Guarda el estado de publicación del video como archivo .status.json en R2."""
    base_no_ext, _ = os.path.splitext(video_key)
    status_key = f"{base_no_ext}.status.json"
    try:
        s3_client.put_object(
            Bucket=R2_BUCKET_NAME,
            Key=status_key,
            Body=json.dumps(status_data, indent=2, ensure_ascii=False).encode("utf-8"),
            ContentType="application/json",
        )
        logger.debug(f"Estado de publicación actualizado en R2: {status_key}")
    except Exception as e:
        logger.error(f"Error al guardar estado de publicación en {status_key}: {e}")


def is_video_ready_to_archive(status_data: dict, require_youtube: bool = False, require_facebook: bool = False) -> bool:
    """
    Determina si un video ya fue publicado en todas las plataformas requeridas
    (Instagram, y opcionalmente YouTube y Facebook si están configuradas).
    """
    ig_done = status_data.get("instagram", {}).get("published", False)
    yt_done = status_data.get("youtube", {}).get("published", False) if require_youtube else True
    fb_done = status_data.get("facebook", {}).get("published", False) if require_facebook else True
    return bool(ig_done and yt_done and fb_done)


def get_next_video_from_queue(s3_client, platform: str = "instagram") -> Optional[Tuple[str, Optional[str], dict]]:
    """
    Busca en R2 el siguiente video pendiente de publicación para la plataforma indicada ('instagram' o 'facebook').
    Retorna (video_key, custom_caption, status_dict) o None si no hay videos pendientes para esa plataforma.
    """
    logger.info(f"Buscando videos pendientes para [{platform.upper()}] en '{R2_BUCKET_NAME}/{QUEUE_PREFIX}'...")
    
    paginator = s3_client.get_paginator("list_objects_v2")
    pages = paginator.paginate(Bucket=R2_BUCKET_NAME, Prefix=QUEUE_PREFIX)

    video_keys = []
    valid_extensions = (".mp4", ".mov", ".m4v")

    for page in pages:
        for obj in page.get("Contents", []):
            key = obj["Key"]
            if key.lower().endswith(valid_extensions) and not key.endswith("/"):
                video_keys.append(key)

    # Si no se encontraron videos bajo el prefijo 'queue/' o el prefijo es vacío, buscar en la raíz del bucket
    if not video_keys:
        logger.debug("Buscando videos en la raíz del bucket...")
        pages_root = paginator.paginate(Bucket=R2_BUCKET_NAME, Prefix="")
        for page in pages_root:
            for obj in page.get("Contents", []):
                key = obj["Key"]
                # Ignorar cualquier archivo dentro de published/ o subcarpetas de archivo
                if key.startswith(PUBLISHED_PREFIX) or key.startswith("published/"):
                    continue
                if key.lower().endswith(valid_extensions) and not key.endswith("/"):
                    video_keys.append(key)

    if not video_keys:
        logger.info(f"ℹ️ No hay archivos de video disponibles en el bucket '{R2_BUCKET_NAME}'.")
        return None

    # Orden cronológico/alfabético
    video_keys.sort()

    for chosen_video in video_keys:
        status = get_video_status(s3_client, chosen_video)
        if status.get(platform, {}).get("published", False):
            continue

        logger.info(f"🎯 Próximo video a publicar seleccionado para [{platform.upper()}]: {chosen_video}")

        # Verificar si existe texto en textos-reels-solo-marruecos.json o companion .txt
        meta = get_video_metadata_from_json(s3_client, chosen_video)
        custom_caption = None
        has_custom_text = False

        if meta and (
            meta.get(platform)
            or (platform == "youtube" and (meta.get("youtube_descripcion") or meta.get("youtube_titulo")))
            or (platform == "facebook" and meta.get("instagram"))
        ):
            has_custom_text = True
            logger.info(f"📝 Se encontró configuración en 'textos-reels-solo-marruecos.json' para [{platform.upper()}]: {chosen_video}")
        else:
            base_no_ext, _ = os.path.splitext(chosen_video)
            caption_txt_key = f"{base_no_ext}.txt"
            try:
                txt_obj = s3_client.get_object(Bucket=R2_BUCKET_NAME, Key=caption_txt_key)
                caption_content = txt_obj["Body"].read().decode("utf-8").strip()
                if caption_content:
                    custom_caption = caption_content
                    has_custom_text = True
                    logger.info(f"📝 Se encontró pie de foto personalizado (.txt) en: {caption_txt_key}")
            except ClientError:
                pass

        if not has_custom_text:
            logger.warning(f"⚠️ Saltando '{chosen_video}' para [{platform.upper()}]: no tiene texto en 'textos-reels-solo-marruecos.json' ni archivo .txt (texto genérico desactivado).")
            continue

        return chosen_video, custom_caption, status

    logger.info(f"ℹ️ Todos los videos en cola ya fueron publicados o carecen de texto para [{platform.upper()}].")
    return None


def get_public_video_url(s3_client, video_key: str) -> str:
    """
    Resolves a public HTTPS URL accessible by Meta crawlers.
    Uses R2_PUBLIC_DOMAIN if configured, or generates a presigned S3 URL.
    """
    if R2_PUBLIC_DOMAIN:
        domain = R2_PUBLIC_DOMAIN
        if not domain.startswith("http://") and not domain.startswith("https://"):
            domain = f"https://{domain}"
        domain = domain.rstrip("/")
        # If public domain points directly to bucket root:
        clean_key = video_key.lstrip("/")
        url = f"{domain}/{clean_key}"
        logger.info(f"🔗 URL pública de video (vía dominio R2): {url}")
        return url

    # Generate Presigned URL (1 hour expiry)
    logger.info("Generando URL prefirmada (Presigned URL) de S3 con 1 hora de validez...")
    presigned_url = s3_client.generate_presigned_url(
        "get_object",
        Params={"Bucket": R2_BUCKET_NAME, "Key": video_key},
        ExpiresIn=3600,
    )
    logger.info(f"🔗 URL prefirmada generada exitosamente.")
    return presigned_url


def move_video_to_published(s3_client, video_key: str):
    """Mueve video, companion .txt y companion .status.json de queue/ a published/ en R2."""
    filename = os.path.basename(video_key)
    dest_video_key = f"{PUBLISHED_PREFIX.rstrip('/')}/{filename}"

    logger.info(f"📦 Moviendo {video_key} -> {dest_video_key}...")
    
    # 1. Copiar y eliminar video
    s3_client.copy_object(
        Bucket=R2_BUCKET_NAME,
        CopySource={"Bucket": R2_BUCKET_NAME, "Key": video_key},
        Key=dest_video_key,
    )
    s3_client.delete_object(Bucket=R2_BUCKET_NAME, Key=video_key)

    base_no_ext, _ = os.path.splitext(video_key)

    # 2. Copiar y eliminar companion .txt si existe
    txt_key = f"{base_no_ext}.txt"
    dest_txt_key = f"{PUBLISHED_PREFIX.rstrip('/')}/{os.path.basename(txt_key)}"
    try:
        s3_client.head_object(Bucket=R2_BUCKET_NAME, Key=txt_key)
        s3_client.copy_object(
            Bucket=R2_BUCKET_NAME,
            CopySource={"Bucket": R2_BUCKET_NAME, "Key": txt_key},
            Key=dest_txt_key,
        )
        s3_client.delete_object(Bucket=R2_BUCKET_NAME, Key=txt_key)
        logger.info(f"📦 Moviendo archivo de texto {txt_key} -> {dest_txt_key}...")
    except ClientError:
        pass  # No txt file existed

    # 3. Copiar y eliminar companion .status.json si existe
    status_key = f"{base_no_ext}.status.json"
    dest_status_key = f"{PUBLISHED_PREFIX.rstrip('/')}/{os.path.basename(status_key)}"
    try:
        s3_client.head_object(Bucket=R2_BUCKET_NAME, Key=status_key)
        s3_client.copy_object(
            Bucket=R2_BUCKET_NAME,
            CopySource={"Bucket": R2_BUCKET_NAME, "Key": status_key},
            Key=dest_status_key,
        )
        s3_client.delete_object(Bucket=R2_BUCKET_NAME, Key=status_key)
        logger.info(f"📦 Moviendo archivo de estado {status_key} -> {dest_status_key}...")
    except ClientError:
        pass

    logger.info(f"✅ Archivos de {filename} transferidos completamente a '{PUBLISHED_PREFIX}'.")


def check_and_archive_fully_published(s3_client, video_key: str, require_youtube: bool = False, require_facebook: bool = False) -> bool:
    """Verifica si el video está completamente publicado en todas las plataformas requeridas y lo archiva en published/ si corresponde."""
    status = get_video_status(s3_client, video_key)
    if is_video_ready_to_archive(status, require_youtube=require_youtube, require_facebook=require_facebook):
        move_video_to_published(s3_client, video_key)
        logger.info(f"🎉 ¡{video_key} completó su ciclo en todas las plataformas requeridas y se archivó en '{PUBLISHED_PREFIX}'!")
        return True
    else:
        parts = []
        ig_status = "✅ Sí" if status.get("instagram", {}).get("published") else "⏳ Pendiente"
        parts.append(f"Instagram: {ig_status}")
        if require_youtube:
            yt_status = "✅ Sí" if status.get("youtube", {}).get("published") else "⏳ Pendiente"
            parts.append(f"YouTube: {yt_status}")
        if require_facebook:
            fb_status = "✅ Sí" if status.get("facebook", {}).get("published") else "⏳ Pendiente"
            parts.append(f"Facebook: {fb_status}")
        logger.info(f"📌 {video_key} permanece en '{QUEUE_PREFIX}' ({' | '.join(parts)}).")
        return False


# -----------------------------------------------------------------------------
# Instagram Graph API Logic
# -----------------------------------------------------------------------------
def get_effective_user_id() -> str:
    """Returns the effective Instagram User ID, querying /me if needed."""
    if INSTAGRAM_ACCESS_TOKEN and INSTAGRAM_ACCESS_TOKEN.startswith("IG"):
        try:
            resp = requests.get(
                f"{GRAPH_API_BASE}/me",
                params={"fields": "id", "access_token": INSTAGRAM_ACCESS_TOKEN},
                timeout=10,
            )
            if resp.status_code == 200 and "id" in resp.json():
                return resp.json()["id"]
        except Exception:
            pass
    return INSTAGRAM_USER_ID or "me"


def check_instagram_credentials():
    """Validates Instagram environment variables."""
    if not INSTAGRAM_ACCESS_TOKEN:
        raise ValueError("Falta la variable de entorno requerida: INSTAGRAM_ACCESS_TOKEN.")


def create_reels_container(video_url: str, caption: str) -> str:
    """
    Step 1: Initializes the Reels container in Instagram Graph API.
    POST /{ig_user_id}/media
    """
    check_instagram_credentials()
    user_id = get_effective_user_id()
    url = f"{GRAPH_API_BASE}/{user_id}/media"
    logger.info(f"Usando ID de cuenta de Instagram: {user_id}")

    
    payload = {
        "media_type": "REELS",
        "video_url": video_url,
        "caption": caption,
        "share_to_feed": "true",
        "access_token": INSTAGRAM_ACCESS_TOKEN,
    }

    logger.info("🚀 [Paso 1/3] Creando contenedor de Reel en Meta Graph API...")
    response = requests.post(url, data=payload, timeout=30)
    data = response.json()

    if response.status_code != 200 or "id" not in data:
        error_msg = data.get("error", {}).get("message", response.text)
        error_type = data.get("error", {}).get("type", "")
        error_code = data.get("error", {}).get("code", "")
        raise RuntimeError(
            f"Error al crear contenedor de Reel en Instagram: {error_msg} (Tipo: {error_type}, Código: {error_code})"
        )

    container_id = data["id"]
    logger.info(f"✅ Contenedor de Reel creado con ID: {container_id}")
    return container_id


def wait_for_container_processing(container_id: str, timeout_seconds: int = 600) -> None:
    """
    Step 2: Polls Instagram container status until FINISHED or ERROR.
    GET /{container_id}?fields=status_code,status
    """
    logger.info("⏳ [Paso 2/3] Esperando a que Meta descargue y procese el video...")
    url = f"{GRAPH_API_BASE}/{container_id}"
    params = {
        "fields": "status_code,status",
        "access_token": INSTAGRAM_ACCESS_TOKEN,
    }

    start_time = time.time()
    poll_interval = 7  # seconds between status checks

    while True:
        elapsed = time.time() - start_time
        if elapsed > timeout_seconds:
            raise TimeoutError(f"Se agotó el tiempo de espera ({timeout_seconds}s) procesando el video {container_id}.")

        response = requests.get(url, params=params, timeout=20)
        data = response.json()

        if response.status_code != 200:
            error_msg = data.get("error", {}).get("message", response.text)
            raise RuntimeError(f"Error consultando estado del contenedor: {error_msg}")

        status_code = data.get("status_code")
        logger.info(f"   Estado actual del procesamiento: {status_code} ({int(elapsed)}s transcurridos)")

        if status_code == "FINISHED":
            logger.info("🎉 ¡Video procesado exitosamente por Meta y listo para publicación!")
            return
        elif status_code == "ERROR":
            error_details = data.get("status", "Sin detalles de error")
            raise RuntimeError(f"Meta reportó un fallo procesando el video: {error_details}")
        elif status_code == "EXPIRED":
            raise RuntimeError(f"El contenedor de video expiró antes de poder ser publicado.")
        elif status_code in ("IN_PROGRESS", None):
            time.sleep(poll_interval)
        else:
            logger.warning(f"Estado no reconocido '{status_code}'. Esperando...")
            time.sleep(poll_interval)


def publish_reels_container(container_id: str) -> Tuple[str, str]:
    """
    Step 3: Publishes the ready container.
    POST /{ig_user_id}/media_publish
    Returns (media_id, permalink)
    """
    user_id = get_effective_user_id()
    url = f"{GRAPH_API_BASE}/{user_id}/media_publish"
    payload = {
        "creation_id": container_id,
        "access_token": INSTAGRAM_ACCESS_TOKEN,
    }

    logger.info("🚀 [Paso 3/3] Publicando Reel en el feed de Instagram...")
    response = requests.post(url, data=payload, timeout=30)
    data = response.json()

    if response.status_code != 200 or "id" not in data:
        error_msg = data.get("error", {}).get("message", response.text)
        raise RuntimeError(f"Error al publicar el Reel en Instagram: {error_msg}")

    media_id = data["id"]
    logger.info(f"🌟 ¡Reel publicado exitosamente! Media ID: {media_id}")

    # Fetch permalink
    permalink = ""
    try:
        info_url = f"{GRAPH_API_BASE}/{media_id}"
        info_resp = requests.get(
            info_url,
            params={"fields": "permalink,shortcode", "access_token": INSTAGRAM_ACCESS_TOKEN},
            timeout=15,
        )
        if info_resp.status_code == 200:
            permalink = info_resp.json().get("permalink", "")
            if permalink:
                logger.info(f"🔗 Enlace directo al Reel: {permalink}")
    except Exception as e:
        logger.warning(f"No se pudo obtener el permalink: {e}")

    return media_id, permalink


# -----------------------------------------------------------------------------
# Facebook Page Reels Logic (API de Reels de páginas)
# -----------------------------------------------------------------------------
_FB_PAGE_TOKEN_CACHE: Optional[str] = None


def is_facebook_configured() -> bool:
    return bool(FACEBOOK_PAGE_ID and (FACEBOOK_PAGE_ACCESS_TOKEN or INSTAGRAM_ACCESS_TOKEN))


def get_facebook_page_token() -> str:
    """
    Devuelve el token de página. Usa FACEBOOK_PAGE_ACCESS_TOKEN; si falta o no es válido,
    lo obtiene a partir del token del usuario del sistema (INSTAGRAM_ACCESS_TOKEN).
    """
    global _FB_PAGE_TOKEN_CACHE
    if _FB_PAGE_TOKEN_CACHE:
        return _FB_PAGE_TOKEN_CACHE

    if FACEBOOK_PAGE_ACCESS_TOKEN:
        try:
            r = requests.get(
                f"{FACEBOOK_GRAPH_BASE}/me",
                params={"fields": "id", "access_token": FACEBOOK_PAGE_ACCESS_TOKEN},
                timeout=15,
            )
            if r.status_code == 200 and str(r.json().get("id")) == str(FACEBOOK_PAGE_ID):
                _FB_PAGE_TOKEN_CACHE = FACEBOOK_PAGE_ACCESS_TOKEN
                return _FB_PAGE_TOKEN_CACHE
            logger.warning("⚠️ FACEBOOK_PAGE_ACCESS_TOKEN no es un token válido de la página; se intenta derivarlo.")
        except Exception as e:
            logger.warning(f"⚠️ No se pudo validar FACEBOOK_PAGE_ACCESS_TOKEN: {e}")

    if INSTAGRAM_ACCESS_TOKEN:
        r = requests.get(
            f"{FACEBOOK_GRAPH_BASE}/{FACEBOOK_PAGE_ID}",
            params={"fields": "access_token", "access_token": INSTAGRAM_ACCESS_TOKEN},
            timeout=15,
        )
        if r.status_code == 200 and r.json().get("access_token"):
            _FB_PAGE_TOKEN_CACHE = r.json()["access_token"]
            logger.info("🔑 Token de página de Facebook obtenido a partir del token del usuario del sistema.")
            return _FB_PAGE_TOKEN_CACHE

    raise RuntimeError("No hay un token de página de Facebook válido (revisa FACEBOOK_PAGE_ACCESS_TOKEN / FACEBOOK_PAGE_ID).")


def _fb_error(resp) -> str:
    try:
        err = resp.json().get("error", {})
        return f"{err.get('message', resp.text)} (Código: {err.get('code', '')})"
    except Exception:
        return resp.text


def publish_facebook_reel(video_url: str, description: str, title: str = "", timeout_seconds: int = 600) -> Tuple[str, str]:
    """
    Publica un Reel en la página de Facebook (flujo oficial en 3 fases):
    1. POST /{page_id}/video_reels upload_phase=start  -> video_id
    2. POST rupload.facebook.com/video-upload/{v}/{video_id} con cabecera file_url (Meta descarga el vídeo de R2)
    3. POST /{page_id}/video_reels upload_phase=finish, video_state=PUBLISHED
    Después espera a que termine el procesado. Retorna (video_id, permalink).
    """
    token = get_facebook_page_token()
    reels_url = f"{FACEBOOK_GRAPH_BASE}/{FACEBOOK_PAGE_ID}/video_reels"

    logger.info("🚀 [FB 1/3] Iniciando subida de Reel a la página de Facebook...")
    r = requests.post(reels_url, data={"upload_phase": "start", "access_token": token}, timeout=30)
    if r.status_code != 200 or "video_id" not in r.json():
        raise RuntimeError(f"Error al iniciar la subida del Reel en Facebook: {_fb_error(r)}")
    video_id = r.json()["video_id"]
    logger.info(f"✅ Sesión de subida creada. Video ID: {video_id}")

    logger.info("⬆️ [FB 2/3] Meta descarga el vídeo desde R2...")
    r = requests.post(
        f"{FACEBOOK_RUPLOAD_BASE}/{video_id}",
        headers={"Authorization": f"OAuth {token}", "file_url": video_url},
        timeout=120,
    )
    if r.status_code != 200 or not r.json().get("success", False):
        raise RuntimeError(f"Error al subir el vídeo del Reel a Facebook: {_fb_error(r)}")

    logger.info("🚀 [FB 3/3] Publicando el Reel en la página...")
    finish = {
        "upload_phase": "finish",
        "video_id": video_id,
        "video_state": "PUBLISHED",
        "description": description,
        "access_token": token,
    }
    if title:
        finish["title"] = title[:255]
    r = requests.post(reels_url, data=finish, timeout=60)
    if r.status_code != 200 or not r.json().get("success", False):
        raise RuntimeError(f"Error al publicar el Reel en Facebook: {_fb_error(r)}")

    # Esperar a que Facebook termine de procesar y publicar
    start = time.time()
    while time.time() - start < timeout_seconds:
        s = requests.get(
            f"{FACEBOOK_GRAPH_BASE}/{video_id}",
            params={"fields": "status", "access_token": token},
            timeout=20,
        )
        st = (s.json() or {}).get("status", {}) if s.status_code == 200 else {}
        video_status = st.get("video_status")
        pub_phase = (st.get("publishing_phase") or {}).get("status")
        logger.info(f"   Estado Facebook: video={video_status} publicación={pub_phase} ({int(time.time() - start)}s)")
        if video_status == "error" or pub_phase == "error":
            raise RuntimeError(f"Facebook reportó un error procesando el Reel: {st}")
        if video_status == "ready" or pub_phase == "complete":
            break
        time.sleep(10)
    else:
        logger.warning("⏳ Facebook sigue procesando el Reel; se da por publicado (se completará solo).")

    permalink = ""
    try:
        p = requests.get(
            f"{FACEBOOK_GRAPH_BASE}/{video_id}",
            params={"fields": "permalink_url", "access_token": token},
            timeout=15,
        )
        if p.status_code == 200:
            permalink = p.json().get("permalink_url", "")
            if permalink and permalink.startswith("/"):
                permalink = f"https://www.facebook.com{permalink}"
    except Exception as e:
        logger.warning(f"No se pudo obtener el enlace del Reel de Facebook: {e}")

    logger.info(f"🌟 ¡Reel publicado en Facebook! Video ID: {video_id} {permalink}")
    return video_id, permalink


def facebook_slot_open(s3_client, spain_hour: Optional[int], check_schedule: bool) -> bool:
    """Decide si en esta ejecución toca publicar en Facebook (2/día en horas pico, sin duplicados)."""
    if get_spain_datetime()[0].date() < FB_PAUSED_UNTIL:
        logger.info(f"⏸️ Facebook en pausa hasta el {FB_PAUSED_UNTIL:%d/%m/%Y}.")
        return False
    fb_today, last_fb = get_facebook_publication_stats(s3_client)
    logger.info(f"📊 Facebook hoy: {fb_today}/{MAX_DAILY_FB_REELS}")
    if fb_today >= MAX_DAILY_FB_REELS:
        logger.info("⏸️ Límite diario de Reels en Facebook alcanzado.")
        return False
    if check_schedule:
        spain_now = get_spain_datetime(datetime.datetime.now(datetime.timezone.utc))[0]
        window = next((w for w in FB_WINDOWS if w[0] <= spain_now.hour < w[1]), None)
        if window is None:
            logger.info("⏸️ Facebook: fuera de sus franjas (14:20 y 20:20 España).")
            return False
        if last_fb is not None:
            last_spain = get_spain_datetime(last_fb)[0]
            if last_spain.date() == spain_now.date() and window[0] <= last_spain.hour < window[1]:
                logger.info("⏸️ Facebook: esta franja ya está cubierta.")
                return False
    if last_fb is not None:
        elapsed = (datetime.datetime.now(datetime.timezone.utc) - last_fb).total_seconds() / 60.0
        if elapsed < FB_MIN_INTERVAL_MINUTES:
            logger.info(f"⏸️ Facebook: el último Reel salió hace {int(elapsed)} min. Se espera a la siguiente franja.")
            return False
    return True


# -----------------------------------------------------------------------------
# YouTube Shorts Logic (Publicación de Shorts)
# -----------------------------------------------------------------------------
def publish_youtube_short(s3_client, video_key: str, title: str, description: str, tags: Optional[list] = None) -> Optional[str]:
    """Publishes a vertical video as a YouTube Short using YouTube Data API v3."""
    yt_client_id = os.getenv("YOUTUBE_CLIENT_ID")
    yt_client_secret = os.getenv("YOUTUBE_CLIENT_SECRET")
    yt_refresh_token = os.getenv("YOUTUBE_REFRESH_TOKEN")

    if not yt_client_id or not yt_client_secret or not yt_refresh_token:
        logger.info("ℹ️ YouTube Shorts no configurado. Se omite.")
        return None

    try:
        from google.oauth2.credentials import Credentials
        from googleapiclient.discovery import build
        from googleapiclient.http import MediaFileUpload
    except ImportError:
        logger.error("❌ Librerías de Google API no instaladas. Asegúrate de tener google-api-python-client y google-auth-oauthlib.")
        return None

    logger.info("🚀 [YouTube] Preparando subida de video a YouTube Shorts...")

    creds = Credentials(
        token=None,
        refresh_token=yt_refresh_token,
        token_uri="https://oauth2.googleapis.com/token",
        client_id=yt_client_id,
        client_secret=yt_client_secret,
        scopes=["https://www.googleapis.com/auth/youtube.upload"],
    )

    youtube = build("youtube", "v3", credentials=creds, cache_discovery=False)

    clean_title = title.strip()
    if "#Shorts" not in clean_title and "#shorts" not in clean_title:
        clean_title = f"{clean_title} #Shorts"
    if len(clean_title) > 100:
        clean_title = clean_title[:91].rstrip() + " | #Shorts"

    clean_desc = description.strip()
    if "#Shorts" not in clean_desc and "#shorts" not in clean_desc:
        clean_desc = f"{clean_desc}\n\n#Shorts #YouTubeShorts"

    if tags is None:
        tags = ["Shorts", "Valencia Tribal", "Valencia", "Excursiones Valencia", "España", "Viajes", "Turismo"]

    import tempfile
    with tempfile.NamedTemporaryFile(suffix=".mp4", delete=False) as tmp_file:
        tmp_path = tmp_file.name

    try:
        logger.info(f"⏳ [YouTube] Descargando {video_key} desde R2 para subida directa...")
        s3_client.download_file(Bucket=R2_BUCKET_NAME, Key=video_key, Filename=tmp_path)
        file_size_mb = os.path.getsize(tmp_path) / (1024 * 1024)
        logger.info(f"✅ [YouTube] Video descargado temporalmente ({file_size_mb:.2f} MB).")

        body = {
            "snippet": {
                "title": clean_title,
                "description": clean_desc,
                "tags": tags,
                "categoryId": "19",  # Travel & Events
            },
            "status": {
                "privacyStatus": "public",
                "selfDeclaredMadeForKids": False,
            },
        }

        media = MediaFileUpload(
            tmp_path,
            mimetype="video/mp4",
            chunksize=5 * 1024 * 1024,
            resumable=True,
        )

        logger.info("⏳ [YouTube] Transfiriendo archivo a YouTube Data API v3...")
        insert_request = youtube.videos().insert(
            part="snippet,status",
            body=body,
            media_body=media,
        )

        response = None
        while response is None:
            status_upload, response = insert_request.next_chunk()
            if status_upload:
                logger.info(f"   [YouTube] Progreso de subida: {int(status_upload.progress() * 100)}%")

        video_id = response.get("id")
        if not video_id:
            logger.error(f"❌ [YouTube] Respuesta sin video ID: {response}")
            return None

        yt_permalink = f"https://www.youtube.com/shorts/{video_id}"
        logger.info(f"🌟 [YouTube] ¡Short publicado en YouTube! URL: {yt_permalink}")
        return yt_permalink

    except Exception as e:
        logger.error(f"❌ [YouTube] Error durante la publicación en YouTube Shorts: {e}")
        return None
    finally:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except Exception:
                pass


# -----------------------------------------------------------------------------
# Main Execution Pipeline
# -----------------------------------------------------------------------------
def run_automation(dry_run: bool = False, specific_video: Optional[str] = None, check_schedule: bool = False):
    """Main function executing the publication workflow."""
    print("=" * 70)
    print("  VALENCIA TRIBAL - AUTOMATIZACIÓN DE INSTAGRAM, FACEBOOK & YOUTUBE SHORTS")
    print("=" * 70)

    if dry_run:
        logger.warning("⚠️  MODO DRY-RUN ACTIVADO: No se publicará nada ni se moverán archivos.")

    # 1. Configuración y validación de plataformas
    yt_client_id = os.getenv("YOUTUBE_CLIENT_ID")
    yt_client_secret = os.getenv("YOUTUBE_CLIENT_SECRET")
    yt_refresh_token = os.getenv("YOUTUBE_REFRESH_TOKEN")
    yt_configured = bool(yt_client_id and yt_client_secret and yt_refresh_token)

    fb_configured = is_facebook_configured()
    if not fb_configured:
        logger.info("ℹ️ Facebook no configurado (faltan FACEBOOK_PAGE_ID / token). Se omite Facebook.")

    should_publish_ig = True
    should_publish_yt = yt_configured
    spain_hour = None

    if check_schedule:
        is_valid, spain_hour, is_summer, is_yt_slot = check_publication_schedule()
        if not is_valid:
            logger.info("🏁 Finalizando ejecución según control de horarios.")
            return 0
        should_publish_yt = yt_configured and is_yt_slot
        if yt_configured and not should_publish_yt:
            logger.info("⏸️ Límite diario de YouTube Shorts alcanzado. YouTube descansando.")

    # 2. Inicializar cliente R2
    s3 = get_r2_client()

    should_publish_fb = fb_configured and facebook_slot_open(s3, spain_hour, check_schedule)

    processed_videos = set()

    # --- MODO VIDEO ESPECÍFICO ---
    if specific_video:
        video_key = specific_video
        video_url = get_public_video_url(s3, video_key)
        status = get_video_status(s3, video_key)
        custom_caption = None
        base_no_ext, _ = os.path.splitext(video_key)
        try:
            txt_obj = s3.get_object(Bucket=R2_BUCKET_NAME, Key=f"{base_no_ext}.txt")
            custom_caption = txt_obj["Body"].read().decode("utf-8").strip()
        except Exception:
            pass

        # Instagram
        if should_publish_ig and not status.get("instagram", {}).get("published"):
            _, caption_ig = get_platform_content(s3, video_key, platform="instagram", custom_caption_fallback=custom_caption)
            if not caption_ig:
                logger.warning(f"⚠️ {video_key} no tiene texto para Instagram en 'textos-reels-solo-marruecos.json' ni .txt. Se omite.")
            elif dry_run:
                logger.info(f"🔎 [DRY-RUN] Publicaría en Instagram: {video_key}")
            else:
                container_id = create_reels_container(video_url, caption_ig)
                wait_for_container_processing(container_id)
                media_id, ig_permalink = publish_reels_container(container_id)
                status["instagram"] = {
                    "published": True,
                    "published_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                    "media_id": media_id,
                    "permalink": ig_permalink,
                }
                save_video_status(s3, video_key, status)
                processed_videos.add(video_key)

        # Facebook
        if fb_configured and not status.get("facebook", {}).get("published"):
            fb_title, caption_fb = get_platform_content(s3, video_key, platform="facebook", custom_caption_fallback=custom_caption)
            if not caption_fb:
                logger.warning(f"⚠️ {video_key} no tiene texto para Facebook. Se omite.")
            elif dry_run:
                logger.info(f"🔎 [DRY-RUN] Publicaría en Facebook: {video_key}")
            else:
                fb_video_id, fb_permalink = publish_facebook_reel(video_url, caption_fb, title=fb_title)
                status["facebook"] = {
                    "published": True,
                    "published_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                    "video_id": fb_video_id,
                    "permalink": fb_permalink,
                }
                save_video_status(s3, video_key, status)
                processed_videos.add(video_key)

        # YouTube
        if should_publish_yt and not status.get("youtube", {}).get("published"):
            yt_title, caption_yt = get_platform_content(s3, video_key, platform="youtube", custom_caption_fallback=custom_caption)
            if not caption_yt:
                logger.warning(f"⚠️ {video_key} no tiene texto para YouTube Shorts en 'textos-reels-solo-marruecos.json' ni .txt. Se omite.")
            elif dry_run:
                logger.info(f"🔎 [DRY-RUN] Publicaría en YouTube Shorts: {video_key} (Título: {yt_title})")
            else:
                yt_permalink = publish_youtube_short(s3, video_key, title=yt_title, description=caption_yt)
                if yt_permalink:
                    status["youtube"] = {
                        "published": True,
                        "published_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                        "permalink": yt_permalink,
                    }
                    save_video_status(s3, video_key, status)
                    processed_videos.add(video_key)

        if not dry_run:
            check_and_archive_fully_published(s3, video_key, require_youtube=yt_configured, require_facebook=fb_configured)
        return 0

    # --- MODO AUTOMÁTICO DESDE COLA ---

    # [Paso 1/3] Publicación en Instagram
    ig_video_key = None
    if should_publish_ig:
        logger.info("--- [1/3] PROCESANDO COLA DE INSTAGRAM ---")
        ig_item = get_next_video_from_queue(s3, platform="instagram")
        if ig_item:
            ig_video_key, ig_custom_caption, ig_status = ig_item
            ig_url = get_public_video_url(s3, ig_video_key)
            _, ig_caption = get_platform_content(s3, ig_video_key, platform="instagram", custom_caption_fallback=ig_custom_caption)

            if not ig_caption:
                logger.warning(f"⚠️ {ig_video_key} no tiene texto para Instagram en 'textos-reels-solo-marruecos.json' ni .txt. Se omite.")
            else:
                print("-" * 70)
                print(f"📷 VISTA PREVIA INSTAGRAM REEL [{ig_video_key}]:")
                print(ig_caption[:250] + ("..." if len(ig_caption) > 250 else ""))
                print("-" * 70)

                if dry_run:
                    logger.info(f"🔎 [DRY-RUN] Instagram publicaría: {ig_video_key} (URL: {ig_url[:60]}...)")
                else:
                    container_id = create_reels_container(ig_url, ig_caption)
                    wait_for_container_processing(container_id)
                    media_id, ig_permalink = publish_reels_container(container_id)
                    ig_status["instagram"] = {
                        "published": True,
                        "published_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                        "media_id": media_id,
                        "permalink": ig_permalink,
                    }
                    save_video_status(s3, ig_video_key, ig_status)
                    processed_videos.add(ig_video_key)
                    logger.info(f"✅ Estado de Instagram guardado para {ig_video_key}.")
        else:
            logger.info("ℹ️ No hay videos pendientes de publicación en Instagram.")

    # [Paso 2/3] Publicación en Facebook (2 Reels/día: 14:20 y 20:20 España)
    if should_publish_fb:
        logger.info("--- [2/3] PROCESANDO COLA DE FACEBOOK ---")
        fb_item = get_next_video_from_queue(s3, platform="facebook")
        if fb_item:
            fb_video_key, fb_custom_caption, _ = fb_item
            fb_status = get_video_status(s3, fb_video_key)
            fb_title, fb_caption = get_platform_content(s3, fb_video_key, platform="facebook", custom_caption_fallback=fb_custom_caption)
            if not fb_caption:
                logger.warning(f"⚠️ {fb_video_key} no tiene texto para Facebook. Se omite.")
            else:
                print("-" * 70)
                print(f"📘 VISTA PREVIA FACEBOOK REEL [{fb_video_key}]:")
                print(fb_caption[:250] + ("..." if len(fb_caption) > 250 else ""))
                print("-" * 70)
                if dry_run:
                    logger.info(f"🔎 [DRY-RUN] Facebook publicaría: {fb_video_key}")
                else:
                    try:
                        fb_url = get_public_video_url(s3, fb_video_key)
                        fb_video_id, fb_permalink = publish_facebook_reel(fb_url, fb_caption, title=fb_title)
                        fb_status["facebook"] = {
                            "published": True,
                            "published_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                            "video_id": fb_video_id,
                            "permalink": fb_permalink,
                        }
                        save_video_status(s3, fb_video_key, fb_status)
                        processed_videos.add(fb_video_key)
                        logger.info(f"✅ Estado de Facebook guardado para {fb_video_key}.")
                    except Exception as e:
                        # Un fallo en Facebook no debe frenar YouTube ni el resto
                        logger.error(f"❌ Error publicando en Facebook: {e}")
        else:
            logger.info("ℹ️ No hay videos pendientes de publicación en Facebook.")

    # [Paso 3/3] Publicación en YouTube Shorts (mismas franjas que Instagram)
    yt_video_key = None
    if should_publish_yt:
        logger.info("--- [3/3] PROCESANDO COLA DE YOUTUBE SHORTS ---")
        yt_item = get_next_video_from_queue(s3, platform="youtube")
        if yt_item:
            yt_video_key, yt_custom_caption, _ = yt_item
            # Recargar estado fresco
            yt_status = get_video_status(s3, yt_video_key)
            yt_title, yt_caption = get_platform_content(s3, yt_video_key, platform="youtube", custom_caption_fallback=yt_custom_caption)

            if not yt_caption:
                logger.warning(f"⚠️ {yt_video_key} no tiene texto para YouTube Shorts en 'textos-reels-solo-marruecos.json' ni .txt. Se omite.")
            else:
                print("-" * 70)
                print(f"🎬 VISTA PREVIA YOUTUBE SHORT [{yt_video_key}]:")
                print(f"🏷️ Título: {yt_title}")
                print(yt_caption[:250] + ("..." if len(yt_caption) > 250 else ""))
                print("-" * 70)

                if dry_run:
                    logger.info(f"🔎 [DRY-RUN] YouTube Shorts publicaría: {yt_video_key} (Título: {yt_title})")
                else:
                    yt_permalink = publish_youtube_short(s3, yt_video_key, title=yt_title, description=yt_caption)
                    if yt_permalink:
                        yt_status["youtube"] = {
                            "published": True,
                            "published_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                            "permalink": yt_permalink,
                        }
                        save_video_status(s3, yt_video_key, yt_status)
                        processed_videos.add(yt_video_key)
                        logger.info(f"✅ Estado de YouTube guardado para {yt_video_key}.")
        else:
            logger.info("ℹ️ No hay videos pendientes de publicación en YouTube Shorts.")
    else:
        if yt_configured:
            logger.info("⏸️ YouTube Shorts descansando en esta franja (límite diario alcanzado).")

    # [Paso 3] Comprobación de archivo a published/
    # Un video solo se archiva si se ha publicado en TODAS las plataformas requeridas
    if not dry_run:
        for vkey in processed_videos:
            check_and_archive_fully_published(s3, vkey, require_youtube=yt_configured, require_facebook=fb_configured)
    else:
        logger.info("🔎 [DRY-RUN] Simulación finalizada. No se archivó ningún archivo en R2.")

    print("=" * 70)
    print("🎉 EJECUCIÓN COMPLETADA")
    print("=" * 70)
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Publicar Reels en Instagram y YouTube Shorts automáticamente desde Cloudflare R2.")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Simula el proceso sin publicar en redes ni mover archivos en R2.",
    )
    parser.add_argument(
        "--video",
        type=str,
        default=None,
        help="Especifica la clave exacta del video en R2 para publicar manualmente (ej: queue/ejemplo.mp4).",
    )
    parser.add_argument(
        "--check-schedule",
        action="store_true",
        help="Verifica si la hora actual en España corresponde al horario programado. Si no, finaliza sin publicar.",
    )
    parser.add_argument(
        "--debug",
        action="store_true",
        help="Activa logs detallados de depuración.",
    )

    args = parser.parse_args()
    if args.debug:
        logger.setLevel(logging.DEBUG)

    try:
        sys.exit(run_automation(dry_run=args.dry_run, specific_video=args.video, check_schedule=args.check_schedule))
    except Exception as exc:
        logger.error(f"❌ Error durante la ejecución: {exc}", exc_info=args.debug)
        sys.exit(1)
