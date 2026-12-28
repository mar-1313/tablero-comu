#!/usr/bin/env python3
"""Actualiza los datos de Facebook, Instagram y Brevo del tablero de OSRJA.

El repositorio y sus registros son públicos: acá nunca se imprimen claves ni se
guardan nombres de campañas, de listas o de contactos.
"""
import json, os, sys, urllib.error, urllib.parse, urllib.request
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

RAIZ = Path(os.environ.get("TABLERO_DIR") or Path(__file__).resolve().parent.parent)
META = os.environ.get("META_API_URL", "https://graph.facebook.com/v26.0")
BREVO = os.environ.get("BREVO_API_URL", "https://api.brevo.com/v3")
PACIFICO = ZoneInfo("America/Los_Angeles")  # Meta corta los días en esta zona
HOY = datetime.now(ZoneInfo("America/Argentina/Buenos_Aires")).date()
DIAS_IG = 90
IG_DIARIO = ["reach", "views", "accounts_engaged", "total_interactions",
             "likes", "comments", "saves", "shares"]


class ErrorApi(Exception):
    pass


def pedir(url, params=None, headers=None):
    if params:
        url += "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={"Accept": "application/json", **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        try:
            c = json.loads(e.read())
            c = c.get("error", c)
            detalle = f"{c.get('code', '')} {c.get('message', '')}".strip()
        except (ValueError, AttributeError):
            detalle = ""
        raise ErrorApi(f"HTTP {e.code} {detalle[:200]}") from None
    except (OSError, ValueError) as e:
        raise ErrorApi(f"sin respuesta válida ({type(e).__name__})") from None


def meta(ruta, token, **params):
    return pedir(f"{META}/{ruta}", params, {"Authorization": f"Bearer {token}"})


def leer(nombre):
    p = RAIZ / nombre
    return json.loads(p.read_text("utf-8")) if p.exists() else None


def guardar(nombre, datos):
    (RAIZ / nombre).write_text(json.dumps(datos, ensure_ascii=False, indent=2) + "\n", "utf-8")


def sumar_historial(nombre, punto):
    """Agrega un punto; si ya había uno de hoy, lo reemplaza."""
    p = RAIZ / nombre
    lineas = p.read_text("utf-8").splitlines() if p.exists() else []
    lineas = [l for l in lineas if l.strip() and json.loads(l).get("updated") != punto["updated"]]
    lineas.append(json.dumps(punto, ensure_ascii=False))
    p.write_text("\n".join(lineas) + "\n", "utf-8")


def aviso(msg):
    print(f"::warning::{msg}")


# ---------- Facebook ----------
def buscar_pagina(token):
    paginas = meta("me/accounts", token, limit=100,
                   fields="id,access_token,instagram_business_account").get("data", [])
    buscada = os.environ.get("FB_PAGE_ID", "").strip()
    if buscada:
        paginas = [p for p in paginas if p["id"] == buscada]
    if not paginas:
        raise ErrorApi("la clave de Meta no tiene acceso a la página")
    if len(paginas) > 1:
        raise ErrorApi("la clave ve varias páginas: cargá la variable FB_PAGE_ID")
    return paginas[0]


def serie_fb(pagina, metrica, periodo):
    """{día: valor}. Meta fecha cada valor al cierre, o sea al día siguiente."""
    r = meta(f"{pagina['id']}/insights", pagina["access_token"], metric=metrica, period=periodo,
             since=(HOY - timedelta(days=62)).isoformat(), until=HOY.isoformat())
    out = {}
    for m in r.get("data", []):
        for v in m.get("values", []):
            if isinstance(v.get("value"), (int, float)):
                cierre = datetime.strptime(v["end_time"], "%Y-%m-%dT%H:%M:%S%z")
                out[cierre.astimezone(PACIFICO).date() - timedelta(days=1)] = v["value"]
    return out


def variacion(actual, previo):
    if actual is None or not previo:
        return None
    return round((actual - previo) / abs(previo) * 100, 1)


def actualizar_facebook(pagina):
    metricas = {"views": "page_media_view", "followers_gained": "page_daily_follows_unique",
                "unfollows": "page_daily_unfollows_unique", "page_visits": "page_views_total",
                "interactions": "page_post_engagements", "video_3s_views": "page_video_views"}
    actual, previo, fin, faltan = {}, {}, None, []
    for campo, metrica in metricas.items():
        try:
            s = serie_fb(pagina, metrica, "days_28")
        except ErrorApi as e:
            aviso(f"Facebook, {metrica}: {e}")
            s = {}
        if not s:
            faltan.append(campo)
        ultimo = max(s) if s else None
        fin = max(filter(None, [fin, ultimo]), default=None)
        actual[campo] = s.get(ultimo)
        previo[campo] = s.get(ultimo - timedelta(days=28)) if ultimo else None
    if actual["views"] is None and actual["page_visits"] is None:
        raise ErrorApi("Facebook no devolvió datos")

    def neto(d):
        a, b = d["followers_gained"], d["unfollows"]
        return None if a is None or b is None else a - b

    tiempo = None
    try:
        s = serie_fb(pagina, "page_video_view_time", "day")
        seg = sum(v for d, v in s.items() if fin - timedelta(days=27) <= d <= fin) / 1000
        if s:
            tiempo = f"{int(seg // 60)} min {int(seg % 60)} s"
    except ErrorApi as e:
        aviso(f"Facebook, tiempo de video: {e}")

    f = lambda d: d.strftime("%d/%m/%Y")
    datos = {"updated": HOY.isoformat(), "method": "api", "source": "API oficial de Meta",
             "period": f"{f(fin - timedelta(days=27))} – {f(fin)} (28 días)"}
    for c in metricas:
        datos[c] = actual[c]
        datos[c + "_delta_pct"] = variacion(actual[c], previo[c])
    datos.update(net_follows=neto(actual), net_follows_delta_pct=variacion(neto(actual), neto(previo)),
                 watch_time=tiempo, conversations_started=None, conversations_delta_pct=None,
                 ads_status="La actualización automática no mide campañas pagas.", stale=False)
    guardar("facebook-data.json", datos)
    sumar_historial("facebook-history.jsonl", datos)
    if faltan:
        raise ErrorApi("se guardó, pero faltaron: " + ", ".join(faltan))


# ---------- Instagram ----------
def dia_ig(ig, token, dia):
    desde = datetime.combine(dia, time(), PACIFICO)
    hasta = datetime.combine(dia + timedelta(days=1), time(), PACIFICO)
    base = dict(period="day", metric_type="total_value",
                since=int(desde.timestamp()), until=int(hasta.timestamp()))
    fila = {"date": dia.isoformat()}
    for m in meta(f"{ig}/insights", token, metric=",".join(IG_DIARIO), **base).get("data", []):
        fila[m["name"]] = m.get("total_value", {}).get("value")
    r = meta(f"{ig}/insights", token, metric="follows_and_unfollows", breakdown="follow_type", **base)
    fila["follower_count"] = None
    for clave, valor in desglose(r):
        if clave == ["FOLLOWER"]:
            fila["follower_count"] = valor
    return fila


def desglose(r):
    for m in r.get("data", []):
        for b in m.get("total_value", {}).get("breakdowns", []):
            for x in b.get("results", []):
                yield x["dimension_values"], x["value"]


def actualizar_instagram(ig, token):
    fallas = []
    perfil = meta(ig, token, fields="username,followers_count,media_count")
    previo = leer("instagram-data.json") or {}
    inicio = HOY - timedelta(days=DIAS_IG)
    dias = {d["date"]: d for d in previo.get("daily", []) if d["date"] >= inicio.isoformat()}
    for i in range(1, DIAS_IG + 1):
        dia = HOY - timedelta(days=i)
        # Los últimos días se vuelven a pedir porque Meta los sigue corrigiendo.
        if i > 4 and dia.isoformat() in dias:
            continue
        try:
            dias[dia.isoformat()] = dia_ig(ig, token, dia)
        except ErrorApi as e:
            aviso(f"Instagram, {dia}: {e}")
            fallas.append("algunos días")
            break  # los que falten se completan en la próxima corrida

    posteos = []
    lista = meta(f"{ig}/media", token, limit=50, fields="id,timestamp,caption,media_type,"
                 "media_product_type,permalink,like_count,comments_count").get("data", [])
    for p in lista:
        if p["timestamp"][:10] < inicio.isoformat():
            continue
        try:
            ins = {m["name"]: m["values"][0]["value"] for m in meta(
                f"{p['id']}/insights", token,
                metric="reach,views,total_interactions,saved,shares").get("data", [])}
        except ErrorApi as e:
            aviso(f"Instagram, un posteo: {e}")
            fallas.append("algunos posteos")
            ins = {}
        posteos.append({
            "timestamp": p["timestamp"], "media_caption": p.get("caption", ""),
            "media_type": "REEL" if p.get("media_product_type") == "REELS" else p["media_type"],
            "media_permalink": p.get("permalink"), "media_reach": ins.get("reach"),
            "media_engagement": ins.get("total_interactions"), "media_views": ins.get("views"),
            "media_like_count": p.get("like_count"), "media_comments_count": p.get("comments_count"),
            "media_saved": ins.get("saved"), "media_shares": ins.get("shares")})

    audiencia = {"genAge": previo.get("genAge", []), "cities": previo.get("cities", [])}
    base = dict(metric="follower_demographics", period="lifetime",
                metric_type="total_value", timeframe="this_month")
    try:
        # Meta ordena las dimensiones como quiere: se reconoce la edad por sus dígitos.
        filas = []
        for dims, v in desglose(meta(f"{ig}/insights", token, breakdown="age,gender", **base)):
            edad = next(d for d in dims if d[:1].isdigit())
            genero = next(d for d in dims if not d[:1].isdigit())
            filas.append({"audience_gender_age_name": f"{genero}.{edad}", "audience_gender_age_size": v})
        ciudades = [{"city": d[0], "audience_city_size": v}
                    for d, v in desglose(meta(f"{ig}/insights", token, breakdown="city", **base))]
        audiencia = {"genAge": filas or audiencia["genAge"], "cities": ciudades or audiencia["cities"]}
    except (ErrorApi, StopIteration) as e:
        aviso(f"Instagram, audiencia: {e}")
        fallas.append("audiencia")

    guardar("instagram-data.json", {
        "updated": HOY.isoformat(), "source": "API oficial de Meta",
        "profile": {k: perfil.get(k) for k in ("username", "followers_count", "media_count")},
        "daily": [dias[k] for k in sorted(dias)], "media": posteos, **audiencia})
    sumar_historial("instagram-history.jsonl",
                    {"updated": HOY.isoformat(), "followers_total": perfil.get("followers_count")})
    if fallas:
        raise ErrorApi("se guardó, pero faltaron: " + ", ".join(sorted(set(fallas))))


# ---------- Brevo ----------
def actualizar_brevo(clave):
    h = {"api-key": clave}
    camp = pedir(f"{BREVO}/emailCampaigns", {"status": "sent", "statistics": "globalStats",
                 "limit": 30, "sort": "desc", "excludeHtmlContent": "true"}, h).get("campaigns", [])
    suscriptores, desde = 0, 0
    while True:
        r = pedir(f"{BREVO}/contacts/lists", {"limit": 50, "offset": desde}, h)
        listas = r.get("lists") or []
        suscriptores += sum(l.get("uniqueSubscribers") or 0 for l in listas)
        desde += 50
        if not listas or desde >= r.get("count", 0):
            break
    salida = []
    for c in camp:
        if not c.get("sentDate"):
            continue
        s = (c.get("statistics") or {}).get("globalStats") or {}
        a, m, d = c["sentDate"][:10].split("-")
        # El nombre interno no se publica: puede decir a quién iba dirigido el envío.
        salida.append({"name": f"Envío del {d}/{m}/{a}", "sentDate": c["sentDate"][:10],
                       "statistics": {"globalStats": {k: s.get(k, 0) for k in (
                           "delivered", "uniqueViews", "uniqueClicks", "unsubscriptions")}}})
    guardar("email-data.json", {"updated": HOY.isoformat(), "source": "API de Brevo",
                                "campaigns": salida, "subscribers_total": suscriptores})


def main():
    fallo, hechos = False, []
    token = os.environ.get("META_TOKEN", "").strip()
    brevo = os.environ.get("BREVO_API_KEY", "").strip()

    def correr(nombre, fn):
        nonlocal fallo
        try:
            r = fn()
            hechos.append(f"- {nombre}: al día")
            return r
        except ErrorApi as e:
            motivo = str(e)
        except Exception as e:  # un canal roto no frena a los demás
            motivo = f"respuesta inesperada ({type(e).__name__})"
        fallo = True
        hechos.append(f"- {nombre}: {motivo}")
        print(f"::error::{nombre}: {motivo}")

    if token:
        pagina = correr("Conexión con Meta", lambda: buscar_pagina(token))
        if pagina:
            correr("Facebook", lambda: actualizar_facebook(pagina))
            ig = (pagina.get("instagram_business_account") or {}).get("id")
            if ig:
                correr("Instagram", lambda: actualizar_instagram(ig, token))
            else:
                fallo = True
                hechos.append("- Instagram: la cuenta no está vinculada a la página")
    else:
        hechos.append("- Facebook e Instagram: falta cargar META_TOKEN")
    if brevo:
        correr("Brevo", lambda: actualizar_brevo(brevo))
    else:
        hechos.append("- Brevo: falta cargar BREVO_API_KEY")

    resumen = "## Tablero OSRJA\n\n" + "\n".join(hechos) + "\n"
    print(resumen)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as f:
            f.write(resumen)
    return 1 if fallo else 0


if __name__ == "__main__":
    sys.exit(main())
