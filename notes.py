"""Reading notes from uploaded files (.pptx, .docx, .pdf, .txt, .md) and picking the most
relevant parts of long notes. Standard library only (PDF needs pypdf).

Copied unchanged from the earlier board-only app (legacy/server.py), so poc_server.py
doesn't depend on the legacy folder."""
import io
import re
import zipfile
import xml.etree.ElementTree as ET

STOPWORDS = set("""a an and are as at be been but by can do does for from has have how i if in into is it its
of on or so than that the their them then there these they this to was we were what when which who why will
with you your our not no yes also more most such each other some any all very just about over""".split())


def _xml_text(data, tag):
    """Collect text from all elements whose tag ends with `tag` (ignores XML namespaces)."""
    root = ET.fromstring(data)
    parts = []
    for el in root.iter():
        if el.tag.endswith("}" + tag) and el.text:
            parts.append(el.text)
    return parts


def extract_pptx(raw):
    with zipfile.ZipFile(io.BytesIO(raw)) as z:
        names = [n for n in z.namelist() if re.match(r"ppt/slides/slide\d+\.xml$", n)]
        names.sort(key=lambda n: int(re.findall(r"\d+", n)[-1]))
        slides = []
        for i, name in enumerate(names, 1):
            root = ET.fromstring(z.read(name))
            paras = []
            for p in root.iter():
                if p.tag.endswith("}p"):
                    t = "".join(r.text or "" for r in p.iter() if r.tag.endswith("}t")).strip()
                    if t:
                        paras.append(t)
            if paras:
                slides.append(f"--- Slide {i} ---\n" + "\n".join(paras))
        return "\n\n".join(slides)


def extract_docx(raw):
    with zipfile.ZipFile(io.BytesIO(raw)) as z:
        root = ET.fromstring(z.read("word/document.xml"))
    paras = []
    for p in root.iter():
        if p.tag.endswith("}p"):
            t = "".join(r.text or "" for r in p.iter() if r.tag.endswith("}t")).strip()
            if t:
                paras.append(t)
    return "\n".join(paras)


def extract_pdf(raw):
    try:
        from pypdf import PdfReader  # optional: copy the pypdf folder next to server.py
    except ImportError:
        raise ValueError("PDF needs the pypdf package on the board. Copy and paste the text instead, "
                         "or export the slides as .pptx.")
    reader = PdfReader(io.BytesIO(raw))
    pages = []
    for i, page in enumerate(reader.pages, 1):
        t = (page.extract_text() or "").strip()
        if t:
            pages.append(f"--- Page {i} ---\n{t}")
    return "\n\n".join(pages)


def extract_text(filename, raw):
    name = filename.lower()
    if name.endswith(".pptx"):
        return extract_pptx(raw)
    if name.endswith(".docx"):
        return extract_docx(raw)
    if name.endswith(".pdf"):
        return extract_pdf(raw)
    if name.endswith((".txt", ".md")):
        return raw.decode("utf-8", "replace")
    raise ValueError("Unsupported file type. Use .txt, .md, .pptx, .docx or .pdf.")


def _words(text):
    return {w for w in re.findall(r"[a-z0-9]+", text.lower()) if len(w) > 2 and w not in STOPWORDS}


def pick_relevant(notes, explanation, budget):
    """If the reference material is too long, keep the chunks that best match the explanation."""
    if len(notes) <= budget:
        return notes
    chunks = [c.strip() for c in re.split(r"\n\s*\n|(?=--- (?:Slide|Page) \d+ ---)", notes) if c and c.strip()]
    target = _words(explanation)
    scored = sorted(range(len(chunks)), key=lambda i: len(_words(chunks[i]) & target), reverse=True)
    keep, used = set(), 0
    for i in scored:
        size = len(chunks[i]) + 2
        if used + size > budget:
            continue
        keep.add(i)
        used += size
    if not keep:  # one huge chunk: just take its start
        return notes[:budget]
    return "\n\n".join(chunks[i] for i in sorted(keep))
