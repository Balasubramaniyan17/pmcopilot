import re
from pathlib import Path
from typing import Dict, Any, Tuple, List
from xml.sax.saxutils import escape as xml_escape
from pypdf import PdfReader
from reportlab.lib.pagesizes import letter
from reportlab.lib.units import inch
from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER, TA_LEFT, TA_RIGHT
from reportlab.lib.styles import ParagraphStyle
from reportlab.platypus import SimpleDocTemplate, Paragraph, Table, TableStyle, HRFlowable
from app.config import RESUMES_DIR, PACKETS_DIR
from app.resume_parser import is_dynamic_role_or_project_header

DATE_SPLIT_RE = re.compile(
    r"(?P<left>.+?)\s*(?:\||\u2014|\u2013|-|,)?\s*"
    r"(?P<date>(?:(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)[a-z]*\.?\s+\d{4}|\d{4})\s*"
    r"(?:-|–|—|to)\s*(?:Present|Current|(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)[a-z]*\.?\s+\d{4}|\d{4}))\s*$",
    re.IGNORECASE,
)

def slugify(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", (text or "").lower()).strip("_")[:40]

def is_role_or_project_header_line(line: str, section_heading: str = "") -> bool:
    s = (line or "").strip()
    if is_dynamic_role_or_project_header(s):
        return True
    if "PROJECT" in (section_heading or "").upper() and len(s) < 95 and not s.endswith("."):
        return True
    return False

def _build_reportlab_resume_pdf(
    pdf_path: Path,
    name: str,
    header_parts: List[str],
    sections: List[Dict[str, Any]],
) -> int:
    ink = colors.HexColor("#111827")
    muted = colors.HexColor("#374151")
    accent = colors.HexColor("#1E3A8A")
    rule_col = colors.HexColor("#9CA3AF")

    def render_at_scale(body_pt: float, margin_in: float) -> int:
        doc = SimpleDocTemplate(
            str(pdf_path),
            pagesize=letter,
            leftMargin=margin_in * inch,
            rightMargin=margin_in * inch,
            topMargin=(margin_in * 0.85) * inch,
            bottomMargin=(margin_in * 0.80) * inch,
        )
        usable_w = letter[0] - 2 * margin_in * inch

        s_name = ParagraphStyle("Name", fontName="Helvetica-Bold", fontSize=body_pt + 6.0, leading=body_pt + 8.0, alignment=TA_CENTER, textColor=ink, spaceAfter=2)
        s_contact = ParagraphStyle("Contact", fontName="Helvetica", fontSize=max(7.8, body_pt - 0.8), leading=body_pt + 1.4, alignment=TA_CENTER, textColor=muted, spaceAfter=4)
        s_sec = ParagraphStyle("SecHead", fontName="Helvetica-Bold", fontSize=body_pt + 0.8, leading=body_pt + 2.4, alignment=TA_LEFT, textColor=accent, spaceBefore=5, spaceAfter=1.5)
        s_role_l = ParagraphStyle("RoleLeft", fontName="Helvetica-Bold", fontSize=body_pt + 0.1, leading=body_pt + 2.2, alignment=TA_LEFT, textColor=ink)
        s_role_r = ParagraphStyle("RoleRight", fontName="Helvetica", fontSize=max(7.8, body_pt - 0.5), leading=body_pt + 2.2, alignment=TA_RIGHT, textColor=muted)
        s_bullet = ParagraphStyle("Bullet", fontName="Helvetica", fontSize=body_pt, leading=body_pt + 2.3, alignment=TA_LEFT, textColor=ink, leftIndent=11, firstLineIndent=-7, spaceAfter=1.4)
        s_plain = ParagraphStyle("Plain", fontName="Helvetica", fontSize=body_pt, leading=body_pt + 2.3, alignment=TA_LEFT, textColor=ink, spaceAfter=1.6)

        story = [Paragraph(xml_escape(name), s_name)]
        if header_parts:
            story.append(Paragraph(xml_escape("  |  ".join(header_parts)), s_contact))

        for sec in sections:
            heading = (sec.get("heading") or "SECTION").strip().upper()
            raw_lines = [str(x).strip() for x in (sec.get("lines") or []) if str(x).strip()]
            if not raw_lines:
                continue

            story.append(Paragraph(xml_escape(heading), s_sec))
            story.append(HRFlowable(width="100%", thickness=0.6, color=rule_col, spaceBefore=0, spaceAfter=3))

            is_skills = "SKILL" in heading
            is_edu = "EDUCATION" in heading

            for ln in raw_lines:
                cleaned = re.sub(r"^[•●▪\-*\s]+", "", ln).strip()
                if not cleaned:
                    continue
                if is_skills and ":" in cleaned:
                    cat, rest = cleaned.split(":", 1)
                    story.append(Paragraph(f"<b>{xml_escape(cat.strip())}:</b> {xml_escape(rest.strip())}", s_plain))
                elif is_edu or is_role_or_project_header_line(cleaned, heading):
                    m_dt = DATE_SPLIT_RE.match(cleaned)
                    if m_dt:
                        left_txt = m_dt.group("left").strip(" -–—|,")
                        right_txt = m_dt.group("date").strip()
                        tbl = Table(
                            [[Paragraph(xml_escape(left_txt), s_role_l), Paragraph(xml_escape(right_txt), s_role_r)]],
                            colWidths=[usable_w * 0.74, usable_w * 0.26],
                        )
                        tbl.setStyle(TableStyle([
                            ("LEFTPADDING", (0, 0), (-1, -1), 0),
                            ("RIGHTPADDING", (0, 0), (-1, -1), 0),
                            ("TOPPADDING", (0, 0), (-1, -1), 2),
                            ("BOTTOMPADDING", (0, 0), (-1, -1), 1.5),
                            ("VALIGN", (0, 0), (-1, -1), "TOP"),
                        ]))
                        story.append(tbl)
                    else:
                        story.append(Paragraph(f"<b>{xml_escape(cleaned)}</b>", s_plain))
                else:
                    story.append(Paragraph(f"&bull;&nbsp; {xml_escape(cleaned)}", s_bullet))

        doc.build(story)
        return len(PdfReader(str(pdf_path)).pages)

    for body_pt, margin_in in [(9.4, 0.48), (8.9, 0.44), (8.5, 0.40), (8.1, 0.36), (7.7, 0.34)]:
        if render_at_scale(body_pt, margin_in) == 1:
            return 1
    return len(PdfReader(str(pdf_path)).pages)

def compile_modified_uploaded_resume(
    job: Dict[str, Any],
    modified_data: Dict[str, Any],
    out_dir: Path = RESUMES_DIR,
) -> Tuple[Path, Path, int]:
    out_dir.mkdir(parents=True, exist_ok=True)
    contact = modified_data.get("contact") or {}
    name = contact.get("name") or "Candidate Resume"
    header_parts = [
        p for p in [
            contact.get("location"),
            contact.get("phone"),
            contact.get("email"),
            (contact.get("linkedin") or "").replace("https://", "").replace("http://", ""),
            (contact.get("portfolio") or contact.get("github") or "").replace("https://", "").replace("http://", ""),
        ] if p
    ]
    name_slug = slugify(name) or "candidate"
    comp_slug = slugify(job.get("company") or "company") or "company"
    role_slug = slugify(job.get("title") or "role") or "role"
    stem = f"{name_slug}_{comp_slug}_{role_slug}_resume"
    tex_path = out_dir / f"{stem}.tex"
    pdf_path = out_dir / f"{stem}.pdf"

    pages = _build_reportlab_resume_pdf(pdf_path, name, header_parts, modified_data.get("modified_sections") or [])
    return tex_path, pdf_path, pages

def save_step_trace_packet(job: Dict[str, Any], modified_data: Dict[str, Any], pdf_path: Path, packets_dir: Path = PACKETS_DIR) -> Path:
    packets_dir.mkdir(parents=True, exist_ok=True)
    packet_path = packets_dir / f"{pdf_path.stem}_trace.md"
    kws = ", ".join(modified_data.get("extracted_keywords") or [])
    content = (
        f"# 4-Step Uploaded-Resume LLM Modification Trace\n"
        f"- **Company**: {job.get('company')}\n"
        f"- **Role**: {job.get('title')}\n"
        f"- **Step 1 (JD Scope)**: {modified_data.get('jd_scope')}\n"
        f"- **Step 2 (Extracted Keywords)**: {kws}\n"
        f"- **Step 4 (Compiled PDF)**: `{pdf_path}`\n"
    )
    packet_path.write_text(content, encoding="utf-8")
    return packet_path
