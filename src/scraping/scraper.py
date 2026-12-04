"""Módulo principal de scraping: navega páginas dos jornais e baixa imagens."""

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
        # Mesmo sem o patch de retomada, não pule lacunas.
        prefix = set()
        number = 1
        while str(number) in pages:
            prefix.add(str(number))
            number += 1
        return prefix

    def _baixar_e_validar(self, src, path, dimensions, cookie_str, user_agent, referer):
        """Baixa e valida o JPEG. Roda em thread: não toca em estado compartilhado."""
        from PIL import Image

        t0 = time.perf_counter()
        temp = path.with_suffix(".jpg.part")
        temp.unlink(missing_ok=True)
        try:
            saved = _download_image_task(src, temp, cookie_str, user_agent, referer)
            if not saved:
                raise RuntimeError(f"Download falhou: {path}")
            with Image.open(temp) as img:
                if img.format != "JPEG" or img.size != tuple(dimensions):
                    raise RuntimeError(f"Imagem fora do tamanho original: {path}")
                img.verify()
            with Image.open(temp) as img:
                img.load()
            temp.replace(path)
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
        self._refresh_http_headers()
        # Download em segundo plano: o navegador já pode seguir para a próxima página.
        tarefa = pool.submit(
            self._baixar_e_validar, src, path, dimensions,
            self._cookie_str, self._user_agent, self._referer,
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
        """Navega por TODAS as páginas de TODAS as edições do jornal."""
        url = f"{HDB_DOCREADER_URL}?bib={self.bib}"
        logger.info(f"Abrindo jornal: {self.nome} ({self.bib})")
        self.driver.get(url)
        time.sleep(3)

        self._resolver_captcha()
        self._fechar_dialog_copyright()

        total_ed = self._get_total_paginas()
        if total_ed == 0:
            raise RuntimeError(f"Não foi possível determinar total de páginas para {self.bib}")

        # Capturar headers HTTP uma vez
        self._refresh_http_headers()

        pasta_ini = self._get_pasta_atual()
        logger.info(f"Jornal {self.nome}: edição '{pasta_ini}' {total_ed} pgs, "
                     f"{len(self.pages_done)} já processadas")

        resultados = []
        global_page = 1
        complete_file = self.cache_file.with_name(f"{self.bib}_original_complete.json")
        if self.pages_done:
            while str(global_page) in self.pages_done:
                global_page += 1
            if complete_file.exists():
                try:
                    if json.loads(complete_file.read_text(encoding="utf-8"))["last_page"] == global_page - 1:
                        logger.info("Acervo já capturado: %s", self.bib)
                        return []
                except (OSError, ValueError, KeyError, TypeError):
                    pass
            logger.info(f"Retomando da página global {global_page}...")
            if global_page > 1:
                # Confirme o último JPEG e verifique se o visor já chegou ao fim.
                self._avancar_para_pagina_global(global_page - 1)
                if self._fim_confirmado():
                    self._marcar_fim(complete_file, global_page - 1)
                    return []
                self._avancar_para_pagina_global(global_page)

        import re
        from urllib.parse import urlsplit
        from selenium.webdriver.support.ui import WebDriverWait

        pool = ThreadPoolExecutor(max_workers=MAX_DOWNLOADS_PARALELOS)
        pendentes = []  # (global_page, dimensions, future)
        try:
            while True:
                if max_pages and len(resultados) >= max_pages:
                    break

                page_str = str(global_page)

                # Confirma a identidade antes de usar o número global.
                def confirm_page(driver):
                    self._tratar_captcha()
                    current = self._get_state_js() or {}
                    name = urlsplit(current.get("imgSrc") or "").path.rsplit("/", 1)[-1]
                    match = re.match(r"I(\d+)-", name, re.I)
                    loaded = driver.execute_script("""
                        const i = document.getElementById('DocumentoImg');
                        return !!(i && i.complete && i.naturalWidth);
                    """)
                    if loaded and match and int(match.group(1)) == global_page:
                        return current
                    return False

                from selenium.common.exceptions import TimeoutException

                for tentativa in range(1, 4):
                    try:
                        with _sem_implicit_wait(self.driver):
                            state = WebDriverWait(self.driver, 30).until(confirm_page)
                        break
                    except TimeoutException as exc:
                        with _sem_implicit_wait(self.driver):
                            atual = self._get_state_js() or {}
                            captcha = self._captcha_visivel()
                            aviso = any(a.is_displayed() for a in self.driver.find_elements(
                                By.ID, "RadWindowWrapper_PesqOpniaoRadWindow"))
                            nome_img = urlsplit(atual.get("imgSrc") or "").path.rsplit("/", 1)[-1]
                            match = re.match(r"I(\d+)-", nome_img, re.I)
                            recebida = int(match.group(1)) if match else None
                            logger.warning(
                                "Timeout navegação: bib=%s esperada=%s recebida=%s "
                                "pagFis=%s pasta=%s CAPTCHA=%s aviso=%s tentativa=%s/3",
                                self.bib, global_page, recebida, atual.get("pagFis"),
                                atual.get("pasta"), captcha, aviso, tentativa,
                            )
                            if tentativa == 3 or captcha or aviso:
                                raise TimeoutException(
                                    f"Página {global_page} não confirmada; "
                                    f"recebida={recebida}, estado={atual}, "
                                    f"CAPTCHA={captcha}, aviso={aviso}"
                                ) from exc
                            # Só repete o avanço normal se ainda estiver na página anterior.
                            # Nunca avança às cegas quando o estado do visor é ambíguo.
                            if (global_page > 1 and recebida == global_page - 1
                                    and str(atual.get("pagFis")) == str(global_page - 1)):
                                for botao in self.driver.find_elements(By.ID, "PagPosBtn"):
                                    if botao.is_displayed() and botao.is_enabled():
                                        botao.click()
                                        logger.info("Repetindo avanço para página %s", global_page)
                                        break
                        # Fora do bloco de implicit wait; preserva a configuração original.
                        self._aguardar_carregamento()
                if page_str in self.pages_done:
                    self._proxima_pagina()
                    global_page += 1
                    continue

                pasta_antes = state["pasta"]
                pag_antes = state["pagAtual"]

                try:
                    metadata = {
                        "bib": self.bib,
                        "jornal": self.nome,
                        "pagina": global_page,
                        "pagina_fisica": state["pagFis"],
                        "pasta": pasta_antes,
                        "link": f"{HDB_BASE_URL}/docreader/{self.bib}/{pag_antes}",
                    }

                    # Parsear ano/edição da pasta
                    parts = pasta_antes.split("\\")
                    if len(parts) >= 2:
                        metadata["ano"] = parts[0].strip()
                        metadata["edicao"] = parts[1].strip()
                    else:
                        metadata["ano"] = pasta_antes
                        metadata["edicao"] = ""

                    # O navegador prepara a página em tamanho original; o download
                    # do JPEG segue em segundo plano. A página só é registrada como
                    # concluída (cache) depois que o download for validado.
                    img_file = self.jornal_img_dir / f"{self.bib}_{global_page:05d}.jpg"
                    t_prep = time.perf_counter()
                    with _sem_implicit_wait(self.driver):
                        qualidade, dimensions, tarefa = self._capturar_original(
                            img_file, global_page, pool)
                    logger.info("Página %s preparada em %.1fs (download em segundo plano)",
                                global_page, time.perf_counter() - t_prep)
                    metadata.update(qualidade)
                    metadata["imagem"] = str(img_file)

                    resultados.append(metadata)
                    pendentes.append((global_page, dimensions, tarefa))

                    if len(resultados) % 100 == 0:
                        logger.info(f"  [{self.bib}] {len(resultados)} pgs "
                                     f"(#{global_page}, {pasta_antes})")

                except Exception as e:
                    logger.error(f"Erro na página {global_page} ({pasta_antes}): {e}")
                    raise

                # Mantém no máximo MAX_DOWNLOADS_PARALELOS downloads em andamento.
                self._coletar_downloads(pendentes, limite=MAX_DOWNLOADS_PARALELOS - 1)

                if self._fim_confirmado():
                    self._coletar_downloads(pendentes, limite=0)
                    self._marcar_fim(complete_file, global_page)
                    logger.info("Fim do acervo na página %s", global_page)
                    break
                if max_pages and len(resultados) >= max_pages:
                    break
                self._proxima_pagina()
                global_page += 1

                if global_page % 50 == 0:
                    self._coletar_downloads(pendentes, limite=0)
                    self._resolver_captcha()

            self._coletar_downloads(pendentes, limite=0)
        except BaseException:
            self._descartar_downloads(pendentes)
            raise
        finally:
            pool.shutdown(wait=True)

        self._save_cache()

        logger.info(f"Jornal {self.nome}: {len(resultados)} novas páginas "
                     f"(global: {global_page})")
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
