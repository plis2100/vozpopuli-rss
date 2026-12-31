"""RSS de Vozpópuli para Feedly. Consultas limitadas y sin paralelismo."""
from __future__ import annotations

import email.utils
import html
import json
import os
import re
import tempfile
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urlsplit

BASE = "https://www.vozpopuli.com"
SITEMAP_NOTICIAS = BASE + "/sitemaps/google-news.xml"
SITEMAP_GENERAL = BASE + "/sitemaps/posts-and-categories.xml"

SALIDA = Path("rss.xml")
ESTADO = Path("estado.json")
MAX_ARTICULOS = 1500
MAX_URLS_ESTADO = 30000
MAX_ARTICULOS_POR_EJECUCION = 12
INTERVALO_GENERAL_HORAS = 4
PAUSA_SEGUNDOS = 3
TIMEOUT = 30
MAX_BYTES = 20 * 1024 * 1024
NS = {
    "sm": "http://www.sitemaps.org/schemas/sitemap/0.9",
    "news": "http://www.google.com/schemas/sitemap-news/0.9",
    "image": "http://www.google.com/schemas/sitemap-image/1.1",
}
HEADERS = {
    "User-Agent": "VozpopuliRSSReader/1.0 (personal RSS monitor)",
    "Accept": "application/xml,text/xml,text/html;q=0.9,*/*;q=0.1",
}
UTC = timezone.utc
ultima_peticion = None


class PausarConsultas(Exception):
    def __init__(self, mensaje, hasta):
        super().__init__(mensaje)
        self.hasta = hasta


def ahora():
    return datetime.now(UTC)


def fecha(valor):
    if not valor:
        return None
    try:
        resultado = datetime.fromisoformat(valor.strip().replace("Z", "+00:00"))
    except (ValueError, AttributeError):
        try:
            resultado = email.utils.parsedate_to_datetime(valor)
        except (ValueError, TypeError, OverflowError):
            return None
    if resultado is None:
        return None
    return (resultado if resultado.tzinfo else resultado.replace(tzinfo=UTC)).astimezone(UTC)


def url_limpia(url):
    return url.strip().split("#", 1)[0].split("?", 1)[0]


def es_articulo(url):
    partes = urlsplit(url)
    ruta = partes.path.lower()
    exclusiones = (
        "/tag/", "/autor/", "/buscar/", "/servicios/", "/corporativo/",
        "/cotizaciones/", "/portal-lector/", "/mi-perfil/", "/loteria/",
        "/sitemaps/", "/wp-admin/", "/tdb_templates/",
    )
    return (
        partes.scheme == "https"
        and partes.netloc == "www.vozpopuli.com"
        and ruta.endswith(".html")
        and not any(x in ruta for x in exclusiones)
    )


class RedireccionLimitada(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # No probar dominios alternativos ni cadenas largas de redirección.
        if urlsplit(newurl).scheme != "https" or urlsplit(newurl).netloc != "www.vozpopuli.com":
            raise PausarConsultas("Redirección fuera del origen oficial.", ahora() + timedelta(hours=6))
        if getattr(req, "_redirigida", False):
            raise PausarConsultas("Más de una redirección.", ahora() + timedelta(hours=6))
        nueva = super().redirect_request(req, fp, code, msg, headers, newurl)
        if nueva is not None:
            nueva._redirigida = True
        return nueva


OPENER = urllib.request.build_opener(RedireccionLimitada())


def descargar(url):
    global ultima_peticion
    if ultima_peticion is not None:
        time.sleep(max(0, PAUSA_SEGUNDOS - (time.monotonic() - ultima_peticion)))
    ultima_peticion = time.monotonic()
    try:
        req = urllib.request.Request(url, headers=HEADERS)
        with OPENER.open(req, timeout=TIMEOUT) as respuesta:
            datos = respuesta.read(MAX_BYTES + 1)
        if not datos or len(datos) > MAX_BYTES:
            raise PausarConsultas("Respuesta vacía o demasiado grande.", ahora() + timedelta(hours=2))
        return datos
    except urllib.error.HTTPError as error:
        if error.code in (404, 410):
            raise
        # Ante limitación, denegación o error del servidor, parar sin reintentos.
        horas = 24 if error.code == 403 else 6
        hasta = ahora() + timedelta(hours=horas)
        retry = error.headers.get("Retry-After", "") if error.headers else ""
        if retry.isdigit():
            hasta = max(hasta, ahora() + timedelta(seconds=int(retry)))
        else:
            f = fecha(retry)
            if f:
                hasta = max(hasta, f)
        raise PausarConsultas(f"HTTP {error.code}: se suspenden las consultas.", hasta) from error
    except (urllib.error.URLError, TimeoutError, OSError) as error:
        raise PausarConsultas(f"Fallo de conexión: {error}", ahora() + timedelta(hours=2)) from error


def leer_sitemap(url):
    raiz = ET.fromstring(descargar(url))
    if raiz.tag.rsplit("}", 1)[-1] != "urlset":
        raise ValueError("Se esperaba un sitemap de URLs.")
    noticias = {}
    for nodo in raiz.findall("sm:url", NS):
        enlace = url_limpia(nodo.findtext("sm:loc", default="", namespaces=NS))
        if not es_articulo(enlace):
            continue
        noticias[enlace] = {
            "titulo": nodo.findtext("news:news/news:title", default="", namespaces=NS).strip(),
            "fecha": nodo.findtext("news:news/news:publication_date", default="", namespaces=NS).strip(),
            "imagen": nodo.findtext("image:image/image:loc", default="", namespaces=NS).strip(),
        }
    return noticias


class MetadatosHTML(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.meta = {}
        self.titulo = ""
        self.en_titulo = False

    def handle_starttag(self, tag, attrs):
        atributos = dict(attrs)
        if tag == "meta":
            clave = atributos.get("property") or atributos.get("name") or atributos.get("itemprop")
            contenido = atributos.get("content")
            if clave and contenido:
                self.meta.setdefault(clave.lower(), contenido)
        elif tag == "title":
            self.en_titulo = True

    def handle_endtag(self, tag):
        if tag == "title":
            self.en_titulo = False

    def handle_data(self, datos):
        if self.en_titulo:
            self.titulo += datos


def limpiar(texto):
    return " ".join(html.unescape(texto or "").split())


def categoria(url):
    ruta = urlsplit(url).path.lower()
    categorias = {
        "/economia/empresas/": "Empresas", "/economia/banca/": "Banca",
        "/economia/energia/": "Energía", "/economia/transporte/": "Transporte",
        "/economia/inmobiliario/": "Inmobiliario", "/economia/distribucion/": "Distribución y consumo",
        "/economia/fiscal/": "Fiscal", "/economia/macroeconomia/": "Macroeconomía",
        "/economia/": "Economía", "/espana/politica/": "Política",
        "/espana/defensa/": "Defensa", "/espana/tribunales/": "Tribunales",
        "/espana/": "España", "/internacional/": "Internacional",
        "/opinion/": "Opinión", "/actualidad/": "Actualidad",
        "/altavoz/": "Zona Abierta", "/medios/": "Medios y televisión",
        "/deportes/": "Deportes", "/bienestar/": "Bienestar",
        "/gastronomia/": "Gastronomía", "/motor/": "Motor",
        "/sanitatem/": "Sanitatem", "/indux/": "Indux", "/dolcevita/": "DolceVita",
    }
    for patron, nombre in categorias.items():
        if patron in ruta:
            return nombre
    return ruta.strip("/").split("/", 1)[0].replace("-", " ").title() or "Vozpópuli"


def crear_item(url, datos):
    parser = MetadatosHTML()
    parser.feed(descargar(url).decode("utf-8", errors="replace"))
    m = parser.meta
    titulo = limpiar(m.get("og:title") or datos.get("titulo") or parser.titulo)
    if not titulo:
        return None
    publicada = fecha(m.get("article:published_time") or m.get("datepublished") or datos.get("fecha"))
    descripcion = limpiar(m.get("description") or m.get("og:description"))
    autor = limpiar(m.get("author"))
    imagen = m.get("og:image") or datos.get("imagen")
    item = ET.Element("item")
    ET.SubElement(item, "title").text = titulo
    ET.SubElement(item, "link").text = url
    ET.SubElement(item, "guid", {"isPermaLink": "true"}).text = url
    if publicada:
        ET.SubElement(item, "pubDate").text = email.utils.format_datetime(publicada)
    ET.SubElement(item, "category").text = categoria(url)
    if descripcion:
        ET.SubElement(item, "description").text = descripcion
    if autor:
        ET.SubElement(item, "author").text = autor
    if imagen and imagen.startswith("https://"):
        ET.SubElement(item, "enclosure", {"url": imagen, "type": "image/jpeg"})
    return item


def leer_rss():
    if not SALIDA.exists():
        return {}
    raiz = ET.parse(SALIDA).getroot()
    return {
        url_limpia(item.findtext("link") or item.findtext("guid") or ""): item
        for item in raiz.findall("./channel/item")
        if item.findtext("link") or item.findtext("guid")
    }


def leer_estado():
    if ESTADO.exists():
        # Ante corrupción, fallar sin reiniciar todo el rastreo.
        return json.loads(ESTADO.read_text(encoding="utf-8"))
    return {}


def guardar_atomico(ruta, contenido):
    with tempfile.NamedTemporaryFile(dir=ruta.parent, delete=False) as tmp:
        tmp.write(contenido)
        temporal = tmp.name
    os.replace(temporal, ruta)


def guardar_rss(articulos):
    rss = ET.Element("rss", {"version": "2.0"})
    canal = ET.SubElement(rss, "channel")
    for nombre, valor in {
        "title": "Vozpópuli — Todas las publicaciones",
        "link": BASE,
        "description": "Todas las noticias públicas de Vozpópuli, incluidas Economía y Empresas.",
        "language": "es-ES",
        "lastBuildDate": email.utils.format_datetime(ahora()),
    }.items():
        ET.SubElement(canal, nombre).text = valor
    ordenados = sorted(
        articulos.values(),
        key=lambda item: fecha(item.findtext("pubDate")) or datetime.min.replace(tzinfo=UTC),
        reverse=True,
    )
    canal.extend(ordenados[:MAX_ARTICULOS])
    ET.indent(rss, space="  ")
    guardar_atomico(SALIDA, ET.tostring(rss, encoding="utf-8", xml_declaration=True))


def main():
    estado = leer_estado()
    articulos = leer_rss()
    pausa = fecha(estado.get("pausa_hasta"))
    if pausa and ahora() < pausa:
        print(f"Origen en pausa hasta {pausa.isoformat()}; no se realizan consultas.")
        return

    vistas = dict.fromkeys(estado.get("urls_vistas", []))
    pendientes = estado.get("pendientes", {})
    pendientes = {
        url: datos for url, datos in pendientes.items()
        if es_articulo(url) and url not in articulos
    }
    primera = not ESTADO.exists()
    ultimo_general = fecha(estado.get("ultimo_sitemap_general"))
    cambios = 0

    try:
        recientes = leer_sitemap(SITEMAP_NOTICIAS)
        # Los pendientes anteriores conservan prioridad; las nuevas noticias
        # se incorporan ordenadas por fecha, sin descargar artículos ya guardados.
        recientes_ordenadas = sorted(
            recientes.items(),
            key=lambda par: fecha(par[1].get("fecha")) or datetime.min.replace(tzinfo=UTC),
            reverse=True,
        )
        for url, datos in recientes_ordenadas:
            if url not in articulos and url not in vistas:
                pendientes.setdefault(url, datos)
            if url in pendientes:
                pendientes[url].update({k: v for k, v in datos.items() if v})

        if not ultimo_general or ahora() - ultimo_general >= timedelta(hours=INTERVALO_GENERAL_HORAS):
            try:
                general = leer_sitemap(SITEMAP_GENERAL)
            except (ET.ParseError, ValueError, urllib.error.HTTPError) as error:
                # Si el sitemap general cambia o desaparece, el de noticias
                # puede seguir funcionando. No probar direcciones adicionales.
                print(f"Sitemap general no disponible: {error}")
            else:
                anteriores = set(estado.get("urls_sitemap_general", vistas))
                for url, datos in general.items():
                    if not primera and url not in anteriores and url not in vistas and url not in articulos:
                        pendientes.setdefault(url, recientes.get(url, datos))
                    vistas.setdefault(url, None)
                estado["urls_sitemap_general"] = list(general)
            estado["ultimo_sitemap_general"] = ahora().isoformat()

        for url in recientes:
            vistas.setdefault(url, None)

        # Sin hilos ni reintentos. Las pendientes sobrantes se guardan.
        for url, datos in list(pendientes.items())[:MAX_ARTICULOS_POR_EJECUCION]:
            try:
                item = crear_item(url, datos)
            except urllib.error.HTTPError as error:
                if error.code in (404, 410):
                    print(f"Artículo no disponible: HTTP {error.code}")
                    pendientes.pop(url, None)
                    continue
                raise
            if item is not None:
                articulos[url] = item
                cambios += 1
            else:
                print("Artículo sin título válido; se descarta.")
            pendientes.pop(url, None)

    except PausarConsultas as error:
        estado["pausa_hasta"] = error.hasta.isoformat()
        print(f"{error} Próxima consulta: {error.hasta.isoformat()}")
    except (ET.ParseError, ValueError, urllib.error.HTTPError) as error:
        estado["pausa_hasta"] = (ahora() + timedelta(hours=4)).isoformat()
        print(f"Sitemap no disponible o inválido: {error}. Se conserva el historial.")
    else:
        estado.pop("pausa_hasta", None)

    # Guardar el XML antes del estado para no dar por incorporada una noticia
    # cuya escritura haya fallado. Nunca sustituirlo por un feed vacío.
    if articulos and (cambios or not SALIDA.exists()):
        guardar_rss(articulos)
    estado["urls_vistas"] = list(vistas)[-MAX_URLS_ESTADO:]
    estado["pendientes"] = pendientes
    estado["ultima_actualizacion"] = ahora().isoformat()
    guardar_atomico(ESTADO, (json.dumps(estado, ensure_ascii=False, indent=2) + "\n").encode())
    print(f"Nuevas noticias: {cambios}; pendientes: {len(pendientes)}")


if __name__ == "__main__":
    main()
