#!/usr/bin/env python3
"""
Comprueba que los secretos de la automatización funcionan, SIN publicar nada
y SIN mostrar nunca el valor de ningún token.
- INSTAGRAM_ACCESS_TOKEN  -> lee la cuenta de Instagram
- FACEBOOK_PAGE_ACCESS_TOKEN + FACEBOOK_PAGE_ID -> lee la página y comprueba permisos de Reels
- R2 (reels y blog-social) -> lista el bucket
- YouTube -> renueva el token de acceso con el refresh token
Sale con código 1 si algo falla.
"""
import os
import sys
import requests

V = os.getenv("GRAPH_API_VERSION", "v21.0")
G = f"https://graph.facebook.com/{V}"
fallos = []


def ok(msg):
    print(f"✅ {msg}")


def ko(msg):
    print(f"❌ {msg}")
    fallos.append(msg)


def err(r):
    try:
        e = r.json().get("error", {})
        return f"{e.get('message', r.text)} (código {e.get('code', '')})"
    except Exception:
        return r.text[:200]


# --- Instagram ---
ig_token = os.getenv("INSTAGRAM_ACCESS_TOKEN", "").strip()
ig_user = os.getenv("INSTAGRAM_USER_ID", "").strip()
if not ig_token or not ig_user:
    ko("Instagram: faltan INSTAGRAM_ACCESS_TOKEN o INSTAGRAM_USER_ID")
else:
    r = requests.get(f"{G}/{ig_user}", params={"fields": "username", "access_token": ig_token}, timeout=20)
    if r.status_code == 200:
        ok(f"Instagram: token válido, cuenta @{r.json().get('username')}")
    else:
        ko(f"Instagram: {err(r)}")

# --- Facebook (página) ---
page_id = os.getenv("FACEBOOK_PAGE_ID", "").strip()
page_token = os.getenv("FACEBOOK_PAGE_ACCESS_TOKEN", "").strip()
if not page_id or not page_token:
    ko("Facebook: faltan FACEBOOK_PAGE_ID o FACEBOOK_PAGE_ACCESS_TOKEN")
else:
    r = requests.get(f"{G}/me", params={"fields": "id,name", "access_token": page_token}, timeout=20)
    if r.status_code != 200:
        ko(f"Facebook: {err(r)}")
    elif str(r.json().get("id")) != page_id:
        ko(f"Facebook: el token es de '{r.json().get('name')}' ({r.json().get('id')}), no de FACEBOOK_PAGE_ID")
    else:
        ok(f"Facebook: token de página válido para '{r.json().get('name')}'")
        # Lectura de la lista de reels de la página (no publica nada)
        r2 = requests.get(f"{G}/{page_id}/video_reels", params={"limit": 1, "access_token": page_token}, timeout=20)
        if r2.status_code == 200:
            ok("Facebook: acceso a Reels de la página correcto")
        else:
            ko(f"Facebook Reels: {err(r2)}")

# --- Cloudflare R2 ---
try:
    import boto3
    from botocore.config import Config
    acc = os.getenv("R2_ACCOUNT_ID")
    s3 = boto3.client(
        "s3",
        endpoint_url=f"https://{acc}.r2.cloudflarestorage.com",
        aws_access_key_id=os.getenv("R2_ACCESS_KEY_ID"),
        aws_secret_access_key=os.getenv("R2_SECRET_ACCESS_KEY"),
        region_name="auto",
        config=Config(signature_version="s3v4"),
    )
    for var in ("R2_BUCKET_NAME", "R2_BUCKET_NAME_BLOG_SOCIAL"):
        b = os.getenv(var)
        if not b:
            continue
        resp = s3.list_objects_v2(Bucket=b, MaxKeys=1000)
        ok(f"R2 ({var}): acceso correcto, {resp.get('KeyCount', 0)} archivos")
except Exception as e:
    ko(f"R2: {e}")

# --- YouTube ---
cid, csec, rtok = (os.getenv(k, "").strip() for k in ("YOUTUBE_CLIENT_ID", "YOUTUBE_CLIENT_SECRET", "YOUTUBE_REFRESH_TOKEN"))
if cid and csec and rtok:
    r = requests.post(
        "https://oauth2.googleapis.com/token",
        data={"client_id": cid, "client_secret": csec, "refresh_token": rtok, "grant_type": "refresh_token"},
        timeout=20,
    )
    if r.status_code == 200 and r.json().get("access_token"):
        ok("YouTube: refresh token válido")
    else:
        ko(f"YouTube: {r.json().get('error_description') or r.json().get('error') or r.text[:200]}")
else:
    print("ℹ️ YouTube: no configurado")

print()
if fallos:
    print(f"Hay {len(fallos)} problema(s).")
    sys.exit(1)
print("Todo correcto.")
