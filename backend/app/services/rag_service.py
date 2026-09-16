import logging
from typing import List, Dict, Any, Optional
import re
from pathlib import Path

from app.core.config import get_settings
from app.db.chromadb import get_chroma_collection
from app.services.ingestion_service import IngestionService
from app.nlp.ner import extract_entities

logger = logging.getLogger("publichealth_ai.rag_service")
settings = get_settings()

# Load high-accuracy prompt template from file, fallback to a short default
_PROMPT_TEMPLATE = None
try:
    _PROMPT_PATH = Path(__file__).parent / "high_accuracy_rag_prompt.md"
    _PROMPT_TEMPLATE = _PROMPT_PATH.read_text(encoding="utf-8")
except Exception:
    _PROMPT_TEMPLATE = (
        "You are a high-accuracy medical/public-health question answering assistant. "
        "Answer the user's question ONLY from the provided PDF documents and retrieved chunks. "
        "Cite filename and page number for every factual statement. If evidence is insufficient, say so."
    )


def _normalize_topic(token: str) -> str:
    if not token:
        return ""
    t = token.strip().lower()
    if t in {"covid", "covid-19", "sars-cov-2"}:
        return "COVID-19"
    if t in {"dengue"}:
        return "Dengue"
    if t in {"malaria"}:
        return "Malaria"
    if t in {"tuberculosis", "tb"}:
        return "Tuberculosis"
    if t in {"influenza", "flu"}:
        return "Influenza"
    return token.strip()


def infer_topic_from_query(query: str) -> Optional[str]:
    """Extract primary disease/topic from user query using NER fallback."""
    ents = extract_entities(query)
    disease = None
    try:
        disease = (ents.disease or [None])[0]
    except Exception:
        disease = None

    if disease:
        return _normalize_topic(disease)

    # no explicit disease found
    return None


def retrieve_chunks_strict(query: str, top_k: int = None) -> List[Dict[str, Any]]:
    """Retrieve chunks strictly matching the inferred topic. Returns empty list if none found.

    Behavior:
    - Infer topic from query. If topic present, apply metadata filter on 'topic' first, then 'disease'.
    - Only return chunks whose metadata topic/disease equals the inferred topic (case-insensitive).
    - Do NOT fall back to other-topic documents when a topic is inferred.
    """
    top_k = top_k or settings.top_k
    collection = get_chroma_collection("public_health_rag")
    topic = infer_topic_from_query(query)

    # Prepare query embedding
    query_embeddings = IngestionService.generate_embeddings([query])
    query_vector = query_embeddings[0] if query_embeddings else [0.0] * 768

    if not topic:
        # No topic inferred: perform a normal (broad) retrieval but return results
        try:
            results = collection.query(query_embeddings=[query_vector], n_results=top_k)
        except Exception as err:
            logger.warning("ChromaDB query error (broad): %s", err)
            return []

        chunks = []
        if results and results.get("documents"):
            docs = results["documents"][0]
            metas = results["metadatas"][0]
            distances = results.get("distances", [[0.0] * len(docs)])[0]
            for idx in range(len(docs)):
                chunks.append({
                    "text": docs[idx],
                    "filename": metas[idx].get("filename") or metas[idx].get("doc_title") or "Verified Document",
                    "page_number": metas[idx].get("page_number", 1),
                    "doc_id": metas[idx].get("doc_id", f"doc_{idx}"),
                    "score": float(1.0 - distances[idx]) if idx < len(distances) else 0.0,
                    "topic": metas[idx].get("topic") or metas[idx].get("disease") or "",
                    "metadata": metas[idx],
                })
        # Apply similarity threshold to discard low-similarity chunks
        min_score = getattr(settings, "min_similarity_score", 0.15)
        filtered = [c for c in chunks if c.get("score", 0.0) >= min_score]
        # If filtering removed everything, fall back to returning top_k original
        return (filtered or chunks)[:top_k]

    # Topic inferred: perform strict metadata-filtered query
    preferred_keys = ["topic", "disease"]
    for key in preferred_keys:
        try:
            query_kwargs = {
                "query_embeddings": [query_vector],
                "n_results": top_k,
                "where": {key: topic},
            }
            results = collection.query(**query_kwargs)
        except Exception as err:
            logger.warning("ChromaDB query error (filtered by %s): %s", key, err)
            results = None

        chunks = []
        if results and results.get("documents") and len(results["documents"][0]) > 0:
            docs = results["documents"][0]
            metas = results["metadatas"][0]
            distances = results.get("distances", [[0.0] * len(docs)])[0]
            for idx in range(len(docs)):
                meta_topic = (metas[idx].get("topic") or metas[idx].get("disease") or "").strip()
                # enforce exact topic match (case-insensitive)
                if meta_topic.lower() != topic.lower():
                    continue
                chunks.append({
                    "text": docs[idx],
                    "filename": metas[idx].get("filename") or metas[idx].get("doc_title") or "Verified Document",
                    "page_number": metas[idx].get("page_number", 1),
                    "doc_id": metas[idx].get("doc_id", f"doc_{idx}"),
                    "score": float(1.0 - distances[idx]) if idx < len(distances) else 0.0,
                    "topic": meta_topic,
                    "metadata": metas[idx],
                })

        if chunks:
            # Apply whitelist boosting if configured
            whitelist = getattr(settings, "authoritative_documents", []) or []
            if whitelist:
                for c in chunks:
                    try:
                        if c.get("filename") in whitelist:
                            c["score"] = min(1.0, float(c.get("score", 0.0)) + 0.25)
                    except Exception:
                        continue
            # Enforce minimum similarity threshold (hybrid/keyword check follows)
            min_score = getattr(settings, "min_similarity_score", 0.15)
            high_sim = [c for c in chunks if c.get("score", 0.0) >= min_score]

            # Minimal keyword overlap check: accept chunk if it contains at least
            # `min_keyword_matches` words from the query (after simple tokenization).
            def _token_set(s: str):
                return set([w for w in re.findall(r"\w+", s.lower()) if len(w) > 2])

            q_tokens = _token_set(query)
            min_keyword_matches = 2

            def _keyword_matches(c):
                return len(q_tokens & _token_set(c.get("text", ""))) >= min_keyword_matches

            hybrid_accepted = [c for c in chunks if _keyword_matches(c)]

            # Prefer high similarity chunks; if none, allow hybrid_accepted
            selected = high_sim or hybrid_accepted or chunks
            selected.sort(key=lambda x: x.get("score", 0.0), reverse=True)
            return selected[:top_k]

    # If no chunks found for any preferred key, return empty (strict behavior)
    return []


def build_system_prompt(topic: Optional[str], chunks: List[Dict[str, Any]], user_query: str) -> str:
    """Build a strict system prompt that forces the LLM to use only the provided chunks and ignore other-topic content."""
    # Use the external prompt template when available
    header = _PROMPT_TEMPLATE or "You are an evidence-grounded public health assistant."

    if topic:
        header += f"\n\nUser query concerns the topic '{topic}'. You MUST only use passages that are explicitly about '{topic}'. "
        header += "If no such passages exist, respond with an 'insufficient evidence' message and do not hallucinate."

    header += "\n\nCite the source filename and page number for every factual statement. Do NOT use or infer information from passages about other diseases or unrelated topics.\n\n"

    context_lines = []
    for c in chunks:
        context_lines.append(f"[Source: {c.get('filename')}, Page {c.get('page_number')}] {c.get('text')}")

    context = "\n\n".join(context_lines)

    prompt = f"{header}\n\nContext:\n{context}\n\nUser Query: {user_query}\n\nAnswer:"
    return prompt


def generate_answer_strict(topic: Optional[str], chunks: List[Dict[str, Any]], user_query: str) -> Dict[str, Any]:
    """Generate a strict, evidence-grounded answer.

    Returns dict with keys: answer (str), citations (list), used_chunks (list)
    """
    if topic and not chunks:
        return {
            "answer": (
                f"Insufficient verified evidence for '{topic}' was found in the knowledge repository. "
                "Please refine your question, or upload relevant reference documents."
            ),
            "citations": [],
            "used_chunks": [],
        }

    # Before generation, perform a final relevance check to avoid hallucination.
    min_score = getattr(settings, "min_similarity_score", 0.15)
    def _token_set(s: str):
        return set([w for w in re.findall(r"\w+", s.lower()) if len(w) > 2])
    q_tokens = _token_set(user_query)
    min_keyword_matches = 2

    def _is_relevant(c: Dict[str, Any]) -> bool:
        text = c.get("text", "") or ""
        # explicit keyword match: does chunk contain any of the query keywords?
        explicit_keywords = [w for w in q_tokens if len(w) > 3 and w not in {topic.lower() if topic else ''}]
        if explicit_keywords:
            for kw in explicit_keywords:
                if re.search(r"\b" + re.escape(kw) + r"\b", text.lower()):
                    return True

        # If we inferred a topic, allow high similarity to be accepted; if no
        # topic was inferred, be conservative and require explicit keyword match
        if topic and c.get("score", 0.0) >= max(min_score, 0.65):
            return True

        # keyword overlap fallback
        return len(q_tokens & _token_set(text)) >= min_keyword_matches

    if chunks and not any(_is_relevant(c) for c in chunks):
        return {
            "answer": "The provided document does not contain relevant information for this query.",
            "citations": [],
            "used_chunks": [],
        }

    prompt = build_system_prompt(topic, chunks, user_query)

    answer_text = ""
    try:
        import google.generativeai as genai  # lazy import
        if settings.gemini_api_key:
            genai.configure(api_key=settings.gemini_api_key)
            model = genai.GenerativeModel("gemini-3.6-flash")
            # Use simple generation API - prompt is already strict
            res = model.generate_content(prompt)
            answer_text = getattr(res, "text", "")
    except Exception as err:
        logger.debug("Gemini not available or generation error: %s", err)

    if not answer_text:
        # Fallback: synthesise a short evidence-based summary from top chunk(s)
        if not chunks:
            answer_text = "No verified evidence available to answer this query."
        else:
            top = chunks[0]
            answer_text = (
                f"Based on {top.get('filename')} (Page {top.get('page_number')}): {top.get('text')}"
            )

    citations = [
        {"filename": c.get("filename"), "page_number": c.get("page_number"), "doc_id": c.get("doc_id")}
        for c in chunks
    ]

    return {"answer": answer_text, "citations": citations, "used_chunks": chunks}
