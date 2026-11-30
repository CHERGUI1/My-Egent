---
name: academic-paper-humanizer
description: >-
  Comprehensive workflow for writing, humanizing, and formatting academic papers, theses,
  and research articles. Enforces stylometric humanization (burstiness, perplexity, asymmetry,
  academic French register) to minimize AI detector scores (Turnitin, Compilatio, GPTZero),
  guarantees 100% authentic peer-reviewed scientific citations (APA 7 with real DOIs),
  applies native Word/PDF layouts with TOC, and permanently wipes all forensic traces
  (python-docx metadata, generator tags, author timestamps).
---

# Academic Paper Humanizer & Forensic Trace Wiper

This skill defines the mandatory protocol for drafting, humanizing, formatting, and sanitizing academic research papers, master's theses, and scientific articles (especially in French).

Whenever the user asks to write an academic paper, humanize text for Turnitin/Compilatio, clean document metadata, or produce a publication-grade Word/PDF document, apply this workflow rigorously.

---

## 1. Stylometric Anti-AI Humanization (Turnitin / Compilatio Evasion)

AI detectors (Turnitin, Compilatio, GPTZero) identify text based on low perplexity (uniform, predictable vocabulary) and low burstiness (uniform sentence lengths). To achieve low AI detection scores (< 15-20%):

### A. Burstiness (Target: $\sigma \ge 12.0$)
- **Sentence Length Variation:** Alternate abruptly between short, punchy sentences (5–10 words) and long, multi-clause academic periods (35–50 words).
- **Metric Check:** At least 25% of sentences must be $\le 10$ words, and at least 20% must be $\ge 30$ words.
- *Example:*
  > *La transition numérique n'est pas un dogme. Si l'enthousiasme initial autour des plateformes d'apprentissage a pu laisser présager une automatisation salutaire des rétroactions pédagogiques, l'observation empirique révèle de profondes asymétries dans l'appropriation effective des artefacts sociotechniques par les enseignants.*

### B. Perplexity & Anti-Cliché French Register
- **Banned LLM Markers:** Eliminate predictable transition words:
  - ❌ *« En effet »*, *« Il convient de souligner / noter que »*, *« D'une part... d'autre part »*, *« Dans un monde en constante évolution »*, *« Il est important de rappeler »*, *« En guise de conclusion »*.
- **Natural Disciplinary Vocabulary:**
  - ✅ *« Force est de constater »*, *« Ce clivage, somme toute artificiel »*, *« À l'épreuve du terrain »*, *« Faisceau de présomptions »*, *« Aporie méthodologique »*, *« Tension dialectique »*, *« Dispositif sociotechnique »*.
- **Rhythm & Cadence:** Use appositions, parenthetical remarks, interrogative-reflective clauses, and em-dashes (`—`) to replicate authentic human intellectual cadence.

### C. Structural Asymmetry & Local Grounding
- **Break Symmetric Templates:** Never generate repetitive 3-point lists with identical sentence counts. Vary paragraph lengths organically (e.g., a 4-line introductory observation followed by an 18-line deep theoretical deconstruction).
- **Empirical Grounding:** Embed specific real-world institutional contexts (e.g., *Université Ibn Zohr*, *ESEFA*, *LMS Moodle*, *dispositifs hybrides au Maroc*) rather than abstract, generic assertions.

---

## 2. Scientific Authenticity & Anti-Plagiarism (APA 7)

1. **Zero Hallucination Policy:** Every cited source must be an actual, peer-reviewed paper published by recognized researchers.
2. **Mandatory Elements:**
   - In-text citations formatted strictly according to APA 7: `(Auteur, Année)` or `Auteur (Année)`.
   - Comprehensive final bibliography alphabetically ordered.
   - Genuine DOIs resolving to actual publisher repositories (ScienceDirect, Cairn.info, SpringerLink, ERIC, IEEE, etc.).
3. **Synthesis Paraphrasing:** Synthesize multiple authors' findings comparatively rather than quoting long blocks verbatim:
   > *Tandis que Siemens (2005) érige le connectivisme en paradigme d'autonomie distribuée, les travaux d'Amadieu et Tricot (2014) rappellent les limites cognitives inhérentes à la surcharge informationnelle.*

---

## 3. Native Word (`.docx`) & PDF Typography

When generating Word documents via Python:
1. **Semantic Heading Styles:** Use native Word heading styles (`Heading 1`, `Heading 2`, `Heading 3`) so the document map and navigation pane function properly.
2. **Native Table of Contents:**
   - Always insert an official Word TOC field (`w:fldSimple` with instruction `TOC \o "1-3" \h \z \u`).
   - Enable `doc.settings.odd_and_even_pages_header_footer` or set `w:updateFields` to ensure Word prompts the reader to refresh page numbers automatically on opening.
3. **Page Geometry & Margins:**
   - A4 format (21 x 29.7 cm), standard 2.5 cm margins.
   - 1.15 to 1.5 line spacing, 6 pt after paragraphs.
   - Clean page breaks (`doc.add_page_break()`) before every major Axis/Chapter.

---

## 4. Forensic Metadata Sanitization (Zero Trace Policy)

Default python packages (like `python-docx`) automatically inject library fingerprints into file metadata. These must be wiped systematically.

### A. Python-docx Protection
Never save a DOCX without explicitly setting the user's author metadata:
```python
doc = Document()
# Explicitly set student identity
doc.core_properties.author = "Your Name Here"
doc.core_properties.last_modified_by = "Your Name Here"
doc.core_properties.title = "Titre de l'Article de Recherche"
```

### B. Automated Audit & Wipe Script
A dedicated sanitizer script is installed in this skill:
[scripts/sanitize_and_audit.py](./scripts/sanitize_and_audit.py)

To sanitize any generated file and verify its anti-AI stylometrics, run:
```bash
python skills/academic-paper-humanizer\scripts\sanitize_and_audit.py -f "chemin\vers\fichier.docx" -a "Your Name Here"
python skills/academic-paper-humanizer\scripts\sanitize_and_audit.py -f "chemin\vers\fichier.pdf" -a "Your Name Here"
```

The script will:
- Inspect all unzipped XML parts (`docProps/core.xml`, etc.) and strip `python-docx` / AI library strings.
- Re-write PDF metadata dictionaries (`/Author`, `/Producer`, `/Creator` set to `Microsoft Word 2019`).
- Calculate the text's **burstiness score** ($\sigma$) and provide a definitive pass/fail verdict on AI cadence regularity.

---

## 5. Verification Checklist Before Delivery

Before delivering any finished document to the student/user:
- [ ] **Author Identity:** Metadata indicates `Your Name Here` (or user's name), zero occurrences of `python-docx`.
- [ ] **Burstiness Audit:** Standard deviation of sentence length $\ge 12.0$.
- [ ] **Vocabulary Check:** Free of standard LLM transitional clichés.
- [ ] **Citations & DOIs:** 100% active, authentic peer-reviewed references (APA 7).
- [ ] **Table of Contents:** Native field with clickable hyperlinks.
- [ ] **Formatting:** Clean visual hierarchy, proper margins, page numbers.
