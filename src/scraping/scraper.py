"""Módulo principal de scraping: navega páginas dos jornais e baixa imagens."""

import base64
import json
import logging
import os
import time
from contextlib import contextmanager
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from selenium.webdriver.common.by import By

from src.config import (
    HDB_BASE_URL,
    HDB_DOCREADER_URL,
    IMAGES_DIR,
    CACHE_DIR,
    CLICK_PAUSE,
    IMPLICIT_WAIT,
)
from src.scraping.driver import human_delay
from src.scraping.captcha import captcha_visivel, resolver_captcha
from src.scraping.ritmo import ritmo_global
from src.scraping.scraper_support import (
    aguardar_carregamento as _aguardar_carregamento_impl,
    download_image_task as _download_image_task,
    fechar_dialog_copyright as _fechar_dialog_copyright_impl,
    get_pagina_atual_num as _get_pagina_atual_num_impl,
    get_pasta_atual as _get_pasta_atual_impl,
    get_state_js as _get_state_js_impl,
    get_total_paginas as _get_total_paginas_impl,
    navegar_para_pagina as _navegar_para_pagina_impl,
    proxima_pagina as _proxima_pagina_impl,
)

logger = logging.getLogger(__name__)

# Quantos downloads de imagem podem ficar em andamento enquanto o navegador
# já prepara a(s) página(s) seguinte(s). 1 = comportamento síncrono original.
MAX_DOWNLOADS_PARALELOS = max(1, int(os.environ.get("HDB_DOWNLOADS_PARALELOS", "3")))


@contextmanager
def _sem_implicit_wait(driver):
    """Desliga o implicit wait do Selenium durante o bloco.

    Com implicit wait ligado, cada find_elements por um elemento AUSENTE (ex.: o
    aviso de copyright quando não há aviso) espera IMPLICIT_WAIT segundos inteiros
    antes de devolver lista vazia. O código de captura já usa WebDriverWait.
    Não aninhar: ao sair, restaura IMPLICIT_WAIT.
    """
    driver.implicitly_wait(0)
    driver._hdb_implicit_zero = True
    try:
        yield
    finally:
        driver._hdb_implicit_zero = False
        driver.implicitly_wait(IMPLICIT_WAIT)


class JornalScraper:
    """Scraper para um jornal específico da HDB."""

    def __init__(self, driver, bib: str, nome: str):
        self.driver = driver
        self.bib = bib
        self.nome = nome
        self.jornal_img_dir = IMAGES_DIR / bib
        self.jornal_img_dir.mkdir(parents=True, exist_ok=True)
        self.cache_file = CACHE_DIR / f"{bib}_original_pages.json"
        self.pages_done = self._load_original_cache()
        # Cache de cookies/headers (evita pedir ao driver toda página)
        self._cookie_str = None
        self._user_agent = None
        self._referer = None
        self.ritmo = ritmo_global()

    def _save_cache(self):
        temp = self.cache_file.with_suffix(".tmp")
        temp.write_text(json.dumps(self._original_sizes, ensure_ascii=False),
                        encoding="utf-8")
        temp.replace(self.cache_file)

    def _load_original_cache(self) -> set:
        from PIL import Image

        self._original_sizes = {}
        if not self.cache_file.exists():
            return set()
        saved = json.loads(self.cache_file.read_text(encoding="utf-8"))
        if not isinstance(saved, dict):
            return set()
        pages = set()
        for number, dimensions in saved.items():
            try:
                number = int(number)
                if number < 1:
                    continue
                path = self.jornal_img_dir / f"{self.bib}_{number:05d}.jpg"
                with Image.open(path) as img:
                    if img.format != "JPEG" or img.size != tuple(dimensions):
                        continue
                    img.verify()
                with Image.open(path) as img:
                    img.load()
                self._original_sizes[str(number)] = list(dimensions)
                pages.add(str(number))
            except Exception:
                continue
        return pages

    def _imagem_cdp(self, src):
        """Recupera somente uma resposta de imagem já recebida pelo Chrome."""
        try:
            for entry in reversed(self.driver.get_log("performance")):
                event = json.loads(entry["message"])["message"]
                if event.get("method") != "Network.responseReceived":
                    continue
                params = event["params"]
                response = params["response"]
                if (response.get("url") != src
                        or response.get("status") != 200
                        or not response.get("mimeType", "").startswith("image/")):
                    continue
                result = self.driver.execute_cdp_cmd(
                    "Network.getResponseBody", {"requestId": params["requestId"]})
                if result.get("base64Encoded"):
                    return base64.b64decode(result["body"], validate=True)
        except Exception as exc:
            logger.debug("CDP indisponível: %s", exc)
        return None

    def _baixar_e_validar(self, src, path, dimensions, cookie_str, user_agent, referer,
                          cdp_data=None):
        """Baixa e valida o JPEG. Roda em thread: não toca em estado compartilhado."""
        from PIL import Image

        t0 = time.perf_counter()
        temp = path.with_suffix(".jpg.part")
        temp.unlink(missing_ok=True)
        def validar():
            with Image.open(temp) as img:
                if img.format != "JPEG" or img.size != tuple(dimensions):
                    raise RuntimeError(f"Imagem fora do tamanho original: {path}")
                img.verify()
            with Image.open(temp) as img:
                img.load()

        try:
            metodo = "HTTP"
            if cdp_data is not None:
                try:
                    temp.write_bytes(cdp_data)
                    validar()
                    metodo = "CDP"
                except Exception as exc:
                    logger.warning("JPEG CDP inválido; usando HTTP: %s", exc)
                    temp.unlink(missing_ok=True)
            if metodo == "HTTP":
                saved = _download_image_task(src, temp, cookie_str, user_agent, referer)
                if not saved:
                    raise RuntimeError(f"Download falhou: {path}")
                validar()
            temp.replace(path)
            logger.info("Método de download: %s", metodo)
            logger.info("Imagem: %s (%sx%s) download+validação %.1fs",
                        path.name, *dimensions, time.perf_counter() - t0)
        finally:
            temp.unlink(missing_ok=True)

    def _coletar_downloads(self, pendentes, limite=0):
        """Finaliza downloads concluídos, em ordem; bloqueia até restarem <= limite."""
        while pendentes:
            pagina, dimensoes, tarefa = pendentes[0]
            if len(pendentes) <= limite and tarefa is not None and not tarefa.done():
                break
            pendentes.pop(0)
            if tarefa is not None:
                tarefa.result()  # propaga erro do download/validação
            self._original_sizes[str(pagina)] = list(dimensoes)
            self.pages_done.add(str(pagina))
            self._save_cache()

    def _descartar_downloads(self, pendentes):
        """Em caso de erro: registra o que já terminou bem e ignora o resto."""
        for pagina, dimensoes, tarefa in pendentes:
            try:
                if tarefa is not None:
                    tarefa.result()
            except Exception as exc:
                logger.warning("Download pendente da página %s falhou: %s", pagina, exc)
                continue
            self._original_sizes[str(pagina)] = list(dimensoes)
            self.pages_done.add(str(pagina))
        pendentes.clear()
        self._save_cache()

    def _capturar_original(self, path, global_page, pool):
        """Prepara a página em tamanho original e agenda o download em segundo plano.

        Retorna (qualidade, dimensions, tarefa). `tarefa` é None se a imagem já
        estava em cache; senão, um Future que deve ser aguardado antes de
        registrar a página como concluída.
        """
        import re
        from urllib.parse import urlsplit
        from selenium.webdriver.support.ui import WebDriverWait

        def manual():
            self._tratar_captcha()

        from selenium.common.exceptions import (
            ElementNotInteractableException, ElementClickInterceptedException,
            StaleElementReferenceException, TimeoutException,
        )
        diagnostico = {}
        melhor = None

        def original(driver):
            nonlocal melhor
            manual()
            if any(a.is_displayed() for a in driver.find_elements(
                    By.ID, "RadWindowWrapper_PesqOpniaoRadWindow")):
                return False
            image = driver.execute_script("""
                const i = document.getElementById('DocumentoImg');
                return i && i.complete && i.naturalWidth ?
                    [i.src, i.naturalWidth, i.naturalHeight] : null;
            """)
            if not image:
                diagnostico.update(estado='imagem ausente ou incompleta')
                return False
            src, w, h = image
            diagnostico.update(src=src, dimensoes=(w, h), estado='imagem carregada')
            name = urlsplit(src).path.rsplit("/", 1)[-1]
            m = re.fullmatch(r"I(\d+)-.*-(\d+)-(\d+)-(\d+)-(\d+)\.jpg", name, re.I)
            if not m:
                diagnostico.update(estado='nome JPEG fora do padrão')
                return False
            page, ch, cw, oh, ow = map(int, m.groups())
            diagnostico.update(pagina=page, pagina_esperada=global_page,
                               dimensoes_cache=(cw, ch), dimensoes_original=(ow, oh),
                               estado='validando página e dimensões')
            if (page != global_page or (w, h) != (cw, ch)
                    or not (0 < w <= ow and 0 < h <= oh)):
                return False
            candidato = (src, (w, h), (ow, oh))
            if melhor is None or w * h > melhor[1][0] * melhor[1][1]:
                melhor = candidato
            if (w, h) == (ow, oh):
                return candidato
            return False

        from selenium.webdriver.common.action_chains import ActionChains
        from selenium.common.exceptions import MoveTargetOutOfBoundsException

        zoom_diagnostico = {}

        def clicar_zoom(driver):
            manual()
            zoom_diagnostico["aviso_fechado"] = self._fechar_dialog_copyright()
            avisos = driver.find_elements(
                By.ID, "RadWindowWrapper_PesqOpniaoRadWindow"
            )
            zoom_diagnostico["aviso_visivel"] = any(
                aviso.is_displayed() for aviso in avisos
            )
            if zoom_diagnostico["aviso_visivel"]:
                return False
            # A página pode já estar no tamanho original após a navegação.
            if original(driver):
                return True
            botoes = driver.find_elements(By.ID, "Zoom100Btn")
            if not any(b.is_displayed() for b in botoes):
                imagens = driver.find_elements(By.ID, "DocumentoImg")
                if imagens and imagens[0].is_displayed():
                    try:
                        ActionChains(driver).move_to_element(imagens[0]).perform()
                    except MoveTargetOutOfBoundsException as exc:
                        zoom_diagnostico["erro_hover"] = str(exc)
                botoes = driver.find_elements(By.ID, "Zoom100Btn")
            zoom_diagnostico["zoom"] = [
                {"visivel": b.is_displayed(), "habilitado": b.is_enabled(),
                 "html": b.get_attribute("outerHTML")}
                for b in botoes
            ]
            zoom_diagnostico["imagem"] = dict(diagnostico)
            for button in botoes:
                if button.is_displayed() and button.is_enabled():
                    try:
                        button.click()
                        return True
                    except (ElementNotInteractableException,
                            ElementClickInterceptedException,
                            StaleElementReferenceException) as exc:
                        zoom_diagnostico["erro_click"] = str(exc)
            return False

        try:
            WebDriverWait(
                self.driver, 15,
                ignored_exceptions=(StaleElementReferenceException,),
            ).until(clicar_zoom)
        except TimeoutException as exc:
            zoom_diagnostico["css"] = self.driver.execute_script("""
                const result = [];
                let e = document.getElementById('Zoom100Btn');
                while (e && result.length < 12) {
                    const s = getComputedStyle(e);
                    result.push({tag: e.tagName, id: e.id, classe: e.className,
                                 display: s.display, visibility: s.visibility,
                                 opacity: s.opacity});
                    e = e.parentElement;
                }
                return result;
            """)
            logger.warning("Timeout zoom: bib=%s página=%s diagnóstico=%r",
                         self.bib, global_page, zoom_diagnostico)
            if melhor is None:
                raise TimeoutException(
                    f"Zoom100Btn indisponível: {zoom_diagnostico}"
                ) from exc
            logger.warning("Zoom indisponível; usando resolução disponível")
        time.sleep(CLICK_PAUSE)
        self._aguardar_carregamento()

        try:
            src, dimensions, original_dimensions = WebDriverWait(self.driver, 10).until(original)
        except TimeoutException as exc:
            logger.warning("Timeout original: bib=%s página=%s diagnóstico=%r",
                         self.bib, global_page, diagnostico)
            original(self.driver)
            if melhor is None or any(a.is_displayed() for a in self.driver.find_elements(
                    By.ID, "RadWindowWrapper_PesqOpniaoRadWindow")):
                raise TimeoutException(
                    f"Imagem válida não confirmada: {diagnostico}"
                ) from exc
            src, dimensions, original_dimensions = melhor
            logger.warning("Resolução disponível: %s página %s: %sx%s (original %sx%s)",
                           self.bib, global_page, *dimensions, *original_dimensions)
        qualidade = {
            "largura": dimensions[0], "altura": dimensions[1],
            "largura_original": original_dimensions[0],
            "altura_original": original_dimensions[1],
            "resolucao_original": dimensions == original_dimensions,
        }
        if self._original_sizes.get(str(global_page)) == list(dimensions):
            return qualidade, dimensions, None
        cdp_data = self._imagem_cdp(src)
        self._refresh_http_headers()
        tarefa = pool.submit(
            self._baixar_e_validar, src, path, dimensions,
            self._cookie_str, self._user_agent, self._referer, cdp_data,
        )
        return qualidade, dimensions, tarefa

    def _refresh_http_headers(self):
        """Atualiza cookies/headers do driver (chamar 1x por acervo ou após CAPTCHA)."""
        try:
            cookies = self.driver.get_cookies()
            self._cookie_str = "; ".join(f"{c['name']}={c['value']}" for c in cookies)
            self._user_agent = self.driver.execute_script("return navigator.userAgent")
            self._referer = self.driver.current_url
        except Exception:
            pass

    def _get_pasta_atual(self) -> str:
        return _get_pasta_atual_impl(self.driver)

    def _avancar_para_pagina_global(self, target: int):
        """Solicita a página física diretamente e confirma o JPEG recebido."""
        import re
        from urllib.parse import urlsplit
        from selenium.webdriver.support.ui import WebDriverWait

        self.driver.execute_script("""
            const p = document.getElementById('hPagFis');
            const b = document.getElementById('CarregaImagemHiddenButton');
            if (!p || !b) throw Error('Controles ausentes');
            p.value = String(arguments[0]);
            b.click();
        """, target)
        time.sleep(CLICK_PAUSE)
        self._aguardar_carregamento()

        def confirm(driver):
            self._tratar_captcha()
            state = self._get_state_js() or {}
            name = urlsplit(state.get("imgSrc") or "").path.rsplit("/", 1)[-1]
            match = re.match(r"I(\d+)-", name, re.I)
            loaded = driver.execute_script("""
                const i = document.getElementById('DocumentoImg');
                return !!(i && i.complete && i.naturalWidth);
            """)
            return (loaded and match and int(match.group(1)) == target
                    and str(state.get("pagFis")) == str(target))

        WebDriverWait(self.driver, 60).until(confirm)
        logger.info("Salto direto confirmado: página %s", target)

    def _get_pagina_atual_num(self) -> int:
        return _get_pagina_atual_num_impl(self.driver)

    def _get_state_js(self):
        """Obtém todo o estado da página em uma única chamada JS."""
        return _get_state_js_impl(self.driver)

    def scrape_todas_paginas(self, max_pages: int = 0) -> list[dict]:
        """Percorre o acervo, preservando lacunas para uma execução posterior."""
        import re
        from urllib.parse import urlsplit
        from selenium.webdriver.support.ui import WebDriverWait

        from src.scraping.acervos import catalogo_disponivel

        total_global = next(
            (int(a.get("paginas") or 0) for a in catalogo_disponivel()
             if str(a["bib"]) == str(self.bib)),
            0,
        )
        if total_global <= 0:
            logger.warning("Acervo %s ignorado: total de páginas desconhecido", self.bib)
            return []

        complete_file = self.cache_file.with_name(f"{self.bib}_original_complete.json")
        global_page = 1
        while str(global_page) in self.pages_done:
            global_page += 1
        if global_page > total_global:
            self._marcar_fim(complete_file, total_global)
            logger.info("Acervo %s já capturado: %s páginas", self.bib, total_global)
            return []
        complete_file.unlink(missing_ok=True)

        url_visor = f"{HDB_DOCREADER_URL}?bib={self.bib}"

        def abrir_visor(recarregar=True):
            """Abre (ou recarrega) o visor e o deixa pronto para capturar.

            Com HTTP 421, ritmo.verificar_bloqueo espera e recarrega até o
            servidor liberar. Devolve True se houve bloqueio 421.
            """
            bloqueio = False
            if recarregar:
                self.driver.get(url_visor)
                time.sleep(3)
                bloqueio = self.ritmo.verificar_bloqueo(self.driver, url_visor)
            self._resolver_captcha()
            self._fechar_dialog_copyright()
            self._refresh_http_headers()
            return bloqueio

        abrir_visor()
        logger.info("Acervo %s: páginas %s a %s", self.bib, global_page, total_global)

        resultados = []
        falhas = []
        visitadas = 0

        def confirm_page(driver):
            self._tratar_captcha()
            self._fechar_dialog_copyright()
            state = self._get_state_js() or {}
            name = urlsplit(state.get("imgSrc") or "").path.rsplit("/", 1)[-1]
            match = re.match(r"I(\d+)-", name, re.I)
            loaded = driver.execute_script("""
                const i = document.getElementById('DocumentoImg');
                return !!(i && i.complete && i.naturalWidth);
            """)
            if (loaded and match and int(match.group(1)) == global_page
                    and str(state.get("pagFis")) == str(global_page)):
                return state
            return False

        # Aguarde o resultado de cada download antes de avançar: os retries
        # precisam ocorrer enquanto o JPEG daquela página ainda está disponível.
        with ThreadPoolExecutor(max_workers=1) as pool:
            while global_page <= total_global and (not max_pages or visitadas < max_pages):
                if str(global_page) in self.pages_done:
                    # ya descargada: avanzar sin tocar el navegador
                    while global_page <= total_global and str(global_page) in self.pages_done:
                        global_page += 1
                    continue
                self.ritmo.antes_de_pagina()
                sucesso = False
                tentativa = 0
                while tentativa < 4:
                    try:
                        with _sem_implicit_wait(self.driver):
                            state = confirm_page(self.driver)
                            if not state:
                                self._avancar_para_pagina_global(global_page)
                                state = WebDriverWait(self.driver, 30).until(confirm_page)
                            if str(global_page) not in self.pages_done:
                                path = self.jornal_img_dir / f"{self.bib}_{global_page:05d}.jpg"
                                qualidade, dimensions, tarefa = self._capturar_original(
                                    path, global_page, pool)
                                if tarefa is not None:
                                    tarefa.result()
                                self._original_sizes[str(global_page)] = list(dimensions)
                                self.pages_done.add(str(global_page))
                                self._save_cache()
                                self.ritmo.pagina_ok()
                                pasta = state["pasta"]
                                parts = pasta.split("\\")
                                resultados.append({
                                    "bib": self.bib, "jornal": self.nome,
                                    "pagina": global_page, "pagina_fisica": state["pagFis"],
                                    "pasta": pasta, "ano": parts[0].strip(),
                                    "edicao": parts[1].strip() if len(parts) > 1 else "",
                                    "link": f"{HDB_BASE_URL}/docreader/{self.bib}/{state['pagAtual']}",
                                    "imagem": str(path), **qualidade,
                                })
                        sucesso = True
                        break
                    except Exception as exc:
                        logger.warning("Página %s: tentativa %s/4 falhou: %s: %s",
                                       global_page, tentativa + 1, type(exc).__name__, exc)
                        try:
                            d = self.driver
                            shot = f"/tmp/falha_{self.bib}_{global_page}_{tentativa + 1}.png"
                            d.save_screenshot(shot)
                            logger.warning(
                                "diag: url=%s titulo=%r estado=%r captcha=%s dialog=%s screenshot=%s",
                                d.current_url, d.title, self._get_state_js(), captcha_visivel(d),
                                [e.is_displayed() for e in
                                 d.find_elements(By.ID, "RadWindowWrapper_PesqOpniaoRadWindow")],
                                shot)
                        except Exception as e2:
                            logger.warning("diag falhou: %s", e2)

                        # esperar ANTES de recargar: si el servidor ya respondió 421,
                        # volver a pedirle el visor enseguida solo empeora el bloqueo.
                        # Con 421, ritmo.problema espera RITMO_ESPERA_421 (2 h), recarga
                        # el visor y repite la espera mientras siga el 421. Si no, espera
                        # 1-2 min, luego 15-30 min y luego 30-60 min si las fallas siguen.
                        if self.ritmo.problema(self.driver, url_visor, exc):
                            # El bloqueo ya pasó y el visor quedó recargado:
                            # este intento no cuenta.
                            try:
                                abrir_visor(recarregar=False)
                            except Exception as e3:
                                logger.warning("Preparo do visor após 421 falhou: %s", e3)
                            continue
                        if tentativa >= 1 and tentativa < 3:
                            # visor possivelmente travado: recarregar e saltar de novo
                            try:
                                if abrir_visor():
                                    continue  # houve 421 na recarga: não conta
                            except Exception as e3:
                                logger.warning("Recarga do visor falhou: %s", e3)
                        tentativa += 1
                visitadas += 1
                if not sucesso:
                    falhas.append(global_page)
                    logger.error("Página %s pendente após 3 retries; seguindo", global_page)
                if max_pages and visitadas >= max_pages:
                    break
                # La pausa entre páginas la hace ritmo.antes_de_pagina().
                # Sin clic en "próxima": la página siguiente casi nunca quedaba
                # confirmada y se volvía a pedir con el salto directo (2 cargas
                # por página). Ahora se pide una sola vez, con el salto directo.
                global_page += 1

        self._save_cache()
        if all(str(n) in self.pages_done for n in range(1, total_global + 1)):
            self._marcar_fim(complete_file, total_global)
        logger.info("Jornal %s: %s novas páginas; pendentes nesta execução: %s; total: %s",
                    self.nome, len(resultados), falhas, total_global)
        return resultados

    def _fim_confirmado(self):
        return self.driver.execute_script("""
            const b = document.getElementById('PagPosBtn');
            return !!(b && (b.disabled || b.getAttribute('aria-disabled') === 'true'));
        """)

    def _marcar_fim(self, path, last_page):
        temp = path.with_suffix(".tmp")
        temp.write_text(json.dumps({"last_page": last_page}), encoding="utf-8")
        temp.replace(path)

    def _captcha_visivel(self) -> bool:
        return captcha_visivel(self.driver)

    def _tratar_captcha(self):
        """Se aparecer CAPTCHA no meio da captura, resolve automaticamente
        (5 tentativas + Refresh, em rondas ilimitadas) em vez de esperar input manual."""
        if not self._captcha_visivel():
            return
        logger.warning("CAPTCHA detectado durante a captura; resolvendo automaticamente...")
        # O resolvedor usa find_element logo após trocar de frame: precisa do implicit wait.
        em_zero = getattr(self.driver, "_hdb_implicit_zero", False)
        if em_zero:
            self.driver.implicitly_wait(IMPLICIT_WAIT)
        try:
            resolvido = self._resolver_captcha()
        finally:
            if em_zero:
                self.driver.implicitly_wait(0)
        if not resolvido:
            raise RuntimeError("Não foi possível resolver o CAPTCHA (OCR indisponível)")

    def _resolver_captcha(self, max_tentativas=5, timeout_manual=300):
        """Detecta e tenta resolver o CAPTCHA. Refresh headers HTTP após sucesso."""
        return resolver_captcha(
            self.driver,
            max_tentativas=max_tentativas,
            timeout_manual=timeout_manual,
            on_success=self._refresh_http_headers,
        )

    def _fechar_dialog_copyright(self):
        return _fechar_dialog_copyright_impl(self.driver)

    def _get_total_paginas(self) -> int:
        return _get_total_paginas_impl(self.driver)

    def _navegar_para_pagina(self, num_pagina: int):
        _navegar_para_pagina_impl(self.driver, num_pagina, self._aguardar_carregamento)

    def _proxima_pagina(self):
        with _sem_implicit_wait(self.driver):
            _proxima_pagina_impl(self.driver, CLICK_PAUSE, self._aguardar_carregamento)

    def _aguardar_carregamento(self, timeout: int = 10):
        _aguardar_carregamento_impl(self.driver, timeout=timeout)


def scrape_jornal(driver, bib: str, nome: str, max_pages: int = 0) -> list[dict]:
    """Função de conveniência para scraping de um jornal."""
    scraper = JornalScraper(driver, bib, nome)
    return scraper.scrape_todas_paginas(max_pages=max_pages)
