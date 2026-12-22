"""Configurações globais do projeto."""

import os
from pathlib import Path
from dotenv import load_dotenv

# Diretórios
BASE_DIR = Path(__file__).parent.parent
ROOT_DIR = Path('/')
load_dotenv(BASE_DIR / ".env")
DATA_DIR = BASE_DIR / "data"
IMAGES_DIR = DATA_DIR / "images"
TEXT_DIR = DATA_DIR / "text"
CHUNKS_DIR = DATA_DIR / "chunks"
CACHE_DIR = DATA_DIR / "cache"
STRUCTURED_DIR = DATA_DIR / "structured"
LOGS_DIR = BASE_DIR / "logs"
CHROMA_DIR = DATA_DIR / "chromadb"

# Criar diretórios se não existirem
for d in [IMAGES_DIR, TEXT_DIR, CHUNKS_DIR, CACHE_DIR, STRUCTURED_DIR, LOGS_DIR, CHROMA_DIR]:
    d.mkdir(parents=True, exist_ok=True)

# URLs da Hemeroteca Digital (redirecionou de memoria.bn.br para memoria.bn.gov.br)
HDB_BASE_URL = "https://memoria.bn.gov.br"
HDB_SEARCH_URL = f"{HDB_BASE_URL}/hdb/"
HDB_DOCREADER_URL = f"{HDB_BASE_URL}/docreader/docreader.aspx"

# Estado alvo (sigla como aparece no dropdown do site)
UF_ALVO = "PE"  # compatibilidade com módulos legados
ACERVOS_CACHE = CACHE_DIR / "acervos_brasil.json"
ACERVOS_PARTIAL = CACHE_DIR / "acervos_brasil_partial.json"

# Períodos disponíveis na HDB (décadas)
PERIODOS_HDB = [
    "1740 - 1749", "1760 - 1769",
    "1800 - 1809", "1810 - 1819", "1820 - 1829", "1830 - 1839",
    "1840 - 1849", "1850 - 1859", "1860 - 1869", "1870 - 1879",
    "1880 - 1889", "1890 - 1899",
    "1900 - 1909", "1910 - 1919", "1920 - 1929", "1930 - 1939",
    "1940 - 1949", "1950 - 1959", "1960 - 1969", "1970 - 1979",
    "1980 - 1989", "1990 - 1999",
    "2000 - 2009", "2010 - 2019", "2020 - 2026",
]

# Selenium
CHROME_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/120.0.0.0 Safari/537.36"
)
PAGE_LOAD_TIMEOUT = 60
IMPLICIT_WAIT = 10
CLICK_PAUSE = 0.5  # segundos entre cliques
# Pausa aleatoria entre páginas (segundos) para no saturar el servidor (error 421).
HUMAN_DELAY_MIN = float(os.environ.get("HDB_PAUSA_MIN", "2.0"))  # delay mínimo
HUMAN_DELAY_MAX = float(os.environ.get("HDB_PAUSA_MAX", "4.0"))  # delay máximo
# Espera base antes de reintentar una página que falló (se duplica en cada intento).
PAUSA_REINTENTO = float(os.environ.get("HDB_PAUSA_REINTENTO", "10"))

# Ritmo de captura
RITMO_PAUSA = (20, 45)          # segundos entre páginas (mín, máx)
RITMO_DESCANSO_CADA = 50        # páginas entre descansos largos
RITMO_DESCANSO = (600, 1200)    # duración del descanso largo (segundos)
RITMO_MAX_HORA = 60             # máximo de páginas por hora (0 = sin tope)
RITMO_MAX_DIA = 0               # máximo de páginas por día (0 = sin tope)
RITMO_ESPERA_421 =  7200        # tiempo espera ante error 421
RITMO_MAX_ESPERAS_421 = 0       # cuantas veces reintenta, si 0, indefinido

# Reinicio opcional del router local ante HTTP 421 (deshabilitado sin credenciales).
ZTE_USER = os.environ.get("ZTE_USER", "")
ZTE_PASS = os.environ.get("ZTE_PASS", "")
ZTE_IP = os.environ.get("ZTE_IP", "192.168.1.1")
ZTE_ESPERA_RECONEXION = 120  # mínimo en segundos; no sustituye RITMO_ESPERA_421

# OCR
TESSDATA_LANGS = ("por", "eng")  # por = páginas, eng = CAPTCHA


def _tem_tessdata(pasta: Path) -> bool:
    arquivos = [pasta / f"{lang}.traineddata" for lang in TESSDATA_LANGS]
    return all(a.is_file() and a.stat().st_size > 0 for a in arquivos)


def _resolver_tessdata() -> Path:
    """Pasta com os modelos do Tesseract: data/tessdata se completa, senão a do sistema.

    Em servidor novo (VPS, Docker) data/tessdata não vem no deploy; sem esse
    fallback o OCR do CAPTCHA falha em loop com "Failed to init API".
    """
    candidatos = [DATA_DIR / "tessdata"]
    if os.environ.get("TESSDATA_PREFIX"):
        candidatos.append(Path(os.environ["TESSDATA_PREFIX"]))
    candidatos += sorted(Path("/usr/share/tesseract-ocr").glob("*/tessdata"), reverse=True)
    candidatos += [Path("/usr/share/tessdata"), Path("/opt/homebrew/share/tessdata"), Path("/usr/local/share/tessdata")]
    for pasta in candidatos:
        if _tem_tessdata(pasta):
            return pasta
    return DATA_DIR / "tessdata"


TESSDATA_DIR = _resolver_tessdata()
os.environ["TESSDATA_PREFIX"] = str(TESSDATA_DIR)
TESSERACT_LANG = "por"  # português
TESSERACT_PSM = 3  # automatic page segmentation

# RAG
CHUNK_SIZE = 1000  # caracteres por chunk
CHUNK_OVERLAP = 200  # sobreposição entre chunks
EMBEDDING_MODEL = "text-embedding-3-small"
EMBEDDING_PROVIDER = "openai"
CHROMA_COLLECTION = "hemeroteca_pe_v2"
STRUCTURED_DB = STRUCTURED_DIR / "hemeroteca.db"
