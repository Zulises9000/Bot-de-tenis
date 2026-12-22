#!/usr/bin/env python3
"""Monitor de stock: solo avisa, no compra. Sirve en casa y en GitHub Actions."""
import json, os, re, time, urllib.error, urllib.parse, urllib.request
from concurrent.futures import ThreadPoolExecutor

# ---------- Configura aquí ----------
TELEGRAM_TOKEN = (os.getenv("TELEGRAM_TOKEN") or "").strip()
TELEGRAM_CHAT_ID = (os.getenv("TELEGRAM_CHAT_ID") or "9103162398").strip()
PARES = [("IW9834", "yachty"), ("IO8766", "nigo")]   # (código, palabra clave)
TALLAS = {"us": {"9", "9.5", "10"}, "cm": {"27", "27.5", "28"}}
MINUTOS = 5
TIENDAS = ["https://99store.mx", "https://lustmexico.com",
           "https://www.headquarterstore.com", "https://barriowarrior.com"]
PAGINAS_SOUL = ["https://soul.com.mx/nuevo.html", "https://soul.com.mx/calzado.html"]
# ------------------------------------

DESCARTADOS = set()   # productos que no son tu par: no se vuelven a pedir
PAUSAS = {}           # tiendas que pidieron bajar el ritmo


def descargar(url, datos=None):
    req = urllib.request.Request(url, datos, {"User-Agent": "monitor-stock-personal/2.0"})
    with urllib.request.urlopen(req, timeout=20) as r:
        return r.read().decode("utf-8", "replace")


def es_mi_par(texto):
    t = texto.lower()
    modelo = "force" in t or "af1" in t
    return any(sku.lower() in t or (nombre in t and modelo) for sku, nombre in PARES)


def talla_ok(titulo):
    t = titulo.lower().replace(",", ".")
    reconocida = False
    for unidad, mias in TALLAS.items():
        nums = (re.findall(rf"(\d+(?:\.\d+)?)\s*{unidad}", t)
                or re.findall(rf"{unidad}\s*(\d+(?:\.\d+)?)", t))
        if nums:
            reconocida = True
            if mias & set(nums):
                return True
    return not reconocida   # formato desconocido: mejor avisar y que la revises


def revisar_tienda(tienda):
    handles = set()
    for texto in (x for par in PARES for x in par):
        q = urllib.parse.urlencode({
            "q": texto, "resources[type]": "product", "resources[limit]": 10,
            "resources[options][fields]": "title,product_type,variants.title,variants.sku,vendor"})
        datos = json.loads(descargar(f"{tienda}/search/suggest.json?{q}"))
        handles |= {p["handle"] for p in datos["resources"]["results"]["products"]}
    hallados = {}
    for handle in handles:
        url = f"{tienda}/products/{handle}"
        if url in DESCARTADOS:
            continue
        time.sleep(0.5)
        try:
            p = json.loads(descargar(url + ".js"))
        except urllib.error.HTTPError as e:
            if e.code == 404:
                continue
            raise
        skus = " ".join(str(v.get("sku", "")) for v in p["variants"])
        if not es_mi_par(f"{p['title']} {handle} {skus}"):
            DESCARTADOS.add(url)
            continue
        hallados[url] = (p["title"], [v["title"] for v in p["variants"]
                                      if v["available"] and talla_ok(v["title"])])
    return hallados


def revisar_soul(pagina):
    enlaces = (urllib.parse.urljoin(pagina, h)
               for h in re.findall(r'href="([^"]+)"', descargar(pagina)) if "-detail" in h)
    return {e: ("Soul publicó tu par", ["revisa en la página"]) for e in enlaces if es_mi_par(e)}


def avisar(mensaje):
    print(f"\n🔔 {mensaje}\n", flush=True)
    if not TELEGRAM_TOKEN:
        return True
    try:
        datos = urllib.parse.urlencode({"chat_id": TELEGRAM_CHAT_ID, "text": mensaje}).encode()
        descargar(f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage", datos)
        return True
    except Exception as e:
        print(f"No se pudo enviar a Telegram: {e}")
        return False


def ciclo(estado):
    fuentes = {t: revisar_tienda for t in TIENDAS}
    fuentes.update({p: revisar_soul for p in PAGINAS_SOUL})
    with ThreadPoolExecutor() as ex:   # todas las tiendas a la vez
        tareas = {f: ex.submit(fn, f) for f, fn in fuentes.items() if time.time() >= PAUSAS.get(f, 0)}
    for fuente, tarea in tareas.items():
        try:
            hallados = tarea.result()
        except Exception as e:
            if getattr(e, "code", None) in (403, 429):
                PAUSAS[fuente] = time.time() + 1800
            print(f"✖ {fuente}: {e}")
            continue
        antes, ahora = estado.get(fuente, {}), {}
        for url, (nombre, tallas) in hallados.items():
            previas = antes.get(url, [])
            if set(tallas) - set(previas) and not avisar(
                    f"HAY STOCK: {nombre}\nTallas: {', '.join(tallas)}\n{url}"):
                ahora[url] = previas   # falló el aviso: se reintenta
            else:
                ahora[url] = tallas
        estado[fuente] = ahora
        print(f"✔ {fuente}: {len(hallados)} coincidencias")


def main():
    try:
        with open("estado.json") as f:
            estado = json.load(f)
    except (OSError, ValueError):
        estado = {}
    en_github = os.getenv("GITHUB_ACTIONS") == "true"
    if not en_github or os.getenv("EVENTO") == "workflow_dispatch":
        avisar("A la orden pal desorden moreno")
    while True:
        ciclo(estado)
        avisar("Qpd carnal, relaja la raja que sigo viendo si hay gama o no pa 👟👀")
        with open("estado.json", "w") as f:
            json.dump(estado, f)
        if en_github:
            break
        print(time.strftime("%H:%M"), f"- siguiente revisión en {MINUTOS} min", flush=True)
        time.sleep(MINUTOS * 60)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("Monitor detenido.")
