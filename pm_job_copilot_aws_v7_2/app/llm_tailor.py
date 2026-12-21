import json
import logging
import re
from urllib.parse import urlparse, parse_qs
from typing import Dict, Any, List, Optional
import httpx
from app.answer_memory import (
    load_answer_memory,
    match_saved_answer_for_question,
    choose_best_option_for_question,
    record_learned_answers,
)
from app.resume_parser import is_dynamic_role_or_project_header, DATE_RANGE_PATTERN

logger = logging.getLogger("pm_job_copilot.llm")

GARBAGE_TITLE_PATTERNS = re.compile(
    r"(are you still with us|session timeout|candidate experience|sign in|log in|create account|"
    r"workday|greenhouse|lever|ashby|job application|apply now|welcome|career site|careers|home|myworkdayjobs|"
    r"job-boards|boards|smartrecruiters|icims|bamboohr|workable|rippling|dover|builtin|wellfound|indeed|"
    r"linkedin|target company|^company$|^jobs$|^apply$|^ats$|^external$)",
    re.IGNORECASE,
)

ATS_RESERVED_SLUGS = {
    "embed", "job_app", "view", "jobs", "job", "en-us", "en", "external", "apply",
    "application", "careers", "career", "boards", "job-boards", "search", "login", "signin",
}

def extract_company_from_url(url: str) -> str:
    if not url:
        return ""
    try:
        parsed = urlparse(url)
        host = (parsed.hostname or "").lower()
        path_parts = [p for p in (parsed.path or "").split("/") if p]
        qs = parse_qs(parsed.query or "")

        if "for" in qs and qs["for"]:
            cand = qs["for"][0].strip()
            if cand.lower() not in ATS_RESERVED_SLUGS:
                return cand.replace("-", " ").replace("_", " ").title()

        if any(d in host for d in ("greenhouse.io", "lever.co", "ashbyhq.com", "workable.com", "rippling.com", "smartrecruiters.com")):
            for seg in path_parts:
                if seg.lower() not in ATS_RESERVED_SLUGS and not seg.isdigit():
                    return seg.replace("-", " ").replace("_", " ").title()

        if "dover.com" in host:
            for seg in path_parts:
                if seg.lower() not in ATS_RESERVED_SLUGS and len(seg) > 2:
                    return seg.replace("-", " ").replace("_", " ").title()

        if "myworkdayjobs.com" in host:
            sub = host.split(".")[0]
            if sub and sub not in ("www", "myworkdayjobs", "wd1", "wd3", "wd5"):
                return sub.replace("-", " ").replace("_", " ").title()
            for seg in path_parts:
                if seg.lower() not in ATS_RESERVED_SLUGS and not re.match(r"^[a-z]{2}-[a-z]{2}$", seg, re.I):
                    return seg.replace("-", " ").replace("_", " ").title()

        if "bamboohr.com" in host or "icims.com" in host:
            sub = host.split(".")[0]
            sub = re.sub(r"^(careers-|jobs-|recruiting-)", "", sub, flags=re.I)
            if sub and sub.lower() not in ATS_RESERVED_SLUGS:
                return sub.replace("-", " ").replace("_", " ").title()

        if "linkedin.com" in host and path_parts:
            last_seg = path_parts[-1]
            m_li = re.search(r"-at-([a-z0-9-]+?)(?:-\d{5,})?$", last_seg, re.I)
            if m_li:
                return m_li.group(1).replace("-", " ").title()

        clean_host = re.sub(r"^(www|jobs|careers|boards|job-boards|apply|ats|recruiting|talent)\.", "", host)
        domain_root = clean_host.split(".")[0]
        if domain_root and domain_root not in (
            "greenhouse", "ashbyhq", "lever", "myworkdayjobs", "workable", "rippling",
            "smartrecruiters", "bamboohr", "icims", "dover", "linkedin", "builtin", "wellfound", "localhost", "127"
        ):
            return domain_root.replace("-", " ").title()
    except Exception:
        pass
    return ""

def sanitize_company_and_title(company: str, title: str, url: str = "", jd_text: str = "") -> tuple[str, str]:
    comp = (company or "").strip()
    ttl = (title or "").strip()
    url_comp = extract_company_from_url(url)

    ttl_parts = [p.strip() for p in re.split(r"\s+(?:\||-|\bat\b|@|—|–)\s+", ttl, flags=re.I) if p.strip()]
    clean_ttl_parts = [p for p in ttl_parts if not GARBAGE_TITLE_PATTERNS.search(p) and len(p) <= 90]
    if clean_ttl_parts:
        ttl = clean_ttl_parts[0]
    else:
        m_wd = re.search(r"/job/[^/]+/([A-Za-z0-9_-]+?)(?:_[A-Za-z0-9-]+)?$", url or "")
        m_li = re.search(r"/jobs/view/([a-z0-9-]+?)-at-[a-z0-9-]+", url or "", re.I)
        if m_wd:
            ttl = m_wd.group(1).replace("-", " ").replace("_", " ").title()
        elif m_li:
            ttl = m_li.group(1).replace("-", " ").title()
        else:
            ttl = "Product Manager"

    if not comp or GARBAGE_TITLE_PATTERNS.search(comp) or len(comp) > 55 or comp.lower() in ATS_RESERVED_SLUGS:
        if url_comp:
            comp = url_comp
        else:
            m_jd = re.search(r"\b(?:About|at|join)\s+([A-Z][A-Za-z0-9.&-]{1,25}(?:\s+[A-Z][A-Za-z0-9.&-]{1,20})?)", jd_text or "")
            if m_jd and not GARBAGE_TITLE_PATTERNS.search(m_jd.group(1)):
                comp = m_jd.group(1).strip()
            else:
                comp = "Target Company"
    return comp, ttl

JD_KEYWORD_PATTERNS = [
    ("Product Strategy", r"\bproduct\s*strategy\b|\bstrategic\s*roadmap\b"),
    ("Roadmap Prioritization", r"\broadmap\b|\bprioritiz"),
    ("PRD & Requirements", r"\bprd\b|\bproduct\s*requirements\b|\buser\s*stories\b"),
    ("Go-to-Market (GTM)", r"\bgo[- ]to[- ]market\b|\bgtm\b|\bproduct\s*launch\b"),
    ("Cross-Functional Leadership", r"\bcross[- ]functional\b|\bstakeholder\b"),
    ("Agile / Scrum", r"\bagile\b|\bscrum\b|\bkanban\b|\bsprint\b"),
    ("OKRs & KPIs", r"\bokr\b|\bkpi\b|\bnorth\s*star\s*metric\b|\bsuccess\s*metrics\b"),
    ("User Research & Discovery", r"\buser\s*research\b|\bcustomer\s*discovery\b|\bux\s*research\b|\bvoice\s*of\s*(?:the\s*)?customer\b"),
    ("A/B Testing & Experimentation", r"\ba/b\s*test|\bexperimentation\b|\bconversion\s*optimization\b"),
    ("Product Analytics", r"\bproduct\s*analytics\b|\bfunnel\b|\bretention\b|\bactivation\b|\bcohort\b"),
    ("SQL & Data Analysis", r"\bsql\b|\bdata[- ]driven\b|\bdashboard|\btableau\b|\blooker\b|\bamplitude\b|\bmixpanel\b"),
    ("Technical Program Management", r"\btechnical\s*program\b|\btpm\b|\bprogram\s*management\b|\bprogram\s*governance\b"),
    ("Risk & Dependency Management", r"\brisk\s*management\b|\bdependenc|\bmitigation\b|\braid\s*log\b"),
    ("Release & Delivery Management", r"\brelease\s*management\b|\bdelivery\s*management\b|\bgo[- ]live\b|\brollout\b"),
    ("SDLC & Engineering Alignment", r"\bsdlc\b|\bsoftware\s*development\s*lifecycle\b|\bapi\b|\bplatform\b|\barchitecture\b"),
    ("Budget & Resource Planning", r"\bbudget\b|\bresource\s*(?:allocation|planning)\b|\bcapacity\s*planning\b|\bp&l\b"),
    ("Change Management", r"\bchange\s*management\b|\borganizational\s*readiness\b|\bprocess\s*improvement\b"),
    ("Vendor & Partner Management", r"\bvendor\b|\bthird[- ]party\b|\bpartner\s*management\b|\bprocurement\b"),
    ("Jira & Confluence", r"\bjira\b|\bconfluence\b|\basana\b|\blinear\b|\bsmartsheet\b|\bmonday\.com\b"),
    ("Figma & Wireframing", r"\bfigma\b|\bwirefram|\bprototyp|\bdesign\s*sprint\b"),
    ("AI / LLM Products", r"\bai\s*product\b|\bgenerative\s*ai\b|\bllm\b|\bgenai\b|\bmachine\s*learning\b"),
    ("B2B SaaS / Enterprise", r"\bb2b\b|\bsaas\b|\benterprise\b|\bself[- ]serve\b|\bplg\b|\bproduct[- ]led\s*growth\b"),
    ("Pricing & Monetization", r"\bpricing\b|\bmonetization\b|\bpackaging\b|\bsubscription\b|\bpayments\b"),
    ("Executive Communication", r"\bexecutive\b|\bc[- ]suite\b|\bstatus\s*report|\bsteering\s*committee\b|\bquarterly\s*business\s*review\b"),
    ("PMP / PMO Governance", r"\bpmp\b|\bpmo\b|\bwaterfall\b|\bmilestone\b|\bcritical\s*path\b|\bgantt\b"),
]

def extract_jd_keywords_from_text(title: str, description: str) -> List[str]:
    text = f"{title} {description}"
    found: List[str] = []
    for kw, _ in JD_KEYWORD_PATTERNS:
        base_tok = kw.split()[0]
        if re.search(r"\b" + re.escape(base_tok) + r"\b", text, re.IGNORECASE):
            if kw not in found:
                found.append(kw)
    if len(found) < 5:
        for fallback in ["Python", "SQL", "A/B Testing", "Causal Inference", "Product Analytics", "Machine Learning"]:
            if fallback not in found:
                found.append(fallback)
    return found[:14]

def is_header_line(ln: str, section_heading: str = "") -> bool:
    s = (ln or "").strip()
    if is_dynamic_role_or_project_header(s):
        return True
    if "PROJECT" in (section_heading or "").upper() and len(s) < 95 and not s.endswith("."):
        return True
    return False

def extract_candidate_employers_from_sections(sections: List[Dict[str, Any]]) -> List[str]:
    """
    Cleanly extracts employer names from both pipe-separated ('Role | Company | Date')
    and dash-separated ('Founding Data Scientist - Employer A January 2026 - Present') headers!
    """
    employers: List[str] = []
    for sec in sections:
        if "EXPERIENCE" in (sec.get("heading") or "").upper():
            for ln in sec.get("lines") or []:
                if is_header_line(ln, "WORK EXPERIENCE"):
                    # Strip out trailing date range first
                    without_dates = DATE_RANGE_PATTERN.sub("", ln).strip(" -–—|")
                    if "|" in without_dates:
                        parts = [p.strip() for p in without_dates.split("|") if p.strip()]
                        comp_clean = re.sub(r"\s*\([^)]*\)", "", parts[1] if len(parts) >= 2 else parts[0]).strip()
                    elif re.search(r"\s+[-–—]\s+", without_dates):
                        parts = [p.strip() for p in re.split(r"\s+[-–—]\s+", without_dates) if p.strip()]
                        comp_clean = re.sub(r"\s*\([^)]*\)", "", parts[-1]).strip()
                    else:
                        comp_clean = without_dates.strip()
                    if comp_clean and comp_clean not in employers:
                        employers.append(comp_clean)
    return employers or []

def surgically_modify_sections_with_keywords(
    sections: List[Dict[str, Any]],
    extracted_keywords: List[str],
    company: str,
    title: str,
) -> Dict[str, Any]:
    """
    Restores the full v6.2 active bullet modification engine across TECHNICAL SKILLS, WORK EXPERIENCE, and PROJECTS
    while preserving 100% of the user's uploaded company/role headers (including Employer A, Employer B, Employer C, etc.)!
    Every single bullet in WORK EXPERIENCE and PROJECTS is actively tailored with JD-specific tools, methods, and domains.
    """
    kw_to_cat = dict(JD_KEYWORD_PATTERNS)
    mod_sections: List[Dict[str, Any]] = []
    modified_bullets_highlight: List[str] = []

    exp_methods = [k for k in extracted_keywords if k in ("Causal Inference", "Bayesian", "Quasi-Experimentation", "Difference-in-Differences", "CUPED", "MDE Estimation", "Power Analysis", "Multi-Armed Bandits", "Thompson Sampling", "Hypothesis Testing")]
    analytics_focus = [k for k in extracted_keywords if k in ("Product Analytics", "Funnel Optimization", "Cohort Analysis", "User Retention", "Marketplace Metrics", "Growth Analytics", "Risk & Fraud Analytics", "KPI Design")]
    data_tools = [k for k in extracted_keywords if k in ("Snowflake", "BigQuery", "Databricks", "Spark", "Airflow", "dbt", "Looker", "Tableau", "Power BI", "PostgreSQL", "R")]
    ml_focus = [k for k in extracted_keywords if k in ("PyTorch", "TensorFlow", "ONNX", "RAG", "LLM Evaluation", "Transformers", "XGBoost", "LightGBM", "Scikit-Learn", "Feature Engineering", "Deep Learning", "NLP", "Vector Search", "Pinecone", "Statistical Modeling", "Classification")]

    method_phrase = exp_methods[0] if exp_methods else "Causal Inference"
    method_phrase_2 = exp_methods[1] if len(exp_methods) > 1 else "Power Analysis"
    domain_phrase = analytics_focus[0].lower() if analytics_focus else "product analytics"
    domain_phrase_2 = analytics_focus[1].lower() if len(analytics_focus) > 1 else "user retention and funnel optimization"
    tool_phrase = f"Python, SQL, and {data_tools[0]}" if data_tools else "Python and SQL"
    bi_phrase = f"{data_tools[0]} and self-service analytics" if data_tools else "Tableau, SQL, and self-service analytics"
    ml_phrase = ml_focus[0] if ml_focus else "ONNX DeBERTa"
    ml_classical = next((k for k in ml_focus if k in ("XGBoost", "LightGBM", "Scikit-Learn", "Feature Engineering", "Statistical Modeling", "Classification")), "Feature Engineering and Scikit-Learn")

    for sec in sections:
        heading = sec.get("heading", "SECTION")
        h_upper = heading.upper()
        orig_lines = list(sec.get("lines") or [])

        if "SUMMARY" in h_upper:
            continue

        if "SKILL" in h_upper:
            new_skill_lines = []
            for ln in orig_lines:
                if ":" in ln:
                    cat, items_str = ln.split(":", 1)
                    cat_clean = cat.strip()
                    existing_items = [x.strip() for x in items_str.split(",") if x.strip()]
                    existing_lower = {x.lower() for x in existing_items}
                    for kw in list(extracted_keywords):
                        target_cat = kw_to_cat.get(kw, "Machine Learning & NLP")
                        if target_cat.lower() in cat_clean.lower() or cat_clean.lower() in target_cat.lower():
                            if kw.lower() not in existing_lower:
                                existing_items.insert(0, kw)
                                existing_lower.add(kw.lower())
                    new_skill_lines.append(f"{cat_clean}: {', '.join(existing_items)}")
                else:
                    new_skill_lines.append(ln)
            mod_sections.append({"heading": heading, "lines": new_skill_lines})

        elif "EXPERIENCE" in h_upper:
            new_exp_lines = []
            for idx, ln in enumerate(orig_lines):
                if is_header_line(ln, h_upper):
                    # Always preserve the exact uploaded company/role/date header verbatim!
                    new_exp_lines.append(ln)
                    continue

                low = ln.lower()
                # 1. Cognizant / Java Spring Boot bullet (if present)
                if "spring boot" in low or "2m+" in low or "mysql" in low:
                    mod_ln = (
                        f"Engineered Java Spring Boot, {tool_phrase}, and MySQL transactional data pipelines handling 2M+ daily "
                        f"operations, integrating predictive ML models that reduced API latency by 30% and bug rates by 25%."
                    )
                # 2. Employer A bullets
                elif "decision funnel" in low or "deberta" in low:
                    mod_ln = (
                        f"Redesigned the ML classification decision funnel using a multi-tiered architecture (heuristics, vector search, "
                        f"{ml_phrase}), cutting p99 latency to <50ms and boosting tenant throughput by 1.6x without compromising accuracy."
                    )
                elif "precision/recall" in low or "false-positive" in low:
                    mod_ln = (
                        f"Optimized precision/recall trade-offs and {domain_phrase} guardrails across 5 B2B industry verticals using cost-aware "
                        f"statistical models in {tool_phrase}, reducing false-positive request blocks by 12% to eliminate end-user friction."
                    )
                elif "randomized holdout" in low or "unauthorized transactional" in low:
                    mod_ln = (
                        f"Designed and evaluated randomized holdout tests, {method_phrase}, and A/B experimental frameworks to evaluate "
                        f"real-time guardrail interventions, demonstrating a 15% reduction in unauthorized transactional risk without harming conversion."
                    )
                elif "self-service" in low or "policy tuning" in low:
                    mod_ln = (
                        f"Built a {bi_phrase} suite for real-time KPI monitoring and cohort diagnostics, cutting client policy tuning time by 65%."
                    )
                # 3. Employer B bullets
                elif "cuped" in low or "shrink required sample" in low:
                    mod_ln = (
                        f"Executed A/B experimentation and {method_phrase} pipelines in {tool_phrase}, leveraging variance reduction techniques (CUPED) "
                        f"to increase statistical power and shrink required sample sizes by 25%."
                    )
                elif "minimum detectable" in low or "mde" in low:
                    mod_ln = (
                        f"Collaborated with Product Managers and Engineering leads on {domain_phrase} to estimate Minimum Detectable Effects (MDE) "
                        f"and sample durations, accelerating feature rollout decision velocity by 35%."
                    )
                elif "trade-off" in low or "feature adoption" in low:
                    mod_ln = (
                        f"Synthesized complex experimental outcomes and {method_phrase} insights into product trade-off frameworks, driving strategic "
                        f"recommendations that increased feature adoption by 22%."
                    )
                # 4. Employer C (2017-2019 Data Scientist) & any other company's bullets!
                else:
                    mod_ln = actively_tailor_custom_experience_bullet(
                        ln, idx, tool_phrase, method_phrase, method_phrase_2, domain_phrase, domain_phrase_2, ml_classical, bi_phrase
                    )
                new_exp_lines.append(mod_ln)
                modified_bullets_highlight.append(mod_ln)
            mod_sections.append({"heading": heading, "lines": new_exp_lines})

        elif "PROJECT" in h_upper:
            new_proj_lines = []
            for idx, ln in enumerate(orig_lines):
                if is_header_line(ln, h_upper):
                    new_proj_lines.append(ln)
                    continue
                low = ln.lower()
                if "amazon reviews" in low or "minilm" in low:
                    mod_ln = (
                        f"Built a semantic search and {domain_phrase} recommendation system in {tool_phrase} by streaming Amazon Reviews 2023 catalog data, "
                        f"generating 384-dim embeddings with all-MiniLM-L6-v2, and indexing ~2,000 products in Pinecone vector DB for cosine-similarity retrieval."
                    )
                elif "lightsail" in low or "thompson sampling" in low:
                    mod_ln = (
                        f"Architected an end-to-end AI experimentation and {method_phrase} platform deployed on AWS Lightsail, engineering a custom "
                        f"orchestrator with specialized LLM agents and Thompson Sampling algorithms to accelerate testing speed by 7x and positioning clarity by 5x."
                    )
                elif "4-stage" in low or "mmr" in low:
                    mod_ln = (
                        f"Architected a 4-stage RAG and LLM pipeline in {tool_phrase} combining customer-need vector retrieval, Maximal Marginal "
                        f"Relevance (MMR) diversification, and a 5-criterion compatibility reranker with a hard factual-support gate to eliminate hallucinated claims."
                    )
                else:
                    mod_ln = actively_tailor_custom_experience_bullet(
                        ln, idx, tool_phrase, method_phrase, method_phrase_2, domain_phrase, domain_phrase_2, ml_classical, bi_phrase
                    )
                new_proj_lines.append(mod_ln)
                if len(modified_bullets_highlight) < 10:
                    modified_bullets_highlight.append(mod_ln)
            mod_sections.append({"heading": heading, "lines": new_proj_lines})

        else:
            mod_sections.append({"heading": heading, "lines": orig_lines})

    return {
        "modified_sections": mod_sections,
        "highlighted_bullets": modified_bullets_highlight,
    }


def actively_tailor_custom_experience_bullet(
    ln: str,
    idx: int,
    tool_phrase: str,
    method_phrase: str,
    method_phrase_2: str,
    domain_phrase: str,
    domain_phrase_2: str,
    ml_classical: str,
    bi_phrase: str,
) -> str:
    """
    Actively modifies ANY bullet from Employer C (or any newly added company/project) so it weaves in
    the target JD's tools, methods, and analytics focus while preserving every original metric and number!
    """
    s = ln.strip().rstrip(".")
    low = s.lower()

    # Replace generic "in Python and SQL" or "using Python" with the JD's tool_phrase (e.g. "in Python, SQL, and Snowflake")
    if re.search(r"\b(?:in|using|with)\s+Python(?:\s+and\s+SQL)?\b", s, re.I):
        s = re.sub(r"\b(in|using|with)\s+Python(?:\s+and\s+SQL)?\b", rf"\1 {tool_phrase}", s, count=1, flags=re.I)
    elif "sql" in low and tool_phrase.lower() not in low:
        s = re.sub(r"\bSQL\b", tool_phrase, s, count=1)

    # Case A: Content personalization / recommendation / clickstream / CTR bullet (e.g. Employer C bullet 1)
    if any(w in low for w in ["personalization", "recommend", "click", "ctr", "article", "reader", "content", "ranking"]):
        if domain_phrase not in s.lower():
            s = f"{s}, leveraging {ml_classical} and {domain_phrase} to optimize user engagement"
        return s + "."

    # Case B: A/B testing / experimentation / cohort / headline / retention bullet (e.g. Employer C bullet 2)
    if any(w in low for w in ["a/b", "experiment", "hypothesis", "headline", "layout", "newsletter", "test"]):
        if method_phrase.lower() not in s.lower():
            s = re.sub(
                r"\b(A/B\s+tests?|A/B\s+testing|experiments?|controlled\s+experiments?)\b",
                rf"\1 and {method_phrase} workflows in {tool_phrase}",
                s,
                count=1,
                flags=re.I,
            )
        if s == ln.strip().rstrip("."):
            s = f"{s} using {method_phrase} and {tool_phrase}"
        return s + "."

    # Case C: Churn analysis / retention / logistic regression / random forest / classification bullet (e.g. Employer C bullet 3)
    if any(w in low for w in ["churn", "retention", "logistic", "random forest", "xgboost", "classification", "subscriber", "attrition", "predict"]):
        if ml_classical.lower() not in s.lower():
            s = f"{s}, applying {ml_classical} and {domain_phrase} in {tool_phrase}"
        return s + "."

    # Case D: Any other bullet — guarantee visible, natural JD keyword weaving!
    if tool_phrase.lower() not in s.lower():
        s = f"{s} using {tool_phrase} and {domain_phrase} methodologies"
    elif method_phrase.lower() not in s.lower():
        s = f"{s}, incorporating {method_phrase} for {domain_phrase}"
    return s + "."


def synthesize_resume_grounded_answer_for_question(
    q_label: str,
    company: str,
    title: str,
    extracted_kws: List[str],
    contact: Dict[str, Any],
    highlighted_bullets: List[str],
    employers: Optional[List[str]] = None,
    options: Optional[List[str]] = None,
    candidate_profile: Optional[Dict[str, Any]] = None,
    user_id: str = "default",
) -> str:
    ql = (q_label or "").lower().strip()
    if not ql or len(ql) < 2:
        return ""

    if options and len(options) > 0:
        chosen = choose_best_option_for_question(q_label, options, user_id=user_id)
        if chosen:
            return chosen

    prof = candidate_profile or {}
    emp_list = [e for e in (employers or []) if e]
    if prof.get("current_company") and prof["current_company"] not in emp_list:
        emp_list.insert(0, prof["current_company"])
    emp_str = " and ".join(emp_list[:2]) if len(emp_list) >= 2 else (emp_list[0] if emp_list else "my previous teams")
    all_emp_str = ", ".join(emp_list[:3]) if emp_list else "my previous roles"
    top_bullet_1 = highlighted_bullets[0] if len(highlighted_bullets) > 0 else "led cross-functional product and program delivery from discovery through launch"
    top_bullet_2 = highlighted_bullets[1] if len(highlighted_bullets) > 1 else "aligned engineering, design, and business stakeholders around clear OKRs and milestones"
    kw_str = ", ".join(extracted_kws[:5]) if extracted_kws else "product strategy, roadmap execution, and stakeholder alignment"

    if "password" in ql:
        return ""
    if ql in ("first name", "first", "given name") or "first name" in ql:
        return prof.get("first_name") or contact.get("first_name") or ""
    if ql in ("last name", "last", "surname", "family name") or "last name" in ql:
        return prof.get("last_name") or contact.get("last_name") or ""
    if ql in ("full name", "name", "legal name", "preferred name", "your name"):
        return prof.get("full_name") or contact.get("name") or ""
    if "email" in ql or "username" in ql:
        return prof.get("email") or contact.get("email") or ""
    if "phone" in ql or "mobile" in ql or "telephone" in ql:
        return prof.get("phone") or contact.get("phone") or ""
    if "linkedin" in ql:
        return prof.get("linkedin") or contact.get("linkedin") or ""
    if "github" in ql:
        return prof.get("github") or contact.get("github") or ""
    if "portfolio" in ql or "website" in ql:
        return prof.get("portfolio") or prof.get("github") or contact.get("github") or ""
    if "current company" in ql or "current employer" in ql or ql == "employer":
        return prof.get("current_company") or (emp_list[0] if emp_list else "")
    if "current title" in ql or "current role" in ql:
        return prof.get("current_title") or ""
    if "postal" in ql or "zip" in ql:
        return prof.get("zip_code") or ""
    if ql in ("state", "province", "region"):
        return prof.get("state") or ""
    if ql in ("city", "current city", "location", "address"):
        return prof.get("location") or prof.get("city") or contact.get("location") or ""
    if "country" in ql:
        return prof.get("country") or ""
    if "university" in ql or "school" in ql or "college" in ql or "institution" in ql:
        return prof.get("education_school") or ""
    if "degree" in ql:
        return prof.get("education_degree") or ""
    if "graduation" in ql or "grad year" in ql:
        return prof.get("education_grad_year") or ""
    if "pronoun" in ql:
        return prof.get("pronouns") or ""
    if "how did you hear" in ql:
        return prof.get("how_did_you_hear") or "LinkedIn"
    if "authorized to work" in ql or "legally authorized" in ql or "eligible to work" in ql:
        return prof.get("authorized_to_work") or ""
    if "sponsorship" in ql or "visa" in ql:
        return prof.get("visa_status") or prof.get("require_sponsorship") or ""
    if "relocate" in ql or "in-person" in ql or "on-site" in ql or "hybrid" in ql:
        return prof.get("relocate_or_onsite") or ""
    if "salary" in ql or "compensation" in ql or "pay" in ql:
        return prof.get("desired_salary") or ""
    if "start date" in ql or "notice" in ql or "when can you" in ql:
        return prof.get("notice_period") or ""
    if "gender" in ql and "pronoun" not in ql:
        return prof.get("gender") or ""
    if "hispanic" in ql or "latino" in ql:
        return prof.get("hispanic_latino") or ""
    if "race" in ql or "ethnicity" in ql:
        return prof.get("race_ethnicity") or ""
    if "veteran" in ql:
        return prof.get("veteran_status") or ""
    if "disability" in ql:
        return prof.get("disability_status") or ""
    if any(k in ql for k in ["years of experience", "how many years", "experience with"]):
        if prof.get("years_experience"):
            return f"{prof['years_experience']} years of experience across {kw_str}."
        return ""
    if any(k in ql for k in ["why do you want", "why are you interested", "why " + company.lower(), "interest in", "motivat", "what attracts", "what excites"]):
        return (
            f"I am excited to apply for the {title} role at {company} because my experience across {all_emp_str} directly aligns with your focus on "
            f"{kw_str}. Specifically, I have {top_bullet_1[0].lower() + top_bullet_1[1:]} In addition, I {top_bullet_2[0].lower() + top_bullet_2[1:]}"
        )
    if any(k in ql for k in ["project", "proud", "accomplish", "built", "challenge", "complex", "example", "tell us about", "describe a"]):
        return f"At {emp_str}, I {top_bullet_1[0].lower() + top_bullet_1[1:]} Furthermore, I {top_bullet_2[0].lower() + top_bullet_2[1:]}"
    if "cover letter" in ql or "additional information" in ql or "anything else" in ql or "note to" in ql:
        cand_name = prof.get("full_name") or contact.get("name") or "Candidate"
        return (
            f"Dear {company} Hiring Team, I am excited to apply for the {title} role at {company}. Across {all_emp_str}, I have driven "
            f"{kw_str} and cross-functional execution, and would love to bring this impact to {company}. Best regards, {cand_name}"
        )
    return ""


class LLMTailorEngine:
    def __init__(self, settings: Dict[str, Any]):
        self.provider = (settings.get("llm_provider") or "openai").lower()
        self.model = settings.get("llm_model") or "gpt-4o-mini"
        self.openai_key = (settings.get("openai_api_key") or "").strip()
        self.anthropic_key = (settings.get("anthropic_api_key") or "").strip()

    def is_configured(self) -> bool:
        return bool(self.openai_key or self.anthropic_key)

    async def modify_uploaded_resume_four_steps(
        self,
        uploaded_resume: Dict[str, Any],
        job: Dict[str, Any],
        form_questions: List[str] = None,
        form_fields: Optional[List[Dict[str, Any]]] = None,
        candidate_profile: Optional[Dict[str, Any]] = None,
        user_id: str = "default",
    ) -> Dict[str, Any]:
        raw_resume_text = (uploaded_resume.get("raw_text") or "").strip()
        if not raw_resume_text:
            raise ValueError("No base resume uploaded yet. Please upload your resume in Tab 2 first.")

        sections = [s for s in (uploaded_resume.get("sections") or []) if "SUMMARY" not in (s.get("heading") or "").upper()]
        contact = dict(uploaded_resume.get("contact") or {})
        if candidate_profile:
            for ck, pk in [
                ("name", "full_name"),
                ("first_name", "first_name"),
                ("last_name", "last_name"),
                ("email", "email"),
                ("phone", "phone"),
                ("location", "location"),
                ("linkedin", "linkedin"),
                ("github", "github"),
                ("portfolio", "portfolio"),
                ("current_company", "current_company"),
            ]:
                if candidate_profile.get(pk):
                    contact[ck] = candidate_profile[pk]
        jd_text = (job.get("description") or "")[:4500]
        company, title = sanitize_company_and_title(job.get("company") or "", job.get("title") or "", job.get("url") or "", jd_text)
        job["company"] = company
        job["title"] = title

        employers = extract_candidate_employers_from_sections(sections)

        structured_fields: List[Dict[str, Any]] = []
        if form_fields:
            structured_fields = form_fields
        elif form_questions:
            for idx, q in enumerate(form_questions):
                if q and len(q.strip()) > 2:
                    structured_fields.append({"id": f"q_{idx}", "question": q.strip(), "field_type": "text", "options": []})

        extracted_kws = extract_jd_keywords_from_text(title, jd_text)
        saved_memory = load_answer_memory(user_id=user_id)

        # Always run the v6.2-grade surgical keyword modification engine FIRST so every section & bullet is guaranteed to be tailored!
        surgical = surgically_modify_sections_with_keywords(sections, extracted_kws, company, title)
        base_mod_sections = surgical["modified_sections"]
        base_highlights = surgical["highlighted_bullets"]

        # Build a lookup set of raw original lines so if the LLM lazily returns an unmodified bullet, we replace it with our tailored bullet!
        raw_original_bullets = set()
        for s in sections:
            for ln in s.get("lines") or []:
                if not is_header_line(ln, s.get("heading", "")):
                    raw_original_bullets.add(ln.strip())

        pre_matched_qna: Dict[str, str] = {}
        question_sources: Dict[str, str] = {}
        for f_obj in structured_fields:
            q = (f_obj.get("question") or "").strip()
            opts = f_obj.get("options") or []
            if not q:
                continue
            matched = match_saved_answer_for_question(q, user_id=user_id, options=opts)
            if matched is not None and matched != "":
                pre_matched_qna[q] = matched
                question_sources[q] = "learned_memory"
            else:
                synth = synthesize_resume_grounded_answer_for_question(
                    q, company, title, extracted_kws, contact, base_highlights, employers=employers, options=opts, candidate_profile=candidate_profile, user_id=user_id
                )
                if synth:
                    pre_matched_qna[q] = synth
                    question_sources[q] = "resume_grounded"

        if self.is_configured():
            logger.info("🤖 [LLM TAILOR] Calling %s:%s for %s — %s (Employers: %s)", self.provider, self.model, company, title, employers)
            # Pass `base_mod_sections` (already keyword-tailored!) to the LLM so the LLM starts with the JD-modified bullets and refines them even further!
            prompt = (
                "You are an elite Product, Program & Project Management Resume Editor and Universal Application Form Filler.\n"
                f"Actively tailor the candidate's RESUME SECTIONS below for the {title} role at {company} by weaving the extracted JD keywords "
                f"({', '.join(extracted_kws)}) into TECHNICAL SKILLS, WORK EXPERIENCE (every bullet under {', '.join(employers)}), and PROJECTS (all 3 projects), AND answer EVERY field in DETECTED PAGE FIELDS.\n\n"
                "STRICT TAILORING & 1-PAGE RULES:\n"
                "1. Preserve the candidate's own uploaded resume sections cleanly so the resume fits strictly on 1 page.\n"
                f"2. Keep the candidate's exact employer header lines ({', '.join(employers)}) in WORK EXPERIENCE, and actively tailor every bullet underneath each employer (all listed employers from the uploaded resume) to match {company}'s JD keywords ({', '.join(extracted_kws)}).\n"
                "3. Write in crisp, natural, executive Product/Program/Project Management English while preserving 100% of the candidate's real metrics, dates, and employers — NEVER invent fake companies or metrics.\n"
                "4. In field_answers.custom_qna, use CANDIDATE LEARNED Q&A STORAGE (`answer_memory.json`) for personal/work-auth/visa/logistics questions, pick the exact string from 'options' when 'options' is non-empty, and write a specific, tailored answer referencing target company "
                f"'{company}' and the candidate's employers ({', '.join(employers)}) for every open-ended question!\n\n"
                f"=== CANDIDATE JD-TAILORED BASELINE RESUME SECTIONS (REFINE & ENHANCE FURTHER FOR {company.upper()}) ===\n{json.dumps(base_mod_sections, indent=2)}\n\n"
                f"=== CANDIDATE LEARNED Q&A STORAGE (answer_memory.json) ===\n{json.dumps(saved_memory)}\n\n"
                f"=== TARGET JOB POSTING ===\nTarget Company: {company}\nTarget Role: {title}\nExtracted Keywords: {', '.join(extracted_kws)}\nJob Description:\n{jd_text}\n\n"
                f"=== DETECTED PAGE FIELDS ===\n{json.dumps(structured_fields[:35])}\n\n"
                "Return STRICT JSON ONLY with this exact structure:\n"
                "{\n"
                '  "jd_scope": "2-sentence summary of role scope and tailoring",\n'
                '  "extracted_keywords": ["keyword1", "keyword2", "..."],\n'
                '  "modified_sections": [\n'
                '    {"heading": "TECHNICAL SKILLS", "lines": ["..."]},\n'
                '    {"heading": "WORK EXPERIENCE", "lines": ["..."]},\n'
                '    {"heading": "EDUCATION", "lines": ["..."]},\n'
                '    {"heading": "PROJECTS", "lines": ["..."]}\n'
                "  ],\n"
                '  "highlighted_modified_bullets": ["Top 6 tailored bullets"],\n'
                '  "field_answers": {\n'
                '    "why_company": "Tailored 3-sentence response",\n'
                '    "most_impressive_project": "Tailored 3-sentence response",\n'
                '    "cover_letter": "Tailored 2-paragraph cover letter",\n'
                '    "custom_qna": {"Exact question string": "Exact chosen option or tailored answer"}\n'
                "  }\n"
                "}"
            )
            llm_res = await self._call_llm_json(prompt)
            if llm_res and llm_res.get("modified_sections"):
                clean_secs = [s for s in llm_res["modified_sections"] if "SUMMARY" not in (s.get("heading") or "").upper()]
                # Ensure no section or bullet was accidentally left unmodified by merging with `base_mod_sections` if needed
                base_sec_map = {s["heading"].upper(): s["lines"] for s in base_mod_sections}
                for sec_obj in clean_secs:
                    h_up = (sec_obj.get("heading") or "").upper()
                    if h_up in ("WORK EXPERIENCE", "PROJECTS", "TECHNICAL SKILLS") and h_up in base_sec_map:
                        base_lines = base_sec_map[h_up]
                        llm_lines = sec_obj.get("lines") or []
                        if len(llm_lines) == len(base_lines):
                            merged_lines = []
                            for l_ln, b_ln in zip(llm_lines, base_lines):
                                # If the LLM returned the raw untailored bullet verbatim, use the surgical JD-modified bullet!
                                if l_ln.strip() in raw_original_bullets and b_ln.strip() != l_ln.strip():
                                    merged_lines.append(b_ln)
                                else:
                                    merged_lines.append(l_ln)
                            sec_obj["lines"] = merged_lines

                fa = llm_res.get("field_answers") or {}
                llm_qna = fa.get("custom_qna") or {}
                merged_qna = dict(pre_matched_qna)
                newly_learned_from_llm = []
                for q_k, q_v in llm_qna.items():
                    if q_v and (q_k not in merged_qna or question_sources.get(q_k) != "learned_memory"):
                        merged_qna[q_k] = str(q_v).strip()
                        question_sources[q_k] = f"llm ({llm_res.get('_provider_tag')})"
                        if len(str(q_v)) < 180 and company.lower() not in str(q_v).lower():
                            newly_learned_from_llm.append({"question": q_k, "answer": str(q_v).strip(), "field_type": "llm_cached"})
                if newly_learned_from_llm:
                    record_learned_answers(newly_learned_from_llm)
                fa["custom_qna"] = merged_qna
                fa["question_sources"] = question_sources
                logger.info("✅ [LLM TAILOR] Tailored 1-Page Resume for %s — %s (Employers: %s | Keywords: %s)", company, title, employers, extracted_kws[:6])
                return {
                    "contact": contact,
                    "employers": employers,
                    "jd_scope": llm_res.get("jd_scope", f"Actively tailored Skills, Experience ({', '.join(employers)}) & Projects for {title} at {company}."),
                    "extracted_keywords": llm_res.get("extracted_keywords") or extracted_kws,
                    "modified_summary": "",
                    "modified_sections": clean_secs or base_mod_sections,
                    "tailored_bullets": llm_res.get("highlighted_modified_bullets") or base_highlights,
                    "field_answers": fa,
                    "llm_provider_used": llm_res.get("_provider_tag", "llm"),
                }

        logger.info("✅ [SURGICAL TAILOR] Tailored 1-Page Resume for %s — %s (Employers: %s | Keywords: %s)", company, title, employers, extracted_kws[:6])
        why_ans = synthesize_resume_grounded_answer_for_question("why do you want to work here", company, title, extracted_kws, contact, base_highlights, employers=employers)
        proj_ans = synthesize_resume_grounded_answer_for_question("most impressive project", company, title, extracted_kws, contact, base_highlights, employers=employers)
        cov_ans = synthesize_resume_grounded_answer_for_question("cover letter", company, title, extracted_kws, contact, base_highlights, employers=employers)
        return {
            "contact": contact,
            "employers": employers,
            "jd_scope": f"Tailored Technical Skills, Work Experience ({', '.join(employers)}) & Projects for {title} at {company} with JD keywords: {', '.join(extracted_kws[:8])}.",
            "extracted_keywords": extracted_kws,
            "modified_summary": "",
            "modified_sections": base_mod_sections,
            "tailored_bullets": base_highlights,
            "field_answers": {
                "why_company": why_ans,
                "most_impressive_project": proj_ans,
                "cover_letter": cov_ans,
                "custom_qna": pre_matched_qna,
                "question_sources": question_sources,
            },
            "llm_provider_used": "surgical_keyword_weaver",
        }

    async def _call_llm_json(self, prompt: str) -> Dict[str, Any]:
        use_openai = (self.provider == "openai" and self.openai_key) or (bool(self.openai_key) and not self.anthropic_key)
        try:
            async with httpx.AsyncClient(timeout=35.0) as client:
                if use_openai:
                    model_name = self.model if "gpt" in self.model else "gpt-4o-mini"
                    resp = await client.post(
                        "https://api.openai.com/v1/chat/completions",
                        headers={"Authorization": f"Bearer {self.openai_key}"},
                        json={
                            "model": model_name,
                            "response_format": {"type": "json_object"},
                            "messages": [
                                {"role": "system", "content": "You actively rewrite resume skills, work experience bullets, and project bullets in natural, grammatically flawless executive English to incorporate JD keywords while preserving the candidate's exact employer headers and dates."},
                                {"role": "user", "content": prompt},
                            ],
                            "temperature": 0.25,
                        },
                    )
                    if resp.status_code == 200:
                        data = json.loads(resp.json()["choices"][0]["message"]["content"])
                        data["_provider_tag"] = f"openai:{model_name}"
                        return data
                    else:
                        logger.warning("OpenAI API returned status %d (falling back to surgical v6.2/v6.4 keyword weaver): %s", resp.status_code, resp.text[:200])
                elif self.anthropic_key:
                    model_name = self.model if "claude" in self.model else "claude-3-5-sonnet-latest"
                    resp = await client.post(
                        "https://api.anthropic.com/v1/messages",
                        headers={
                            "x-api-key": self.anthropic_key,
                            "anthropic-version": "2023-06-01",
                            "content-type": "application/json",
                        },
                        json={
                            "model": model_name,
                            "max_tokens": 2500,
                            "messages": [{"role": "user", "content": prompt}],
                        },
                    )
                    if resp.status_code == 200:
                        txt = resp.json()["content"][0]["text"].strip()
                        s, e = txt.find("{"), txt.rfind("}")
                        if s != -1 and e != -1:
                            data = json.loads(txt[s : e + 1])
                            data["_provider_tag"] = f"anthropic:{model_name}"
                            return data
                    else:
                        logger.warning("Anthropic API returned status %d (falling back to surgical v6.2/v6.4 keyword weaver): %s", resp.status_code, resp.text[:200])
        except Exception as e:
            logger.warning("LLM 4-step call error (using surgical v6.2/v6.4 keyword weaver): %s", e)
        return {}
