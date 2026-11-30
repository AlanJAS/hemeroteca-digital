"""Identificação e validação das imagens originais do DocReader."""
import re
from urllib.parse import urlsplit


def original_dimensions(url, page):
    name = urlsplit(url).path.rsplit("/", 1)[-1]
    match = re.fullmatch(r"I(\d+)-.*-(\d+)-(\d+)-(\d+)-(\d+)\.jpg", name, re.I)
    if not match:
        return None
    number, h, w, oh, ow = map(int, match.groups())
    if number == page and (w, h) == (ow, oh) and w > 0 and h > 0:
        return w, h
    return None


def select_original(driver, page, pause=0.5):
    from selenium.webdriver.common.by import By
    from selenium.webdriver.support.ui import WebDriverWait
    from src.scraping.captcha import captcha_visivel
    import time

    def manual():
        if captcha_visivel(driver):
            if getattr(driver, "_codex_headless", False):
                raise RuntimeError("CAPTCHA pendente: use --no-headless")
            while captcha_visivel(driver):
                time.sleep(1)

    manual()
    driver.find_element(By.ID, "Zoom100Btn").click()
    time.sleep(pause)

    def ready(d):
        manual()
        image = d.execute_script("""
            const i = document.getElementById('DocumentoImg');
            return i && i.complete && i.naturalWidth ?
                [i.src, i.naturalWidth, i.naturalHeight] : null;
        """)
        if image and original_dimensions(image[0], page) == tuple(image[1:]):
            return image[0], tuple(image[1:])
        return False

    return WebDriverWait(driver, 60).until(ready)
