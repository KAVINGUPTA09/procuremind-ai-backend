import re
from langchain_text_splitters import RecursiveCharacterTextSplitter
from sqlalchemy import delete
from sqlalchemy.orm import Session

from app.database.database import SessionLocal
from app.database.models import DocumentChunk

STOPWORDS = {
    "a", "an", "and", "are", "as", "at", "be", "been", "being", "but",
    "by", "can", "could", "did", "do", "does", "for", "from", "had",
    "has", "have", "he", "her", "hers", "him", "his", "how", "i", "if",
    "in", "into", "is", "it", "its", "may", "might", "more", "most",
    "my", "of", "on", "or", "our", "ours", "shall", "she",
    "should", "so", "than", "that", "the", "their", "theirs", "them",
    "then", "there", "these", "they", "this", "those", "to", "was",
    "we", "were", "what", "when", "where", "which", "who", "whom", "why",
    "will", "with", "would", "you", "your", "yours",
}
BROAD_QUERY_PATTERN = re.compile(
    r"\b(?:compare|summary|summaries|summarize|overall)\b|\ball\s+vendors\b",
    re.IGNORECASE,
)
BROAD_QUERY_WORDS = {
    "all", "compare", "overall", "summaries", "summarize", "summary",
    "vendor", "vendors",
}
PROCUREMENT_SYNONYM_GROUPS = (
    {"penalty", "fine", "delay", "late"},
    {"warranty", "guarantee"},
    {"payment", "net", "advance"},
    {"gst", "tax"},
    {"delivery", "shipment", "leadtime"},
)


# 1. Chunking
def chunk_text(text: str, chunk_size: int = 800, chunk_overlap: int = 150) -> list[str]:
    if not text or not text.strip():
        return []

    text_splitter = RecursiveCharacterTextSplitter(
        chunk_size=chunk_size,
        chunk_overlap=chunk_overlap,
        separators=["\n\n", "\n", ". ", "!", "?", " ", ""],
    )
    return text_splitter.split_text(text.strip())


# 2. Indexing (legacy public name retained)
def store_documents_in_chromadb(
    analysis_id,
    user_id,
    text: str,
    vendor_name: str = "General",
    doc_type: str = "quotation",
    db: Session | None = None,
) -> int:
    chunks = chunk_text(text)
    if not chunks:
        return 0

    vendor = _document_vendor(vendor_name, doc_type)
    session = db if db is not None else SessionLocal()
    close_session = db is None

    try:
        session.query(DocumentChunk).filter(
            DocumentChunk.user_id == user_id,
            DocumentChunk.analysis_id == analysis_id,
            DocumentChunk.vendor == vendor,
        ).delete(synchronize_session=False)

        session.add_all(
            [
                DocumentChunk(
                    user_id=user_id,
                    analysis_id=analysis_id,
                    vendor=vendor,
                    chunk_index=index,
                    content=chunk,
                    embedding=None,
                )
                for index, chunk in enumerate(chunks)
            ]
        )
        session.commit()
        return len(chunks)
    except Exception:
        session.rollback()
        raise
    finally:
        if close_session:
            session.close()


def _document_vendor(vendor_name: str, doc_type: str) -> str:
    vendor = vendor_name.strip()
    if doc_type.casefold() == "rfq" or vendor.casefold() == "rfq":
        return "RFQ"

    if vendor.casefold().startswith("vendor quote -"):
        vendor = vendor.split("-", 1)[1].strip()
    return f"Vendor Quote - {vendor}"


# 4. Keyword search
def semantic_search(
    query: str,
    user_id,
    analysis_id=None,
    top_k: int = 8,
    db: Session | None = None,
    allow_cross_user_chunks: bool = False,
):
    top_k = max(1, min(int(top_k), 15))
    if not query or not query.strip():
        return []

    query_terms = _tokenize(query)
    if not query_terms:
        return []

    broad_query = bool(BROAD_QUERY_PATTERN.search(query))
    specific_query = " ".join(
        word
        for word in re.findall(r"[^\W_]+", query.casefold(), flags=re.UNICODE)
        if word not in STOPWORDS and word not in BROAD_QUERY_WORDS
    )
    specific_terms = _tokenize(specific_query)
    filters = []
    if not allow_cross_user_chunks or analysis_id in (None, ""):
        filters.append(DocumentChunk.user_id == user_id)
    if analysis_id not in (None, ""):
        filters.append(DocumentChunk.analysis_id == analysis_id)

    session = db if db is not None else SessionLocal()
    close_session = db is None

    try:
        rows = session.query(DocumentChunk).filter(
            *filters
        ).order_by(
            DocumentChunk.vendor,
            DocumentChunk.chunk_index,
            DocumentChunk.id,
        ).all()
    finally:
        if close_session:
            session.close()

    candidates = []
    seen_ids = set()
    seen_texts = set()
    has_specific_match = False
    for row in rows:
        normalized = " ".join(row.content.strip().split()).lower()
        if row.id in seen_ids or normalized in seen_texts:
            continue

        document_terms = _tokenize(normalized)
        overlap = query_terms & document_terms
        if overlap:
            has_specific_match = True
        elif not broad_query:
            continue

        if broad_query and specific_terms and not overlap:
            score = 0.0
        else:
            score = len(overlap) / max(len(query_terms), 1)

        seen_ids.add(row.id)
        seen_texts.add(normalized)
        candidates.append(
            {
                "id": row.id,
                "text": row.content,
                "vendor": row.vendor,
                "score": score,
                "normalized": normalized,
            }
        )

    if broad_query and specific_terms and not has_specific_match:
        return []

    candidates.sort(
        key=lambda item: (
            -item["score"],
            item["vendor"].casefold(),
            item["id"],
        )
    )

    selected = []
    selected_ids = set()
    selected_texts = set()
    vendor_counts = {}
    include_rfq_in_balance = broad_query or len(candidates) <= top_k

    for max_vendor_chunks in (1, 2):
        for candidate in candidates:
            vendor_key = candidate["vendor"].casefold()
            if (
                (
                    vendor_key == "rfq"
                    and not (
                        include_rfq_in_balance
                        and max_vendor_chunks == 1
                    )
                )
                or vendor_counts.get(vendor_key, 0) >= max_vendor_chunks
                or candidate["id"] in selected_ids
                or candidate["normalized"] in selected_texts
            ):
                continue
            selected.append(candidate)
            selected_ids.add(candidate["id"])
            selected_texts.add(candidate["normalized"])
            vendor_counts[vendor_key] = vendor_counts.get(vendor_key, 0) + 1
            if len(selected) == top_k:
                break
        if len(selected) == top_k:
            break

    if len(selected) < top_k:
        for candidate in candidates:
            if (
                candidate["id"] in selected_ids
                or candidate["normalized"] in selected_texts
            ):
                continue
            selected.append(candidate)
            selected_ids.add(candidate["id"])
            selected_texts.add(candidate["normalized"])
            if len(selected) == top_k:
                break

    return [
        {"text": item["text"], "vendor": item["vendor"]}
        for item in selected
    ]


def _tokenize(text: str) -> set[str]:
    text = re.sub(
        r"\blead[\s_-]+time\b",
        "leadtime",
        text.casefold(),
    )
    terms = set()
    for word in re.findall(r"[^\W_]+", text, flags=re.UNICODE):
        if word in STOPWORDS:
            continue
        terms.update(_word_forms(word))

    for synonym_group in PROCUREMENT_SYNONYM_GROUPS:
        group_terms = set().union(
            *(_word_forms(word) for word in synonym_group)
        )
        if terms.intersection(group_terms):
            terms.update(group_terms)
    return terms


def _word_forms(word: str) -> set[str]:
    forms = {word}

    if len(word) > 4 and word.endswith("ies"):
        forms.update((word[:-3], word[:-3] + "y"))
    if len(word) > 5 and word.endswith("ing"):
        root = word[:-3]
        forms.update((root, root + "e"))
        if len(root) > 2 and root[-1] == root[-2]:
            forms.add(root[:-1])
    if len(word) > 4 and word.endswith("ed"):
        root = word[:-2]
        forms.update((root, root + "e"))
        if len(root) > 2 and root[-1] == root[-2]:
            forms.add(root[:-1])
    if len(word) > 4 and word.endswith("es"):
        forms.update((word[:-2], word[:-1]))
    elif len(word) > 3 and word.endswith("s"):
        forms.add(word[:-1])
    if len(word) > 4 and word.endswith("y"):
        forms.add(word[:-1])

    return forms


# 5. Augmentation (structured data + retrieved docs + recent messages)
def augment_prompt(
    top_k_docs: list[dict],
    query: str,
    structured_data: str = "",
    chat_history: list[dict[str, str]] | None = None,
) -> str:
    context = "\n\n".join(
        f"[{_clean_vendor_name(doc['vendor'])}]: {doc['text']}"
        for doc in top_k_docs
    )
    history = "\n".join(
        f"{message['role']}: {message['content']}"
        for message in (chat_history or [])
    )
    return (
        "Answer only from the supplied procurement data. Do not infer or invent missing facts.\n"
        "Use STRUCTURED ANALYSIS DATA for exact scores, totals, rankings, and compliance percentages.\n"
        "Use DOCUMENT CONTEXT for clauses and details from the PDFs.\n"
        "Use RECENT CONVERSATION only to understand follow-up references; it is not evidence.\n"
        "For multiple-vendor comparisons, use a concise Markdown table and add 1-2 short takeaway bullets only when useful.\n"
        "For a single vendor or clause question, answer directly or with concise bullets and bold vendor names.\n"
        "Do not use raw HTML, JSON dumps, internal IDs, filler introductions, or excessive blank lines.\n"
        'If the supplied data does not answer the question, say "No relevant information found in documents."\n\n'
        f"STRUCTURED ANALYSIS DATA:\n{structured_data or 'None available.'}\n\n"
        f"DOCUMENT CONTEXT:\n{context or 'None available.'}\n\n"
        f"RECENT CONVERSATION:\n{history or 'None.'}\n\n"
        f"QUESTION:\n{query}"
    )


# 6. Generation (LLM call)
def ask_chatbot(
    query: str,
    user_id,
    llm,
    analysis_id=None,
    top_k: int = 8,
    structured_data: str = "",
    chat_history: list[dict[str, str]] | None = None,
    db: Session | None = None,
    allow_cross_user_chunks: bool = False,
) -> dict:
    top_k_docs = semantic_search(
        query,
        user_id,
        analysis_id,
        top_k,
        db=db,
        allow_cross_user_chunks=allow_cross_user_chunks,
    )
    used_structured_data = bool(structured_data and structured_data.strip())
    if not top_k_docs and not used_structured_data:
        return shape_response(
            "No relevant information found in documents.",
            [],
            used_structured_data=False,
        )

    combined_prompt = augment_prompt(
        top_k_docs,
        query,
        structured_data,
        chat_history,
    )

    response = llm.invoke(combined_prompt)
    answer = response.content if hasattr(response, "content") else str(response)

    return shape_response(
        answer,
        top_k_docs,
        used_structured_data=used_structured_data,
    )


def delete_analysis_docs(
    analysis_id,
    user_id,
    db: Session | None = None,
) -> bool:
    close_session = db is None
    session = db

    try:
        if session is None:
            session = SessionLocal()

        session.execute(
            delete(DocumentChunk).where(
                DocumentChunk.user_id == user_id,
                DocumentChunk.analysis_id == analysis_id,
            )
        )
        session.commit()
        return True
    except Exception as e:
        if session is not None:
            session.rollback()
        print("PostgreSQL document chunk deletion error:", e)
        return False
    finally:
        if close_session and session is not None:
            session.close()


def shape_response(
    answer: str,
    documents: list[dict],
    used_structured_data: bool,
) -> dict:
    clean_answer = re.sub(
        r"\n{3,}",
        "\n\n",
        "\n".join(line.rstrip() for line in str(answer).splitlines()).strip(),
    )
    if clean_answer.casefold() == "no relevant information found in documents.":
        used_structured_data = False

    context = []
    sources = []
    seen_sources = set()

    for document in documents:
        vendor = str(document.get("vendor", "General")).strip()
        clean_vendor = _clean_vendor_name(vendor)
        source = "RFQ" if clean_vendor.casefold() == "rfq" else clean_vendor
        if source and source.casefold() not in seen_sources:
            sources.append(source)
            seen_sources.add(source.casefold())
        context.append(
            {
                "text": re.sub(r"\s+", " ", str(document.get("text", ""))).strip(),
                "vendor": vendor,
            }
        )

    return {
        "answer": clean_answer,
        "context": context,
        "sources": sources,
        "used_structured_data": used_structured_data,
    }


def _clean_vendor_name(vendor: str) -> str:
    return re.sub(
        r"^Vendor Quote\s*-\s*",
        "",
        str(vendor).strip(),
        flags=re.IGNORECASE,
    ).strip()