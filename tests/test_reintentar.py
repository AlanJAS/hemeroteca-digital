"""capturar --reintentar: volver solo a las páginas que quedaron en resolución reducida."""

import json

import pytest
from PIL import Image

from src.scraping import acervos
from src.scraping import ritmo as R
from src.scraping import scraper as S

BIB = "999999_01"
ORIGINAL = (600, 900)


class DriverFalso:
    current_url = "visor"
    title = "visor"

    def __init__(self):
        self.urls = []

    def get(self, url):
        self.urls.append(url)

    def execute_script(self, js, *args):
        return "visor" if "innerText" in js else True

    def implicitly_wait(self, segundos):
        pass

    def save_screenshot(self, ruta):
        pass

    def find_elements(self, *args):
        return []


@pytest.fixture
def entorno(tmp_path, monkeypatch):
    for nombre in ("IMAGES_DIR", "CACHE_DIR", "LOGS_DIR"):
        carpeta = tmp_path / nombre
        carpeta.mkdir()
        monkeypatch.setattr(S, nombre, carpeta)
    return tmp_path


def _guardar(paginas, originales=None, anotar=True):
    """Simula capturas previas: {página: (ancho, alto)} -> JPEG + cache del scraper.

    anotar=False: imágenes bajadas por otro comando (no figuran en el cache).
    """
    carpeta = S.IMAGES_DIR / BIB
    carpeta.mkdir(exist_ok=True)
    for n, tamanho in paginas.items():
        Image.new("L", tamanho).save(carpeta / f"{BIB}_{n:05d}.jpg", "JPEG")
    if anotar:
        (S.CACHE_DIR / f"{BIB}_original_pages.json").write_text(
            json.dumps({str(n): list(t) for n, t in paginas.items()}))
    if originales is not None:
        (S.CACHE_DIR / f"{BIB}_tamanho_original.json").write_text(
            json.dumps({str(n): list(t) for n, t in originales.items()}))


def _scraper(entorno, monkeypatch, total):
    """JornalScraper con el navegador simulado; devuelve (scraper, páginas pedidas)."""
    sc = S.JornalScraper(DriverFalso(), BIB, "Jornal")
    monkeypatch.setattr(acervos, "catalogo_disponivel",
                        lambda: [{"bib": BIB, "paginas": total}])
    monkeypatch.setattr(S.time, "sleep", lambda s: None)
    sc.ritmo = R.Ritmo(archivo_estado=entorno / "ritmo.json", pausa=(0, 0), max_por_hora=0)
    for metodo in ("_resolver_captcha", "_fechar_dialog_copyright",
                   "_refresh_http_headers", "_tratar_captcha"):
        monkeypatch.setattr(sc, metodo, lambda *a, **k: None)
    actual = {"n": 1}
    monkeypatch.setattr(sc, "_get_state_js", lambda: {
        "imgSrc": f"/x/I{actual['n']:05d}-a.jpg", "pagFis": str(actual["n"]),
        "pasta": "1900\\Ed 1", "pagAtual": actual["n"]})
    monkeypatch.setattr(sc, "_avancar_para_pagina_global", lambda n: actual.update(n=n))
    pedidas = []

    def capturar(path, n, pool):  # esta vez el servidor da la original
        pedidas.append(n)
        Image.new("L", ORIGINAL).save(path, "JPEG")
        qualidade = {"largura": ORIGINAL[0], "altura": ORIGINAL[1],
                     "largura_original": ORIGINAL[0], "altura_original": ORIGINAL[1],
                     "resolucao_original": True}
        return qualidade, ORIGINAL, None

    monkeypatch.setattr(sc, "_capturar_original", capturar)
    return sc, pedidas


def test_registro_distingue_reducidas(entorno, monkeypatch):
    _guardar({1: ORIGINAL, 2: (300, 450)}, originales={1: ORIGINAL, 2: ORIGINAL})
    sc, _ = _scraper(entorno, monkeypatch, total=2)
    assert sc._paginas_reduzidas() == {"2"}


def test_capturas_viejas_por_logs(entorno, monkeypatch):
    # todo el acervo quedó reducido: el tamaño no alcanza, los logs sí
    _guardar({1: (300, 450), 2: (300, 450), 3: (300, 450)})
    (S.LOGS_DIR / "hemeroteca_20261201_100000.log").write_text(
        f"2026-12-01 10:00:00 - WARNING - Resolução disponível: {BIB} página 2: "
        "300x450 (original 600x900)\n"
        # página 3: el log es de una captura reemplazada después (otro tamaño)
        f"2026-12-01 10:05:00 - WARNING - Resolução disponível: {BIB} página 3: "
        "200x300 (original 600x900)\n"
        "2026-12-01 10:06:00 - WARNING - Resolução disponível: 000000_00 página 1: "
        "300x450 (original 600x900)\n",
        encoding="utf-8")
    sc, _ = _scraper(entorno, monkeypatch, total=3)
    assert sc._paginas_reduzidas() == {"2"}


def test_capturas_viejas_por_tamano(entorno, monkeypatch):
    _guardar({1: ORIGINAL, 2: (100, 150), 3: (580, 880)})
    sc, _ = _scraper(entorno, monkeypatch, total=3)
    assert sc._paginas_reduzidas() == {"2"}


def test_sin_reintentar_no_toca_las_reducidas(entorno, monkeypatch):
    _guardar({1: ORIGINAL, 2: (300, 450)}, originales={1: ORIGINAL, 2: ORIGINAL})
    sc, pedidas = _scraper(entorno, monkeypatch, total=2)
    assert sc.scrape_todas_paginas() == []
    assert pedidas == [] and sc.driver.urls == []


def test_reintentar_vuelve_a_reducidas_y_faltantes(entorno, monkeypatch):
    _guardar({1: ORIGINAL, 2: (300, 450), 3: ORIGINAL},
             originales={1: ORIGINAL, 2: ORIGINAL, 3: ORIGINAL})
    sc, pedidas = _scraper(entorno, monkeypatch, total=4)
    resultados = sc.scrape_todas_paginas(reintentar=True)
    assert pedidas == [2, 4]  # la reducida y la que faltaba; 1 y 3 no se piden
    assert [r["pagina"] for r in resultados] == [2, 4]
    cache = json.loads((S.CACHE_DIR / f"{BIB}_original_pages.json").read_text())
    assert cache["2"] == list(ORIGINAL)
    assert (S.CACHE_DIR / f"{BIB}_original_complete.json").exists()

    # la corrida siguiente ya no tiene nada que reintentar
    sc2, pedidas2 = _scraper(entorno, monkeypatch, total=4)
    assert sc2.scrape_todas_paginas(reintentar=True) == []
    assert pedidas2 == []


# --- sin --reintentar alcanza el nombre del archivo; el tamaño solo con --reintentar ---

def _archivos_sueltos():
    """1 y 3 bajadas por otro comando (sin cache), 2 dañada, más nombres que no cuentan."""
    _guardar({1: ORIGINAL, 3: (300, 450)}, anotar=False)
    carpeta = S.IMAGES_DIR / BIB
    (carpeta / f"{BIB}_00002.jpg").write_bytes(b"no es un jpeg")
    (carpeta / f"{BIB}_4.jpg").write_bytes(b"nombre sin ceros")
    (carpeta / f"{BIB}_00005.jpg.part").write_bytes(b"descarga a medias")


def test_saltea_toda_imagen_con_el_nombre_correcto(entorno, monkeypatch):
    _archivos_sueltos()
    sc, pedidas = _scraper(entorno, monkeypatch, total=5)
    assert sc.pages_done == {"1", "2", "3"}
    sc.scrape_todas_paginas()
    assert pedidas == [4, 5]  # ni la dañada ni la reducida se tocan


def test_reintentar_verifica_el_tamano_de_cada_imagen(entorno, monkeypatch):
    _archivos_sueltos()
    sc, pedidas = _scraper(entorno, monkeypatch, total=5)
    sc.scrape_todas_paginas(reintentar=True)
    assert pedidas == [2, 3, 4, 5]  # 2 no se abre, 3 es chica, 4 y 5 faltan


def test_reintentar_usa_el_tamano_real_y_no_el_anotado(entorno, monkeypatch):
    _guardar({1: ORIGINAL, 2: (300, 450)}, originales={1: ORIGINAL, 2: ORIGINAL})
    # el cache dice que la 2 está en original, pero el archivo es el reducido
    (S.CACHE_DIR / f"{BIB}_original_pages.json").write_text(
        json.dumps({"1": list(ORIGINAL), "2": list(ORIGINAL)}))
    sc, _ = _scraper(entorno, monkeypatch, total=2)
    assert sc._paginas_reduzidas() == {"2"}
