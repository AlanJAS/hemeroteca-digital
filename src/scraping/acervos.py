"""Módulo para buscar e listar todos os acervos (jornais) do Brasil na HDB."""

import json
import logging
import re
import time

from selenium.webdriver.common.by import By
from selenium.common.exceptions import NoSuchElementException

from src.config import HDB_SEARCH_URL, CACHE_DIR, ACERVOS_CACHE, ACERVOS_PARTIAL
from src.scraping.driver import create_driver
from src.scraping.captcha import resolver_captcha
from src.scraping.acervos_telerik import (
    aguardar_ajax as _aguardar_ajax_impl,
    clicar_aba_local as _clicar_aba_local_impl,
    eval_js as _eval_js_impl,
    telerik_get_items as _telerik_get_items_impl,
    telerik_select as _telerik_select_impl,
)

logger = logging.getLogger(__name__)

UFS = set("AC AL AP AM BA CE DF ES GO MA MT MS MG PA PB PR PE PI RJ RN RS RO RR SC SP SE TO".split())


def _eval_js(driver, code):
    return _eval_js_impl(driver, code)


def _salvar_json(path, data):
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    temp.replace(path)


def catalogo_disponivel():
    """Retorna o catálogo final ou uma fotografia do progresso parcial."""
    if ACERVOS_CACHE.exists():
        return json.loads(ACERVOS_CACHE.read_text(encoding="utf-8"))
    if ACERVOS_PARTIAL.exists():
        progress = json.loads(ACERVOS_PARTIAL.read_text(encoding="utf-8"))
        return list(progress["acervos"].values())
    return []


def buscar_acervos(driver=None, headless: bool = False) -> list[dict]:
    """Busca os acervos de todas as UFs disponíveis, com retomada."""
    if ACERVOS_CACHE.exists():
        return catalogo_disponivel()

    own_driver = driver is None
    if own_driver:
        driver = create_driver(headless=headless)

    try:
        progress = {"acervos": {}, "done": []}
        if ACERVOS_PARTIAL.exists():
            progress = json.loads(ACERVOS_PARTIAL.read_text(encoding="utf-8"))
        acervos = progress["acervos"]
        done = set(progress["done"])

        driver.get(HDB_SEARCH_URL)
        time.sleep(5)
        if not resolver_captcha(driver, max_tentativas=5, timeout_manual=300):
            _esperar_intervencao_manual(driver)
        _clicar_aba_local(driver)
        estados = list(dict.fromkeys(uf for uf in _telerik_get_items(driver, "UFCmb3") if uf in UFS))
        if not estados:
            raise RuntimeError("Nenhuma UF encontrada no seletor UFCmb3")
        logger.info("UFs disponíveis: %s", estados)

        for uf in estados:
            periodos = _setup_e_ler_periodos(driver, uf)
            if not periodos:
                raise RuntimeError(f"Nenhum período encontrado para {uf}")
            pendentes = progress.setdefault("pending_folders", {})
            ignorados = progress.setdefault("ignored_periods", {})
            for key in list(pendentes):
                state, _, period = key.partition("|")
                if state == uf and period.casefold().strip().replace(".", "") in {"si", "ni", "ano si", "ano ni"}:
                    ignorados[key] = pendentes.pop(key)
                    _salvar_json(ACERVOS_PARTIAL, progress)
            for periodo in periodos:
                key = f"{uf}|{periodo}"
                if key in done:
                    continue
                logger.info("Buscando %s | %s", uf, periodo)
                try:
                    resultados = _pesquisar_com_retentativas(driver, periodo, uf)
                except (PastaNaoEncontrada, ListaExpirada) as exc:
                    progress.setdefault("pending_folders", {})[key] = str(exc)
                    _salvar_json(ACERVOS_PARTIAL, progress)
                    logger.warning("Resultados indisponíveis; busca adiada %s: %s", key, exc)
                    continue
                except TimeoutError as exc:
                    progress.setdefault("pending_folders", {})[key] = str(exc)
                    _salvar_json(ACERVOS_PARTIAL, progress)
                    logger.warning("Busca adiada %s: %s", key, exc)
                    continue
                progress.setdefault("pending_folders", {}).pop(key, None)
                for a in resultados:
                    bib = a["bib"]
                    if bib not in acervos:
                        acervos[bib] = dict(a, uf=uf, periodo_busca=periodo)
                    elif a.get("paginas", 0) > acervos[bib].get("paginas", 0):
                        acervos[bib]["paginas"] = a["paginas"]
                done.add(key)
                progress["done"] = sorted(done)
                _salvar_json(ACERVOS_PARTIAL, progress)
                logger.info("%s acervos únicos encontrados", len(acervos))

        pendentes = progress.get("pending_folders", {})
        resultado = sorted(acervos.values(), key=lambda a: (a["uf"], a["nome"], a["bib"]))
        if pendentes:
            logger.warning("Catálogo parcial: pastas pendentes: %s", ", ".join(sorted(pendentes)))
            return resultado
        _salvar_json(ACERVOS_CACHE, resultado)
        ACERVOS_PARTIAL.unlink(missing_ok=True)
        return resultado
    finally:
        if own_driver:
            driver.quit()


def _aguardar_ajax(driver, timeout=20):
    _aguardar_ajax_impl(driver, timeout=timeout)


def _telerik_select(driver, combo_id, valor, timeout=15):
    return _telerik_select_impl(driver, combo_id, valor, timeout=timeout)


def _telerik_get_items(driver, combo_id) -> list[str]:
    return _telerik_get_items_impl(driver, combo_id)


def _clicar_aba_local(driver):
    _clicar_aba_local_impl(driver)


def _setup_e_ler_periodos(driver, uf) -> list[str]:
    """Navega à HDB, seleciona aba Local + UF, retorna períodos disponíveis."""
    driver.get(HDB_SEARCH_URL)
    time.sleep(5)

    # CAPTCHA pode aparecer ao entrar na página
    resolver_captcha(driver, max_tentativas=5, timeout_manual=300)

    # Aba Local (3a)
    _clicar_aba_local(driver)

    # Selecionar UF
    _telerik_select(driver, "UFCmb3", uf)
    time.sleep(3)
    _aguardar_ajax(driver)

    # CAPTCHA pode aparecer após o postback do combo UF
    resolver_captcha(driver, max_tentativas=5, timeout_manual=300)

    # Aguardar PeriodoCmb3 ficar habilitado e populado
    for _ in range(20):
        enabled = _eval_js(driver,
            "var c=$find('PeriodoCmb3'); return c ? c.get_enabled() : false;"
        )
        if enabled:
            break
        time.sleep(1)
    else:
        raise TimeoutError(f"PeriodoCmb3 não habilitou para {uf}")

    time.sleep(1)

    # Ler períodos disponíveis para UF (filtrar "Todos" e "n.i.")
    periodos = _telerik_get_items(driver, "PeriodoCmb3")
    periodos = [p for p in periodos
                if not p.lower().startswith("todos")
                and p.lower().strip().replace(".", "")
                not in {"si", "ni", "ano si", "ano ni"}]
    return periodos


def _pesquisar_periodo(driver, periodo: str, uf) -> list[dict]:
    """
    Navega à HDB, seleciona UF + período, pesquisa, e extrai resultados.
    Cada chamada faz a navegação completa para garantir estado limpo.
    """
    driver.get(HDB_SEARCH_URL)
    time.sleep(5)

    # CAPTCHA pode aparecer ao entrar na página
    resolver_captcha(driver, max_tentativas=5, timeout_manual=300)

    # Aba Local
    _clicar_aba_local(driver)

    # Selecionar UF
    _telerik_select(driver, "UFCmb3", uf)
    time.sleep(3)
    _aguardar_ajax(driver)

    # CAPTCHA pode aparecer após o postback do combo UF
    resolver_captcha(driver, max_tentativas=5, timeout_manual=300)

    # Aguardar PeriodoCmb3 ficar habilitado
    for _ in range(20):
        enabled = _eval_js(driver,
            "var c=$find('PeriodoCmb3'); return c ? c.get_enabled() : false;"
        )
        if enabled:
            break
        time.sleep(1)

    # Selecionar período
    _telerik_select(driver, "PeriodoCmb3", periodo)
    time.sleep(3)
    _aguardar_ajax(driver)

    # CAPTCHA pode aparecer após selecionar período
    resolver_captcha(driver, max_tentativas=5, timeout_manual=300)

    # Aguardar botão Pesquisar ficar habilitado
    for _ in range(15):
        btn_enabled = _eval_js(driver,
            "var btn = $find('PesquisarBtn3'); "
            "return btn ? btn.get_enabled() : false;"
        )
        if btn_enabled:
            break
        time.sleep(1)

    # Clicar Pesquisar via Selenium (mouse real — JS .click() não dispara submit)
    btn = driver.find_element(By.ID, "PesquisarBtn3")
    btn.click()
    time.sleep(3)

    # CAPTCHA pode aparecer após clicar Pesquisar (bloqueia abertura da janela)
    resolver_captcha(driver, max_tentativas=5, timeout_manual=300)

    # Aguardar nova janela abrir
    janela_principal = driver.window_handles[0]
    for _ in range(30):
        if len(driver.window_handles) > 1:
            break
        time.sleep(1)
    else:
        raise TimeoutError(f"Sem janela de resultados: {uf} {periodo}")

    # Trocar para janela de resultados
    driver.switch_to.window(driver.window_handles[-1])
    time.sleep(3)

    try:
        if not _aguardar_resultados(driver):
            return []
        direto = _extrair_docreader(driver)
        acervos = [direto] if direto else _extrair_tabela(driver)
        if not acervos:
            raise TimeoutError("Tabela encontrada, mas nenhum BIB extraído")
        return acervos
    finally:
        driver.close()
        driver.switch_to.window(janela_principal)
        time.sleep(1)


class PastaNaoEncontrada(RuntimeError):
    """DocReader informou que a pasta solicitada não existe."""


class ListaExpirada(RuntimeError):
    """A lista temporária de resultados não está mais no servidor."""


def _pesquisar_com_retentativas(driver, periodo, uf, max_tentativas=3):
    from selenium.common.exceptions import TimeoutException

    for tentativa in range(1, max_tentativas + 1):
        try:
            return _pesquisar_periodo(driver, periodo, uf)
        except (ListaExpirada, TimeoutError, TimeoutException) as exc:
            logger.warning("Falha temporária %s | %s (%d/%d): %s",
                           uf, periodo, tentativa, max_tentativas, exc)
            if tentativa == max_tentativas:
                if isinstance(exc, TimeoutException):
                    raise TimeoutError(f"Timeout Selenium: {uf} | {periodo}") from exc
                raise
            time.sleep(5 * tentativa)


def _classificar_pagina_resultados(driver):
    from src.scraping.resultados import ResultadoBusca, classificar_texto

    texto = driver.find_element(By.TAG_NAME, "body").text.strip()
    resultado = classificar_texto(texto)
    if resultado is ResultadoBusca.LISTA_EXPIRADA:
        raise ListaExpirada(f"{driver.current_url} | {texto[:500]}")
    if resultado is ResultadoBusca.PASTA_INEXISTENTE:
        raise PastaNaoEncontrada(f"{driver.current_url} | {texto[:500]}")
    return resultado, texto


def _extrair_docreader(driver):
    """Identifica um acervo aberto diretamente, sem tabela de resultados."""
    from urllib.parse import parse_qs, urlparse

    url = urlparse(driver.current_url)
    if not url.path.lower().endswith("/docreader/docreader.aspx"):
        return None

    bib = parse_qs(url.query).get("bib", [""])[0]
    if not re.fullmatch(r"[0-9]+(?:_[0-9]+)*[xX]?", bib):
        return None

    titulo = driver.title.strip()
    suffix = " - DocReader Web"
    if not titulo.endswith(suffix):
        return None
    nome = titulo[:-len(suffix)].strip()
    if not nome:
        return None

    # PagTotalLbl pode indicar apenas o total da edição atual.
    # Não usar esse valor como total do acervo.
    return {"bib": bib, "nome": nome, "paginas": 0}


def _esperar_intervencao_manual(driver):
    from src.scraping.captcha import captcha_visivel
    if not captcha_visivel(driver):
        return
    if getattr(driver, "_codex_headless", False):
        raise RuntimeError("CAPTCHA pendente: execute com --no-headless")
    logger.warning("Resolva o CAPTCHA manualmente; busca pausada.")
    while captcha_visivel(driver):
        time.sleep(1)


def _aguardar_resultados(driver, timeout=300):
    """Retorna False somente quando a página confirma ausência de resultados."""
    from src.scraping.captcha import captcha_visivel
    from src.scraping.resultados import ResultadoBusca

    if captcha_visivel(driver):
        if not resolver_captcha(driver, max_tentativas=5, timeout_manual=timeout):
            _esperar_intervencao_manual(driver)

    deadline = time.monotonic() + 120
    texto = ""
    while time.monotonic() < deadline:
        if captcha_visivel(driver):
            _esperar_intervencao_manual(driver)
            deadline = time.monotonic() + 120
        resultado, texto = _classificar_pagina_resultados(driver)
        if _extrair_docreader(driver):
            logger.info("Resultado direto no DocReader")
            return True
        if driver.find_elements(By.CSS_SELECTOR, "tr.rgRow, tr.rgAltRow"):
            return True
        if resultado is ResultadoBusca.VAZIO:
            logger.info("Pesquisa sem resultados (confirmada pela página)")
            return False
        time.sleep(1)

    logger.error("Página de resultados: %s | %s | %s",
                 driver.current_url, driver.title, texto[:500])
    raise TimeoutError("Timeout aguardando resultados da pesquisa")


def _indice_pagina(driver):
    """Índice da página ativa, independente dos BIBs exibidos."""
    return _eval_js(driver, """
        var rows = document.querySelector('tr.rgRow, tr.rgAltRow');
        var grid = rows && rows.closest('.RadGrid');
        if (!grid) return null;
        var c = window.$find && $find(grid.id);
        if (c && c.get_masterTableView) {
            var view = c.get_masterTableView();
            if (view && view.get_currentPageIndex) {
                var n = view.get_currentPageIndex();
                if (Number.isInteger(n) && n >= 0) return n;
            }
        }
        var selected = grid.querySelector('.rgNumPart .rgCurrentPage');
        var text = selected && selected.textContent.trim();
        return text && /^[0-9]+$/.test(text) ? Number(text) - 1 : null;
    """)


def _extrair_tabela(driver) -> list[dict]:
    """Percorre páginas da tabela; falha se a paginação não avançar."""
    from selenium.webdriver.support.ui import WebDriverWait
    from selenium.common.exceptions import StaleElementReferenceException
    acervos = {}
    seen = set()
    while True:
        _classificar_pagina_resultados(driver)
        lote = _extrair_linhas(driver)
        signature = tuple(a["bib"] for a in lote)
        indice = _indice_pagina(driver)
        chave = ("pagina", indice) if indice is not None else ("bibs", signature)
        if not signature or chave in seen:
            raise TimeoutError("Paginação vazia ou repetida")
        seen.add(chave)
        for a in lote:
            acervos[a["bib"]] = a
        buttons = driver.find_elements(By.CSS_SELECTOR, ".rgPageNext")
        buttons = [b for b in buttons if b.is_displayed()]
        active = [b for b in buttons if b.is_enabled()
                  and "disabled" not in (b.get_attribute("class") or "").lower()
                  and b.get_attribute("aria-disabled") != "true"]
        if not active:
            # Não certificar uma tabela com controles numéricos não tratados.
            numeric = driver.find_elements(By.CSS_SELECTOR, ".rgNumPart a")
            if not buttons and len(numeric) > 1:
                raise RuntimeError("Paginação numérica não reconhecida")
            return list(acervos.values())
        logger.info("Paginação: índice=%s, lote=%d, BIBs únicos=%d",
                    indice, len(signature), len(acervos))
        active[0].click()
        _aguardar_ajax(driver)
        def pagina_avancou(d):
            _classificar_pagina_resultados(d)
            if _eval_js(d, "try { return Sys.WebForms.PageRequestManager.getInstance()"
                        ".get_isInAsyncPostBack(); } catch(e) { return false; }"):
                return False
            if any(e.is_displayed() for e in d.find_elements(By.CSS_SELECTOR, ".raDiv")):
                return False
            novo = _indice_pagina(d)
            if indice is not None and novo != indice + 1:
                return False
            atual = tuple(a["bib"] for a in _extrair_linhas(d))
            if not atual:
                return False
            return (novo == indice + 1) if indice is not None else atual != signature

        from selenium.common.exceptions import TimeoutException
        try:
            WebDriverWait(driver, 30, ignored_exceptions=(
                StaleElementReferenceException,
            )).until(pagina_avancou)
        except TimeoutException as exc:
            raise TimeoutError(
                f"Paginação não avançou após 30 s | página {len(seen)} | "
                f"{len(signature)} BIBs | índice anterior={indice} | "
                f"índice atual={_indice_pagina(driver)} | {driver.current_url}"
            ) from exc


def _extrair_linhas(driver) -> list[dict]:
    acervos = []
    rows = driver.find_elements(By.CSS_SELECTOR, "tr.rgRow, tr.rgAltRow")

    for row in rows:
        try:
            tds = row.find_elements(By.TAG_NAME, "td")
            if len(tds) < 3:
                continue

            nome = tds[0].text.strip()
            paginas = tds[1].text.strip()

            try:
                bib_img = row.find_element(By.ID, "BibMaisButton")
            except NoSuchElementException:
                continue

            onmouseover = bib_img.get_attribute("onmouseover") or ""
            match = re.search(r"showMenu\(event,\s*[\"']([^\"']+)[\"']", onmouseover)
            if not match:
                continue

            acervos.append({
                "bib": match.group(1),
                "nome": nome,
                "paginas": int(paginas) if paginas.isdigit() else 0,
            })
        except Exception as e:
            raise RuntimeError("Erro ao extrair linha da tabela") from e

    if len(acervos) != len(rows):
        raise RuntimeError(f"Tabela incompleta: {len(acervos)}/{len(rows)} linhas")
    return acervos


def listar_acervos():
    """Lista os acervos salvos no cache."""
    if not ACERVOS_CACHE.exists():
        print("Nenhum acervo em cache. Execute 'python main.py listar' primeiro.")
        return

    with open(ACERVOS_CACHE) as f:
        acervos = json.load(f)

    total_paginas = sum(a.get("paginas", 0) for a in acervos)
    print(f"\nAcervos do Brasil: {len(acervos)} jornais | {total_paginas:,} páginas total\n")
    for i, a in enumerate(acervos, 1):
        print(f"  {i:3d}. [{a['bib']:>10}] {a['nome']} ({a.get('paginas', '?')} pág.)")


def limpar_cache():
    """Remove o cache de acervos."""
    ACERVOS_PARTIAL.unlink(missing_ok=True)
    if ACERVOS_CACHE.exists():
        ACERVOS_CACHE.unlink()
        print("Cache de acervos removido.")
