"""Insert the PDF engine i18n keys into every locale bundle.

The bundles are hand-formatted (some keys share a line), so they are edited
as text rather than re-serialized — a round trip would reformat the whole
file.
"""

import io
import json
import re
from pathlib import Path

I18N_DIR = Path("src/i18n")

CATEGORY_LABEL = {
    "en": "PDF Parsing Engine",
    "zh": "PDF 解析引擎",
    "ru": "Движок разбора PDF",
    "it": "Motore di parsing PDF",
}

SECTION = {
    "en": {
        "title": "PDF Parsing Engine",
        "description": "Choose the engine used to parse PDFs. The built-in pdfium engine is the default and needs no configuration; the other engines recover tables, formulas and complex layouts better.",
        "engineLabel": "Parsing engine",
        "enginePdfium": "pdfium (built-in)",
        "enginePdfiumHint": "Fast, zero configuration, always available.",
        "engineMineru": "MinerU",
        "engineMineruHint": "MinerU cloud or a self-hosted mineru-api — best for tables, formulas and scanned pages.",
        "engineDocling": "Docling (IBM)",
        "engineDoclingHint": "Layout and table structure models. Runs in-process or against a docling-serve endpoint.",
        "engineMarker": "Marker",
        "engineMarkerHint": "Surya neural pipeline. Accurate but slow on CPU — point it at a marker-api endpoint to offload the work.",
        "enginePaddleocr": "PaddleOCR (PP-StructureV3)",
        "enginePaddleocrHint": "Layout, table, formula and OCR models. Strong on scanned Chinese documents.",
        "enginePymupdf": "PyMuPDF",
        "enginePymupdfHint": "Fast native text extraction — good for text-heavy documents.",
        "enginePdfmux": "pdfmux",
        "enginePdfmuxHint": "Self-healing multi-channel extraction with a per-page confidence score.",
        "pdfiumNote": "The built-in pdfium engine ships with the app — no dependencies to install and no models to download.",
        "pymupdfNote": "PyMuPDF is installed together with the app — no models to download, fast and small, best for text-heavy PDFs.",
        "notInstalled": "Not installed",
        "notInstalledHint": "The dependency is missing — run `uv sync` to install it.",
        "modelStatus": "Model status",
        "modelReady": "Models ready",
        "modelMissing": "Models not downloaded",
        "modelDownload": "Download models",
        "modelDownloading": "Downloading",
        "modelCancel": "Cancel download",
        "downloadSource": "Model download source",
        "downloadSourceOfficial": "Official source (HuggingFace)",
        "downloadSourceCnMirror": "China mirror (hf-mirror.com / Baidu BOS) — recommended",
        "downloadSourceHint": "This option applies to every engine that needs models. The weights land in the engine's official cache directory, so an offline deployment is a matter of copying that directory.",
        "endpoint": "Remote service endpoint (optional)",
        "endpointHint": "Leave empty to run in-process. With an endpoint the parsing is offloaded to a remote service (docling-serve / marker-api), which lets a GPU machine do the inference.",
        "language": "OCR language",
        "languageHint": "Accepted values: ch (Chinese), en (English), japan, korean.",
        "quality": "Extraction quality",
        "qualityFast": "Fast — one extraction pass, no auditing",
        "qualityStandard": "Standard — extract, audit, re-extract weak pages",
        "qualityHigh": "High — most accurate, slowest",
        "qualityHint": "Standard first extracts every page quickly, audits the quality and re-extracts weak pages with OCR; high is the most accurate and the slowest.",
        "pdfmuxExtras": "The base pdfmux install needs no models; install pdfmux[tables] to recognise tables, which pulls in the Docling models.",
        "engineSwitched": "Engine switched — it applies to PDFs imported from now on. Already-ingested PDFs are re-parsed with the new engine only after you re-scan the original sources.",
    },
    "zh": {
        "title": "PDF 解析引擎",
        "description": "选择用于解析 PDF 的引擎。默认使用内置 pdfium，无需任何配置；其他引擎可获得更好的表格、公式与复杂版面还原。",
        "engineLabel": "解析引擎",
        "enginePdfium": "pdfium（内置）",
        "enginePdfiumHint": "快速、零配置，始终可用。",
        "engineMineru": "MinerU",
        "engineMineruHint": "MinerU 云端或自托管 mineru-api——表格、公式与扫描件效果最好。",
        "engineDocling": "Docling（IBM）",
        "engineDoclingHint": "版面与表格结构模型。可在进程内运行，也可指向 docling-serve 端点。",
        "engineMarker": "Marker",
        "engineMarkerHint": "Surya 神经管线。精度高但 CPU 较慢——可指向 marker-api 端点分摊算力。",
        "enginePaddleocr": "PaddleOCR（PP-StructureV3）",
        "enginePaddleocrHint": "版面、表格、公式与 OCR 模型，对中文扫描件表现突出。",
        "enginePymupdf": "PyMuPDF",
        "enginePymupdfHint": "原生文本提取，速度快，适合以文字为主的文档。",
        "enginePdfmux": "pdfmux",
        "enginePdfmuxHint": "自愈式多通道提取，并给出逐页置信度。",
        "pdfiumNote": "内置 pdfium 引擎随应用一起分发，无需安装依赖，也无需下载模型。",
        "pymupdfNote": "PyMuPDF 随应用一并安装，无需下载模型，速度快、体积小，适合以文字为主的 PDF。",
        "notInstalled": "未安装",
        "notInstalledHint": "依赖未安装，请运行 uv sync 安装。",
        "modelStatus": "模型状态",
        "modelReady": "模型已就绪",
        "modelMissing": "未下载模型",
        "modelDownload": "下载模型",
        "modelDownloading": "下载中",
        "modelCancel": "取消下载",
        "downloadSource": "模型下载源",
        "downloadSourceOfficial": "官方源（HuggingFace）",
        "downloadSourceCnMirror": "国内镜像（hf-mirror.com / 百度 BOS）——推荐",
        "downloadSourceHint": "该选项对所有需要模型的引擎生效。模型会下载到引擎官方的缓存目录，离线部署时拷贝整个目录即可。",
        "endpoint": "远程服务地址（可选）",
        "endpointHint": "留空则在本进程内运行。填写地址后改由远程服务解析（例如 docling-serve / marker-api），可把模型推理交给带 GPU 的机器。",
        "language": "OCR 语言",
        "languageHint": "可选值：ch（中文）、en（英文）、japan、korean 等。",
        "quality": "提取质量",
        "qualityFast": "快速——只提取一轮，不做质量审计",
        "qualityStandard": "标准——先提取，再逐页审计并重提取薄弱页",
        "qualityHigh": "最高——精度最高，耗时最长",
        "qualityHint": "standard 会先快速提取再逐页审计质量，必要时用 OCR 重提取；high 最准但最慢。",
        "pdfmuxExtras": "pdfmux 基础版无需模型；安装 pdfmux[tables] 后可识别表格，并需要下载 Docling 模型。",
        "engineSwitched": "引擎已切换——对之后导入的 PDF 生效；已摄取的 PDF 需重新扫描原始资料后才会用新引擎重新解析。",
    },
    "ru": {
        "title": "Движок разбора PDF",
        "description": "Выберите движок для разбора PDF. Встроенный pdfium используется по умолчанию и не требует настройки; остальные движки лучше восстанавливают таблицы, формулы и сложную вёрстку.",
        "engineLabel": "Движок разбора",
        "enginePdfium": "pdfium (встроенный)",
        "enginePdfiumHint": "Быстро, без настройки, всегда доступен.",
        "engineMineru": "MinerU",
        "engineMineruHint": "Облако MinerU или собственный mineru-api — лучший результат для таблиц, формул и сканов.",
        "engineDocling": "Docling (IBM)",
        "engineDoclingHint": "Модели вёрстки и структуры таблиц. Работает в процессе или через endpoint docling-serve.",
        "engineMarker": "Marker",
        "engineMarkerHint": "Нейронный конвейер Surya. Точен, но медленен на CPU — можно указать endpoint marker-api.",
        "enginePaddleocr": "PaddleOCR (PP-StructureV3)",
        "enginePaddleocrHint": "Модели вёрстки, таблиц, формул и OCR. Хорошо работает с китайскими сканами.",
        "enginePymupdf": "PyMuPDF",
        "enginePymupdfHint": "Быстрое извлечение текста — подходит для документов, где преобладает текст.",
        "enginePdfmux": "pdfmux",
        "enginePdfmuxHint": "Самовосстанавливающееся многоканальное извлечение с оценкой уверенности по страницам.",
        "pdfiumNote": "Встроенный движок pdfium поставляется вместе с приложением — зависимости и модели не нужны.",
        "pymupdfNote": "PyMuPDF устанавливается вместе с приложением — модели не нужны, быстрый и лёгкий.",
        "notInstalled": "Не установлен",
        "notInstalledHint": "Зависимость отсутствует — выполните `uv sync`.",
        "modelStatus": "Состояние моделей",
        "modelReady": "Модели готовы",
        "modelMissing": "Модели не скачаны",
        "modelDownload": "Скачать модели",
        "modelDownloading": "Загрузка",
        "modelCancel": "Отменить загрузку",
        "downloadSource": "Источник загрузки моделей",
        "downloadSourceOfficial": "Официальный источник (HuggingFace)",
        "downloadSourceCnMirror": "Китайское зеркало (hf-mirror.com / Baidu BOS) — рекомендуется",
        "downloadSourceHint": "Параметр действует на все движки, которым нужны модели. Веса попадают в официальный кэш движка, поэтому офлайн-развёртывание — это просто копирование каталога.",
        "endpoint": "Адрес удалённого сервиса (необязательно)",
        "endpointHint": "Оставьте пустым, чтобы работать в процессе. С адресом разбор передаётся удалённому сервису (docling-serve / marker-api) — вычисления можно вынести на GPU-машину.",
        "language": "Язык OCR",
        "languageHint": "Допустимые значения: ch (китайский), en (английский), japan, korean.",
        "quality": "Качество извлечения",
        "qualityFast": "Быстро — один проход без аудита",
        "qualityStandard": "Стандарт — извлечь, проверить, переизвлечь слабые страницы",
        "qualityHigh": "Максимум — точнее всего, дольше всего",
        "qualityHint": "Стандарт сначала быстро извлекает страницы, затем проверяет качество и переизвлекает слабые страницы через OCR; максимум — самый точный и самый долгий.",
        "pdfmuxExtras": "Базовый pdfmux не требует моделей; установка pdfmux[tables] добавляет распознавание таблиц и требует моделей Docling.",
        "engineSwitched": "Движок переключён — он применяется к PDF, импортируемым дальше. Уже обработанные PDF будут разобраны заново только после повторного сканирования исходников.",
    },
    "it": {
        "title": "Motore di parsing PDF",
        "description": "Scegli il motore usato per analizzare i PDF. Il motore integrato pdfium è il predefinito e non richiede configurazione; gli altri motori ricostruiscono meglio tabelle, formule e layout complessi.",
        "engineLabel": "Motore di parsing",
        "enginePdfium": "pdfium (integrato)",
        "enginePdfiumHint": "Veloce, senza configurazione, sempre disponibile.",
        "engineMineru": "MinerU",
        "engineMineruHint": "MinerU cloud o mineru-api self-hosted — migliore per tabelle, formule e documenti scansionati.",
        "engineDocling": "Docling (IBM)",
        "engineDoclingHint": "Modelli di layout e struttura delle tabelle. Funziona nel processo o verso un endpoint docling-serve.",
        "engineMarker": "Marker",
        "engineMarkerHint": "Pipeline neurale Surya. Accurato ma lento su CPU — si può puntare a un endpoint marker-api.",
        "enginePaddleocr": "PaddleOCR (PP-StructureV3)",
        "enginePaddleocrHint": "Modelli di layout, tabelle, formule e OCR. Molto efficace sui documenti scansionati in cinese.",
        "enginePymupdf": "PyMuPDF",
        "enginePymupdfHint": "Estrazione del testo nativa e veloce — adatta ai documenti prevalentemente testuali.",
        "enginePdfmux": "pdfmux",
        "enginePdfmuxHint": "Estrazione multi-canale auto-riparante con punteggio di confidenza per pagina.",
        "pdfiumNote": "Il motore pdfium integrato viene fornito con l'app — nessuna dipendenza da installare, nessun modello da scaricare.",
        "pymupdfNote": "PyMuPDF viene installato insieme all'app — nessun modello da scaricare, veloce e leggero.",
        "notInstalled": "Non installato",
        "notInstalledHint": "Dipendenza mancante — esegui `uv sync` per installarla.",
        "modelStatus": "Stato dei modelli",
        "modelReady": "Modelli pronti",
        "modelMissing": "Modelli non scaricati",
        "modelDownload": "Scarica i modelli",
        "modelDownloading": "Download in corso",
        "modelCancel": "Annulla download",
        "downloadSource": "Origine dei modelli",
        "downloadSourceOfficial": "Origine ufficiale (HuggingFace)",
        "downloadSourceCnMirror": "Mirror cinese (hf-mirror.com / Baidu BOS) — consigliato",
        "downloadSourceHint": "L'opzione vale per tutti i motori che richiedono modelli. I pesi finiscono nella cache ufficiale del motore, quindi un'installazione offline è una copia della cartella.",
        "endpoint": "Endpoint del servizio remoto (facoltativo)",
        "endpointHint": "Lascia vuoto per eseguire nel processo. Con un endpoint il parsing viene delegato a un servizio remoto (docling-serve / marker-api), utile per affidare l'inferenza a una macchina con GPU.",
        "language": "Lingua OCR",
        "languageHint": "Valori ammessi: ch (cinese), en (inglese), japan, korean.",
        "quality": "Qualità di estrazione",
        "qualityFast": "Veloce — un passaggio, senza audit",
        "qualityStandard": "Standard — estrae, verifica, riestrae le pagine deboli",
        "qualityHigh": "Massima — più accurato, più lento",
        "qualityHint": "Standard estrae rapidamente ogni pagina, verifica la qualità e riestrae con OCR le pagine deboli; la qualità massima è la più accurata e la più lenta.",
        "pdfmuxExtras": "L'installazione base di pdfmux non richiede modelli; pdfmux[tables] aggiunge il riconoscimento delle tabelle e richiede i modelli Docling.",
        "engineSwitched": "Motore cambiato — vale per i PDF importati da ora in poi. I PDF già elaborati vengono rianalizzati solo dopo una nuova scansione delle sorgenti originali.",
    },
}


def find_object_span(text: str, start: int) -> int:
    """Index just past the closing brace of the object that starts at ``start``."""
    depth = 0
    in_string = False
    escaped = False
    for index in range(start, len(text)):
        char = text[index]
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return index + 1
    raise ValueError("unbalanced object")


def find_key_object(text: str, parent_key: str, child_key: str) -> tuple[int, int]:
    """Locate ``child_key``'s object inside ``parent_key``'s object.

    Returns the ``(start, end)`` span of the child's braces.
    """
    parent = re.search(rf'"{parent_key}"\s*:\s*\{{', text)
    if not parent:
        raise ValueError(f"{parent_key} not found")
    parent_start = text.index("{", parent.start())
    parent_end = find_object_span(text, parent_start)
    region = text[parent_start:parent_end]
    child = re.search(rf'"{child_key}"\s*:\s*\{{', region)
    if not child:
        raise ValueError(f"{child_key} not found in {parent_key}")
    start = parent_start + region.index("{", child.start())
    return start, find_object_span(text, start)


def insert_category(text: str, label: str) -> str:
    """Add ``pdfEngine`` right after the ``mineru`` category entry."""
    parent = re.search(r'"categories"\s*:\s*\{', text)
    if not parent:
        raise ValueError("categories not found")
    parent_start = text.index("{", parent.start())
    parent_end = find_object_span(text, parent_start)
    region = text[parent_start:parent_end]
    match = re.search(r'\n(\s*)"mineru": "[^"]*",', region)
    if not match:
        raise ValueError("mineru category not found")
    indent = match.group(1)
    at = parent_start + match.end()
    return text[:at] + f'\n{indent}"pdfEngine": "{label}",' + text[at:]


def insert_section(text: str, section: dict) -> str:
    """Add the ``pdfEngine`` section right after the ``mineru`` section."""
    start, end = find_key_object(text, "sections", "mineru")
    # The MinerU section is the last key of ``settings.sections`` — it has no
    # trailing comma, so one is added before the new block.
    tail = text[end:]
    has_comma = tail.lstrip().startswith(",")
    block = []
    indent = "      "
    inner = indent + "  "
    block.append(f'{indent}"pdfEngine": {{')
    entries = list(section.items())
    for position, (key, value) in enumerate(entries):
        comma = "," if position < len(entries) - 1 else ""
        block.append(
            f"{inner}{json.dumps(key, ensure_ascii=False)}: {json.dumps(value, ensure_ascii=False)}{comma}"
        )
    block.append(f"{indent}}}")
    inserted = ("" if has_comma else ",") + "\n" + "\n".join(block)
    return text[:end] + inserted + text[end:]


for locale in ("en", "zh", "ru", "it"):
    path = I18N_DIR / f"{locale}.json"
    raw = path.read_text(encoding="utf-8")
    if '"pdfEngine"' in raw:
        print(f"{locale}: already present — skipped")
        continue
    updated = insert_category(raw, CATEGORY_LABEL[locale])
    updated = insert_section(updated, SECTION[locale])
    path.write_text(updated, encoding="utf-8")
    parsed = json.loads(updated)
    assert parsed["settings"]["categories"]["pdfEngine"] == CATEGORY_LABEL[locale]
    assert parsed["settings"]["sections"]["pdfEngine"]["title"] == SECTION[locale]["title"]
    print(f"{locale}: {len(SECTION[locale])} section keys added")
