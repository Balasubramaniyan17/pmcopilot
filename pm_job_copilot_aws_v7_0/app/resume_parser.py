import io
import re
import zipfile
import xml.etree.ElementTree as ET
from typing import Dict, Any, List, Optional

NL = chr(10)

STRICT_SECTION_HEADERS = {
    "summary": "SUMMARY",
    "professional summary": "PROFESSIONAL SUMMARY",
    "executive summary": "EXECUTIVE SUMMARY",
    "profile": "PROFILE",
    "technical skills": "TECHNICAL SKILLS",
    "skills": "TECHNICAL SKILLS",
    "core competencies": "CORE COMPETENCIES",
    "work experience": "WORK EXPERIENCE",
    "professional experience": "WORK EXPERIENCE",
    "experience": "WORK EXPERIENCE",
    "employment": "WORK EXPERIENCE",
    "employment history": "WORK EXPERIENCE",
    "projects": "PROJECTS",
    "selected projects": "PROJECTS",
    "key projects": "PROJECTS",
    "academic projects": "PROJECTS",
    "personal projects": "PROJECTS",
    "education": "EDUCATION",
    "academic background": "EDUCATION",
    "certifications": "CERTIFICATIONS",
    "achievements": "ACHIEVEMENTS",
    "honors": "HONORS & AWARDS",
    "leadership": "LEADERSHIP",
}

DATE_RANGE_PATTERN = re.compile(
    r"\b((?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|Jul(?:y)?|Aug(?:ust)?|"
    r"Sep(?:tember)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)?\.?\s*(?:199\d|200\d|201\d|202\d)\s*"
    r"(?:[-–—]|\bto\b)\s*"
    r"(?:Present|Current|(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|Jul(?:y)?|"
    r"Aug(?:ust)?|Sep(?:tember)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)?\.?\s*(?:199\d|200\d|201\d|202\d)))",
    re.IGNORECASE,
)

def is_dynamic_role_or_project_header(line: str) -> bool:
    """
    Universal detector for ANY role/company/date header or project/degree header in ANY uploaded resume.
    Works for any company name, any role title, and any year range (e.g. 2017 - 2019, May 2020 - Mar 2025, Present).
    """
    s = (line or "").strip()
    if not s or len(s) > 130:
        return False
    # Action bullets almost always end with a period and have >12 words
    if s.endswith(".") and "|" not in s and not DATE_RANGE_PATTERN.search(s):
        return False
    # Any line with pipe separators like "Role | Company | Date" or "Project Title | Tech Stack"
    if "|" in s and len(s) < 125 and not s.endswith("."):
        return True
    # Any line containing a date range (e.g. "2017 - 2019", "Feb 2023 - Jun 2023", "Jan 2026 - Present")
    if DATE_RANGE_PATTERN.search(s) and len(s) < 115 and not s.endswith("."):
        return True
    # Degree lines
    if re.match(r"^(Master of|Bachelor of|M\.S\.|B\.S\.|B\.Tech|M\.Tech|Ph\.D\.|MBA)\b", s, re.IGNORECASE) and len(s) < 120:
        return True
    return False

def reflow_word_per_line_pdf_text(raw_text: str) -> str:
    """
    Reflows PDF text even if pypdf emitted 1 word per line, while preserving normal line-broken PDFs verbatim!
    Works dynamically for ANY company names, role titles, and dates (including 2010s and 2020s).
    """
    if not raw_text:
        return ""
    raw_lines = [ln.strip() for ln in raw_text.splitlines() if ln.strip()]
    if not raw_lines:
        return ""

    short_lines = sum(1 for ln in raw_lines if len(ln.split()) <= 2)
    is_fragmented = (len(raw_lines) > 25) and (short_lines / float(len(raw_lines)) > 0.40)

    if not is_fragmented:
        return NL.join(raw_lines)

    joined = " ".join(raw_lines)
    joined = re.sub(r"\s+", " ", joined).strip()

    for hdr in [
        "Technical Skills",
        "Work Experience",
        "Professional Experience",
        "Experience",
        "Education",
        "Projects",
        "Selected Projects",
        "Summary",
        "Professional Summary",
        "Certifications",
        "Achievements",
    ]:
        joined = re.sub(r"(?<!^)\b(" + re.escape(hdr) + r")\b", NL + r"\1" + NL, joined, flags=re.IGNORECASE)

    for cat in [
        "Programming Languages:",
        "AI & LLM:",
        "Experimentation:",
        "Product & Business Analytics:",
        "Machine Learning & NLP:",
        "Reporting:",
        "Languages:",
        "Frameworks:",
        "Databases:",
        "Tools:",
        "Cloud:",
    ]:
        joined = re.sub(r"(?<!^)\b(" + re.escape(cat) + r")", NL + r"\1", joined, flags=re.IGNORECASE)

    # Insert newline before bullet symbols
    joined = re.sub(r"\s*[•●▪]\s*", NL + "• ", joined)

    # Insert newline after any date range (e.g. "2017 - 2019", "January 2026 - Present", "May 2020 - Mar 2025")
    joined = DATE_RANGE_PATTERN.sub(r"\1" + NL, joined)

    # Insert newline after sentence-ending period if followed by a Role | Company | Date header or Degree header
    joined = re.sub(
        r"\.\s+([A-Z][A-Za-z0-9\s/&,-]{2,45}\s*\|\s*[A-Z][A-Za-z0-9\s.&,-]{1,45})",
        r"." + NL + r"\1",
        joined,
    )
    joined = re.sub(
        r"\.\s+((?:Master|Bachelor)\s+of\s+[A-Za-z\s&]+)",
        r"." + NL + r"\1",
        joined,
    )

    final_lines = [ln.strip() for ln in joined.splitlines() if ln.strip() and ln.strip() != "•"]
    return NL.join(final_lines)

def extract_text_from_bytes(filename: str, raw_bytes: bytes) -> str:
    fname = (filename or "").lower()
    if fname.endswith(".pdf"):
        try:
            import pypdfium2 as pdfium
            doc = pdfium.PdfDocument(raw_bytes)
            pages_text = []
            for page in doc:
                textpage = page.get_textpage()
                pages_text.append(textpage.get_text_range())
            combined = NL.join(pages_text).strip()
            if combined:
                return reflow_word_per_line_pdf_text(combined)
        except Exception:
            pass
        try:
            from pypdf import PdfReader
            reader = PdfReader(io.BytesIO(raw_bytes))
            pages = [p.extract_text() or "" for p in reader.pages]
            text = NL.join(pages).strip()
            if text:
                return reflow_word_per_line_pdf_text(text)
        except Exception:
            pass
    if fname.endswith(".docx"):
        try:
            with zipfile.ZipFile(io.BytesIO(raw_bytes)) as zf:
                xml_content = zf.read("word/document.xml")
            tree = ET.fromstring(xml_content)
            paragraphs = []
            for elem in tree.iter():
                if elem.tag.endswith("}p"):
                    texts = [t.text for t in elem.iter() if t.tag.endswith("}t") and t.text]
                    if texts:
                        paragraphs.append("".join(texts))
            if paragraphs:
                return NL.join(paragraphs)
        except Exception:
            pass
    try:
        decoded = raw_bytes.decode("utf-8", errors="ignore")
        return reflow_word_per_line_pdf_text(decoded)
    except Exception:
        return ""

def parse_uploaded_resume_structure(filename: str, raw_text: str, saved_path: str = "") -> Dict[str, Any]:
    reflowed_text = reflow_word_per_line_pdf_text(raw_text or "")
    cleaned_lines = [line.strip() for line in reflowed_text.splitlines() if line.strip()]

    email_m = re.search(r"[a-zA-Z0-9_.+-]+@[a-zA-Z0-9-]+\.[a-zA-Z0-9-.]+", reflowed_text)
    phone_m = re.search(r"(\+?1?[\s.-]?\(?\d{3}\)?[\s.-]?\d{3}[\s.-]?\d{4})", reflowed_text)
    li_m = re.search(r"(https?://(?:www\.)?linkedin\.com/in/[a-zA-Z0-9_-]+|(?:www\.)?linkedin\.com/in/[a-zA-Z0-9_-]+)", reflowed_text, re.IGNORECASE)
    gh_m = re.search(r"(https?://(?:www\.)?github\.com/[a-zA-Z0-9_-]+|(?:www\.)?github\.com/[a-zA-Z0-9_-]+)", reflowed_text, re.IGNORECASE)

    top_chunk = " ".join(cleaned_lines[:2]) if cleaned_lines else "Candidate"
    name_candidate = re.split(r"(\bData\s+Scientist\b|\bSan\s+Francisco\b|\||•|\(?\d{3}\)?|[a-zA-Z0-9_.+-]+@)", top_chunk, flags=re.IGNORECASE)[0].strip()
    if not name_candidate or len(name_candidate) < 3:
        name_candidate = cleaned_lines[0][:50] if cleaned_lines else "Candidate"

    name_parts = name_candidate.split()
    first_name = name_parts[0] if name_parts else ""
    last_name = name_parts[-1] if len(name_parts) > 1 else ""

    linkedin_url = li_m.group(1) if li_m else ""
    if linkedin_url and not linkedin_url.startswith("http"):
        linkedin_url = "https://" + linkedin_url
    github_url = gh_m.group(1) if gh_m else ""
    if github_url and not github_url.startswith("http"):
        github_url = "https://" + github_url

    loc_m = re.search(r"(San\s+Francisco,\s*(?:CA|California)|[A-Z][a-zA-Z\s.]+,\s*[A-Z]{2})", " ".join(cleaned_lines[:5]))
    location = loc_m.group(1).strip() if loc_m else "San Francisco, CA"

    contact = {
        "name": name_candidate,
        "first_name": first_name,
        "last_name": last_name,
        "email": email_m.group(0) if email_m else "",
        "phone": phone_m.group(1).strip() if phone_m else "",
        "linkedin": linkedin_url,
        "github": github_url,
        "location": location,
    }

    sections: List[Dict[str, Any]] = []
    current_section: Optional[Dict[str, Any]] = None

    for line in cleaned_lines:
        norm_key = re.sub(r"[^a-zA-Z\s&]", "", line).strip().lower()
        norm_key = re.sub(r"\s+", " ", norm_key)
        if norm_key in STRICT_SECTION_HEADERS:
            if current_section and current_section["lines"]:
                sections.append(current_section)
            current_section = {"heading": STRICT_SECTION_HEADERS[norm_key], "lines": []}
            continue

        if current_section is None:
            if any(x in line.lower() for x in ["@gmail", "linkedin.com", "github.com", "san francisco", name_candidate.lower()]):
                continue
            current_section = {"heading": "SUMMARY", "lines": []}

        cleaned_item = re.sub(r"^[•●▪\-*\s]+", "", line).strip()
        if cleaned_item:
            current_section["lines"].append(cleaned_item)

    if current_section and current_section["lines"]:
        sections.append(current_section)

    return {
        "has_resume": bool(sections or cleaned_lines),
        "filename": filename,
        "saved_path": saved_path,
        "raw_text": reflowed_text,
        "contact": contact,
        "sections": sections,
    }
