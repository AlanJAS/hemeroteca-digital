"""Módulo compartilhado para detecção e resolução automática de CAPTCHAs da HDB.

O CAPTCHA da Biblioteca Nacional aparece em 2 lugares:
- Busca de acervos (Pesquisa.aspx)
- Visualização de páginas (DocReader.aspx) a cada ~50 páginas

Ambos usam o mesmo RadCaptcha do Telerik com os mesmos IDs.
"""

import io
import logging
import re
import time
import re

import tesserocr
from selenium.webdriver.common.by import By

from PIL import Image, ImageFilter

from src.config import TESSDATA_DIR

logger = logging.getLogger(__name__)


class OCRIndisponivel(RuntimeError):
    """Tesseract não inicializa (tessdata ausente ou incompatível): erro de instalação, não do CAPTCHA."""


def validar_codigo(codigo: str) -> bool:
    return re.fullmatch(r"[0-9]{3}", codigo.strip()) is not None


def _driver_is_headless(driver) -> bool:
    return bool(getattr(driver, "_codex_headless", False))


def captcha_visivel(driver) -> bool:
    """Retorna True se o iframe de CAPTCHA estiver visível na página."""
    try:
        iframes = driver.find_elements(By.NAME, "CaptchaWnd")
        if not iframes:
            return False
        parent = iframes[0].find_element(By.XPATH, "./..")
        return parent.is_displayed()
    except Exception:
        return False


def ocr_captcha(img_data: bytes) -> str:
    """Tenta reconhecer o texto da imagem do CAPTCHA via Tesseract.

    Usa múltiplas abordagens de pré-processamento (blur + threshold)
    e retorna o primeiro resultado com >= 3 caracteres.
    """
    try:

        img = Image.open(io.BytesIO(img_data))
        gray = img.convert("L")

        approaches = [
            lambda g: g.filter(ImageFilter.MedianFilter(5)).point(
                lambda p: 255 if p > 140 else 0
            ),
            lambda g: g.filter(ImageFilter.MedianFilter(3)).point(
                lambda p: 255 if p > 140 else 0
            ),
            lambda g: g.point(lambda p: 255 if p > 160 else 0),
        ]

        for preprocess in approaches:
            processed = preprocess(gray)
            big = processed.resize(
                (img.width * 3, img.height * 3), Image.LANCZOS
            )
            text = tesserocr.image_to_text(
                big, lang="eng", path=str(TESSDATA_DIR),
                psm=tesserocr.PSM.SINGLE_WORD,
            )
            cleaned = re.sub(r'[^A-Za-z0-9]', '', text.strip())
            if len(cleaned) >= 3:
                return cleaned

        return ""
    except RuntimeError as e:
        if "init" in str(e).lower():
            raise OCRIndisponivel(f"{e} (tessdata em {TESSDATA_DIR}; instale tesseract-ocr-eng)") from e
        logger.warning(f"OCR do CAPTCHA exception: {e}", exc_info=True)
        return ""
    except Exception as e:
        logger.warning(f"OCR do CAPTCHA exception: {e}", exc_info=True)
        return ""


def _renovar_captcha(driver) -> bool:
    """Clica em Refresh (RadCaptcha1_CaptchaLinkButton) para pedir uma nova imagem."""
    try:
        driver.switch_to.default_content()
        iframe = driver.find_element(By.NAME, "CaptchaWnd")
        driver.switch_to.frame(iframe)
        refresh = driver.find_element(By.ID, "RadCaptcha1_CaptchaLinkButton")
        driver.execute_script("arguments[0].click();", refresh)
        time.sleep(1.5)
        return True
    except Exception as e:
        logger.warning("Não foi possível renovar o CAPTCHA: %s", e)
        return False
    finally:
        try:
            driver.switch_to.default_content()
        except Exception:
            pass


def resolver_captcha(driver, max_tentativas=5, timeout_manual=300,
                     on_success=None, max_rodadas=None) -> bool:
    """Detecta e tenta resolver o CAPTCHA via OCR automaticamente.

    O modo automático funciona em rondas: após `max_tentativas` tentativas
    sem sucesso, clica em Refresh e começa uma nova ronda de `max_tentativas`.

    Args:
        driver: Selenium WebDriver
        max_tentativas: tentativas de OCR por ronda; ao esgotá-las, clica em Refresh
        timeout_manual: segundos para esperar resolução manual (só se max_rodadas
            for definido e as rondas automáticas se esgotarem)
        on_success: callback opcional executado após resolver (ex: refresh headers)
        max_rodadas: None (padrão) = repete rondas automáticas indefinidamente até
            resolver. Se for um inteiro, faz no máximo essas rondas e depois cai
            no fallback manual (ou retorna False em headless).

    Returns:
        True se resolvido (auto ou manual), False se timeout
    """
    if not captcha_visivel(driver):
        return True

    headless = _driver_is_headless(driver)
    tentativa = 0
    rodada = 1

    while True:
        if not captcha_visivel(driver):
            logger.info("CAPTCHA resolvido!")
            if on_success:
                on_success()
            return True

        # Ronda esgotada: Refresh e nova ronda (sem limite se max_rodadas é None)
        if tentativa >= max_tentativas:
            if max_rodadas is not None and rodada >= max_rodadas:
                break

            logger.info(
                "%s tentativas sem sucesso (ronda %s); clicando em Refresh e tentando de novo...",
                max_tentativas, rodada,
            )
            _renovar_captcha(driver)
            rodada += 1
            tentativa = 0
            continue

        tentativa += 1
        logger.info(
            "CAPTCHA detectado, ronda %s, tentativa %s/%s...",
            rodada, tentativa, max_tentativas,
        )

        try:
            iframe = driver.find_element(By.NAME, "CaptchaWnd")
            driver.switch_to.frame(iframe)
            time.sleep(0.5)

            captcha_img = driver.find_element(By.ID, "RadCaptcha1_CaptchaImageUP")

            # Pegar imagem via screenshot do elemento (bypassa Cloudflare 403)
            try:
                img_data = captcha_img.screenshot_as_png
            except Exception as e:
                logger.warning(f"Screenshot captcha falhou: {e}")
                driver.switch_to.default_content()
                continue

            try:
                texto_captcha = ocr_captcha(img_data)
            except OCRIndisponivel as e:
                # tentar de novo não adianta: falha uma vez, com a causa, em vez de girar até o timeout
                driver.switch_to.default_content()
                logger.error("OCR do CAPTCHA indisponível: %s", e)
                return False

            if not texto_captcha:
                logger.warning("OCR falhou no CAPTCHA, refreshing...")
                try:
                    refresh = driver.find_element(By.ID, "RadCaptcha1_CaptchaLinkButton")
                    driver.execute_script("arguments[0].click();", refresh)
                    time.sleep(1.5)
                except Exception:
                    pass
                driver.switch_to.default_content()
                continue

            logger.info(f"OCR leu CAPTCHA: '{texto_captcha}'")

            if validar_codigo(texto_captcha):
                driver.execute_script(
                    "var el = document.getElementById('RadCaptcha1_CaptchaTextBox');"
                    "if (el) { el.value = arguments[0]; el.dispatchEvent(new Event('change')); }",
                    texto_captcha
                )
                time.sleep(0.3)
                driver.execute_script(
                    "document.getElementById('EnviarBtn_input').click();"
                )
                driver.switch_to.default_content()
                time.sleep(2)

                if not captcha_visivel(driver):
                    logger.info("CAPTCHA resolvido automaticamente!")
                    if on_success:
                        on_success()
                    return True

                logger.warning("CAPTCHA incorreto, tentando novamente...")
            else:
                logger.warning("CAPTCHA incorreto no valido, tentando novamente...")

        except Exception as e:
            logger.warning(f"Erro ao resolver CAPTCHA: {e}")
            try:
                driver.switch_to.default_content()
            except Exception:
                pass

    if headless:
        logger.error("CAPTCHA não resolvido após %s rondas em modo headless", max_rodadas)
        return False

    logger.warning(
        "Auto-solve falhou após %s rondas de %s tentativas. Se necessário, clique em Refresh "
        "(RadCaptcha1_CaptchaLinkButton) no navegador para renovar o código "
        "e resolva o CAPTCHA manualmente. A captura continuará após a validação.",
        max_rodadas, max_tentativas,
    )

    # Conta somente cliques reais do usuário durante a etapa manual.
    # O contador fica na janela principal para sobreviver ao postback do iframe.
    driver.switch_to.default_content()
    driver.execute_script("window.__hdbManualCaptcha = {count: 0, last: 0};")

    deadline = time.monotonic() + timeout_manual
    while time.monotonic() < deadline:
        if not captcha_visivel(driver):
            logger.info("CAPTCHA resolvido manualmente!")
            if on_success:
                on_success()
            return True

        try:
            iframe = driver.find_element(By.NAME, "CaptchaWnd")
            driver.switch_to.frame(iframe)
            state = driver.execute_script("""
                const state = window.parent.__hdbManualCaptcha;
                if (!document.__hdbManualCaptchaListener) {
                    document.addEventListener('click', function (event) {
                        if (!event.isTrusted) return;
                        const target = event.target.closest(
                            '#EnviarBtn_input, #RadCaptcha1_CaptchaLinkButton'
                        );
                        if (!target) return;
                        const s = window.parent.__hdbManualCaptcha;
                        if (target.id === 'RadCaptcha1_CaptchaLinkButton') {
                            s.count = 0;
                        } else {
                            s.count++;
                            s.last = Date.now();
                        }
                    }, true);
                    document.__hdbManualCaptchaListener = true;
                }
                return {count: state.count, elapsed: Date.now() - state.last,
                        ready: document.readyState === 'complete'};
            """)

            # Aguarda a resposta do último envio antes de renovar o desafio.
            if state["count"] >= 5 and state["elapsed"] >= 2500 and state["ready"]:
                refresh = driver.find_element(By.ID, "RadCaptcha1_CaptchaLinkButton")
                if refresh.is_displayed() and refresh.is_enabled():
                    refresh.click()
                    logger.info("Cinco envios manuais sem validação; CAPTCHA renovado. Digite o novo código.")
                    driver.switch_to.default_content()
                    driver.execute_script("window.__hdbManualCaptcha = {count: 0, last: 0};")
        except Exception as exc:
            logger.debug("Aguardando atualização do CAPTCHA manual: %s", exc)
        finally:
            driver.switch_to.default_content()

        time.sleep(0.25)

    logger.error("Timeout esperando CAPTCHA")
    return False
