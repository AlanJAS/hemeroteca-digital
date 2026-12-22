"""Control de ritmo de la captura: menos pedidos por hora a la Hemeroteca.

- Pausa al azar antes de cada página.
- Descanso largo cada N páginas.
- Tope de páginas por hora (y opcional por día). El historial se guarda en
  data/cache/ritmo_estado.json para que reiniciar el script no lo resetee.
- Esperas crecientes cuando una página falla seguido.
- Si el servidor responde HTTP 421 (IP bloqueada), espera RITMO_ESPERA_421
  (2 h por defecto), recarga y vuelve a probar; si sigue bloqueado, espera
  otra vez, sin límite salvo que se fije RITMO_MAX_ESPERAS_421.
- Opcionalmente reinicia el ZTE F680 una vez por episodio de 421, sin
  reducir la espera del servidor ni resetear los límites de captura.

Los parámetros del ritmo se configuran en src/config.py.

El tope es por proceso: no correr varias capturas a la vez desde la misma IP.
"""

import json
import logging
import random
import re
import time
import urllib.error

from src import config

logger = logging.getLogger(__name__)

ARCHIVO_ESTADO = config.CACHE_DIR / "ritmo_estado.json"


class BloqueoIP(SystemExit):
    """La IP sigue bloqueada (HTTP 421) tras todas las esperas permitidas.

    Solo se lanza si RITMO_MAX_ESPERAS_421 > 0. Hereda de SystemExit para que
    los `except Exception` del bucle de captura no la atrapen y el programa
    realmente se detenga.
    """


def es_error_421(exc):
    """True si la excepción es una respuesta HTTP 421 (descarga por urllib)."""
    return isinstance(exc, urllib.error.HTTPError) and exc.code == 421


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
                 max_por_hora=None, max_por_dia=None, archivo_estado=None,
                 espera_421=None, max_esperas_421=None):
        self.pausa = pausa or config.RITMO_PAUSA
        self.descanso_cada = descanso_cada or config.RITMO_DESCANSO_CADA
        self.descanso = descanso or config.RITMO_DESCANSO
        self.max_por_hora = (max_por_hora if max_por_hora is not None
                             else config.RITMO_MAX_HORA)
        self.max_por_dia = (max_por_dia if max_por_dia is not None
                            else config.RITMO_MAX_DIA)
        self.espera_421 = espera_421 or config.RITMO_ESPERA_421
        self.max_esperas_421 = (max_esperas_421 if max_esperas_421 is not None
                                else config.RITMO_MAX_ESPERAS_421)
        self.archivo = archivo_estado or ARCHIVO_ESTADO
        self._hist = self._cargar()
        self._desde_descanso = 0
        self._fallas_seguidas = 0
        self._factor = 1.0  # sube con las fallas, baja con las páginas OK
        self._reinicio_421_intentado = False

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
        self._reinicio_421_intentado = False
        self._factor = max(1.0, self._factor * 0.9)

    def problema(self, driver=None, url=None, exc=None):
        """Llamar en cada intento fallido.

        Si la falla es un bloqueo 421, espera hasta que se levante (ver
        verificar_bloqueo) y devuelve True: el navegador ya quedó recargado
        en `url`. Si no, aplica las esperas crecientes y devuelve False.
        """
        if self.verificar_bloqueo(driver, url, exc):
            return True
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
        return False

    def verificar_bloqueo(self, driver, url=None, exc=None):
        """Si hay HTTP 421, espera y reintenta hasta que el servidor responda.

        Cada espera dura self.espera_421 segundos. Después recarga `url` (o la
        dirección actual del navegador) y vuelve a mirar: si sigue el 421,
        espera otra vez. Con max_esperas_421 > 0, tras esa cantidad de esperas
        lanza BloqueoIP; con 0 (por defecto) sigue esperando sin límite.

        Devuelve True si hubo bloqueo (ya superado) y False si no lo hubo.
        """
        bloqueo = es_error_421(exc) or (
            driver is not None and codigo_error_http(driver) == 421)
        if not bloqueo:
            return False
        # No repetir el reinicio hasta que se haya guardado otra página.
        # Incluso si falla la llamada, el router podría haber recibido la orden.
        espera_reconexion = 0
        if not self._reinicio_421_intentado and config.ZTE_USER and config.ZTE_PASS:
            self._reinicio_421_intentado = True
            self._reiniciar_router()
            espera_reconexion = config.ZTE_ESPERA_RECONEXION

        esperas = 0
        while True:
            if self.max_esperas_421 and esperas >= self.max_esperas_421:
                logger.error("HTTP 421: la IP sigue bloqueada tras %d espera(s). "
                             "Se detiene la captura.", esperas)
                raise BloqueoIP("Bloqueo HTTP 421: captura detenida")
            esperas += 1
            segundos = max(self.espera_421, espera_reconexion)
            espera_reconexion = 0
            reintento = time.strftime(
                "%d/%m %H:%M", time.localtime(time.time() + segundos))
            logger.warning("HTTP 421: el servidor bloqueó la IP. Espera n.º %d de "
                           "%.0f min; nuevo intento el %s",
                           esperas, segundos / 60, reintento)
            self._dormir(segundos)
            if driver is None:
                break
            try:
                driver.get(url or driver.current_url)
                time.sleep(3)
            except Exception as e:
                # No dar por recuperada la conexión si la recarga falla.
                logger.warning("Recarga tras la espera por 421 falló: %s", e)
                continue
            if codigo_error_http(driver) != 421:
                logger.info("Bloqueo 421 superado tras %d espera(s)", esperas)
                break
        # Retomar más despacio: el 421 suele venir de pedir demasiado rápido.
        self._fallas_seguidas = 0
        self._factor = min(4.0, self._factor * 1.5)
        return True

    def _reiniciar_router(self):
        """Recuperación opcional del router local; nunca omite la pausa 421."""
        try:
            from src.scraping.reiniciar_f680 import reiniciar_router

            reiniciar_router(config.ZTE_USER, config.ZTE_PASS, config.ZTE_IP)
            logger.info("ZTE F680: reinicio aceptado; esperando reconexión")
        except Exception as exc:
            # No registrar credenciales ni repetir automáticamente la orden.
            logger.warning("ZTE F680: reinicio no confirmado (%s); "
                           "se mantiene la espera HTTP 421", type(exc).__name__)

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
