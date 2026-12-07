"""Control de ritmo de la captura: menos pedidos por hora a la Hemeroteca.

- Pausa al azar antes de cada página.
- Descanso largo cada N páginas.
- Tope de páginas por hora (y opcional por día). El historial se guarda en
  data/cache/ritmo_estado.json para que reiniciar el script no lo resetee.
- Esperas crecientes cuando una página falla seguido.
- Si el visor muestra "HTTP ERROR 421", detiene el programa (BloqueoIP).

Se ajusta con variables de entorno:
  HDB_RITMO_PAUSA=20,45          segundos entre páginas (mín,máx)
  HDB_RITMO_DESCANSO_CADA=50     páginas entre descansos largos
  HDB_RITMO_DESCANSO=600,1200    duración del descanso largo (mín,máx)
  HDB_RITMO_MAX_HORA=60          tope de páginas por hora (0 = sin tope)
  HDB_RITMO_MAX_DIA=0            tope de páginas por día (0 = sin tope)

El tope es por proceso: no correr varias capturas a la vez desde la misma IP.
"""

import json
import logging
import os
import random
import re
import time

from src.config import CACHE_DIR

logger = logging.getLogger(__name__)

ARCHIVO_ESTADO = CACHE_DIR / "ritmo_estado.json"


class BloqueoIP(SystemExit):
    """El servidor bloqueó la IP (HTTP 421).

    Hereda de SystemExit para que los `except Exception` del bucle de captura
    no la atrapen y el programa realmente se detenga.
    """


def _rango(nombre, defecto):
    valor = os.environ.get(nombre)
    if not valor:
        return defecto
    a, b = (float(x) for x in valor.split(","))
    return (min(a, b), max(a, b))


def _entero(nombre, defecto):
    valor = os.environ.get(nombre)
    return int(valor) if valor else defecto


def codigo_error_http(driver):
    """Código si Chrome muestra su página de error ("HTTP ERROR 421"); si no, None."""
    try:
        texto = driver.execute_script(
            "return document.body ? document.body.innerText : ''"
        ) or ""
    except Exception:
        return None
    m = re.search(r"HTTP ERROR (\d{3})", texto)
    return int(m.group(1)) if m else None


class Ritmo:
    def __init__(self, pausa=None, descanso_cada=None, descanso=None,
                 max_por_hora=None, max_por_dia=None, archivo_estado=None):
        self.pausa = pausa or _rango("HDB_RITMO_PAUSA", (20, 45))
        self.descanso_cada = descanso_cada or _entero("HDB_RITMO_DESCANSO_CADA", 50)
        self.descanso = descanso or _rango("HDB_RITMO_DESCANSO", (600, 1200))
        self.max_por_hora = (max_por_hora if max_por_hora is not None
                             else _entero("HDB_RITMO_MAX_HORA", 60))
        self.max_por_dia = (max_por_dia if max_por_dia is not None
                            else _entero("HDB_RITMO_MAX_DIA", 0))
        self.archivo = archivo_estado or ARCHIVO_ESTADO
        self._hist = self._cargar()
        self._desde_descanso = 0
        self._fallas_seguidas = 0
        self._factor = 1.0  # sube con las fallas, baja con las páginas OK

    # ---------- puntos de enganche ----------

    def antes_de_pagina(self):
        """Llamar antes de pedir cada página nueva."""
        if self._desde_descanso >= self.descanso_cada:
            self._dormir(random.uniform(*self.descanso), "descanso largo")
            self._desde_descanso = 0
        if self.max_por_hora:
            self._respetar_tope(3600, self.max_por_hora, "tope por hora")
        if self.max_por_dia:
            self._respetar_tope(86400, self.max_por_dia, "tope diario")
        self._dormir(random.uniform(*self.pausa) * self._factor)

    def pagina_ok(self):
        """Llamar cuando la imagen de la página quedó guardada."""
        ahora = time.time()
        self._hist.append(ahora)
        self._hist = [t for t in self._hist if t > ahora - 86400]
        self._guardar()
        self._desde_descanso += 1
        self._fallas_seguidas = 0
        self._factor = max(1.0, self._factor * 0.9)

    def problema(self, driver=None):
        """Llamar en cada intento fallido: corta si hay 421, si no espera."""
        self.verificar_bloqueo(driver)
        self._fallas_seguidas += 1
        self._factor = min(4.0, self._factor * 1.5)
        n = self._fallas_seguidas
        if n == 1:
            espera = random.uniform(60, 120)
        elif n == 2:
            espera = random.uniform(900, 1800)
        else:
            espera = random.uniform(1800, 3600)
        self._dormir(espera, f"{n} falla(s) seguida(s)")

    def verificar_bloqueo(self, driver):
        if driver is not None and codigo_error_http(driver) == 421:
            logger.error("HTTP 421: el servidor bloqueó la IP. Se detiene la captura.")
            raise BloqueoIP("Bloqueo HTTP 421: captura detenida")

    # ---------- internos ----------

    def _respetar_tope(self, ventana, tope, motivo):
        ahora = time.time()
        recientes = [t for t in self._hist if t > ahora - ventana]
        if len(recientes) >= tope:
            espera = recientes[-tope] + ventana - ahora + random.uniform(5, 30)
            self._dormir(espera, f"{motivo} ({tope} páginas)")

    def _dormir(self, segundos, motivo=None):
        if segundos <= 0:
            return
        if motivo:
            logger.info("Pausa de %.0f min: %s", segundos / 60, motivo)
        time.sleep(segundos)

    def _cargar(self):
        try:
            datos = json.loads(self.archivo.read_text(encoding="utf-8"))
            limite = time.time() - 86400
            return [float(t) for t in datos if float(t) > limite]
        except (OSError, ValueError, TypeError):
            return []

    def _guardar(self):
        try:
            temp = self.archivo.with_suffix(".tmp")
            temp.write_text(json.dumps(self._hist), encoding="utf-8")
            temp.replace(self.archivo)
        except OSError as exc:
            logger.warning("No se pudo guardar el estado del ritmo: %s", exc)


_global = None


def ritmo_global() -> Ritmo:
    """Una sola instancia por proceso, compartida entre acervos."""
    global _global
    if _global is None:
        _global = Ritmo()
    return _global
