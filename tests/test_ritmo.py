import pytest

from src import config
from src.scraping import ritmo as R


@pytest.fixture
def reloj(monkeypatch):
    estado = {"t": 1_000_000.0, "dormido": []}

    def sleep(s):
        estado["dormido"].append(s)
        estado["t"] += s

    monkeypatch.setattr(R.time, "time", lambda: estado["t"])
    monkeypatch.setattr(R.time, "sleep", sleep)
    return estado


ERROR_421 = "This page isn’t working\nHTTP ERROR 421\nReload"


class DriverFalso:
    """Muestra el primer texto; cada get() pasa al siguiente (el último queda)."""

    def __init__(self, *textos):
        self.textos = list(textos)
        self.current_url = "https://visor/actual"
        self.urls = []

    def execute_script(self, js):
        return self.textos[0]

    def get(self, url):
        self.urls.append(url)
        if len(self.textos) > 1:
            self.textos.pop(0)


def _esperas_421(reloj):
    return [s for s in reloj["dormido"] if s >= 3600]


def _capturar(r, reloj, n, seg_por_pagina=10):
    for _ in range(n):
        r.antes_de_pagina()
        reloj["t"] += seg_por_pagina
        r.pagina_ok()


def test_tope_por_hora(tmp_path, reloj):
    r = R.Ritmo(archivo_estado=tmp_path / "estado.json")
    _capturar(r, reloj, 300)
    hist = r._hist
    peor = max(sum(1 for t in hist if a <= t < a + 3600) for a in hist)
    assert peor <= 60
    horas = (reloj["t"] - 1_000_000) / 3600
    assert 300 / horas <= 60


def test_tope_sobrevive_reinicio(tmp_path, reloj):
    archivo = tmp_path / "estado.json"
    r = R.Ritmo(archivo_estado=archivo, pausa=(0.1, 0.2))
    _capturar(r, reloj, 60, seg_por_pagina=1)
    reloj["dormido"].clear()
    r2 = R.Ritmo(archivo_estado=archivo, pausa=(0.1, 0.2))
    assert len(r2._hist) == 60
    primera = r2._hist[0]
    r2.antes_de_pagina()
    assert reloj["t"] >= primera + 3600  # esperó a que se libere la hora


def test_descanso_largo(tmp_path, reloj):
    r = R.Ritmo(archivo_estado=tmp_path / "e.json", max_por_hora=0,
                pausa=(1, 2), descanso_cada=5, descanso=(600, 700))
    _capturar(r, reloj, 6)
    assert sum(1 for s in reloj["dormido"] if s >= 600) == 1


def test_fallas_esperan_cada_vez_mas(tmp_path, reloj):
    r = R.Ritmo(archivo_estado=tmp_path / "e.json")
    for _ in range(3):
        r.problema(DriverFalso("visor normal"))
    a, b, c = reloj["dormido"]
    assert 60 <= a <= 120 and 900 <= b <= 1800 and 1800 <= c <= 3600
    r.pagina_ok()
    assert r._fallas_seguidas == 0


def test_421_espera_2_horas_y_reintenta(tmp_path, reloj):
    r = R.Ritmo(archivo_estado=tmp_path / "e.json")
    driver = DriverFalso(ERROR_421, "visor normal")
    assert r.problema(driver, url="https://visor") is True
    assert _esperas_421(reloj) == [7200]
    assert driver.urls == ["https://visor"]
    assert r._fallas_seguidas == 0


def test_421_sigue_esperando_mientras_dure(tmp_path, reloj):
    r = R.Ritmo(archivo_estado=tmp_path / "e.json")
    driver = DriverFalso(ERROR_421, ERROR_421, ERROR_421, "visor normal")
    assert r.verificar_bloqueo(driver) is True
    assert _esperas_421(reloj) == [7200, 7200, 7200]
    assert driver.urls == ["https://visor/actual"] * 3  # sin url: recarga la actual


def test_421_en_descarga_http(tmp_path, reloj):
    import urllib.error

    r = R.Ritmo(archivo_estado=tmp_path / "e.json")
    exc = urllib.error.HTTPError("https://img", 421, "Misdirected Request", {}, None)
    assert r.problema(DriverFalso("visor normal"), url="https://visor", exc=exc) is True
    assert _esperas_421(reloj) == [7200]


def test_sin_421_no_hay_espera_larga(tmp_path, reloj):
    r = R.Ritmo(archivo_estado=tmp_path / "e.json")
    assert r.verificar_bloqueo(DriverFalso("visor normal")) is False
    assert r.problema(DriverFalso("visor normal")) is False
    assert reloj["dormido"] and max(reloj["dormido"]) <= 120


def test_421_espera_configurable(tmp_path, reloj, monkeypatch):
    monkeypatch.setattr(config, "RITMO_ESPERA_421", 1800)
    r = R.Ritmo(archivo_estado=tmp_path / "e.json")
    r.verificar_bloqueo(DriverFalso(ERROR_421, ERROR_421, "visor normal"))
    assert [s for s in reloj["dormido"] if s >= 1800] == [1800, 1800]


def test_421_con_tope_de_esperas_detiene(tmp_path, reloj):
    r = R.Ritmo(archivo_estado=tmp_path / "e.json", max_esperas_421=2)
    with pytest.raises(SystemExit):
        try:
            r.problema(DriverFalso(ERROR_421))
        except Exception:
            pytest.fail("BloqueoIP no debe ser atrapada por except Exception")
    assert _esperas_421(reloj) == [7200, 7200]


def test_configuracion(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "RITMO_PAUSA", (30, 60))
    monkeypatch.setattr(config, "RITMO_DESCANSO_CADA", 25)
    monkeypatch.setattr(config, "RITMO_DESCANSO", (300, 600))
    monkeypatch.setattr(config, "RITMO_MAX_HORA", 40)
    monkeypatch.setattr(config, "RITMO_MAX_DIA", 500)
    monkeypatch.setattr(config, "RITMO_ESPERA_421", 3600)
    monkeypatch.setattr(config, "RITMO_MAX_ESPERAS_421", 5)
    r = R.Ritmo(archivo_estado=tmp_path / "e.json")
    assert r.pausa == (30, 60)
    assert r.descanso_cada == 25
    assert r.descanso == (300, 600)
    assert r.max_por_hora == 40
    assert r.max_por_dia == 500
    assert r.espera_421 == 3600
    assert r.max_esperas_421 == 5

def test_421_reinicia_una_vez_y_conserva_la_espera(tmp_path, reloj, monkeypatch):
    monkeypatch.setattr(config, "ZTE_USER", "usuario")
    monkeypatch.setattr(config, "ZTE_PASS", "secreto")
    intentos = []
    monkeypatch.setattr(R.Ritmo, "_reiniciar_router", lambda self: intentos.append(True))
    r = R.Ritmo(archivo_estado=tmp_path / "e.json")
    driver = DriverFalso(ERROR_421, ERROR_421, "visor normal")
    assert r.verificar_bloqueo(driver) is True
    assert intentos == [True]
    assert _esperas_421(reloj) == [7200, 7200]
    # Un nuevo 421 antes de guardar una página no vuelve a reiniciar.
    r.verificar_bloqueo(DriverFalso(ERROR_421, "visor normal"))
    assert intentos == [True]
    r.pagina_ok()
    r.verificar_bloqueo(DriverFalso(ERROR_421, "visor normal"))
    assert intentos == [True, True]


def test_421_sin_credenciales_no_reinicia(tmp_path, reloj, monkeypatch):
    monkeypatch.setattr(config, "ZTE_USER", "")
    monkeypatch.setattr(config, "ZTE_PASS", "")
    monkeypatch.setattr(R.Ritmo, "_reiniciar_router",
                        lambda self: pytest.fail("No debe reiniciar"))
    r = R.Ritmo(archivo_estado=tmp_path / "e.json")
    assert r.verificar_bloqueo(DriverFalso(ERROR_421, "visor normal"))
    assert _esperas_421(reloj) == [7200]


def test_421_espera_reconexion_si_es_mayor(tmp_path, reloj, monkeypatch):
    monkeypatch.setattr(config, "ZTE_USER", "usuario")
    monkeypatch.setattr(config, "ZTE_PASS", "secreto")
    monkeypatch.setattr(config, "ZTE_ESPERA_RECONEXION", 120)
    monkeypatch.setattr(R.Ritmo, "_reiniciar_router", lambda self: None)
    r = R.Ritmo(archivo_estado=tmp_path / "e.json", espera_421=30)
    assert r.verificar_bloqueo(DriverFalso(ERROR_421, "visor normal"))
    assert reloj["dormido"] == [120, 3]


def test_421_no_da_por_recuperada_recarga_fallida(tmp_path, reloj, monkeypatch):
    monkeypatch.setattr(config, "ZTE_USER", "")
    monkeypatch.setattr(config, "ZTE_PASS", "")
    driver = DriverFalso(ERROR_421, "visor normal")
    get_original = driver.get
    llamadas = []

    def get(url):
        llamadas.append(url)
        if len(llamadas) == 1:
            raise OSError("sin conexión")
        get_original(url)

    driver.get = get
    r = R.Ritmo(archivo_estado=tmp_path / "e.json")
    assert r.verificar_bloqueo(driver)
    assert _esperas_421(reloj) == [7200, 7200]
    assert len(llamadas) == 2

