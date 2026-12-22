#!/usr/bin/env python3
"""Monitor de stock interactivo con Telegram: solo avisa, no compra.
Funciona en casa (polling continuo) y en GitHub Actions (una pasada por cron)."""

import copy
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor

# ---------- Configura aquí ----------
TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN") or ""   # casa: pega tu token; GitHub: déjalo vacío
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID") or "9103162398"

PARES_INICIALES = [
    {"sku": "IW9834", "nombre": "yachty", "filtro": ["force", "af1"]},
    {"sku": "IO8766", "nombre": "nigo", "filtro": ["force", "af1"]},
    { "sku": "IU0734-001", "nombre": "Anthracite and Aurora Green", "filtro": [] },
]

# Si alguna tienda maneja solo MX, agrega: "mx": {"7", "7.5", "8"}
TALLAS = {"us": {"9", "9.5", "10"}, "cm": {"27", "27.5", "28"}}

MINUTOS = 5
TIENDAS = [
    "https://99store.mx",
    "https://lustmexico.com",
    "https://www.headquarterstore.com",
    "https://barriowarrior.com",
]
PAGINAS_SOUL = [
    "https://soul.com.mx/nuevo.html",
    "https://soul.com.mx/calzado.html",
]

ARCHIVO_ESTADO = "estado.json"
MAX_WORKERS = 6
PAUSA_SEG = 1800                # 30 min si una tienda responde 403/429
TTL_DESCARTADOS_SEG = 86400     # 24 h antes de reevaluar productos descartados
LIMITE_MSG_TELEGRAM = 3800      # margen bajo el límite de 4096 caracteres
LONG_POLL_LOCAL_SEG = 15        # tiempo de respuesta en casa (~instantáneo)
# ------------------------------------

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json,text/html;q=0.9,*/*;q=0.8",
    "Accept-Language": "es-MX,es;q=0.9,en;q=0.8",
}

PREFIJO_RE = (
    r"^(?:(?:ey|hey|oye|hola|buenas|porfa|por\s+favor|bot|"
    r"me\s+puedes|puedes|quiero|ay[uú]dame\s+a)\s*[,!.:]*\s*)*"
)
ADD_RE = re.compile(
    PREFIJO_RE
    + r"/?(?:agrega(?:r|me|lo)?|a[ñn]ade|a[ñn]adir|mete(?:r)?|suma(?:r)?|"
    + r"monitorea(?:r)?|busca(?:r)?)"
    + r"(?:\s+(?:este|el|un|otro|nuevo))?"
    + r"(?:\s+(?:par|tenis|sneaker|modelo|c[oó]digo|codigo))?"
    + r"(?:\s*[:,-])?\s*(.*)$",
    re.IGNORECASE,
)
DEL_RE = re.compile(
    PREFIJO_RE
    + r"/?(?:quita(?:r|me|lo)?|elimina(?:r)?|borra(?:r)?|saca(?:r)?|deja\s+de\s+buscar)"
    + r"(?:\s+(?:este|el|un))?"
    + r"(?:\s+(?:par|tenis|sneaker|modelo|c[oó]digo|codigo))?"
    + r"(?:\s*[:,-])?\s*(.+)$",
    re.IGNORECASE,
)
LIST_RE = re.compile(
    PREFIJO_RE + r"/?(?:lista|listar|pares|ver\s+pares|monitoreando|qu[eé]\s+(?:est[aá]s\s+)?buscas)\s*[?!.]*$",
    re.IGNORECASE,
)
TALLAS_RE = re.compile(PREFIJO_RE + r"/?(?:tallas|ver\s+tallas|mis\s+tallas)\s*[?!.]*$", re.IGNORECASE)
CANCEL_RE = re.compile(PREFIJO_RE + r"/?(?:cancela(?:r)?|olv[ií]dalo|ya\s+no|nada)\s*[.!]*$", re.IGNORECASE)
HELP_RE = re.compile(
    PREFIJO_RE + r"/?(?:start|help|ayuda|estado|status|ping|hola|buenas|sigues\s+(?:activo|vivo))\s*[?!.]*$",
    re.IGNORECASE,
)
SKU_RE = re.compile(r"\b([A-Za-z]{1,3}\d{3,6}(?:-[A-Za-z0-9]{2,4})?|\d{5,6}-\d{3})\b")
URL_PRODUCTO_RE = re.compile(r"https?://\S+/products/([A-Za-z0-9\-_%]+)\S*", re.IGNORECASE)
CORTESIA_FINAL_RE = re.compile(r"\s+(?:por\s+favor|porfa|pls|gracias)\s*[.!?]*$", re.IGNORECASE)


def descargar(url, datos=None, timeout=20, reintentos=2):
    req = urllib.request.Request(url, datos, HEADERS)
    for intento in range(reintentos + 1):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            if e.code in (500, 502, 503, 504) and intento < reintentos:
                time.sleep(2 ** intento)
                continue
            raise
        except (urllib.error.URLError, TimeoutError, OSError):
            if intento < reintentos:
                time.sleep(2 ** intento)
                continue
            raise


def telegram_api(metodo, params=None, timeout=25):
    if not TELEGRAM_TOKEN:
        return None
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/{metodo}"
    datos = urllib.parse.urlencode(params).encode() if params else None
    for intento in range(2):
        try:
            raw = descargar(url, datos=datos, timeout=timeout, reintentos=1)
            resp = json.loads(raw)
            return resp if isinstance(resp, dict) and resp.get("ok") else None
        except urllib.error.HTTPError as e:
            cuerpo = ""
            try:
                cuerpo = e.read().decode("utf-8", "replace")
            except Exception:
                pass
            if e.code == 429 and intento == 0:
                espera = 3
                try:
                    espera = min(10, max(1, int(json.loads(cuerpo)["parameters"]["retry_after"])))
                except Exception:
                    pass
                time.sleep(espera)
                continue
            if e.code == 409:
                print(
                    "⚠ Telegram 409 (Conflict): hay otra instancia usando el mismo bot "
                    "(ej. casa y GitHub Actions al mismo tiempo).",
                    flush=True,
                )
            else:
                print(f"✖ Telegram {metodo} HTTP {e.code}", flush=True)
            return None
        except Exception as e:
            print(f"✖ Telegram {metodo}: {type(e).__name__}", flush=True)
            return None
    return None


def dividir_mensaje(texto, limite=LIMITE_MSG_TELEGRAM):
    bloques, actual = [], ""
    for linea in texto.split("\n"):
        while len(linea) > limite:
            if actual:
                bloques.append(actual)
                actual = ""
            bloques.append(linea[:limite])
            linea = linea[limite:]
        candidato = f"{actual}\n{linea}" if actual else linea
        if len(candidato) > limite:
            bloques.append(actual)
            actual = linea
        else:
            actual = candidato
    if actual:
        bloques.append(actual)
    return bloques


def avisar(mensaje):
    print(f"\n🔔 {mensaje}\n", flush=True)
    if not TELEGRAM_TOKEN:
        return True
    bloques = dividir_mensaje(mensaje)
    for idx, bloque in enumerate(bloques):
        resp = telegram_api(
            "sendMessage",
            {
                "chat_id": TELEGRAM_CHAT_ID,
                "text": bloque,
                "disable_web_page_preview": "true",
            },
        )
        if not resp:
            return False
        if idx + 1 < len(bloques):
            time.sleep(0.3)
    return True


def enviar_lote_alertas(alertas, stock):
    grupo, largo = [], 0
    for item in alertas:
        msg = item[2]
        extra = len(msg) + (2 if grupo else 0)
        if grupo and largo + extra > LIMITE_MSG_TELEGRAM:
            if avisar("\n\n".join(x[2] for x in grupo)):
                for fuente, url, _, tallas, _ in grupo:
                    stock[fuente][url] = tallas
            grupo, largo = [], 0
        grupo.append(item)
        largo += len(msg) + (2 if len(grupo) > 1 else 0)
    if grupo and avisar("\n\n".join(x[2] for x in grupo)):
        for fuente, url, _, tallas, _ in grupo:
            stock[fuente][url] = tallas


def normalizar_num(valor):
    try:
        return format(float(valor), "g")
    except ValueError:
        return valor


def talla_ok(titulo):
    t = str(titulo or "").lower().replace(",", ".").strip()
    if not t or t == "default title":
        return True
    reconocida = False
    for unidad, mias in TALLAS.items():
        mias_norm = {normalizar_num(x) for x in mias}
        nums = (
            re.findall(rf"(\d+(?:\.\d+)?)\s*{re.escape(unidad)}\b", t)
            + re.findall(rf"\b{re.escape(unidad)}\s*(\d+(?:\.\d+)?)", t)
        )
        if nums:
            reconocida = True
            if mias_norm & {normalizar_num(n) for n in nums}:
                return True
    if reconocida:
        return False
    solo_num = re.fullmatch(r"(\d+(?:\.\d+)?)", t)
    if solo_num:
        todas = {normalizar_num(x) for s in TALLAS.values() for x in s}
        return normalizar_num(solo_num.group(1)) in todas
    return True   # formato desconocido (ej. EU/MX sin configurar): mejor avisar


def es_mi_par(texto, pares):
    t_low = str(texto or "").lower()
    t_words = re.sub(r"[-_/]+", " ", t_low)
    t_compact = re.sub(r"[\s\-_/]+", "", t_low)
    for par in pares:
        sku = (par.get("sku") or "").strip()
        nombre = (par.get("nombre") or "").strip()
        filtro = par.get("filtro") or []
        if sku:
            sku_c = re.sub(r"[\s\-_/]+", "", sku.lower())
            if sku_c and sku_c in t_compact:
                return True
        if nombre:
            palabras = [w for w in re.sub(r"[-_/]+", " ", nombre.lower()).split() if w]
            if palabras and all(re.search(rf"\b{re.escape(w)}\b", t_words) for w in palabras):
                if not filtro or any(re.search(rf"\b{re.escape(f.lower())}\b", t_words) for f in filtro):
                    return True
    return False


def revisar_tienda(tienda, pares, descartados_set):
    if not pares:
        return {}, set(), False, False
    terminos = list(
        dict.fromkeys(
            x.strip()
            for par in pares
            for x in (par.get("sku", ""), par.get("nombre", ""))
            if x and x.strip()
        )
    )
    handles = set()
    hubo_error = False
    for texto in terminos:
        q = urllib.parse.urlencode(
            {
                "q": texto,
                "resources[type]": "product",
                "resources[limit]": 10,
                "resources[options][fields]": "title,product_type,variants.title,variants.sku,vendor",
            }
        )
        try:
            datos = json.loads(descargar(f"{tienda}/search/suggest.json?{q}"))
            if not isinstance(datos, dict):
                raise ValueError("Respuesta JSON no es un objeto")
            productos = ((datos.get("resources") or {}).get("results") or {}).get("products") or []
            if not isinstance(productos, list):
                raise ValueError("Estructura 'products' inesperada")
            handles |= {p["handle"] for p in productos if isinstance(p, dict) and p.get("handle")}
        except urllib.error.HTTPError as e:
            print(f"⚠ {tienda} (suggest '{texto}'): HTTP {e.code}", flush=True)
            if e.code in (403, 429):
                return {}, set(), True, True
            hubo_error = True
        except Exception as e:
            print(f"⚠ {tienda} (suggest '{texto}'): {e}", flush=True)
            hubo_error = True

    hallados = {}
    nuevos_descartados = set()
    pausar = False
    for handle in handles:
        url = f"{tienda}/products/{handle}"
        if url in descartados_set:
            continue
        time.sleep(0.5)
        try:
            p = json.loads(descargar(url + ".js"))
        except urllib.error.HTTPError as e:
            if e.code == 404:
                continue
            print(f"⚠ {tienda} ({handle}): HTTP {e.code}", flush=True)
            hubo_error = True
            if e.code in (403, 429):
                pausar = True
                break
            continue
        except Exception as e:
            print(f"⚠ {tienda} ({handle}): {e}", flush=True)
            hubo_error = True
            continue

        if not isinstance(p, dict):
            continue
        variants = p.get("variants") or []
        titulo = str(p.get("title") or handle)
        skus = " ".join(str(v.get("sku") or "") for v in variants if isinstance(v, dict))
        if not es_mi_par(f"{titulo} {handle} {skus}", pares):
            nuevos_descartados.add(url)
            continue
        tallas = sorted(
            {
                (str(v.get("title") or "").strip() or "Revisa la página")
                for v in variants
                if isinstance(v, dict) and v.get("available") is True and talla_ok(v.get("title", ""))
            }
        )
        hallados[url] = (titulo, tallas)

    return hallados, nuevos_descartados, hubo_error, pausar


def revisar_soul(pagina, pares, descartados_set):
    if not pares:
        return {}, set(), False, False
    try:
        html = descargar(pagina)
    except urllib.error.HTTPError as e:
        if e.code in (403, 429):
            return {}, set(), True, True
        raise
    enlaces_todos = list(
        dict.fromkeys(
            urllib.parse.urljoin(pagina, h)
            for h in re.findall(r'href="([^"]+)"', html)
            if "-detail" in h
        )
    )
    print(f"   ↳ {pagina}: {len(enlaces_todos)} enlaces '-detail' leídos", flush=True)
    hallados = {
        e: ("Soul publicó tu par", ["revisa en la página"])
        for e in enlaces_todos
        if es_mi_par(e, pares)
    }
    return hallados, set(), False, False


def formatear_par(par):
    partes = []
    if par.get("sku"):
        partes.append(par["sku"])
    if par.get("nombre"):
        partes.append(par["nombre"])
    texto = " | ".join(partes)
    if par.get("filtro"):
        texto += f" (filtro: {', '.join(par['filtro'])})"
    return texto


def texto_lista_pares(estado):
    pares = estado.get("pares", [])
    if not pares:
        return "No tienes pares en monitoreo. Escríbeme: ey agrega este par DZ5485-612 chicago"
    lineas = [f"{i}. {formatear_par(p)}" for i, p in enumerate(pares, 1)]
    return "Pares monitoreados:\n" + "\n".join(lineas)


def texto_ayuda(estado):
    return (
        f"Monitor activo ({len(estado.get('pares', []))} pares en "
        f"{len(TIENDAS) + len(PAGINAS_SOUL)} fuentes).\n\n"
        "Puedes escribirme:\n"
        "• ey agrega este par DZ5485-612 jordan 1 chicago\n"
        "• ey agrega este par\n"
        "• quita yachty  (o el código SKU)\n"
        "• lista\n"
        "• tallas"
    )


def parsear_par(entrada):
    limpio = CORTESIA_FINAL_RE.sub("", entrada.strip()).strip(" :,-")
    handle_nombre = ""
    m_url = URL_PRODUCTO_RE.search(limpio)
    if m_url:
        handle_nombre = re.sub(r"[-_]+", " ", urllib.parse.unquote(m_url.group(1))).strip().lower()
        limpio = (limpio[: m_url.start()] + " " + limpio[m_url.end() :]).strip()

    sku = ""
    m_sku = SKU_RE.search(limpio)
    if m_sku:
        sku = m_sku.group(1).upper()
        limpio = (limpio[: m_sku.start()] + " " + limpio[m_sku.end() :]).strip()

    nombre = re.sub(r"\s+", " ", limpio).strip(" :,-").lower()
    if not nombre and handle_nombre:
        nombre = handle_nombre
    return sku, nombre


def agregar_par(sku, nombre, estado, en_github):
    if not sku and not nombre:
        estado["esperando_par"] = True
        return (
            "Claro, pásame el código (SKU) y/o el nombre del par y lo agrego.\n"
            "Ejemplo: DZ5485-612 jordan 1 chicago"
        ), False

    sku_c = re.sub(r"[\s\-_/]+", "", sku.lower())
    for existente in estado.setdefault("pares", []):
        ex_sku_c = re.sub(r"[\s\-_/]+", "", (existente.get("sku") or "").lower())
        ex_nom = (existente.get("nombre") or "").strip().lower()
        if (sku_c and sku_c == ex_sku_c) or (nombre and nombre == ex_nom and (not sku_c or not ex_sku_c or sku_c == ex_sku_c)):
            return f"Ese par ya está en la lista:\n• {formatear_par(existente)}", False

    nuevo = {"sku": sku, "nombre": nombre, "filtro": []}
    estado["pares"].append(nuevo)
    estado["descartados"] = {}   # reevaluar productos descartados con el nuevo par
    estado["esperando_par"] = False

    nota_sku = (
        "\n(Tip: si también tienes el código SKU, es aún más exacto.)"
        if not sku
        else ""
    )
    cuando = "Lo incluyo en esta misma revisión." if en_github else "Lo reviso ahora mismo."
    return f"Listo, agregué este par:\n• {formatear_par(nuevo)}\n{cuando}{nota_sku}", True


def quitar_par(consulta, estado):
    q = consulta.strip(" :,-").lower()
    q_c = re.sub(r"[\s\-_/]+", "", q)
    if len(q) < 2:
        return "Dime al menos 2 caracteres del código SKU o del nombre para quitarlo.", False

    conservados, quitados = [], []
    for p in estado.get("pares", []):
        p_sku_c = re.sub(r"[\s\-_/]+", "", (p.get("sku") or "").lower())
        p_nom = (p.get("nombre") or "").lower()
        coincide = (p_sku_c and q_c in p_sku_c) or (p_nom and q in p_nom)
        if coincide:
            quitados.append(p)
        else:
            conservados.append(p)

    if not quitados:
        return f"No encontré '{consulta}' en tu lista.\n\n{texto_lista_pares(estado)}", False

    estado["pares"] = conservados
    estado["descartados"] = {}
    resumen = "\n".join(f"• {formatear_par(p)}" for p in quitados)
    return f"Listo, quité:\n{resumen}\n\n{texto_lista_pares(estado)}", True


def interpretar_mensaje(texto, estado, en_github):
    t = texto.strip()

    if CANCEL_RE.match(t):
        estaba_esperando = bool(estado.pop("esperando_par", False))
        return ("Cancelado, no agregué nada." if estaba_esperando else "Listo, aquí sigo pendiente."), False

    if LIST_RE.match(t):
        estado["esperando_par"] = False
        return texto_lista_pares(estado), False

    if TALLAS_RE.match(t):
        estado["esperando_par"] = False
        lineas = [f"• {u.upper()}: {', '.join(sorted(v))}" for u, v in TALLAS.items()]
        return "Tallas configuradas:\n" + "\n".join(lineas), False

    m_del = DEL_RE.match(t)
    if m_del:
        estado["esperando_par"] = False
        return quitar_par(m_del.group(1), estado)

    m_add = ADD_RE.match(t)
    if m_add:
        sku, nombre = parsear_par(m_add.group(1))
        return agregar_par(sku, nombre, estado, en_github)

    if HELP_RE.match(t):
        estado["esperando_par"] = False
        return texto_ayuda(estado), False

    if estado.get("esperando_par"):
        sku, nombre = parsear_par(t)
        return agregar_par(sku, nombre, estado, en_github)

    return f"Recibido. Para agregar o quitar pares dime algo así:\n\n{texto_ayuda(estado)}", False


def procesar_mensajes_telegram(estado, long_poll=0, en_github=False):
    if not TELEGRAM_TOKEN:
        return False
    params = {
        "timeout": long_poll,
        "allowed_updates": json.dumps(["message"]),
    }
    if estado.get("telegram_offset"):
        params["offset"] = estado["telegram_offset"]

    resp = telegram_api("getUpdates", params, timeout=long_poll + 15)
    if not resp:
        return False
    updates = resp.get("result") or []
    if not updates:
        return False

    cambio_pares = False
    offset_inicial = estado.get("telegram_offset", 0)

    for upd in updates:
        upd_id = upd.get("update_id")
        if isinstance(upd_id, int):
            estado["telegram_offset"] = max(estado.get("telegram_offset", 0), upd_id + 1)

        msg = upd.get("message") or {}
        chat_id = str((msg.get("chat") or {}).get("id", ""))
        if TELEGRAM_CHAT_ID and chat_id != str(TELEGRAM_CHAT_ID):
            continue

        texto = (msg.get("text") or msg.get("caption") or "").strip()
        if not texto:
            avisar("Solo leo mensajes de texto. Prueba con: ey agrega este par DZ5485-612 chicago")
            continue

        respuesta, modificado = interpretar_mensaje(texto, estado, en_github)
        cambio_pares = cambio_pares or modificado
        avisar(respuesta)

    if cambio_pares or estado.get("telegram_offset", 0) != offset_inicial:
        guardar_estado(estado)
    return cambio_pares


def cargar_estado():
    try:
        with open(ARCHIVO_ESTADO, encoding="utf-8") as f:
            estado = json.load(f)
        if not isinstance(estado, dict):
            estado = {}
    except (OSError, ValueError):
        estado = {}

    if "pares" not in estado or not isinstance(estado["pares"], list):
        estado["pares"] = copy.deepcopy(PARES_INICIALES)
    estado.setdefault("stock", {})
    estado.setdefault("descartados", {})
    estado.setdefault("pausas", {})
    estado.setdefault("telegram_offset", 0)
    estado.setdefault("esperando_par", False)
    return estado


def guardar_estado(estado):
    tmp = f"{ARCHIVO_ESTADO}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(estado, f, ensure_ascii=False, indent=2)
    os.replace(tmp, ARCHIVO_ESTADO)


def ciclo(estado):
    ahora_ts = time.time()
    descartados = {
        u: ts for u, ts in estado.get("descartados", {}).items() if ahora_ts - ts < TTL_DESCARTADOS_SEG
    }
    estado["descartados"] = descartados
    descartados_set = frozenset(descartados)
    pares = estado.get("pares", [])
    if not pares:
        print("Sin pares configurados. Agrégalos desde Telegram.", flush=True)
        return

    pausas = estado.setdefault("pausas", {})
    stock = estado.setdefault("stock", {})
    fuentes = {t: revisar_tienda for t in TIENDAS}
    fuentes.update({p: revisar_soul for p in PAGINAS_SOUL})

    activas = {f: fn for f, fn in fuentes.items() if ahora_ts >= pausas.get(f, 0)}
    omitidas = len(fuentes) - len(activas)
    if omitidas:
        print(f"⏸ {omitidas} fuente(s) en pausa temporal por 403/429", flush=True)

    alertas = []
    with ThreadPoolExecutor(max_workers=min(MAX_WORKERS, max(1, len(activas)))) as ex:
        tareas = {f: ex.submit(fn, f, pares, descartados_set) for f, fn in activas.items()}
        for fuente, tarea in tareas.items():
            try:
                hallados, nuevos_descartados, hubo_error, pausar = tarea.result()
            except Exception as e:
                if getattr(e, "code", None) in (403, 429):
                    pausas[fuente] = time.time() + PAUSA_SEG
                print(f"✖ {fuente}: {e}", flush=True)
                continue

            for url in nuevos_descartados:
                descartados[url] = time.time()
            if pausar:
                pausas[fuente] = time.time() + PAUSA_SEG

            antes = stock.get(fuente, {})
            ahora = dict(antes) if hubo_error else {}
            for url, (nombre, tallas) in hallados.items():
                previas = antes.get(url, [])
                nuevas = [t for t in tallas if t not in previas]
                if tallas and nuevas:
                    msg = f"HAY STOCK: {nombre}\nTallas: {', '.join(tallas)}\n{url}"
                    alertas.append((fuente, url, msg, tallas, previas))
                    ahora[url] = previas   # solo se actualiza si Telegram confirma envío
                else:
                    ahora[url] = tallas
            stock[fuente] = ahora
            icono = "⚠" if hubo_error else "✔"
            print(f"{icono} {fuente}: {len(hallados)} coincidencias", flush=True)

    if alertas:
        enviar_lote_alertas(alertas, stock)


def main():
    estado = cargar_estado()
    en_github = os.getenv("GITHUB_ACTIONS") == "true"

    if not en_github or os.getenv("EVENTO") == "workflow_dispatch":
        avisar(texto_ayuda(estado))

    while True:
        procesar_mensajes_telegram(estado, long_poll=0, en_github=en_github)
        ciclo(estado)
        guardar_estado(estado)
        if en_github:
            break

        siguiente = time.time() + MINUTOS * 60
        print(time.strftime("%H:%M"), f"- siguiente revisión en {MINUTOS} min", flush=True)
        while time.time() < siguiente:
            if not TELEGRAM_TOKEN:
                time.sleep(max(0, siguiente - time.time()))
                break
            espera = min(LONG_POLL_LOCAL_SEG, max(1, int(siguiente - time.time())))
            if procesar_mensajes_telegram(estado, long_poll=espera, en_github=False):
                break   # agregaste o quitaste un par: revisa de inmediato


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("Monitor detenido.")
