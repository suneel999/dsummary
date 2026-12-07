import base64
import json
import os
import random
import re
import secrets
import time
from copy import deepcopy
from datetime import datetime
from io import BytesIO
from pathlib import Path

import pdfplumber
import requests
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docxtpl import DocxTemplate

from layout_fit import StyleResolver, fit_report_boxes
from layout_fit import font_available as layout_fit_font_available
from pdf_convert import ConversionUnavailable, available_engine, docx_to_pdf
from dotenv import load_dotenv
from flask import Flask, flash, jsonify, redirect, render_template, request, send_file, url_for
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.utils import secure_filename

load_dotenv()

APP_ROOT = Path(__file__).resolve().parent
WORD_TEMPLATE_DIR = APP_ROOT / "word_template"
DEFAULT_TEMPLATE_PATH = APP_ROOT / "template.docx"
ALLOWED_EXTENSIONS = {"pdf"}
OPENAI_CHAT_COMPLETIONS_URL = "https://api.openai.com/v1/chat/completions"
DEFAULT_OPENAI_MODEL = "gpt-4.1"
GEMINI_GENERATE_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
DEFAULT_GEMINI_MODEL = "gemini-3.8-flash"
MAX_UPLOAD_MB = int(os.getenv("MAX_UPLOAD_MB", "16"))

EMPTY_PATIENT_DATA = {
    "name": "",
    "age/gender": "",
    "ad1": "",
    "ad2": "",
    "mob": "",
    "admision_number": "",
    "umr": "",
    "ward": "",
    "admission_date": "",
    "discharge_date": "",
    "Diagnosis": [],
    "Riskfactors": [],
    "PastHistory": [],
    "ChiefComplaints": "",
    "Course": [],
    "Vitals": {
        "TEMP": "",
        "PR": "",
        "BP": "",
        "SPo2": "",
        "RR": "",
    },
    "Examination": {
        "CVS": "",
        "RS": "",
        "CNS": "",
        "PA": "",
    },
    "Medications": [],
    "MedicationNotes": [],
    "Notes": [],
    "UrgentCare": [],
    "cross1": "",
    "cross2": "",
    "cross3": "",
    "cross4": "",
}

DISCHARGE_SUMMARY_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "name": {"type": "string"},
        "age/gender": {"type": "string"},
        "ad1": {"type": "string"},
        "ad2": {"type": "string"},
        "mob": {"type": "string"},
        "admision_number": {"type": "string"},
        "umr": {"type": "string"},
        "ward": {"type": "string"},
        "admission_date": {"type": "string"},
        "discharge_date": {"type": "string"},
        "Diagnosis": {"type": "array", "items": {"type": "string"}},
        "Riskfactors": {"type": "array", "items": {"type": "string"}},
        "PastHistory": {"type": "array", "items": {"type": "string"}},
        "ChiefComplaints": {"type": "string"},
        "Course": {"type": "array", "items": {"type": "string"}},
        "Vitals": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "TEMP": {"type": "string"},
                "PR": {"type": "string"},
                "BP": {"type": "string"},
                "SPo2": {"type": "string"},
                "RR": {"type": "string"},
            },
            "required": ["TEMP", "PR", "BP", "SPo2", "RR"],
        },
        "Examination": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "CVS": {"type": "string"},
                "RS": {"type": "string"},
                "CNS": {"type": "string"},
                "PA": {"type": "string"},
            },
            "required": ["CVS", "RS", "CNS", "PA"],
        },
        "Medications": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "form": {"type": "string"},
                    "name": {"type": "string"},
                    "dosage": {"type": "string"},
                    "freq": {"type": "string"},
                    "time": {"type": "string"},
                },
                "required": ["form", "name", "dosage", "freq", "time"],
            },
        },
        "MedicationNotes": {"type": "array", "items": {"type": "string"}},
        "Notes": {"type": "array", "items": {"type": "string"}},
        "UrgentCare": {"type": "array", "items": {"type": "string"}},
        "cross1": {"type": "string"},
        "cross2": {"type": "string"},
        "cross3": {"type": "string"},
        "cross4": {"type": "string"},
    },
    "required": [
        "name",
        "age/gender",
        "ad1",
        "ad2",
        "mob",
        "admision_number",
        "umr",
        "ward",
        "admission_date",
        "discharge_date",
        "Diagnosis",
        "Riskfactors",
        "PastHistory",
        "ChiefComplaints",
        "Course",
        "Vitals",
        "Examination",
        "Medications",
        "MedicationNotes",
        "Notes",
        "UrgentCare",
        "cross1",
        "cross2",
        "cross3",
        "cross4",
    ],
}

OPENAI_SYSTEM_PROMPT = """
You are a strict medical discharge summary extractor.
Return only valid JSON that matches the requested schema.
Do not invent facts, defaults, medications, diagnoses, or doctor names.
Preserve wording from the source document as closely as possible.
Use an empty string for missing string fields and an empty array for missing list fields.
Convert dates to YYYY-MM-DD only when a date is present in the source.
""".strip()

OPENAI_USER_PROMPT = """
Extract this discharge summary into the required JSON structure.

Rules:
1. Copy the source text as written whenever possible.
2. Do not summarize, expand, or clean up the medical wording.
3. If a field is absent, use "" for strings and [] for arrays.
4. Separate Riskfactors and PastHistory even if the source combines them. Diagnosis: every line of the DIAGNOSIS field, including "ADVICE : ..." lines written inside it (e.g. "ADVICE : CARDIAC MRI AFTER 1 MONTH"), copied as written; one item per line.
5. Extract every medication you can find. For each medicine: "dosage" is the strength (e.g. "650 MG"); "freq" is only how often (e.g. "ONCE DAILY", "TWICE DAILY", "SOS"); "time" is when/how it is taken (e.g. "AT 8AM AND 8PM AFTER FOOD", "IF FEVER/PAINS", including "FOR 5 DAYS"). Never repeat the same words in both freq and time. Example: "TAB DOLO 650 MG SOS IF FEVER/PAINS" -> name "DOLO", dosage "650 MG", freq "SOS", time "IF FEVER/PAINS".
6. Keep medicine forms like TAB, CAP, INJ, SYP, and DROP when present.
7. cross1-cross4: fill ONLY from the field whose label is "Cross Consultation(s)" / "Cross Consultant(s)" / "Cross Consults" (the label may be split over two lines, e.g. "CROSS" above "CONSULTATION", with the doctor written next to it), copying each doctor exactly as written (one per field). If the document has no such heading, leave all four empty (""). Never use the treating/consultant doctors, referring doctor or signature names for these fields.
8. Course: one array item per paragraph exactly as the source divides it into paragraphs (usually 2-3). Keep all sentences of a paragraph together in one item, and join lines the PDF wrapped in the middle of a sentence. Do not split a paragraph into separate sentences. Do not include bullet symbols or numbering.
9. MedicationNotes: instruction lines written directly below the discharge medication list (for example "Continue old diabetic medications as earlier"), copied as written. Use [] if there are none. Do not put follow-up, review or diet advice here.
10. Notes: each point written in the "NOTE" field (follow-up / review instructions), one item per point, joining lines the PDF wrapped in the middle of a point, copied as written. Use [] if there is no NOTE field.
11. UrgentCare: the numbered points of the "WHEN AND HOW TO OBTAIN URGENT CARE" field, one item per number, without the number, copied as written. Do not include "IF ANY EPISODE OF" or the contact / appointment phone lines. Use [] if the field is absent.
12. Output JSON only.
""".strip()

app = Flask(__name__)
app.secret_key = os.getenv("SECRET_KEY") or secrets.token_hex(32)
app.config["MAX_CONTENT_LENGTH"] = MAX_UPLOAD_MB * 1024 * 1024
app.wsgi_app = ProxyFix(app.wsgi_app, x_proto=1, x_host=1, x_prefix=1)


def empty_patient_data():
    return deepcopy(EMPTY_PATIENT_DATA)


def normalize_string(value):
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    return str(value).strip()


def normalize_string_list(value):
    if not value:
        return []
    items = value if isinstance(value, list) else str(value).splitlines()
    normalized = []
    for item in items:
        clean_item = normalize_string(item)
        if clean_item:
            normalized.append(clean_item)
    return normalized


def normalize_nested_fields(source, keys):
    source = source if isinstance(source, dict) else {}
    return {key: normalize_string(source.get(key)) for key in keys}


def _squash(text):
    return re.sub(r"\s+", "", text or "").upper()


SOS_SPLIT_RE = re.compile(r"^(?P<freq>S\.?O\.?S\.?)\b[\s,:\-]*(?P<rest>.+)$", re.IGNORECASE)


def split_frequency_and_time(freq, time_text):
    """Keep "how often" in the frequency and "when" in the time, without repeating words.

    e.g. "TAB DOLO 650 MG SOS IF FEVER/PAINS" is often read as freq "SOS IF FEVER / PAINS" and
    time "IF FEVER / PAINS"; it becomes freq "SOS", time "IF FEVER/PAINS".
    """
    freq = freq or ""
    time_text = time_text or ""
    if freq and time_text and _squash(freq) != _squash(time_text) and _squash(freq).endswith(_squash(time_text)):
        pattern = r"\s*".join(re.escape(ch) for ch in re.sub(r"\s+", "", time_text)) + r"\s*$"
        trimmed = re.sub(pattern, "", freq, flags=re.IGNORECASE).strip(" ,;-")
        if trimmed:
            freq = trimmed

    sos = SOS_SPLIT_RE.match(freq)
    if sos and (not time_text or _squash(time_text) in (_squash(sos.group("rest")), _squash(freq))):
        freq, time_text = sos.group("freq").upper(), sos.group("rest").strip()
    elif not freq:
        sos = SOS_SPLIT_RE.match(time_text)
        if sos:
            freq, time_text = sos.group("freq").upper(), sos.group("rest").strip()
    return freq, time_text


def normalize_medications(items):
    if not isinstance(items, list):
        return []

    medications = []
    for item in items:
        item = item if isinstance(item, dict) else {}
        freq, time_text = split_frequency_and_time(
            normalize_string(item.get("freq")), normalize_string(item.get("time"))
        )
        medication = {
            "form": normalize_string(item.get("form")).upper(),
            "name": normalize_string(item.get("name")),
            "dosage": normalize_string(item.get("dosage")),
            "freq": freq,
            "time": time_text,
        }
        if any(medication.values()):
            medications.append(medication)

    return medications


def normalize_json_data(data):
    data = data if isinstance(data, dict) else {}
    normalized = empty_patient_data()
    normalized.update(
        {
            "name": normalize_string(data.get("name")),
            "age/gender": normalize_string(data.get("age/gender")),
            "ad1": normalize_string(data.get("ad1")),
            "ad2": normalize_string(data.get("ad2")),
            "mob": normalize_string(data.get("mob")),
            "admision_number": normalize_string(data.get("admision_number")),
            "umr": normalize_string(data.get("umr")),
            "ward": normalize_string(data.get("ward")),
            "admission_date": normalize_string(data.get("admission_date")),
            "discharge_date": normalize_string(data.get("discharge_date")),
            "Diagnosis": normalize_string_list(data.get("Diagnosis")),
            "Riskfactors": normalize_string_list(data.get("Riskfactors")),
            "PastHistory": normalize_string_list(data.get("PastHistory")),
            "ChiefComplaints": normalize_string(data.get("ChiefComplaints")),
            "Course": normalize_string_list(data.get("Course")),
            "Vitals": normalize_nested_fields(data.get("Vitals"), ["TEMP", "PR", "BP", "SPo2", "RR"]),
            "Examination": normalize_nested_fields(data.get("Examination"), ["CVS", "RS", "CNS", "PA"]),
            "Medications": normalize_medications(data.get("Medications")),
            "MedicationNotes": normalize_string_list(data.get("MedicationNotes")),
            "Notes": normalize_string_list(data.get("Notes")),
            "UrgentCare": normalize_string_list(data.get("UrgentCare")),
            "cross1": normalize_string(data.get("cross1")),
            "cross2": normalize_string(data.get("cross2")),
            "cross3": normalize_string(data.get("cross3")),
            "cross4": normalize_string(data.get("cross4")),
        }
    )
    return normalized


def get_available_doctors():
    doctors = {}
    if not WORD_TEMPLATE_DIR.exists():
        return doctors

    for template_file in sorted(WORD_TEMPLATE_DIR.glob("*.docx")):
        filename = template_file.name
        stem_lower = template_file.stem.lower()

        if stem_lower.endswith(" custom"):
            doctor_name = stem_lower[: -len(" custom")].strip()
            template_type = "custom"
        elif stem_lower.endswith(" default"):
            doctor_name = stem_lower[: -len(" default")].strip()
            template_type = "default"
        else:
            continue

        doctor_entry = doctors.setdefault(doctor_name, {"name": doctor_name, "templates": {}})
        doctor_entry["templates"][template_type] = filename

    return dict(sorted(doctors.items()))


def get_template_path(selected_doctor, template_type):
    selected_doctor = normalize_string(selected_doctor).lower()
    template_type = normalize_string(template_type).lower() or "default"
    template_filename = get_available_doctors().get(selected_doctor, {}).get("templates", {}).get(template_type)
    if not template_filename:
        return None

    template_path = WORD_TEMPLATE_DIR / template_filename
    return template_path if template_path.exists() else None


def resolve_posted_template_path(raw_path):
    if not raw_path:
        return DEFAULT_TEMPLATE_PATH if DEFAULT_TEMPLATE_PATH.exists() else None

    candidate = Path(raw_path)
    candidate = candidate.resolve() if candidate.is_absolute() else (APP_ROOT / candidate).resolve()

    if candidate == DEFAULT_TEMPLATE_PATH.resolve() and candidate.exists():
        return candidate

    if WORD_TEMPLATE_DIR.resolve() in candidate.parents and candidate.suffix.lower() == ".docx" and candidate.exists():
        return candidate

    return DEFAULT_TEMPLATE_PATH if DEFAULT_TEMPLATE_PATH.exists() else None


def allowed_file(filename):
    return "." in filename and filename.rsplit(".", 1)[1].lower() in ALLOWED_EXTENSIONS


def extract_text_from_pdf(pdf_bytes):
    with pdfplumber.open(BytesIO(pdf_bytes)) as pdf:
        page_text = [(page.extract_text() or "").strip() for page in pdf.pages]
    return "\n".join(text for text in page_text if text)


def get_openai_settings():
    load_dotenv(override=True)
    api_key = os.getenv("OPENAI_API_KEY")
    model = os.getenv("OPENAI_MODEL", DEFAULT_OPENAI_MODEL)
    if not api_key:
        raise RuntimeError("Missing OPENAI_API_KEY environment variable")
    return api_key, model


def encode_pdf_bytes(pdf_bytes):
    encoded = base64.b64encode(pdf_bytes).decode("utf-8")
    return f"data:application/pdf;base64,{encoded}"


def build_openai_messages(filename=None, pdf_bytes=None, pdf_text=None):
    if pdf_bytes is not None:
        safe_name = secure_filename(filename or "upload.pdf") or "upload.pdf"
        user_content = [
            {
                "type": "file",
                "file": {
                    "filename": safe_name,
                    "file_data": encode_pdf_bytes(pdf_bytes),
                },
            },
            {
                "type": "text",
                "text": OPENAI_USER_PROMPT,
            },
        ]
    else:
        user_content = f"{OPENAI_USER_PROMPT}\n\nPDF text:\n\"\"\"\n{pdf_text}\n\"\"\""

    return [
        {"role": "system", "content": OPENAI_SYSTEM_PROMPT},
        {"role": "user", "content": user_content},
    ]


def get_json_schema_response_format():
    return {
        "type": "json_schema",
        "json_schema": {
            "name": "medical_discharge_summary",
            "strict": True,
            "schema": DISCHARGE_SUMMARY_SCHEMA,
        },
    }


def extract_completion_text(response_data):
    message = response_data["choices"][0]["message"]

    if message.get("refusal"):
        raise RuntimeError(message["refusal"])

    content = message.get("content", "")
    if isinstance(content, str):
        return content.strip()

    if isinstance(content, list):
        text_parts = []
        for part in content:
            if not isinstance(part, dict):
                continue
            if part.get("type") in {"text", "output_text"} and part.get("text"):
                text_parts.append(part["text"])
        if text_parts:
            return "\n".join(text_parts).strip()

    raise RuntimeError("OpenAI returned an empty response")


def parse_json_response(raw_text):
    text = normalize_string(raw_text)
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.IGNORECASE)
        text = re.sub(r"\s*```$", "", text).strip()

    try:
        return json.loads(text)
    except json.JSONDecodeError:
        match = re.search(r"\{.*\}", text, re.DOTALL)
        if not match:
            raise
        return json.loads(match.group(0))


def model_allows_custom_temperature(model):
    name = normalize_string(model).lower()
    blocked_prefixes = ("gpt-4.1", "gpt-5", "gpt-6", "o1", "o3", "o4")
    return not name.startswith(blocked_prefixes)


def openai_http_status(exc):
    match = re.search(r"(?:OpenAI|Gemini) API error \((\d+)\)", str(exc))
    return int(match.group(1)) if match else None


def raise_for_openai_response(response):
    if response.ok:
        return response.json()

    try:
        error_message = response.json().get("error", {}).get("message") or response.text
    except ValueError:
        error_message = response.text
    raise RuntimeError(f"OpenAI API error ({response.status_code}): {error_message}")


def public_extraction_error(exc):
    message = normalize_string(str(exc))
    if message.startswith(("OpenAI API error", "Gemini API error", "Missing OPENAI_API_KEY", "Missing GEMINI_API_KEY")):
        return message[:500]
    return "The model could not extract structured data from this PDF. Please try another PDF or use manual entry."


def call_openai(messages, response_format, timeout=90):
    api_key, model = get_openai_settings()
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    payload = {
        "model": model,
        "messages": messages,
        "response_format": response_format,
    }
    if model_allows_custom_temperature(model):
        payload["temperature"] = 0

    response = requests.post(OPENAI_CHAT_COMPLETIONS_URL, headers=headers, json=payload, timeout=timeout)
    try:
        return raise_for_openai_response(response)
    except RuntimeError as exc:
        if "temperature" not in payload:
            raise
        error_text = str(exc).lower()
        if "temperature" in error_text and "unsupported" in error_text:
            payload.pop("temperature", None)
            response = requests.post(OPENAI_CHAT_COMPLETIONS_URL, headers=headers, json=payload, timeout=timeout)
            return raise_for_openai_response(response)
        raise


def request_openai_json(messages, max_retries=3, base_delay=2):
    response_formats = [
        get_json_schema_response_format(),
        {"type": "json_object"},
    ]
    last_error = None

    for response_format in response_formats:
        for attempt in range(max_retries):
            try:
                response_data = call_openai(messages, response_format=response_format)
                parsed = parse_json_response(extract_completion_text(response_data))
                return normalize_json_data(parsed)
            except Exception as exc:
                last_error = exc
                status = openai_http_status(exc)
                if status in {401, 403}:
                    raise
                permanent_request_error = status is not None and status not in {408, 409, 429} and status < 500
                if permanent_request_error or attempt >= max_retries - 1:
                    app.logger.warning("OpenAI extraction failed with %s: %s", response_format["type"], exc)
                    break

                sleep_time = (base_delay * (2 ** attempt)) + random.uniform(0, 1)
                app.logger.warning(
                    "OpenAI extraction attempt %s failed with %s. Retrying in %.2fs.",
                    attempt + 1,
                    response_format["type"],
                    sleep_time,
                )
                time.sleep(sleep_time)

    raise last_error or RuntimeError("OpenAI extraction failed")


# "Cross Consultation" heading on one line ("CROSS CONSULTATION : Dr. X") ...
CROSS_INLINE_HEADING_RE = re.compile(r"^\s*cross[\s\-_.]*consult\w*\s*[:\-]?\s*(?P<value>.*)$", re.IGNORECASE)
# ... or as a two-line label with the value next to the first line:
#     CROSS        : Dr. Seshayamma MBBS,MD(General medicine).
#     CONSULTATION
CROSS_LABEL_RE = re.compile(r"^\s*cross\b\s*[:\-]?\s*(?P<value>.*)$", re.IGNORECASE)
CONSULT_LABEL_RE = re.compile(r"^\s*consult\w*\b\s*[:\-]?\s*(?P<value>.*)$", re.IGNORECASE)
# Start of the next field in the label column, e.g. "DIAGNOSIS : ..." or "Referred By :".
NEXT_FIELD_RE = re.compile(r"^\s*[A-Za-z][A-Za-z /&().'-]{1,40}?\s*:")
DOCTOR_SPLIT_RE = re.compile(r"\s*[,;]?\s*(?=\bDr\b\.?\s)", re.IGNORECASE)


def _split_doctors(text):
    parts = [part.strip(" ,;") for part in DOCTOR_SPLIT_RE.split(text or "")]
    return [part for part in parts if part]


def find_cross_consultants(pdf_text):
    """Return (heading_found, [doctor, ...]) from the PDF text, copied as written."""
    lines = pdf_text.splitlines()
    for index, line in enumerate(lines):
        value = None
        next_index = index + 1
        inline = CROSS_INLINE_HEADING_RE.match(line)
        if inline:
            value = inline.group("value")
        else:
            label = CROSS_LABEL_RE.match(line)
            following = CONSULT_LABEL_RE.match(lines[index + 1]) if index + 1 < len(lines) else None
            if label and following:
                value = f"{label.group('value')} {following.group('value')}".strip()
                next_index = index + 2
        if value is None:
            continue

        doctors = _split_doctors(value)
        # More cross consultants continue on the following lines, one per line, until the next field.
        for extra in lines[next_index:]:
            stripped = extra.strip()
            if not stripped or NEXT_FIELD_RE.match(stripped) or not re.match(r"dr\b", stripped, re.IGNORECASE):
                break
            doctors.extend(_split_doctors(stripped))
        return True, doctors
    return False, []


def apply_cross_consultation_rule(data, pdf_bytes):
    """Cross consultants come only from the source PDF's "Cross Consultation" field.

    * No such heading in the PDF: the fields are cleared (the box is removed from the report).
    * Heading present: the doctors written there are used exactly as written; if they cannot be
      read from the text, the AI's answer is kept.
    Scanned PDFs have no extractable text; then the AI result (bound by the same rule in its
    prompt) is kept as is.
    """
    try:
        pdf_text = extract_text_from_pdf(pdf_bytes)
    except Exception as exc:
        app.logger.warning("Could not read PDF text for cross consultation check: %s", exc)
        return data

    if not pdf_text.strip():
        return data

    heading_found, doctors = find_cross_consultants(pdf_text)
    if not heading_found:
        for index in range(1, 5):
            data[f"cross{index}"] = ""
    elif doctors:
        for index in range(1, 5):
            data[f"cross{index}"] = doctors[index - 1] if index <= len(doctors) else ""
    return data


# Lines repeated at the top/bottom of every source page; they are not part of any field.
PAGE_HEADER_RE = re.compile(r"^\s*(page\s+\d+\s+of\s+\d+|patient\s+name\s*:|referred\s+by\s*:)", re.IGNORECASE)
NOTE_HEADING_RE = re.compile(r"^\s*notes?\s*:\s*(?P<value>.*)$", re.IGNORECASE)
URGENT_HEADING_RE = re.compile(r"^\s*when\s+and\s+how\b[^:]*:?\s*(?P<value>.*)$", re.IGNORECASE)
# Parts of the wrapped "WHEN AND HOW / TO OBTAIN / URGENT CARE" label that land in the text.
URGENT_LABEL_PART_RE = re.compile(r"^\s*(to\s+obtain|urgent\s+care)\b\s*", re.IGNORECASE)
URGENT_END_RE = re.compile(r"^\s*(please\s+contact|in\s+emergency|for\s+appointments?)\b", re.IGNORECASE)
NUMBERED_POINT_RE = re.compile(r"^\s*(\d{1,2})\s*[.)]\s*(?P<text>.*)$")
DIAGNOSIS_HEADING_RE = re.compile(r"^\s*diagnosis\s*:", re.IGNORECASE)
DIAGNOSIS_END_RE = re.compile(
    r"^\s*(risk\s+factors?|past\s+history|presenting|chief\s+complaints?|general|course|investigation)\b",
    re.IGNORECASE,
)
ADVICE_LINE_RE = re.compile(r"^\s*advi[cs]e\s*:\s*(?P<value>.+)$", re.IGNORECASE)


def _content_lines(pdf_text):
    return [line.strip() for line in pdf_text.splitlines() if line.strip() and not PAGE_HEADER_RE.match(line)]


def find_diagnosis_advice(pdf_text):
    """ "ADVICE : ..." lines written inside the DIAGNOSIS field, exactly as written."""
    lines = _content_lines(pdf_text)
    advice = []
    in_diagnosis = False
    for line in lines:
        if DIAGNOSIS_HEADING_RE.match(line):
            in_diagnosis = True
            continue
        if not in_diagnosis:
            continue
        if DIAGNOSIS_END_RE.match(line):
            break
        match = ADVICE_LINE_RE.match(line)
        if match:
            advice.append(f"ADVICE : {match.group('value').strip()}")
    return advice


def find_note_points(pdf_text):
    """Points of the "NOTE :" field. A new point starts with a number, or after a line that
    ends a sentence (")" or ".") when the next line starts with a capital letter."""
    lines = _content_lines(pdf_text)
    for index, line in enumerate(lines):
        heading = NOTE_HEADING_RE.match(line)
        if not heading:
            continue
        points = []
        chunk = [heading.group("value").strip()] + lines[index + 1:]
        for raw in chunk:
            if not raw:
                continue
            if URGENT_HEADING_RE.match(raw) or NEXT_FIELD_RE.match(raw):
                break
            numbered = NUMBERED_POINT_RE.match(raw)
            text = numbered.group("text").strip() if numbered else raw
            starts_point = (
                not points
                or numbered is not None
                or (points[-1].rstrip().endswith((")", ".")) and text[:1].isupper())
            )
            if starts_point:
                points.append(text)
            else:
                points[-1] = f"{points[-1]} {text}"
        return [point.strip() for point in points if point.strip()]
    return []


def find_urgent_care_points(pdf_text):
    """Numbered points of "WHEN AND HOW TO OBTAIN URGENT CARE", without their numbers."""
    lines = _content_lines(pdf_text)
    for index, line in enumerate(lines):
        heading = URGENT_HEADING_RE.match(line)
        if not heading:
            continue
        points = []
        for raw in [heading.group("value")] + lines[index + 1:]:
            text = URGENT_LABEL_PART_RE.sub("", raw or "").strip()
            if not text:
                continue
            if URGENT_END_RE.match(text) or (NEXT_FIELD_RE.match(text) and not NUMBERED_POINT_RE.match(text)):
                break
            numbered = NUMBERED_POINT_RE.match(text)
            if numbered:
                points.append(numbered.group("text").strip())
            elif points:
                points[-1] = f"{points[-1]} {text}"
            # Text before the first number ("IF ANY EPISODE OF") is the template's fixed intro.
        return [point for point in points if point]
    return []


def _contains_text(items, text):
    needle = re.sub(r"[^A-Z0-9]", "", text.upper())
    return any(needle and needle in re.sub(r"[^A-Z0-9]", "", item.upper()) for item in items)


def apply_source_text_rules(data, pdf_bytes):
    """Fields read directly from the source PDF text, so they never depend on the AI alone.

    Scanned PDFs have no extractable text; then the AI result is kept as is.
    """
    try:
        pdf_text = extract_text_from_pdf(pdf_bytes)
    except Exception as exc:
        app.logger.warning("Could not read PDF text for the source checks: %s", exc)
        return data
    if not pdf_text.strip():
        return data

    # ADVICE lines inside the Diagnosis field belong to the Diagnosis box.
    for advice in find_diagnosis_advice(pdf_text):
        value = advice.split(":", 1)[1]
        if _contains_text(data.get("Diagnosis", []), value):
            continue
        for key in ("Riskfactors", "PastHistory"):
            data[key] = [item for item in data.get(key, []) if not _contains_text([item], value)]
        data.setdefault("Diagnosis", []).append(advice)

    # Note & urgent-care points: the AI's split is kept when it read them; otherwise the source text.
    if not data.get("Notes"):
        data["Notes"] = find_note_points(pdf_text)
    urgent = find_urgent_care_points(pdf_text)
    if urgent:
        data["UrgentCare"] = urgent
    return data


def get_json_from_pdf_via_openai(pdf_bytes, filename, max_retries=3, base_delay=2):
    try:
        return request_openai_json(
            build_openai_messages(filename=filename, pdf_bytes=pdf_bytes),
            max_retries=max_retries,
            base_delay=base_delay,
        )
    except Exception as pdf_error:
        app.logger.warning("OpenAI PDF extraction failed for %s: %s", filename, pdf_error)
        if openai_http_status(pdf_error) in {401, 403} or "Missing OPENAI_API_KEY" in str(pdf_error):
            raise RuntimeError(public_extraction_error(pdf_error)) from pdf_error

        pdf_text = extract_text_from_pdf(pdf_bytes)
        if not pdf_text:
            if str(pdf_error).startswith("OpenAI API error"):
                raise RuntimeError(public_extraction_error(pdf_error)) from pdf_error
            raise RuntimeError(
                "OpenAI could not read this PDF. Please try a clearer PDF or use manual entry."
            ) from pdf_error

        try:
            return request_openai_json(
                build_openai_messages(pdf_text=pdf_text),
                max_retries=max_retries,
                base_delay=base_delay,
            )
        except Exception as text_error:
            app.logger.error(
                "OpenAI extraction failed for %s. PDF input error: %s | Text fallback error: %s",
                filename,
                pdf_error,
                text_error,
            )
            detail = text_error if str(text_error).startswith("OpenAI API error") else pdf_error
            if str(detail).startswith("OpenAI API error") or str(detail).startswith("Missing OPENAI_API_KEY"):
                raise RuntimeError(public_extraction_error(detail)) from text_error
            raise RuntimeError(public_extraction_error(text_error)) from text_error


def get_llm_provider():
    load_dotenv(override=True)
    provider = normalize_string(os.getenv("LLM_PROVIDER")).lower()
    if provider in {"gemini", "google"}:
        return "gemini"
    return "openai"


def get_gemini_settings():
    load_dotenv(override=True)
    api_key = os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY")
    model = os.getenv("GEMINI_MODEL", DEFAULT_GEMINI_MODEL)
    if not api_key:
        raise RuntimeError("Missing GEMINI_API_KEY environment variable")
    return api_key, model


def gemini_error_message(response):
    try:
        body = response.json()
        error = body.get("error", {})
        return error.get("message") or response.text
    except ValueError:
        return response.text


def gemini_generation_config(include_thinking):
    config = {
        "responseFormat": {
            "text": {
                "mimeType": "APPLICATION_JSON",
                "schema": DISCHARGE_SUMMARY_SCHEMA,
            }
        }
    }
    if include_thinking:
        config["thinkingConfig"] = {"thinkingLevel": "LOW"}
    return config


def extract_gemini_text(response_data):
    candidates = response_data.get("candidates") or []
    if not candidates:
        feedback = response_data.get("promptFeedback") or response_data
        raise RuntimeError(f"Gemini API error: {feedback}")

    text_parts = []
    for part in candidates[0].get("content", {}).get("parts") or []:
        if part.get("thought"):
            continue
        text = part.get("text")
        if text:
            text_parts.append(text)
    if text_parts:
        return "\n".join(text_parts).strip()
    raise RuntimeError("Gemini returned an empty response")


def call_gemini(parts, timeout=90):
    api_key, model = get_gemini_settings()
    url = GEMINI_GENERATE_URL.format(model=model)
    headers = {
        "x-goog-api-key": api_key,
        "Content-Type": "application/json",
    }
    include_thinking = True
    last_error = None

    for _attempt in range(2):
        payload = {
            "contents": [{"parts": parts}],
            "generationConfig": gemini_generation_config(include_thinking),
        }
        response = requests.post(url, headers=headers, json=payload, timeout=timeout)
        if response.ok:
            return extract_gemini_text(response.json())

        error_message = gemini_error_message(response)
        last_error = RuntimeError(f"Gemini API error ({response.status_code}): {error_message}")
        if include_thinking and response.status_code == 400 and "thinking" in error_message.lower():
            include_thinking = False
            continue
        raise last_error

    raise last_error or RuntimeError("Gemini extraction failed")


def request_gemini_json(parts, max_retries=3, base_delay=2):
    last_error = None
    for attempt in range(max_retries):
        try:
            raw_text = call_gemini(parts)
            return normalize_json_data(parse_json_response(raw_text))
        except Exception as exc:
            last_error = exc
            status = openai_http_status(exc)
            if status in {400, 401, 403, 404}:
                raise
            if attempt >= max_retries - 1:
                break
            time.sleep((base_delay * (2 ** attempt)) + random.uniform(0, 1))
    raise last_error or RuntimeError("Gemini extraction failed")


def gemini_parts_for_pdf(pdf_bytes):
    prompt = f"{OPENAI_SYSTEM_PROMPT}\n\n{OPENAI_USER_PROMPT}"
    return [
        {
            "inline_data": {
                "mime_type": "application/pdf",
                "data": base64.b64encode(pdf_bytes).decode("utf-8"),
            }
        },
        {"text": prompt},
    ]


def gemini_parts_for_text(pdf_text):
    prompt = f"{OPENAI_SYSTEM_PROMPT}\n\n{OPENAI_USER_PROMPT}\n\nPDF text:\n\"\"\"\n{pdf_text}\n\"\"\""
    return [{"text": prompt}]


def get_json_from_pdf_via_gemini(pdf_bytes, filename, max_retries=3, base_delay=2):
    try:
        return request_gemini_json(
            gemini_parts_for_pdf(pdf_bytes),
            max_retries=max_retries,
            base_delay=base_delay,
        )
    except Exception as pdf_error:
        app.logger.warning("Gemini PDF extraction failed for %s: %s", filename, pdf_error)
        status = openai_http_status(pdf_error)
        if status in {401, 403} or "Missing GEMINI_API_KEY" in str(pdf_error):
            raise RuntimeError(public_extraction_error(pdf_error)) from pdf_error

        pdf_text = extract_text_from_pdf(pdf_bytes)
        if not pdf_text:
            if str(pdf_error).startswith("Gemini API error"):
                raise RuntimeError(public_extraction_error(pdf_error)) from pdf_error
            raise RuntimeError(
                "The model could not read this PDF. Please try a clearer PDF or use manual entry."
            ) from pdf_error

        try:
            return request_gemini_json(
                gemini_parts_for_text(pdf_text),
                max_retries=max_retries,
                base_delay=base_delay,
            )
        except Exception as text_error:
            app.logger.error(
                "Gemini extraction failed for %s. PDF input error: %s | Text fallback error: %s",
                filename,
                pdf_error,
                text_error,
            )
            detail = text_error if str(text_error).startswith("Gemini API error") else pdf_error
            raise RuntimeError(public_extraction_error(detail)) from text_error


def get_json_from_pdf(pdf_bytes, filename):
    if get_llm_provider() == "gemini":
        data = get_json_from_pdf_via_gemini(pdf_bytes, filename)
    else:
        data = get_json_from_pdf_via_openai(pdf_bytes, filename)
    # Same rule for every provider: cross consultants only when the source has that heading.
    data = apply_cross_consultation_rule(data, pdf_bytes)
    return apply_source_text_rules(data, pdf_bytes)


def format_multiline_field(content):
    if not content:
        return ""
    return "\n".join(content) if isinstance(content, list) else str(content)


def parse_multiline(text):
    return [line.strip() for line in str(text or "").splitlines() if line.strip()]


def unique_preserve_order(items):
    return list(dict.fromkeys(item for item in items if item))


def format_display_date(value):
    value = normalize_string(value)
    if not value:
        return ""

    try:
        return datetime.strptime(value, "%Y-%m-%d").strftime("%d-%b-%Y")
    except ValueError:
        return value


def get_max_medications(template_type):
    # Same as the number of medicine rows in the templates (custom: 19, default: 12).
    return 19 if template_type == "custom" else 12


COURSE_MARKER = "@@COURSE_BLOCK@@"
CHIEF_COMPLAINTS_MARKER = "@@CHIEF_COMPLAINTS_BLOCK@@"
DIAGNOSIS_MARKER = "@@DIAGNOSIS_BLOCK@@"
RISKFACTORS_MARKER = "@@RISKFACTORS_BLOCK@@"
# Diagnosis / Risk factor lists: identical margins in both boxes. Each item starts at 17pt,
# lines that wrap continue 10pt further in, so separate items stay easy to tell apart.
LIST_BOX_INDENT = (540, 200, 140)  # (left, hanging, right) in twips
LIST_ITEM_GAP_TWIPS = 30  # 1.5pt between items
CHIEF_COMPLAINTS_RIGHT_INDENT_TWIPS = 460  # 23pt: text box overhangs its background by ~5pt
MEDICATION_NOTE_TEMPLATE_TEXT = "CONTINUE OLD DIABETIC"
MEDICATION_NOTE_GAP_TWIPS = 160  # ~8pt gap between last medicine row and the note
LEADING_BULLET_RE = re.compile(r"^\s*(?:[-*•●▪■‣⁃➢➤·>]+|\(?\d{1,2}[.)]|\(?[a-zA-Z][.)](?=\s))\s*")
TERMINAL_PUNCTUATION = (".", "!", "?", ":", ";")


def clean_course_items(items):
    """Normalize course lines so the report lays them out consistently.

    Strips bullets/numbering copied from the source, collapses stray whitespace,
    and re-joins lines that the source PDF wrapped in the middle of a sentence.
    """
    cleaned = []
    for raw in items or []:
        for line in str(raw).splitlines():
            text = re.sub(r"\s+", " ", line.replace(" ", " ")).strip()
            text = LEADING_BULLET_RE.sub("", text, count=1).strip()
            if not text:
                continue
            starts_lower = text[0].islower() or text[0] in ",)&"
            if cleaned and starts_lower and not cleaned[-1].endswith(TERMINAL_PUNCTUATION):
                cleaned[-1] = f"{cleaned[-1]} {text}"
            else:
                cleaned.append(text)
    return cleaned


def _paragraph_text(paragraph_el):
    return "".join(t.text or "" for t in paragraph_el.iter(qn("w:t")))


COURSE_PARAGRAPH_GAP_TWIPS = 120  # ~6pt between course paragraphs


def parse_course_text(text):
    """Split the Course textarea into paragraphs.

    Blank lines separate paragraphs; lines inside a paragraph are joined. Without any blank
    line, each line is treated as its own paragraph (wrapped lines are re-joined later).
    """
    text = str(text or "").replace("\r\n", "\n").strip()
    if not text:
        return []
    blocks = [block for block in re.split(r"\n\s*\n", text) if block.strip()]
    if len(blocks) > 1:
        return [" ".join(line.strip() for line in block.splitlines() if line.strip()) for block in blocks]
    return parse_multiline(text)


def finalize_course_paragraphs(items):
    """Drop empty paragraphs. Text is kept exactly as in the source (nothing is added)."""
    return [item.strip() for item in items if item and item.strip()]


def _set_paragraph_layout(paragraph_el, justify="both", space_before=0, space_after=0, right_indent=0, indent=None):
    """Plain paragraph layout: no indents/numbering, consistent spacing and justification."""
    p_pr = paragraph_el.find(qn("w:pPr"))
    if p_pr is None:
        p_pr = OxmlElement("w:pPr")
        paragraph_el.insert(0, p_pr)

    for tag in ("w:ind", "w:jc", "w:spacing", "w:numPr", "w:tabs"):
        for existing in p_pr.findall(qn(tag)):
            p_pr.remove(existing)

    spacing = OxmlElement("w:spacing")
    spacing.set(qn("w:before"), str(space_before))
    spacing.set(qn("w:after"), str(space_after))
    spacing.set(qn("w:line"), "276")
    spacing.set(qn("w:lineRule"), "auto")
    ind = OxmlElement("w:ind")
    if indent:
        # indent = (left, hanging, right) in twips; wrapped lines start at `left`,
        # the first line starts `hanging` further out.
        left, hanging, right = indent
        ind.set(qn("w:left"), str(left))
        ind.set(qn("w:right"), str(right))
        ind.set(qn("w:hanging"), str(hanging))
    else:
        ind.set(qn("w:left"), "0")
        ind.set(qn("w:right"), str(right_indent))
        ind.set(qn("w:firstLine"), "0")
    jc = OxmlElement("w:jc")
    jc.set(qn("w:val"), justify)

    # Keep schema order: ... spacing, ind, ... jc ... rPr (last)
    r_pr = p_pr.find(qn("w:rPr"))
    for element in (spacing, ind, jc):
        if r_pr is not None:
            r_pr.addprevious(element)
        else:
            p_pr.append(element)


def _make_text_run(text, run_props=None):
    run = OxmlElement("w:r")
    if run_props is not None:
        run.append(deepcopy(run_props))
    text_el = OxmlElement("w:t")
    text_el.set("{http://www.w3.org/XML/1998/namespace}space", "preserve")
    text_el.text = text
    run.append(text_el)
    return run


def render_course_block(
    document,
    course_items,
    marker=COURSE_MARKER,
    right_indent=0,
    justify="both",
    paragraph_gap=COURSE_PARAGRAPH_GAP_TWIPS,
    indent=None,
):
    """Replace the marker with the given text written as paragraph(s).

    Returns one list of created paragraphs per marker occurrence (a text box usually has a
    modern copy and a legacy fallback copy), so the caller can fit them to their box.
    """
    created = []
    body = document.element.body
    # Only paragraphs whose *own* runs hold the marker; the outer paragraph that anchors
    # the text box also contains the marker text through its nested drawing.
    targets = [
        p
        for p in body.iter(qn("w:p"))
        if marker in "".join(t.text or "" for t in p.findall(f"{qn('w:r')}/{qn('w:t')}"))
    ]

    for template_p in targets:
        runs = template_p.findall(qn("w:r"))
        marker_run = next((r for r in runs if marker in _paragraph_text(r)), runs[0] if runs else None)
        run_props = marker_run.find(qn("w:rPr")) if marker_run is not None else None

        for child in list(template_p):
            if child.tag != qn("w:pPr"):
                template_p.remove(child)

        blank_paragraph = deepcopy(template_p)
        paragraphs = finalize_course_paragraphs(course_items) or [""]
        anchor = template_p
        group = []
        for index, text in enumerate(paragraphs):
            paragraph_el = template_p if index == 0 else deepcopy(blank_paragraph)
            is_last = index == len(paragraphs) - 1
            _set_paragraph_layout(
                paragraph_el,
                justify=justify,
                space_after=0 if is_last else paragraph_gap,
                right_indent=right_indent,
                indent=indent,
            )
            if text:
                paragraph_el.append(_make_text_run(text, run_props))
            if index:
                anchor.addnext(paragraph_el)
                anchor = paragraph_el
            group.append(paragraph_el)
        created.append(group)

    return created


def clean_chief_complaints(text):
    """One clean uppercase line of text: no stray spaces, tabs or source line breaks."""
    text = re.sub(r"\s+", " ", str(text or "").replace("\u00a0", " ")).strip()
    text = re.sub(r"\s+([,.;:])", r"\1", text)
    return text.upper()


EMU_PER_PT = 12700
CROSS_REMOVED_TOP_GAP_PT = 10  # breathing room under the Consultants box
VML_NS = "urn:schemas-microsoft-com:vml"
MC_NS = "http://schemas.openxmlformats.org/markup-compatibility/2006"
WP_NS = "http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing"


def _top_level_anchors(document):
    """Floating shapes anchored directly in the document (not nested inside other shapes)."""
    anchors = []
    for anchor in document.element.body.iter(f"{{{WP_NS}}}anchor"):
        parent = anchor.getparent()
        nested = False
        while parent is not None:
            if parent.tag == f"{{{WP_NS}}}anchor" or parent.tag == qn("w:txbxContent"):
                nested = True
                break
            parent = parent.getparent()
        if not nested:
            anchors.append(anchor)
    return anchors


def _find_anchor(anchors, *labels):
    for anchor in anchors:
        text = "".join(t.text or "" for t in anchor.iter(qn("w:t")))
        if all(label in text for label in labels):
            return anchor
    return None


def _anchor_top(anchor):
    pos_v = anchor.find(f"{{{WP_NS}}}positionV")
    if pos_v is None or pos_v.get("relativeFrom") != "page":
        return None
    offset = pos_v.find(f"{{{WP_NS}}}posOffset")
    return int(offset.text) if offset is not None and offset.text else None


def _alternate_content(anchor):
    parent = anchor.getparent()
    while parent is not None and parent.tag != f"{{{MC_NS}}}AlternateContent":
        parent = parent.getparent()
    return parent


def _set_anchor_top(anchor, top_emu):
    """Move a page-anchored shape (and its legacy VML fallback copy) to a new top position."""
    anchor.find(f"{{{WP_NS}}}positionV").find(f"{{{WP_NS}}}posOffset").text = str(int(top_emu))
    alt = _alternate_content(anchor)
    if alt is None:
        return
    fallback = alt.find(f"{{{MC_NS}}}Fallback")
    if fallback is None:
        return
    top_pt = f"{top_emu / EMU_PER_PT:.2f}".rstrip("0").rstrip(".")
    for shape in fallback.iter():
        style = shape.get("style")
        if shape.tag.startswith(f"{{{VML_NS}}}") and style and "margin-top:" in style:
            shape.set("style", re.sub(r"margin-top:[-\d.]+pt", f"margin-top:{top_pt}pt", style, count=1))
            break


def arrange_cross_consultation_box(document, has_cross_consultants):
    """Remove the empty Cross Consultants box and pull the boxes below it up.

    Diagnosis and Risk Factors / Treatment Plan are always top-aligned with each other. Without
    cross consultants they move up to where the Cross Consultants box started.
    """
    anchors = _top_level_anchors(document)
    cross = _find_anchor(anchors, "Cross", "Consultants")
    diagnosis = _find_anchor(anchors, "Diagnosis:")
    risk = _find_anchor(anchors, "Risk Factors")
    if diagnosis is None or _anchor_top(diagnosis) is None:
        return

    new_top = _anchor_top(diagnosis)
    if not has_cross_consultants and cross is not None and _anchor_top(cross) is not None:
        new_top = _anchor_top(cross) + CROSS_REMOVED_TOP_GAP_PT * EMU_PER_PT
        holder = _alternate_content(cross)
        if holder is None:
            holder = cross.getparent()  # w:drawing
        holder.getparent().remove(holder)

    _set_anchor_top(diagnosis, new_top)
    if risk is not None and _anchor_top(risk) is not None:
        _set_anchor_top(risk, new_top)


def _find_medication_table(document):
    for table in document.element.body.iter(qn("w:tbl")):
        first_row = table.find(qn("w:tr"))
        header_text = _paragraph_text(first_row).upper() if first_row is not None else ""
        if "MEDICATION" in header_text and "DOSAGE" in header_text:
            return table
    return None


def render_medication_note(document, note_lines):
    """Replace the template's fixed floating note with a note placed right under the medicine table.

    The template's note is a floating text box at a fixed offset sized for a full table, so it
    leaves a large gap once empty rows are removed. It is removed, and when the source has a note
    below the medications it is added as a borderless last row of the table instead.
    """
    body = document.element.body
    run_props = None

    for text_el in list(body.iter(qn("w:t"))):
        if MEDICATION_NOTE_TEMPLATE_TEXT not in (text_el.text or "").upper():
            continue
        if run_props is None:
            inner_run = text_el.getparent()
            found = inner_run.find(qn("w:rPr")) if inner_run is not None else None
            run_props = deepcopy(found) if found is not None else None

    # Remove the run in a body-level paragraph that carries the floating note text box.
    for paragraph in list(body.iterchildren(qn("w:p"))):
        for run in list(paragraph.iterchildren(qn("w:r"))):
            if MEDICATION_NOTE_TEMPLATE_TEXT in _paragraph_text(run).upper():
                paragraph.remove(run)

    note_lines = [line for line in (note_lines or []) if line.strip()]
    table = _find_medication_table(document)
    if not note_lines or table is None:
        return

    grid_cols = table.find(qn("w:tblGrid"))
    col_widths = [int(col.get(qn("w:w"), "0")) for col in grid_cols.iterchildren(qn("w:gridCol"))] if grid_cols is not None else []

    row = OxmlElement("w:tr")
    cell = OxmlElement("w:tc")
    tc_pr = OxmlElement("w:tcPr")
    tc_w = OxmlElement("w:tcW")
    tc_w.set(qn("w:w"), str(sum(col_widths) or 9000))
    tc_w.set(qn("w:type"), "dxa")
    tc_pr.append(tc_w)
    if len(col_widths) > 1:
        span = OxmlElement("w:gridSpan")
        span.set(qn("w:val"), str(len(col_widths)))
        tc_pr.append(span)
    borders = OxmlElement("w:tcBorders")
    for side in ("top", "left", "bottom", "right"):
        border = OxmlElement(f"w:{side}")
        border.set(qn("w:val"), "nil")
        borders.append(border)
    tc_pr.append(borders)
    shading = OxmlElement("w:shd")
    shading.set(qn("w:val"), "clear")
    shading.set(qn("w:color"), "auto")
    shading.set(qn("w:fill"), "auto")
    tc_pr.append(shading)
    cell.append(tc_pr)

    for index, line in enumerate(note_lines):
        paragraph = OxmlElement("w:p")
        _set_paragraph_layout(
            paragraph,
            justify="left",
            space_before=MEDICATION_NOTE_GAP_TWIPS if index == 0 else 0,
        )
        paragraph.append(_make_text_run(line.upper(), run_props))
        cell.append(paragraph)

    row.append(cell)
    table.append(row)


NOTES_HEADING_TEXT = "Note & Instructions"
URGENT_HEADING_TEXT = "When And How To Obtain"
URGENT_INTRO_TEXT = "IF ANY EPISODE OF"


def _text_boxes_with(document, heading):
    """Every copy (modern text box + legacy fallback) of the text box containing heading."""
    boxes = []
    for txbx in document.element.body.iter(qn("w:txbxContent")):
        paragraphs = list(txbx.iterchildren(qn("w:p")))
        if any(heading in _paragraph_text(p) for p in paragraphs):
            boxes.append(txbx)
    return boxes


def _set_paragraph_text(paragraph, text):
    """Replace a paragraph's runs with one run carrying the first run's formatting."""
    runs = list(paragraph.iterchildren(qn("w:r")))
    run_props = None
    for run in runs:
        if (_paragraph_text(run) or "").strip():
            found = run.find(qn("w:rPr"))
            run_props = deepcopy(found) if found is not None else None
            break
    for child in list(paragraph):
        if child.tag != qn("w:pPr"):
            paragraph.remove(child)
    paragraph.append(_make_text_run(text, run_props))


def render_notes_box(document, notes):
    """Write the source's Note points (one paragraph each) into "Note & Instructions".

    Without notes the template's own note is kept. Returns the new paragraphs per box copy.
    """
    notes = [note.strip() for note in (notes or []) if note.strip()]
    groups = []
    if not notes:
        return groups
    for txbx in _text_boxes_with(document, NOTES_HEADING_TEXT):
        paragraphs = list(txbx.iterchildren(qn("w:p")))
        heading_index = next(i for i, p in enumerate(paragraphs) if NOTES_HEADING_TEXT in _paragraph_text(p))
        body = [p for p in paragraphs[heading_index + 1:] if _paragraph_text(p).strip()]
        if not body:
            continue
        prototype = body[0]
        anchor = paragraphs[heading_index]
        created = []
        for note in notes:
            paragraph = deepcopy(prototype)
            _set_paragraph_text(paragraph, note.upper())
            anchor.addnext(paragraph)
            anchor = paragraph
            created.append(paragraph)
        for old in body:
            txbx.remove(old)
        groups.append(created)
    return groups


def render_urgent_care_box(document, points):
    """Write the source's numbered urgent-care points into "When And How To Obtain".

    The template's numbered list is shortened or extended to the source's number of points
    (Word numbers them automatically). Without points the template's list is kept.
    """
    points = [NUMBERED_POINT_RE.sub(r"\g<text>", point).strip(" .") for point in (points or [])]
    points = [point for point in points if point]
    groups = []
    if not points:
        return groups
    for txbx in _text_boxes_with(document, URGENT_HEADING_TEXT):
        numbered = [
            p for p in txbx.iterchildren(qn("w:p"))
            if p.find(qn("w:pPr")) is not None and p.find(qn("w:pPr")).find(qn("w:numPr")) is not None
        ]
        if not numbered:
            continue
        prototype = numbered[0]
        anchor = numbered[-1]
        created = []
        for point in points:
            paragraph = deepcopy(prototype)
            _set_paragraph_text(paragraph, point.upper())
            anchor.addnext(paragraph)
            anchor = paragraph
            created.append(paragraph)
        for old in numbered:
            txbx.remove(old)
        groups.append(created)
    return groups


CELL_GAP_INSIDE_EIGHTHS = 14  # 1.75pt white line between cells (Word's 2 x 0.9pt cell spacing)
CELL_GAP_OUTSIDE_EIGHTHS = 7  # 0.9pt around the table


def replace_cell_spacing_with_borders(document):
    """Draw the medicines table's white gaps as white borders instead of "cell spacing".

    LibreOffice ignores cell spacing: the white lines disappear and text runs into the next
    column. White borders of the same width look the same in Word and in LibreOffice.
    """
    table = _find_medication_table(document)
    if table is None:
        return
    tbl_pr = table.find(qn("w:tblPr"))
    if tbl_pr is None or tbl_pr.find(qn("w:tblCellSpacing")) is None:
        return
    for spacing in list(table.iter(qn("w:tblCellSpacing"))):
        spacing.getparent().remove(spacing)

    borders = OxmlElement("w:tblBorders")
    for side in ("top", "left", "bottom", "right", "insideH", "insideV"):
        border = OxmlElement(f"w:{side}")
        border.set(qn("w:val"), "single")
        size = CELL_GAP_INSIDE_EIGHTHS if side.startswith("inside") else CELL_GAP_OUTSIDE_EIGHTHS
        border.set(qn("w:sz"), str(size))
        border.set(qn("w:space"), "0")
        border.set(qn("w:color"), "FFFFFF")
        borders.append(border)
    # Schema order: ... tblW, jc, tblCellSpacing, tblInd, tblBorders, shd, tblLayout, tblCellMar, tblLook
    anchor = None
    for tag in ("w:tblInd", "w:jc", "w:tblW", "w:tblpPr", "w:tblStyle"):
        anchor = tbl_pr.find(qn(tag))
        if anchor is not None:
            break
    if anchor is not None:
        anchor.addnext(borders)
    else:
        tbl_pr.insert(0, borders)

    # The cell widths left out the cell spacing; without it Word would draw the table narrower
    # than before. Give every cell its full column width from the grid (what LibreOffice uses).
    grid = [column.get(qn("w:w")) for column in table.iter(qn("w:gridCol"))]
    for row in table.iterchildren(qn("w:tr")):
        cells = row.findall(qn("w:tc"))
        if len(cells) != len(grid) or any(cell.find(f"{qn('w:tcPr')}/{qn('w:gridSpan')}") is not None for cell in cells):
            continue
        for cell, width in zip(cells, grid):
            tc_w = cell.find(f"{qn('w:tcPr')}/{qn('w:tcW')}")
            if tc_w is not None and width and tc_w.get(qn("w:type")) == "dxa":
                tc_w.set(qn("w:w"), width)

    # Cell-level "no border" overrides would hide the white lines.
    for cell_borders in list(table.iter(qn("w:tcBorders"))):
        cell_borders.getparent().remove(cell_borders)


def left_align_medication_times(document):
    """The template right-aligns the "time of the medicine" cells; align them like the others."""
    table = _find_medication_table(document)
    if table is None:
        return
    for row in list(table.iterchildren(qn("w:tr")))[1:]:
        cells = row.findall(qn("w:tc"))
        if len(cells) < 2:
            continue
        for paragraph in cells[-1].iterchildren(qn("w:p")):
            for jc in paragraph.iter(qn("w:jc")):
                if jc.get(qn("w:val")) in ("right", "end", "center"):
                    jc.set(qn("w:val"), "left")


def _is_blank_paragraph(element):
    if element.tag != qn("w:p"):
        return False
    if element.find(f".//{qn('w:drawing')}") is not None or element.find(f".//{qn('w:pict')}") is not None:
        return False
    if element.find(f".//{qn('w:sectPr')}") is not None or element.find(f".//{qn('w:br')}") is not None:
        return False
    if element.find(f".//{{{MC_NS}}}AlternateContent") is not None:
        return False
    return not _paragraph_text(element).strip()


def remove_trailing_blank_paragraphs(document):
    """Drop empty lines at the very end of the report.

    Some templates have many empty lines after the signature; they spill onto an extra, blank
    last page (carrying only the footer). Framed paragraphs (the pinned website text) stay.
    """
    body = document.element.body
    for element in reversed(list(body)):
        if element.tag == qn("w:sectPr"):
            continue
        if element.tag == qn("w:p") and element.find(f".//{qn('w:framePr')}") is not None:
            continue
        if not _is_blank_paragraph(element):
            break
        body.remove(element)


WRAP_TAGS = ("wrapSquare", "wrapTopAndBottom", "wrapTight", "wrapThrough", "wrapNone")
TITLE_EXTRA_ROOM_TWIPS = 80  # 4pt: Word fits the title with <1pt to spare, LibreOffice wraps it


def normalize_layout_for_all_renderers(document):
    """Small template adjustments so Word (any version) and LibreOffice lay pages out the same.

    * Boxes pinned to a fixed page position no longer push text away. They are decoration over
      empty spacer lines anyway, but LibreOffice pushes the very paragraph they are anchored to
      onto the next page, taking every box on that page with it.
    * The "DISCHARGE SUMMARY" title gets a few points more room so it never wraps.
    """
    body = document.element.body
    for anchor in body.iter(f"{{{WP_NS}}}anchor"):
        if any(ancestor.tag == f"{{{WP_NS}}}anchor" for ancestor in anchor.iterancestors()):
            continue
        pos_v = anchor.find(f"{{{WP_NS}}}positionV")
        wrap = next((child for child in anchor if child.tag.split("}")[1] in WRAP_TAGS), None)
        if pos_v is None or wrap is None:
            continue
        if pos_v.get("relativeFrom") == "page":
            if wrap.tag != f"{{{WP_NS}}}wrapNone":
                wrap.addprevious(OxmlElement("wp:wrapNone"))
                anchor.remove(wrap)
        elif wrap.tag in (f"{{{WP_NS}}}wrapSquare", f"{{{WP_NS}}}wrapTight", f"{{{WP_NS}}}wrapThrough"):
            # Boxes that move with the text (e.g. Course) must push what follows *below* them.
            # Word does that for these near full-width boxes; LibreOffice slides text up beside
            # or under them. "Top and bottom" wrapping means the same thing to both.
            extent = anchor.find(f"{{{WP_NS}}}extent")
            if extent is not None and int(extent.get("cx", "0")) >= 400 * EMU_PER_PT:
                # If the box's paragraph ends the page (a page-starting section break follows),
                # there is nothing to push down: keep it in front of text, otherwise LibreOffice
                # may move a tall box to the next page and leave a blank page behind.
                holder = anchor
                while holder is not None and holder.getparent() is not body:
                    holder = holder.getparent()
                sect = holder.find(f"{qn('w:pPr')}/{qn('w:sectPr')}") if holder is not None else None
                sect_type = sect.find(qn("w:type")) if sect is not None else None
                ends_page = sect is not None and (sect_type is None or sect_type.get(qn("w:val")) != "continuous")
                # ...but only when the box also starts its page (just empty lines since the last
                # page break). Otherwise its own height is what moves it to a new page.
                starts_page = ends_page and _only_blank_since_page_break(holder)
                if ends_page and not starts_page and int(extent.get("cy", "0")) >= 400 * EMU_PER_PT:
                    # A full-page box (custom Course) that only reaches its own page because it
                    # is too tall for the previous one: make that page break explicit. Word puts
                    # the box's paragraph at the very top of the new page; the blank spacer lines
                    # before it are invisible filler that would otherwise spill onto a page of
                    # their own, so they are removed.
                    previous = holder.getprevious()
                    while previous is not None and _is_blank_paragraph(previous):
                        before = previous.getprevious()
                        previous.getparent().remove(previous)
                        previous = before
                    _add_page_break_before(holder)
                    starts_page = True
                replacement = OxmlElement("wp:wrapNone" if starts_page else "wp:wrapTopAndBottom")
                wrap.addprevious(replacement)
                anchor.remove(wrap)

    _fix_consultant_line_breaks(body)
    _fix_signature_line_breaks(body)
    _relax_two_column_header(body)
    _match_header_line_heights(document, body)
    _complete_underlines(document)

    for paragraph in body.iterchildren(qn("w:p")):
        p_pr = paragraph.find(qn("w:pPr"))
        style = p_pr.find(qn("w:pStyle")) if p_pr is not None else None
        if style is None or style.get(qn("w:val")) != "Title":
            continue
        ind = p_pr.find(qn("w:ind"))
        if ind is None:
            # Title style indent (ind left 2020) comes from the style; override it here.
            styles = document.styles.element
            title_style = styles.find(f"{qn('w:style')}[@{qn('w:styleId')}='Title']")
            style_ind = title_style.find(f"{qn('w:pPr')}/{qn('w:ind')}") if title_style is not None else None
            left = int(style_ind.get(qn("w:left"), "0")) if style_ind is not None else 0
            ind = OxmlElement("w:ind")
            ind.set(qn("w:left"), str(max(0, left - TITLE_EXTRA_ROOM_TWIPS)))
            # schema order inside pPr: pStyle ... spacing, ind ... rPr
            r_pr = p_pr.find(qn("w:rPr"))
            if r_pr is not None:
                r_pr.addprevious(ind)
            else:
                p_pr.append(ind)


def _add_page_break_before(paragraph):
    p_pr = paragraph.find(qn("w:pPr"))
    if p_pr is None:
        p_pr = OxmlElement("w:pPr")
        paragraph.insert(0, p_pr)
    if p_pr.find(qn("w:pageBreakBefore")) is not None:
        return
    page_break = OxmlElement("w:pageBreakBefore")
    for tag in ("w:keepLines", "w:keepNext", "w:pStyle"):
        anchor = p_pr.find(qn(tag))
        if anchor is not None:
            anchor.addnext(page_break)
            return
    p_pr.insert(0, page_break)


def _only_blank_since_page_break(paragraph):
    """True when every paragraph between the previous page-starting break and this one is empty."""
    previous = paragraph.getprevious()
    while previous is not None:
        if previous.tag == qn("w:p"):
            sect = previous.find(f"{qn('w:pPr')}/{qn('w:sectPr')}")
            if sect is not None:
                sect_type = sect.find(qn("w:type"))
                if sect_type is None or sect_type.get(qn("w:val")) != "continuous":
                    return True
            if previous.find(f".//{qn('w:br')}[@{qn('w:type')}='page']") is not None:
                return True
            has_drawing = previous.find(f".//{qn('w:drawing')}") is not None or previous.find(f".//{qn('w:pict')}") is not None
            if "".join(t.text or "" for t in previous.iter(qn("w:t"))).strip() or has_drawing:
                return False
        elif previous.tag == qn("w:tbl"):
            return False
        previous = previous.getprevious()
    return True


def _set_right_indent(paragraph, twips):
    p_pr = paragraph.find(qn("w:pPr"))
    ind = p_pr.find(qn("w:ind")) if p_pr is not None else None
    if ind is not None:
        ind.set(qn("w:right"), str(twips))


def _fix_consultant_line_breaks(body):
    """One doctor per line by explicit line breaks, not by squeezing text with a right indent.

    In the Consultants box two doctors share a paragraph and the line only breaks between them
    because a large right indent forces the wrap. Any renderer that measures text slightly
    differently breaks it elsewhere (e.g. "(CTVS)" falling onto its own line).
    """
    for txbx in body.iter(qn("w:txbxContent")):
        for paragraph in txbx.iterchildren(qn("w:p")):
            doctor_runs = [
                run for run in paragraph.iterchildren(qn("w:r"))
                if "".join(t.text or "" for t in run.iter(qn("w:t"))).strip().startswith("Dr.")
            ]
            if not doctor_runs:
                continue
            if len(doctor_runs) < 2:
                # a single doctor on the line: just stop the indent from squeezing it
                _set_right_indent(paragraph, 0)
                continue
            for run in doctor_runs[1:]:
                # drop the space run right before the name, then break the line
                previous = run.getprevious()
                while previous is not None and previous.tag != qn("w:r"):
                    previous = previous.getprevious()
                if previous is not None and not "".join(t.text or "" for t in previous.iter(qn("w:t"))).strip():
                    previous.getparent().remove(previous)
                first_text = run.find(qn("w:t"))
                br = OxmlElement("w:br")
                if first_text is not None:
                    first_text.addprevious(br)
                else:
                    run.append(br)
            _set_right_indent(paragraph, 0)


def _fix_signature_line_breaks(body):
    """'Created By ... / Modified By ...' share a paragraph that only breaks via a right indent."""
    for paragraph in body.iterchildren(qn("w:p")):
        runs = list(paragraph.iterchildren(qn("w:r")))
        texts = ["".join(t.text or "" for t in run.iter(qn("w:t"))) for run in runs]
        if not any(text.strip().startswith("Created") for text in texts):
            continue
        for run, text in zip(runs, texts):
            t_el = run.find(qn("w:t"))
            position = text.find("Modified")
            if position > 0 and t_el is not None and len(run.findall(qn("w:t"))) == 1:
                # "DOCTOR Modified " in one piece of text: break the line inside it
                before, after = text[:position].rstrip(), text[position:]
                t_el.text = before
                br = OxmlElement("w:br")
                t_el.addnext(br)
                new_t = OxmlElement("w:t")
                new_t.set("{http://www.w3.org/XML/1998/namespace}space", "preserve")
                new_t.text = after
                br.addnext(new_t)
                _set_right_indent(paragraph, -2000)
                break
            if text.strip().startswith("Modified"):
                previous = run.getprevious()
                if previous is not None and previous.tag == qn("w:r") and not "".join(
                    t.text or "" for t in previous.iter(qn("w:t"))
                ).strip() and previous.find(qn("w:tab")) is None:
                    previous.getparent().remove(previous)
                first_text = run.find(qn("w:t"))
                br = OxmlElement("w:br")
                (first_text.addprevious(br) if first_text is not None else run.append(br))
                # The block sits in a narrow column next to a wide empty gap; let the lines use
                # some of that gap so "DUTY DOCTOR" never wraps.
                _set_right_indent(paragraph, -2000)
                break


def _complete_underlines(document):
    """Underlines that set only a colour inherit their style's line type in Word but not in
    LibreOffice; write the line type out explicitly."""
    styles = {}
    try:
        for style in document.styles.element.iterchildren(qn("w:style")):
            styles[style.get(qn("w:styleId"))] = style
    except Exception:
        return

    def style_underline(style_id, seen=()):
        style = styles.get(style_id)
        if style is None or style_id in seen:
            return None
        u = style.find(f"{qn('w:rPr')}/{qn('w:u')}")
        if u is not None and u.get(qn("w:val")):
            return u.get(qn("w:val"))
        based = style.find(qn("w:basedOn"))
        return style_underline(based.get(qn("w:val")), seen + (style_id,)) if based is not None else None

    for paragraph in document.element.body.iter(qn("w:p")):
        style_el = paragraph.find(f"{qn('w:pPr')}/{qn('w:pStyle')}")
        inherited = style_underline(style_el.get(qn("w:val"))) if style_el is not None else None
        for u in paragraph.iterfind(f"{qn('w:r')}/{qn('w:rPr')}/{qn('w:u')}"):
            if not u.get(qn("w:val")):
                u.set(qn("w:val"), inherited or "single")


def _two_column_header_paragraphs(body):
    """Body paragraphs of the page-1 patient details header (the first two-column section)."""
    children = list(body)
    for index, element in enumerate(children):
        sect = element.find(f"{qn('w:pPr')}/{qn('w:sectPr')}") if element.tag == qn("w:p") else None
        cols = sect.find(qn("w:cols")) if sect is not None else None
        if cols is None or cols.get(qn("w:num")) != "2":
            continue
        # paragraphs of this section run back to the previous section break
        start = index
        while start > 0:
            prev = children[start - 1]
            if prev.tag == qn("w:p") and prev.find(f"{qn('w:pPr')}/{qn('w:sectPr')}") is not None:
                break
            start -= 1
        return [paragraph for paragraph in children[start:index + 1] if paragraph.tag == qn("w:p")]
    return []


def _relax_two_column_header(body):
    """Right-hand patient details column: no positive right indents (they make lines wrap)."""
    for paragraph in _two_column_header_paragraphs(body):
        ind = paragraph.find(f"{qn('w:pPr')}/{qn('w:ind')}")
        if ind is not None and int(ind.get(qn("w:right"), "0") or 0) > 0:
            ind.set(qn("w:right"), "0")


CONSULTANT_LINE_TWIPS = 310  # 15.5pt: Word's own spacing of the consultant names, within ~2pt


def _set_spacing(paragraph, **values):
    p_pr = paragraph.find(qn("w:pPr"))
    if p_pr is None:
        p_pr = OxmlElement("w:pPr")
        paragraph.insert(0, p_pr)
    spacing = p_pr.find(qn("w:spacing"))
    if spacing is None:
        spacing = OxmlElement("w:spacing")
        # Schema order: pStyle, keepNext, keepLines, pageBreakBefore, ..., spacing, ind, ..., rPr
        following = next(
            (p_pr.find(qn(tag)) for tag in ("w:ind", "w:contextualSpacing", "w:jc", "w:rPr") if p_pr.find(qn(tag)) is not None),
            None,
        )
        if following is not None:
            following.addprevious(spacing)
        else:
            p_pr.append(spacing)
    for key, value in values.items():
        spacing.set(qn(f"w:{key}"), str(value))


# Height of one line as a multiple of the font size, as Word computes it (hhea ascent + descent +
# line gap of the Windows fonts). The server's look-alike fonts or fallbacks can differ.
WORD_LINE_RATIO = {
    "tahoma": 1.2070,
    "times new roman": 1.1499,
    "arial": 1.1499,
    "lucida sans unicode": 1.5366,
    "consolas": 1.1709,
    "calibri": 1.2207,
    "calibri light": 1.2207,
    "cambria": 1.1724,
}
# Fonts the server has with exactly Word's line height (Wine Tahoma with corrected metrics,
# Liberation for Times/Arial, Carlito, Caladea). An empty line in one of these is already as
# tall as in Word, and fixing its height changes how Word wraps it around floating tables.
# (Empty lines that anchor floating pictures still differ in LibreOffice and keep the fix.)
SERVER_EXACT_FONTS = {"tahoma", "times new roman", "arial", "calibri", "calibri light", "cambria"}
# Part of the line height below the baseline (Windows descent / units per em).
WORD_DESCENT_RATIO = {
    "tahoma": 423 / 2048,
    "times new roman": 443 / 2048,
    "arial": 434 / 2048,
    "calibri": 512 / 2048,
}


def _inline_picture_line_height(paragraph, resolver, fonts):
    """Word's height of a one-line paragraph holding inline pictures: tallest picture + descent."""
    heights = [int(extent.get("cy", "0")) / EMU_PER_PT for extent in paragraph.iter(f"{{{WP_NS}}}inline")
               for extent in extent.iterchildren(f"{{{WP_NS}}}extent")]
    descents = [WORD_DESCENT_RATIO.get(font.lower()) for font, _, _ in fonts]
    ratios = [WORD_LINE_RATIO.get(font.lower()) for font, _, _ in fonts]
    if not heights or any(value is None for value in descents + ratios):
        return None
    picture = max(heights) + max(d * size for d, (_, size, _) in zip(descents, fonts))
    text = max(r * size for r, (_, size, _) in zip(ratios, fonts))
    return max(picture, text)


def _fix_line_heights(paragraph, resolver):
    """Give lines whose height LibreOffice computes differently Word's height as a fixed value.

    * Multiplied line spacing (e.g. 1.15, 1.67): Word puts the extra space above the text,
      LibreOffice below it, so everything positioned from such lines (header details, the
      Medicines banner and table) came out several points lower.
    * Empty spacer lines: their height comes from the font of the paragraph mark, and the server
      may not have that font (Lucida Sans Unicode) or has a look-alike with another line height.
      The many spacer lines above the signature added up to an 11pt difference.
    A fixed height of the same size is laid out identically by both; in Word nothing moves.
    """
    p_pr = paragraph.find(qn("w:pPr"))
    spacing = p_pr.find(qn("w:spacing")) if p_pr is not None else None
    rule = spacing.get(qn("w:lineRule"), "auto") if spacing is not None else "auto"
    line = int(spacing.get(qn("w:line"))) if spacing is not None and spacing.get(qn("w:line")) else 240
    if rule != "auto" or p_pr is None:
        return
    if any(br.get(qn("w:type")) in ("page", "column") for br in paragraph.iter(qn("w:br"))):
        return
    if paragraph.find(f".//{{{WP_NS}}}inline") is not None:
        # Logo / icon lines: LibreOffice adds ~2pt more below a picture than Word does.
        if line != 240 or paragraph.find(f".//{qn('w:br')}") is not None:
            return
        text_runs = [run for run in paragraph.iterchildren(qn("w:r")) if run.find(qn("w:t")) is not None]
        fonts = [resolver.run_props(paragraph, run.find(qn("w:rPr"))) for run in text_runs]
        fonts.append(resolver.run_props(paragraph, p_pr.find(qn("w:rPr"))))
        if _paragraph_text(paragraph).strip():
            return  # text beside the picture could wrap onto a second line
        height = _inline_picture_line_height(paragraph, resolver, fonts)
        if height is not None:
            _set_spacing(paragraph, line=int(round(height * 20)), lineRule="exact")
        return
    if paragraph.find(f".//{qn('w:framePr')}") is not None or paragraph.find(f".//{qn('w:fldChar')}") is not None:
        return
    runs = [
        run for run in paragraph.iterchildren(qn("w:r"))
        if "".join(t.text or "" for t in run.iterchildren(qn("w:t"))).strip()
    ]
    if runs:
        if line == 240:
            return  # single-spaced text: the look-alike fonts already give Word's height
        fonts = [resolver.run_props(paragraph, run.find(qn("w:rPr"))) for run in runs]
    else:
        if any(t.text for t in paragraph.iter(qn("w:t"))) and paragraph.find(f".//{qn('w:txbxContent')}") is None:
            return  # only spaces: keep as is
        fonts = [resolver.run_props(paragraph, p_pr.find(qn("w:rPr")))]
        holds_shapes = paragraph.find(f".//{{{WP_NS}}}anchor") is not None or paragraph.find(f".//{qn('w:pict')}") is not None
        if fonts[0][0].lower() in SERVER_EXACT_FONTS and not holds_shapes:
            return
    ratios = [WORD_LINE_RATIO.get(font.lower()) for font, _, _ in fonts]
    if any(ratio is None for ratio in ratios):
        return
    height = max(ratio * size for ratio, (_, size, _) in zip(ratios, fonts))
    _set_spacing(paragraph, line=int(round(line / 240 * height * 20)), lineRule="exact")


def _split_leading_column_break(paragraph, resolver):
    """A line that starts with a column break and has space before (the signature's doctor name).

    Word keeps that space above the text at the top of the next column; LibreOffice drops it, so
    the doctor's name and everything after it sat 6-8pt higher. The break moves to a line of its
    own whose fixed height is that space; both programs lay that out the same way.
    """
    before = resolver.paragraph_props(paragraph).get("before")
    if not before or int(before) <= 0:
        return
    for run in paragraph.iterchildren(qn("w:r")):
        breaks = [child for child in run if child.tag == qn("w:br") and child.get(qn("w:type")) == "column"]
        content = [child for child in run if child.tag != qn("w:rPr")]
        if not breaks:
            if any(child.tag == qn("w:t") and (child.text or "").strip() for child in content):
                return  # text comes before any column break
            continue
        if content[0] is not breaks[0]:
            return
        column_break = breaks[0]
        run.remove(column_break)
        if not [child for child in run if child.tag != qn("w:rPr")]:
            paragraph.remove(run)
        holder = OxmlElement("w:p")
        holder.append(deepcopy(paragraph.find(qn("w:pPr"))))
        for sect in holder.iter(qn("w:sectPr")):
            sect.getparent().remove(sect)
        break_run = OxmlElement("w:r")
        break_run.append(column_break)
        holder.append(break_run)
        _set_spacing(holder, before=0, after=0, line=int(before), lineRule="exact")
        _set_spacing(paragraph, before=0)
        paragraph.addprevious(holder)
        return


def _match_header_line_heights(document, body):
    """Page-1 header: line positions that Word and LibreOffice compute the same way.

    * The title's "space before" opens the two-column header section. Word applies it to the left
      column only; LibreOffice moves both columns down, so the right-hand details sat 8pt below
      their icons. The space becomes an empty line of that height above the title instead.
    * Lines with multiplied spacing (e.g. 1.15) place their text differently inside the line; they
      get the same height as a fixed value.
    * Consultant names (raised text) get a fixed line height; LibreOffice made each line ~1pt taller.
    """
    paragraphs = _two_column_header_paragraphs(body)
    resolver = StyleResolver(document)
    if paragraphs:
        first = paragraphs[0]
        before = resolver.paragraph_props(first).get("before")
        if before and int(before) > 0 and _paragraph_text(first).strip():
            _set_spacing(first, before=0)
            spacer = OxmlElement("w:p")
            spacer_ppr = OxmlElement("w:pPr")
            spacing = OxmlElement("w:spacing")
            for key, value in (("before", "0"), ("after", "0"), ("line", str(max(20, int(before)))), ("lineRule", "exact")):
                spacing.set(qn(f"w:{key}"), value)
            spacer_ppr.append(spacing)
            spacer_rpr = OxmlElement("w:rPr")
            size = OxmlElement("w:sz")
            size.set(qn("w:val"), "2")
            spacer_rpr.append(size)
            spacer_ppr.append(spacer_rpr)
            spacer.append(spacer_ppr)
            first.addprevious(spacer)

    for paragraph in list(body.iterchildren(qn("w:p"))):
        _split_leading_column_break(paragraph, resolver)
    for paragraph in list(body.iterchildren(qn("w:p"))):
        _fix_line_heights(paragraph, resolver)

    # Footer text pinned in a frame: with a fixed frame width LibreOffice starts the text ~19pt
    # left of where Word does; a frame sized to its text is placed identically by both.
    for frame in body.iter(qn("w:framePr")):
        if frame.get(qn("w:hAnchor")) == "page" and frame.get(qn("w:x")) is not None:
            jc = frame.getparent().find(qn("w:jc"))
            if jc is None or jc.get(qn("w:val")) in ("left", "start"):
                frame.attrib.pop(qn("w:w"), None)

    for txbx in body.iter(qn("w:txbxContent")):
        paragraphs = list(txbx.iterchildren(qn("w:p")))
        if not paragraphs or not _paragraph_text(paragraphs[0]).strip().startswith("Consultants"):
            continue
        for paragraph in paragraphs[1:]:
            spacing = paragraph.find(f"{qn('w:pPr')}/{qn('w:spacing')}")
            if not _paragraph_text(paragraph).strip().startswith("Dr"):
                continue
            if spacing is not None and spacing.get(qn("w:line")):
                continue
            if paragraph.find(f".//{qn('w:br')}") is not None:
                continue  # several names in one paragraph: keep its natural spacing
            _set_spacing(paragraph, line=CONSULTANT_LINE_TWIPS, lineRule="exact")


def start_notes_on_new_page(document):
    """Replace the blank spacer lines after the medicines with a real page break.

    The template pushes the next page ("Note & Instructions") over with empty paragraphs. When
    the medicines page is full those spill onto their own page and leave a blank page behind.
    """
    table = _find_medication_table(document)
    if table is None:
        return
    element = table.getnext()
    # Keep the paragraphs that anchor the "Medicines" banner (and the old note box).
    while element is not None and element.tag == qn("w:p") and "Medicines" in "".join(
        t.text or "" for t in element.iter(qn("w:t"))
    ):
        element = element.getnext()

    spacers = []
    while element is not None and _is_blank_paragraph(element):
        spacers.append(element)
        element = element.getnext()
    if element is None or element.tag != qn("w:p") or not spacers:
        return

    p_pr = element.find(qn("w:pPr"))
    if p_pr is None:
        p_pr = OxmlElement("w:pPr")
        element.insert(0, p_pr)
    if p_pr.find(qn("w:pageBreakBefore")) is None:
        page_break = OxmlElement("w:pageBreakBefore")
        # Schema order: pStyle, keepNext, keepLines, pageBreakBefore, ...
        anchor = None
        for tag in ("w:keepLines", "w:keepNext", "w:pStyle"):
            anchor = p_pr.find(qn(tag))
            if anchor is not None:
                break
        if anchor is not None:
            anchor.addnext(page_break)
        else:
            p_pr.insert(0, page_break)

    for spacer in spacers:
        spacer.getparent().remove(spacer)


def remove_empty_medication_rows(document):
    """Drop medication table rows that have no medicine data (keeps header and filled rows)."""
    for table in document.element.body.iter(qn("w:tbl")):
        rows = [row for row in table.iterchildren(qn("w:tr"))]
        if not rows:
            continue
        header_text = _paragraph_text(rows[0]).upper()
        if "MEDICATION" not in header_text or "DOSAGE" not in header_text:
            continue

        for row in rows[1:]:
            cells = row.findall(qn("w:tc"))
            data_cells = cells[1:] if len(cells) > 1 else cells
            if not any(_paragraph_text(cell).strip() for cell in data_cells):
                table.remove(row)


def build_document_context(edited_data, max_meds):
    diagnosis = unique_preserve_order(edited_data.get("Diagnosis", []))
    combined_history = unique_preserve_order(
        edited_data.get("Riskfactors", []) + edited_data.get("PastHistory", [])
    )

    context = {
        "umr": edited_data.get("umr", ""),
        "name": edited_data.get("name", "").title(),
        "age": edited_data.get("age/gender", ""),
        "ad1": edited_data.get("ad1", "").title(),
        "ad2": edited_data.get("ad2", "").title(),
        "mob": edited_data.get("mob", ""),
        "admision": edited_data.get("admision_number", ""),
        "ward": edited_data.get("ward", "").upper(),
        "admit": format_display_date(edited_data.get("admission_date", "")),
        "discharge": format_display_date(edited_data.get("discharge_date", "")),
        "Diagnosis": DIAGNOSIS_MARKER,
        "ChiefComplaints": CHIEF_COMPLAINTS_MARKER,
        "Riskfactors": RISKFACTORS_MARKER,
        "Course": COURSE_MARKER,
        "TEMP": edited_data.get("Vitals", {}).get("TEMP", ""),
        "BP": edited_data.get("Vitals", {}).get("BP", ""),
        "PR": edited_data.get("Vitals", {}).get("PR", ""),
        "SPo2": edited_data.get("Vitals", {}).get("SPo2", ""),
        "RR": edited_data.get("Vitals", {}).get("RR", ""),
        "CVS": edited_data.get("Examination", {}).get("CVS", ""),
        "RS": edited_data.get("Examination", {}).get("RS", ""),
        "CNS": edited_data.get("Examination", {}).get("CNS", ""),
        "PA": edited_data.get("Examination", {}).get("PA", ""),
        "current_date": datetime.now().strftime("%d-%b-%Y"),
        "current_time": datetime.now().strftime("%I:%M %p"),
        "cross1": edited_data.get("cross1", ""),
        "cross2": edited_data.get("cross2", ""),
        "cross3": edited_data.get("cross3", ""),
        "cross4": edited_data.get("cross4", ""),
    }

    meds = edited_data.get("Medications") or []
    for index in range(max_meds):
        med = meds[index] if index < len(meds) else {}
        context[f"TAB{index + 1}"] = f"{med.get('form', '')} {med.get('name', '')}".strip()
        context[f"DOSAGE{index + 1}"] = med.get("dosage", "")
        context[f"FREQ{index + 1}"] = med.get("freq", "")
        context[f"TOM{index + 1}"] = med.get("time", "")

    return context


def validate_json_data(data):
    for field in ["name", "age/gender", "admission_date", "discharge_date"]:
        if not normalize_string(data.get(field)):
            raise ValueError(f"Missing required field: {field}")
    return True


@app.errorhandler(413)
def request_entity_too_large(_error):
    flash(f"File is too large. Maximum allowed size is {MAX_UPLOAD_MB}MB.", "danger")
    return redirect(url_for("home"))


@app.route("/health", methods=["GET"])
def health():
    try:
        import PIL  # noqa: F401

        pillow = True
    except ImportError:
        pillow = False
    return jsonify(
        {
            "status": "ok",
            "time": datetime.utcnow().isoformat() + "Z",
            # Setup checks for the PDF preview and the text-fitting measurements.
            "pdf_engine": available_engine() or "none (install LibreOffice)",
            "pillow_installed": pillow,
            "times_font_found": layout_fit_font_available("Times New Roman"),
        }
    )


@app.route("/", methods=["GET", "POST"])
def home():
    doctors = get_available_doctors()

    if request.method == "POST":
        selected_doctor = normalize_string(request.form.get("selected_doctor")).lower()
        template_type = normalize_string(request.form.get("template_type")).lower() or "default"

        if not selected_doctor:
            flash("Please select a doctor first", "warning")
            return render_template("index.html", doctors=doctors)

        template_path = get_template_path(selected_doctor, template_type)
        if not template_path:
            flash(f"Template not found for {selected_doctor} ({template_type})", "danger")
            return render_template("index.html", doctors=doctors)

        uploaded_file = request.files.get("pdf")
        if not uploaded_file or not uploaded_file.filename:
            flash("Please choose a PDF file first", "danger")
            return redirect(request.url)

        if not allowed_file(uploaded_file.filename):
            flash("Invalid file. Please upload a PDF.", "danger")
            return redirect(request.url)

        try:
            filename = secure_filename(uploaded_file.filename) or "upload.pdf"
            pdf_bytes = uploaded_file.read()
            if not pdf_bytes:
                raise ValueError("The uploaded PDF is empty")

            json_data = get_json_from_pdf(pdf_bytes, filename)
            flash("PDF processed successfully! Please review and edit before generating.", "success")
            return render_template(
                "edit_form.html",
                data=json_data,
                is_manual=False,
                template_path=str(template_path),
                selected_doctor=selected_doctor,
                template_type=template_type,
            )
        except Exception as exc:
            app.logger.error("Error processing PDF upload: %s", exc, exc_info=True)
            flash(f"Error processing PDF: {exc}", "danger")
            return redirect(request.url)

    return render_template("index.html", doctors=doctors)


@app.route("/manual", methods=["GET", "POST"])
def manual_entry():
    doctors = get_available_doctors()

    if request.method == "POST":
        selected_doctor = normalize_string(request.form.get("selected_doctor")).lower()
        template_type = normalize_string(request.form.get("template_type")).lower() or "default"

        if not selected_doctor:
            flash("Please select a doctor first", "warning")
            return render_template("index.html", doctors=doctors)

        template_path = get_template_path(selected_doctor, template_type)
        if not template_path:
            flash(f"Template not found for {selected_doctor} ({template_type})", "danger")
            return render_template("index.html", doctors=doctors)

        return render_template(
            "edit_form.html",
            data=empty_patient_data(),
            is_manual=True,
            template_path=str(template_path),
            selected_doctor=selected_doctor,
            template_type=template_type,
        )

    flash("Please select a doctor and template first", "info")
    return redirect(url_for("home"))


def edited_data_from_form(form, template_type):
    """Read the review form into normalized patient data (no validation)."""
    raw_json = form.get("json_data", "")
    session_data = normalize_json_data(json.loads(raw_json)) if raw_json else empty_patient_data()
    max_meds = get_max_medications(template_type)

    edited_data = {
        "umr": normalize_string(form.get("umr")) or session_data.get("umr", ""),
        "name": normalize_string(form.get("name")) or session_data.get("name", ""),
        "age/gender": normalize_string(form.get("age_gender")) or session_data.get("age/gender", ""),
        "ad1": normalize_string(form.get("ad1")) or session_data.get("ad1", ""),
        "ad2": normalize_string(form.get("ad2")) or session_data.get("ad2", ""),
        "mob": normalize_string(form.get("mob")) or session_data.get("mob", ""),
        "admision_number": normalize_string(form.get("admision_number")) or session_data.get("admision_number", ""),
        "ward": normalize_string(form.get("ward")) or session_data.get("ward", ""),
        "admission_date": normalize_string(form.get("admission_date")) or session_data.get("admission_date", ""),
        "discharge_date": normalize_string(form.get("discharge_date")) or session_data.get("discharge_date", ""),
        "Diagnosis": parse_multiline(form.get("Diagnosis")),
        "Riskfactors": parse_multiline(form.get("Riskfactors")),
        "PastHistory": parse_multiline(form.get("PastHistory")),
        "ChiefComplaints": normalize_string(form.get("ChiefComplaints")),
        "Course": parse_course_text(form.get("Course")),
        "Vitals": {key: normalize_string(form.get(key)) for key in ("TEMP", "PR", "BP", "SPo2", "RR")},
        "Examination": {key: normalize_string(form.get(key)) for key in ("CVS", "RS", "CNS", "PA")},
        "Medications": [],
        "MedicationNotes": parse_multiline(form.get("MedicationNotes")),
        "Notes": parse_multiline(form.get("Notes")),
        "UrgentCare": parse_multiline(form.get("UrgentCare")),
        "cross1": normalize_string(form.get("cross1")),
        "cross2": normalize_string(form.get("cross2")),
        "cross3": normalize_string(form.get("cross3")),
        "cross4": normalize_string(form.get("cross4")),
    }

    for index in range(1, max_meds + 1):
        medication = {
            "form": normalize_string(form.get(f"TAB{index}_form")).upper(),
            "name": normalize_string(form.get(f"TAB{index}_name")),
            "dosage": normalize_string(form.get(f"DOSAGE{index}")),
            "freq": normalize_string(form.get(f"FREQ{index}")),
            "time": normalize_string(form.get(f"TOM{index}")),
        }
        if any(medication.values()):
            edited_data["Medications"].append(medication)

    return normalize_json_data(edited_data)


def build_report_docx(edited_data, selected_doctor, template_type, posted_template_path=None):
    """Render the discharge summary. Returns (docx bytes, base file name without extension)."""
    template_path = get_template_path(selected_doctor, template_type) or resolve_posted_template_path(
        posted_template_path
    )
    if not template_path:
        raise FileNotFoundError("Selected Word template was not found")

    max_meds = get_max_medications(template_type)
    context = build_document_context(edited_data, max_meds)
    doc = DocxTemplate(str(template_path))
    doc.render(context)
    rendered = {
        "course": render_course_block(doc.docx, clean_course_items(edited_data.get("Course", []))),
        "chief_complaints": render_course_block(
            doc.docx,
            [clean_chief_complaints(edited_data.get("ChiefComplaints", ""))],
            marker=CHIEF_COMPLAINTS_MARKER,
            # The text box is wider than its rounded background; keep an even margin on the right.
            right_indent=CHIEF_COMPLAINTS_RIGHT_INDENT_TWIPS,
        ),
        "diagnosis": render_course_block(
            doc.docx,
            unique_preserve_order(edited_data.get("Diagnosis", [])),
            marker=DIAGNOSIS_MARKER,
            justify="left",
            paragraph_gap=LIST_ITEM_GAP_TWIPS,
            indent=LIST_BOX_INDENT,
        ),
        "riskfactors": render_course_block(
            doc.docx,
            unique_preserve_order(edited_data.get("Riskfactors", []) + edited_data.get("PastHistory", [])),
            marker=RISKFACTORS_MARKER,
            justify="left",
            paragraph_gap=LIST_ITEM_GAP_TWIPS,
            indent=LIST_BOX_INDENT,
        ),
    }
    rendered["notes"] = render_notes_box(doc.docx, edited_data.get("Notes", []))
    rendered["urgent_care"] = render_urgent_care_box(doc.docx, edited_data.get("UrgentCare", []))
    arrange_cross_consultation_box(doc.docx, any(edited_data.get(f"cross{index}") for index in range(1, 5)))
    remove_empty_medication_rows(doc.docx)
    left_align_medication_times(doc.docx)
    replace_cell_spacing_with_borders(doc.docx)
    render_medication_note(doc.docx, edited_data.get("MedicationNotes", []))
    start_notes_on_new_page(doc.docx)
    remove_trailing_blank_paragraphs(doc.docx)
    normalize_layout_for_all_renderers(doc.docx)
    fit_report_boxes(doc.docx, rendered, medication_table=_find_medication_table(doc.docx))

    output_buffer = BytesIO()
    doc.save(output_buffer)

    patient_slug = re.sub(r"[^A-Za-z0-9]+", "_", context["name"]).strip("_") or "Patient"
    base_name = f"Discharge_{patient_slug}_{datetime.now().strftime('%Y%m%d_%H%M%S')}"
    return output_buffer.getvalue(), base_name


@app.route("/preview", methods=["POST"])
def preview():
    """Live preview for the review screen: the exact report as a PDF (shown inline)."""
    selected_doctor = normalize_string(request.form.get("selected_doctor")).lower()
    template_type = normalize_string(request.form.get("template_type")).lower() or "default"
    try:
        edited_data = edited_data_from_form(request.form, template_type)
        docx_bytes, _ = build_report_docx(
            edited_data, selected_doctor, template_type, request.form.get("template_path")
        )
        pdf_bytes = docx_to_pdf(docx_bytes)
    except ConversionUnavailable as exc:
        return jsonify({"error": str(exc), "unavailable": True}), 503
    except Exception as exc:
        app.logger.error("Preview failed: %s", exc, exc_info=True)
        return jsonify({"error": f"Preview failed: {exc}"}), 500

    response = send_file(BytesIO(pdf_bytes), mimetype="application/pdf", as_attachment=False)
    response.headers["Cache-Control"] = "no-store"
    return response


@app.route("/review", methods=["GET", "POST"])
def review():
    if request.method == "GET":
        flash("No data to review. Please upload a PDF first.", "warning")
        return redirect(url_for("home"))

    raw_json = request.form.get("json_data", "")
    selected_doctor = normalize_string(request.form.get("selected_doctor")).lower()
    template_type = normalize_string(request.form.get("template_type")).lower() or "default"
    is_manual = normalize_string(request.form.get("is_manual")).lower() == "true"
    output_format = "pdf" if normalize_string(request.form.get("output")).lower() == "pdf" else "docx"

    try:
        if not raw_json:
            flash("Data expired. Please start again.", "warning")
            return redirect(url_for("home"))

        edited_data = edited_data_from_form(request.form, template_type)
        validate_json_data(edited_data)
        docx_bytes, base_name = build_report_docx(
            edited_data, selected_doctor, template_type, request.form.get("template_path")
        )

        if output_format == "pdf":
            payload, filename, mimetype = docx_to_pdf(docx_bytes), f"{base_name}.pdf", "application/pdf"
        else:
            payload, filename = docx_bytes, f"{base_name}.docx"
            mimetype = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"

        response = send_file(BytesIO(payload), as_attachment=True, download_name=filename, mimetype=mimetype)
        # Lets the page know the download started so it can re-enable the download buttons.
        download_token = re.sub(r"[^A-Za-z0-9_-]", "", request.form.get("download_token", ""))[:64]
        if download_token:
            response.set_cookie("download_token", download_token, max_age=120, path="/", samesite="Lax")
        return response
    except Exception as exc:
        app.logger.error("Error generating document: %s", exc, exc_info=True)
        flash(f"Error during generation: {exc}", "danger")

        try:
            fallback_data = normalize_json_data(edited_data if "edited_data" in locals() else json.loads(raw_json))
        except Exception:
            fallback_data = empty_patient_data()

        return render_template(
            "edit_form.html",
            data=fallback_data,
            is_manual=is_manual,
            template_path=str(resolve_posted_template_path(request.form.get("template_path")) or ""),
            selected_doctor=selected_doctor,
            template_type=template_type,
        )


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", "8000")), debug=False)
