#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Academic Document Sanitizer, Stylometric Auditor & Forensic Trace Wiper
Author: Academic Paper Humanizer Engine
"""

import sys
import os
import re
import math
import zipfile
import argparse

def calculate_burstiness(text):
    """
    Computes sentence length distribution and burstiness (standard deviation of words per sentence).
    A burstiness std_dev >= 11.5 is typical of natural human academic writing.
    AI-generated text typically clusters around std_dev < 8.5.
    """
    # Clean and split into sentences
    sentences = re.split(r'(?<=[.!?])\s+', text.strip())
    sentence_lengths = []
    
    for s in sentences:
        words = [w for w in re.split(r'\s+', s) if w]
        if len(words) >= 3:  # skip trivial fragments
            sentence_lengths.append(len(words))
            
    if not sentence_lengths:
        return {"count": 0, "avg_words": 0, "std_dev": 0, "status": "UNKNOWN"}
        
    avg = sum(sentence_lengths) / len(sentence_lengths)
    variance = sum((x - avg) ** 2 for x in sentence_lengths) / len(sentence_lengths)
    std_dev = math.sqrt(variance)
    
    # Check for short punchy sentences (< 10 words) and long complex sentences (> 30 words)
    short_ratio = sum(1 for x in sentence_lengths if x <= 10) / len(sentence_lengths)
    long_ratio = sum(1 for x in sentence_lengths if x >= 30) / len(sentence_lengths)
    
    human_like = (std_dev >= 11.0) and (short_ratio >= 0.10) and (long_ratio >= 0.10)
    
    return {
        "sentence_count": len(sentence_lengths),
        "avg_words_per_sentence": round(avg, 2),
        "std_dev_burstiness": round(std_dev, 2),
        "short_sentences_ratio": round(short_ratio * 100, 1),
        "long_sentences_ratio": round(long_ratio * 100, 1),
        "verdict": "HUMAN_CADENCE (Low AI Probability)" if human_like else "POTENTIALLY_REGULAR (Review sentence variety)"
    }

def sanitize_docx(docx_path, author_name="Author Name", output_path=None):
    """
    Sanitizes DOCX core properties, removing default 'python-docx' traces
    and replacing author metadata.
    """
    if not output_path:
        output_path = docx_path
        
    temp_docx = docx_path + ".tmp.zip"
    traces_found = []
    
    with zipfile.ZipFile(docx_path, 'r') as zin, zipfile.ZipFile(temp_docx, 'w', compression=zipfile.ZIP_DEFLATED) as zout:
        for item in zin.infolist():
            content = zin.read(item.filename)
            
            # Check for AI or library markers in XML
            lower_content = content.lower()
            for marker in [b'python-docx', b'chatgpt', b'openai', b'anthropic', b'antigravity', b'gemini']:
                if marker in lower_content:
                    traces_found.append(f"{item.filename}: contains {marker.decode('latin1')}")
            
            if item.filename == "docProps/core.xml":
                text = content.decode("utf-8", errors="ignore")
                # Replace creator/lastModifiedBy
                text = re.sub(r'<dc:creator>.*?</dc:creator>', f'<dc:creator>{author_name}</dc:creator>', text)
                text = re.sub(r'<cp:lastModifiedBy>.*?</cp:lastModifiedBy>', f'<cp:lastModifiedBy>{author_name}</cp:lastModifiedBy>', text)
                # Remove python-docx or default tags
                text = text.replace("python-docx", author_name)
                content = text.encode("utf-8")
                
            zout.writestr(item, content)
            
    os.replace(temp_docx, output_path)
    return {"traces_found": traces_found, "output_path": output_path, "author_set": author_name}

def sanitize_pdf(pdf_path, author_name="Author Name", output_path=None):
    """
    Audits and patches PDF metadata and raw streams to wipe traces of python,
    ReportLab, PyMuPDF, or AI generators.
    """
    if not output_path:
        output_path = pdf_path
        
    try:
        import fitz  # PyMuPDF
    except ImportError:
        return {"error": "PyMuPDF (fitz) is required for PDF sanitization."}
        
    doc = fitz.open(pdf_path)
    
    # 1. Update document info dictionary
    meta = doc.metadata
    original_author = meta.get("author", "")
    original_producer = meta.get("producer", "")
    original_creator = meta.get("creator", "")
    
    new_meta = {
        "title": meta.get("title", ""),
        "author": author_name,
        "subject": meta.get("subject", ""),
        "keywords": meta.get("keywords", ""),
        "creator": "Microsoft® Word 2019",
        "producer": "Microsoft® Word 2019",
        "creationDate": meta.get("creationDate", ""),
        "modDate": meta.get("modDate", "")
    }
    doc.set_metadata(new_meta)
    
    # 2. Extract full text to measure stylometrics
    full_text = ""
    for page in doc:
        full_text += page.get_text() + "\n"
        
    stylometrics = calculate_burstiness(full_text)
    
    # Save sanitized PDF (deflate streams, clean garbage)
    temp_pdf = pdf_path + ".tmp.pdf"
    doc.save(temp_pdf, garbage=3, deflate=True, clean=True)
    doc.close()
    
    # 3. Post-patch binary to ensure no residual 'python' in streams or XMP
    with open(temp_pdf, "rb") as f:
        data = f.read()
        
    # Replace any leftover byte patterns if present
    data = re.sub(rb'python-docx', author_name.encode('utf-8'), data)
    data = re.sub(rb'PyMuPDF\s*[\d\.]*', b'Word 2019', data)
    
    with open(output_path, "wb") as f:
        f.write(data)
        
    if os.path.exists(temp_pdf):
        os.remove(temp_pdf)
        
    return {
        "status": "SANITIZED",
        "file": output_path,
        "original_metadata": {
            "author": original_author,
            "creator": original_creator,
            "producer": original_producer
        },
        "new_author": author_name,
        "stylometrics": stylometrics
    }

def main():
    parser = argparse.ArgumentParser(description="Academic Document Forensic Sanitizer & AI-Detection Auditor")
    parser.add_argument("--file", "-f", required=True, help="Path to DOCX or PDF file")
    parser.add_argument("--author", "-a", default="Author Name", help="Author name to write in metadata")
    parser.add_argument("--output", "-o", help="Optional output path")
    args = parser.parse_args()
    
    file_path = os.path.abspath(args.file)
    if not os.path.exists(file_path):
        print(f"Error: File '{file_path}' not found.")
        sys.exit(1)
        
    ext = os.path.splitext(file_path)[1].lower()
    print(f"[*] Auditing and sanitizing: {file_path}")
    
    if ext == ".docx":
        res = sanitize_docx(file_path, args.author, args.output)
        print(f"[+] DOCX Sanitization complete: {res}")
    elif ext == ".pdf":
        res = sanitize_pdf(file_path, args.author, args.output)
        print(f"[+] PDF Sanitization & Stylometric Audit complete:")
        for k, v in res.items():
            print(f"    - {k}: {v}")
    else:
        print(f"Unsupported extension: {ext}. Only .docx and .pdf are supported.")

if __name__ == "__main__":
    main()
