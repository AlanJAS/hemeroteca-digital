"""Reinicio del ZTE ZXHN F680 mediante su interfaz web autenticada."""

import base64
import hashlib
import re
import xml.etree.ElementTree as ET

import requests
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import padding


def reiniciar_router(USER: str, PASS: str, IP: str = "192.168.1.1") -> bool:
    """Envía la orden de reinicio y devuelve True si el router la acepta.

    Lanza una excepción si falla la autenticación, el protocolo o la conexión.
    No espera a que el router termine de reiniciarse y no reintenta el POST.
    """
    url = f"http://{IP}"
    login_url = url + "/?_type=loginData&_tag=login_entry"

    with requests.Session() as s:
        s.headers.update({
            "User-Agent": "Mozilla/5.0",
            "X-Requested-With": "XMLHttpRequest",
            "Referer": url + "/",
            "Origin": url,
        })

        def get(parametros=""):
            r = s.get(url + "/" + parametros, timeout=15)
            r.raise_for_status()
            return r

        # Cookies, token y desafío de autenticación.
        get()
        token = get("?_type=loginData&_tag=login_entry").json()["sess_token"]
        xml = get("?_type=loginData&_tag=login_token").text
        desafio = "".join(ET.fromstring(xml).itertext())
        password_hash = hashlib.sha256((PASS + desafio).encode()).hexdigest()

        r = s.post(login_url, data={
            "action": "login",
            "Username": USER,
            "Password": password_hash,
            "_sessionTOKEN": token,
        }, timeout=15)
        r.raise_for_status()
        resultado = r.json()

        if not resultado.get("login_need_refresh"):
            raise RuntimeError("Error de autenticación: " +
                               str(resultado.get("loginErrMsg", "Desconocido")))

        inicio = get().text
        pagina = get("?_type=menuView&_tag=rebootAndReset&Menu3Location=0").text

        if "Btn_restart" not in pagina:
            raise RuntimeError("No se encontró el botón de reinicio.")

        m = re.search(r"""_sessionTmpToken\s*=\s*["']([^"']+)["']""", pagina)
        if not m:
            raise RuntimeError("No se encontró el token de reinicio.")

        token = re.sub(r"\\x([0-9a-fA-F]{2})",
                       lambda x: chr(int(x.group(1), 16)), m.group(1))

        body = "IF_ACTION=Restart&Btn_restart=&_sessionTOKEN=" + token
        headers = {"Content-Type": "application/x-www-form-urlencoded; charset=UTF-8"}

        # Cabecera Check, cuando el firmware exige control de integridad.
        codigo = inicio + "\n" + pagina
        integridad = re.search(r"""["']?IntegCheck["']?\s*:\s*(true|false)""",
                              codigo, re.I)

        if not integridad:
            raise RuntimeError("No se pudo identificar IntegCheck.")

        if integridad.group(1).lower() == "true":
            clave = re.search(
                r"-----BEGIN PUBLIC KEY-----(.*?)-----END PUBLIC KEY-----",
                codigo, re.S)
            if not clave:
                raise RuntimeError("No se encontró la clave pública RSA.")

            pem = clave.group(0).replace("\\n", "\n")
            rsa = serialization.load_pem_public_key(pem.encode())
            digest = hashlib.sha256(body.encode()).hexdigest()
            firma = rsa.encrypt(digest.encode(), padding.PKCS1v15())
            headers["Check"] = base64.b64encode(firma).decode()

        # Enviar exactamente una orden de reinicio.
        r = s.post(url + "/?_type=menuData&_tag=devmgr_restartmgr_lua.lua",
                   data=body, headers=headers, timeout=20)
        r.raise_for_status()

        respuesta = ET.fromstring(r.text)
        if (respuesta.findtext("IF_ERRORID") != "0" or
                any(respuesta.findtext(campo) != "SUCC" for campo in
                    ("IF_ERRORPARAM", "IF_ERRORTYPE", "IF_ERRORSTR"))):
            raise RuntimeError("El router no confirmó el reinicio: " +
                               str(respuesta.findtext("IF_ERRORSTR", "Desconocido")))

        return True
