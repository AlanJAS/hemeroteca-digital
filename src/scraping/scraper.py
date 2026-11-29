"""Módulo principal de scraping: navega páginas dos jornais e baixa imagens."""

import json
import logging
import time
from pathlib import Path

from selenium.webdriver.common.by import By

from src.config import (
    HDB_BASE_URL,
    HDB_DOCREADER_URL,
    IMAGES_DIR,
    CACHE_DIR,
    CLICK_PAUSE,
)
from src.scraping.driver import human_delay
from src.scraping.captcha import captcha_visivel, resolver_captcha
from src.scraping.scraper_support import (
    aguardar_carregamento as _aguardar_carregamento_impl,
    create_download_pool,
    download_image_task as _download_image_task,
    fechar_dialog_copyright as _fechar_dialog_copyright_impl,
    flush_downloads as _flush_downloads_impl,
    get_pagina_atual_num as _get_pagina_atual_num_impl,
    get_pasta_atual as _get_pasta_atual_impl,
    get_state_js as _get_state_js_impl,
    get_total_paginas as _get_total_paginas_impl,
    navegar_para_pagina as _navegar_para_pagina_impl,
    proxima_pagina as _proxima_pagina_impl,
)

logger = logging.getLogger(__name__)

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
        # Thread pool para downloads assíncronos
        self._download_pool = create_download_pool(max_workers=3)
        self._download_futures = []
        # Cache de cookies/headers (evita pedir ao driver toda página)
        self._cookie_str = None
        self._user_agent = None
        self._referer = None

    def _load_cache(self) -> set:
        from PIL import Image

        pages = set()
        prefix = f"{self.bib}_"
        for path in self.jornal_img_dir.glob(f"{prefix}*.jpg"):
            number = path.stem[len(prefix):]
            if not number.isdigit() or int(number) < 1:
                continue
            try:
                with Image.open(path) as img:
                    img.verify()
                with Image.open(path) as img:
                    img.load()
                pages.add(str(int(number)))
            except Exception:
                from uuid import uuid4
                invalid = path.with_name(f"{path.name}.{uuid4().hex}.invalid")
                path.rename(invalid)
                logger.warning("Imagem inválida preservada: %s", invalid)
        return pages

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

    def _capturar_original(self, path, global_page):
        import re
        from urllib.parse import urlsplit
        from PIL import Image
        from selenium.webdriver.support.ui import WebDriverWait

        def manual():
            if self._captcha_visivel():
                if getattr(self.driver, "_codex_headless", False):
                    raise RuntimeError("CAPTCHA: execute com --no-headless")
                logger.warning("Resolva o CAPTCHA manualmente no navegador")
                while self._captcha_visivel():
                    time.sleep(1)

        manual()
        self.driver.find_element(By.ID, "Zoom100Btn").click()
        time.sleep(CLICK_PAUSE)
        self._aguardar_carregamento()

        def original(driver):
            manual()
            image = driver.execute_script("""
                const i = document.getElementById('DocumentoImg');
                return i && i.complete && i.naturalWidth ?
                    [i.src, i.naturalWidth, i.naturalHeight] : null;
            """)
            if not image:
                return False
            src, w, h = image
            name = urlsplit(src).path.rsplit("/", 1)[-1]
            m = re.fullmatch(r"I(\d+)-.*-(\d+)-(\d+)-(\d+)-(\d+)\.jpg", name, re.I)
            if not m:
                return False
            page, ch, cw, oh, ow = map(int, m.groups())
            if page == global_page and (w, h) == (cw, ch) == (ow, oh):
                return src, (w, h)
            return False

        src, dimensions = WebDriverWait(self.driver, 60).until(original)
        if self._original_sizes.get(str(global_page)) == list(dimensions):
            return
        self._refresh_http_headers()
        temp = path.with_suffix(".jpg.part")
        temp.unlink(missing_ok=True)
        try:
            saved = _download_image_task(src, temp, self._cookie_str,
                                         self._user_agent, self._referer)
            if not saved:
                raise RuntimeError(f"Download falhou: {path}")
            with Image.open(temp) as img:
                if img.format != "JPEG" or img.size != dimensions:
                    raise RuntimeError(f"Imagem fora do tamanho original: {path}")
                img.verify()
            with Image.open(temp) as img:
                img.load()
            temp.replace(path)
            self._original_sizes[str(global_page)] = list(dimensions)
            logger.info("Original: %s (%sx%s)", path.name, *dimensions)
        finally:
            temp.unlink(missing_ok=True)

    def _refresh_http_headers(self):
        """Atualiza cookies/headers do driver (chamar 1x por acervo ou após CAPTCHA)."""
        try:
            cookies = self.driver.get_cookies()
            self._cookie_str = "; ".join(f"{c['name']}={c['value']}" for c in cookies)
            self._user_agent = self.driver.execute_script("return navigator.userAgent")
            self._referer = self.driver.current_url
        except Exception:
            pass

    def _flush_downloads(self):
        """Aguarda downloads pendentes terminarem."""
        _flush_downloads_impl(self._download_futures)
        self._download_futures.clear()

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
            if self._captcha_visivel():
                if getattr(driver, "_codex_headless", False):
                    raise RuntimeError("CAPTCHA: execute com --no-headless")
                logger.warning("Resolva o CAPTCHA manualmente no navegador")
                while self._captcha_visivel():
                    time.sleep(1)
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
            logger.warning(f"Não foi possível determinar total de páginas para {self.bib}")
            return []

        # Capturar headers HTTP uma vez
        self._refresh_http_headers()

        pasta_ini = self._get_pasta_atual()
        logger.info(f"Jornal {self.nome}: edição '{pasta_ini}' {total_ed} pgs, "
                     f"{len(self.pages_done)} já processadas")

        resultados = []
        global_page = 1

        if self.pages_done:
            while str(global_page) in self.pages_done:
                global_page += 1
            logger.info(f"Retomando da página global {global_page}...")
            if global_page > 1:
                self._avancar_para_pagina_global(global_page)

        stale_count = 0
        max_stale = 5
        save_interval = 10  # salvar cache a cada N páginas

        while True:
            if max_pages and len(resultados) >= max_pages:
                break

            page_str = str(global_page)
            # Confirma a identidade antes de usar o número global.
            import re
            from urllib.parse import urlsplit
            from selenium.webdriver.support.ui import WebDriverWait

            def confirm_page(driver):
                if self._captcha_visivel():
                    if getattr(driver, "_codex_headless", False):
                        raise RuntimeError("CAPTCHA: execute com --no-headless")
                    logger.warning("Resolva o CAPTCHA manualmente no navegador")
                    while self._captcha_visivel():
                        time.sleep(1)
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

            state = WebDriverWait(self.driver, 30).until(confirm_page)
            if page_str in self.pages_done:
                self._proxima_pagina()
                global_page += 1
                continue

            pasta_antes = state["pasta"]
            pag_antes = state["pagAtual"]

            try:
                # Extrair metadata + enfileirar download em paralelo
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

                # Captura síncrona, em tamanho original, antes de registrar progresso.
                img_file = self.jornal_img_dir / f"{self.bib}_{global_page:05d}.jpg"
                self._capturar_original(img_file, global_page)
                metadata["imagem"] = str(img_file)

                resultados.append(metadata)
                self.pages_done.add(page_str)
                self._save_cache()

                if len(resultados) % 100 == 0:
                    logger.info(f"  [{self.bib}] {len(resultados)} pgs "
                                 f"(#{global_page}, {pasta_antes})")

            except Exception as e:
                logger.error(f"Erro na página {global_page} ({pasta_antes}): {e}")
                raise

            # Avançar para próxima página
            self._proxima_pagina()

            # Checar mudança de edição via JS rápido
            try:
                new_state = self.driver.execute_script("""
                    var p = document.getElementById('PastaTxt');
                    var pg = document.getElementById('PagAtualTxt');
                    return {
                        pasta: p ? (p.innerText || p.title || '').trim() : '',
                        pagAtual: pg ? parseInt(pg.value) || 1 : 1
                    };
                """)
                pasta_depois = new_state["pasta"]
                pag_depois = new_state["pagAtual"]
            except Exception:
                pasta_depois = pasta_antes
                pag_depois = pag_antes

            if pasta_depois == pasta_antes and pag_depois == pag_antes:
                total_ed = self._get_total_paginas()
                if pag_antes >= total_ed:
                    stale_count += 1
                    if stale_count >= max_stale:
                        logger.info(f"Fim do acervo em '{pasta_antes}' pag {pag_antes}")
                        break
                else:
                    stale_count = 0
            else:
                stale_count = 0
                if pasta_depois != pasta_antes:
                    logger.info(f"  Nova edição: '{pasta_depois}'")
                    # Atualizar headers após mudança de edição
                    self._refresh_http_headers()

            global_page += 1

            if global_page % 50 == 0:
                self._resolver_captcha()
                # Limpar futures já concluídas
                self._download_futures = [f for f in self._download_futures if not f.done()]

        # Salvar cache final e aguardar downloads pendentes
        self._save_cache()
        self._flush_downloads()
        self._download_pool.shutdown(wait=False)

        logger.info(f"Jornal {self.nome}: {len(resultados)} novas páginas "
                     f"(global: {global_page})")
        return resultados

    def _captcha_visivel(self) -> bool:
        return captcha_visivel(self.driver)

    def _resolver_captcha(self, max_tentativas=5, timeout_manual=300):
        """Detecta e tenta resolver o CAPTCHA. Refresh headers HTTP após sucesso."""
        return resolver_captcha(
            self.driver,
            max_tentativas=max_tentativas,
            timeout_manual=timeout_manual,
            on_success=self._refresh_http_headers,
        )

    def _fechar_dialog_copyright(self):
        _fechar_dialog_copyright_impl(self.driver)

    def _get_total_paginas(self) -> int:
        return _get_total_paginas_impl(self.driver)

    def _navegar_para_pagina(self, num_pagina: int):
        _navegar_para_pagina_impl(self.driver, num_pagina, self._aguardar_carregamento)

    def _proxima_pagina(self):
        _proxima_pagina_impl(self.driver, CLICK_PAUSE, self._aguardar_carregamento)

    def _aguardar_carregamento(self, timeout: int = 10):
        _aguardar_carregamento_impl(self.driver, timeout=timeout)


def scrape_jornal(driver, bib: str, nome: str, max_pages: int = 0) -> list[dict]:
    """Função de conveniência para scraping de um jornal."""
    scraper = JornalScraper(driver, bib, nome)
    return scraper.scrape_todas_paginas(max_pages=max_pages)
