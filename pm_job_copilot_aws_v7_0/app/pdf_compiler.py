import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Dict, Any, Tuple, List
from pypdf import PdfReader
from app.config import RESUMES_DIR, PACKETS_DIR
from app.resume_parser import is_dynamic_role_or_project_header

NL = chr(10)

LATEX_SUBS = {
    "&": r"\&",
    "%": r"\%",
    "$": r"\$",
    "#": r"\#",
    "_": r"\_",
    "{": r"\{",
    "}": r"\}",
    "~": r"\textasciitilde{}",
    "^": r"\textasciicircum{}",
    "<": r"$<$",
    ">": r"$>$",
}

def latex_escape(text: Any) -> str:
    if text is None:
        return ""
    return "".join(LATEX_SUBS.get(ch, ch) for ch in str(text))

def slugify(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", (text or "").lower()).strip("_")[:40]

def is_role_or_project_header_line(line: str, section_heading: str = "") -> bool:
    s = (line or "").strip()
    if is_dynamic_role_or_project_header(s):
        return True
    # In PROJECTS section, a short title line without a trailing period is a project header
    if "PROJECT" in (section_heading or "").upper() and len(s) < 95 and not s.endswith("."):
        return True
    return False

def _build_single_page_pdf_bytes(lines: List[Tuple[str, int, bool]]) -> bytes:
    def esc(s: str) -> str:
        cleaned = s.encode("ascii", "replace").decode("ascii")
        return cleaned.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")

    content_ops = ["BT", "42 758 Td"]
    first = True
    for text, size, bold in lines[:52]:
        font = "/F2" if bold else "/F1"
        if not first:
            content_ops.append(f"0 -{size + 3} Td")
        first = False
        content_ops.append(f"{font} {size} Tf ({esc(text[:115])}) Tj")
    content_ops.append("ET")
    stream_bytes = NL.join(content_ops).encode("latin-1")

    objs = [
        b"1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n",
        b"2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj\n",
        b"3 0 obj << /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 4 0 R /F2 5 0 R >> >> /Contents 6 0 R >> endobj\n",
        b"4 0 obj << /Type /Font /Subtype /Type1 /BaseFont /Helvetica >> endobj\n",
        b"5 0 obj << /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold >> endobj\n",
        f"6 0 obj << /Length {len(stream_bytes)} >> stream\n".encode("latin-1") + stream_bytes + b"\nendstream endobj\n",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for o in objs:
        offsets.append(len(out))
        out.extend(o)
    xref_pos = len(out)
    out.extend(f"xref\n0 {len(offsets)}\n0000000000 65535 f \n".encode("latin-1"))
    for off in offsets[1:]:
        out.extend(f"{off:010d} 00000 n \n".encode("latin-1"))
    out.extend(f"trailer << /Size {len(offsets)} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode("latin-1"))
    return bytes(out)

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
            (contact.get("linkedin") or "").replace("https://", ""),
            (contact.get("github") or "").replace("https://", ""),
        ] if p
    ]
    header_line = " | ".join(header_parts)

    tex_lines = [
        r"\documentclass[9pt,letterpaper]{article}",
        r"\usepackage[top=0.35in,bottom=0.35in,left=0.44in,right=0.44in]{geometry}",
        r"\usepackage[hidelinks]{hyperref}",
        r"\pagenumbering{gobble}",
        r"\setlength{\parindent}{0pt}",
        r"\setlength{\parskip}{1.4pt}",
        r"\begin{document}",
        r"\begin{center}",
        rf"  {{\Large \textbf{{{latex_escape(name)}}}}} \\[2pt]",
        rf"  {{\footnotesize {latex_escape(header_line)}}}",
        r"\end{center}",
        r"\vspace{-4pt}",
    ]

    for sec in modified_data.get("modified_sections", []):
        heading = (sec.get("heading") or "SECTION").upper()
        raw_lines = [str(x).strip() for x in (sec.get("lines") or []) if str(x).strip()]
        if not raw_lines:
            continue

        tex_lines.extend([
            r"\vspace{3pt}",
            rf"\textbf{{\normalsize {latex_escape(heading)}}} \\",
            r"\vspace{-5pt}\hrule\vspace{3pt}",
        ])

        if "SKILL" in heading or "EDUCATION" in heading:
            for ln in raw_lines:
                cleaned = re.sub(r"^[•●▪\-*\s]+", "", ln).strip()
                if ":" in cleaned and "SKILL" in heading:
                    cat, rest = cleaned.split(":", 1)
                    tex_lines.append(rf"{{\footnotesize \textbf{{{latex_escape(cat.strip())}:}} {latex_escape(rest.strip())}}} \\[1pt]")
                else:
                    tex_lines.append(rf"{{\footnotesize \textbf{{{latex_escape(cleaned)}}}}} \\[1pt]")
        else:
            in_itemize = False
            for ln in raw_lines:
                cleaned = re.sub(r"^[•●▪\-*\s]+", "", ln).strip()
                if not cleaned:
                    continue
                if is_role_or_project_header_line(cleaned, heading):
                    if in_itemize:
                        tex_lines.append(r"\end{itemize}\vspace{1pt}")
                        in_itemize = False
                    tex_lines.append(rf"{{\footnotesize \textbf{{{latex_escape(cleaned)}}}}} \vspace{{-2pt}}")
                else:
                    if not in_itemize:
                        tex_lines.append(r"\begin{itemize}\setlength\itemsep{1pt}\setlength\parskip{0pt}\setlength\topsep{1pt}")
                        in_itemize = True
                    tex_lines.append(rf"  \item {{\footnotesize {latex_escape(cleaned)}}}")
            if in_itemize:
                tex_lines.append(r"\end{itemize}")

    tex_lines.append(r"\end{document}")
    tex_source = NL.join(tex_lines)

    name_slug = slugify(name) or "candidate"
    comp_slug = slugify(job.get("company") or "company") or "company"
    role_slug = slugify(job.get("title") or "role") or "role"
    stem = f"{name_slug}_{comp_slug}_{role_slug}_resume"
    tex_path = out_dir / f"{stem}.tex"
    pdf_path = out_dir / f"{stem}.pdf"
    tex_path.write_text(tex_source, encoding="utf-8")

    extra_paths = ["/Library/TeX/texbin", "/opt/homebrew/bin", "/usr/local/bin"]
    env_path = os.environ.get("PATH", "")
    for ep in extra_paths:
        if ep not in env_path and os.path.isdir(ep):
            env_path = f"{ep}:{env_path}"

    tex_bin = shutil.which("lualatex", path=env_path) or shutil.which("pdflatex", path=env_path)
    compiled_ok = False
    if tex_bin:
        try:
            proc = subprocess.run(
                [tex_bin, "-interaction=nonstopmode", "-halt-on-error", f"-output-directory={out_dir}", str(tex_path)],
                env={**os.environ, "PATH": env_path},
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                timeout=25,
                check=False,
            )
            if proc.returncode == 0 and pdf_path.exists():
                compiled_ok = True
        except Exception:
            compiled_ok = False

    if not compiled_ok:
        fallback_lines: List[Tuple[str, int, bool]] = [
            (name, 13, True),
            (header_line, 8, False),
        ]
        for sec in modified_data.get("modified_sections", []):
            fallback_lines.append(((sec.get("heading") or "SECTION").upper(), 9, True))
            for ln in (sec.get("lines") or [])[:12]:
                fallback_lines.append((f"- {ln[:110]}", 8, False))
        pdf_path.write_bytes(_build_single_page_pdf_bytes(fallback_lines))

    reader = PdfReader(str(pdf_path))
    return tex_path, pdf_path, len(reader.pages)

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
