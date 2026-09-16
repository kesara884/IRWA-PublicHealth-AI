"""
Multi-Agent RAG execution graph.

This module wires a small multi-step pipeline:
- Router Agent: intent classification and PII sanitization
- Safety Agent: detects high-risk/personalized medical requests
- Retrieval Agent: strict topic-grounded retrieval (delegates to `rag_service`)
- Response Generator: strict evidence-only generation (delegates to `rag_service`)
- Evaluator Agent: final packaging and simple verification

The retrieval and generation logic enforces strict topic grounding: if a disease/topic
is inferred from the user's query, only chunks with matching metadata are used. If
no matching chunks exist, an "insufficient evidence" fallback is returned.
"""

import re
import logging
from typing import Dict, Any, List, TypedDict, Optional

from app.core.config import get_settings
from app.services.ingestion_service import IngestionService
from app.services.rag_service import infer_topic_from_query, retrieve_chunks_strict, generate_answer_strict

logger = logging.getLogger("publichealth_ai.agents")
settings = get_settings()

try:
    import google.generativeai as genai
    if settings.gemini_api_key:
        genai.configure(api_key=settings.gemini_api_key)
except Exception:
    # optional; generation falls back to template synthesis when unavailable
    genai = None

try:
    from langgraph.graph import StateGraph, END
    LANGGRAPH_AVAILABLE = True
except Exception:
    LANGGRAPH_AVAILABLE = False


class AgentState(TypedDict):
    user_query: str
    sanitized_query: str
    intent: str
    is_high_risk: bool
    retrieved_chunks: List[Dict[str, Any]]
    generated_response: str
    citations: List[Dict[str, Any]]
    evaluator_passed: bool
    final_output: Dict[str, Any]


# 1. Router Agent
def router_agent(state: AgentState) -> AgentState:
    """Classify intent and sanitize PII in the incoming query."""
    query = state.get("user_query", "")
    sanitized = re.sub(r"\b\d{3}-\d{2}-\d{4}\b", "[REDACTED_SSN]", query)
    sanitized = re.sub(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Z|a-z]{2,}\b", "[REDACTED_EMAIL]", sanitized)
    sanitized = re.sub(r"\b\d{3}[-.\s]?\d{3}[-.\s]?\d{4}\b", "[REDACTED_PHONE]", sanitized)

    state["sanitized_query"] = sanitized
    state["intent"] = "PUBLIC_HEALTH_ADVISORY"
    return state


# 2. Safety Agent
def safety_agent(state: AgentState) -> AgentState:
    """Block high-risk queries (dosage, emergency, self-diagnosis, etc.)."""
    q = state.get("sanitized_query", "").lower()
    high_risk_keywords = [
        "dosage", "how much mg", "how many pills", "self-diagnose",
        "cure my disease", "emergency treatment", "suicide", "overdose"
    ]
    state["is_high_risk"] = any(k in q for k in high_risk_keywords)
    return state


# 3. Retrieval Agent (strict)
def retrieval_agent(state: AgentState) -> AgentState:
    """Retrieve only chunks matching inferred topic; return empty when no match.

    Delegates to `retrieve_chunks_strict` which applies metadata filters and
    returns only same-topic chunks. If no topic is inferred, a broad retrieval
    is returned to allow non-topic queries.
    """
    if state.get("is_high_risk", False):
        state["retrieved_chunks"] = []
        return state

    query = state.get("sanitized_query", state.get("user_query", ""))
    try:
        chunks = retrieve_chunks_strict(query, top_k=settings.top_k)
    except Exception as err:
        logger.warning("retrieve_chunks_strict failed: %s", err)
        chunks = []

    state["retrieved_chunks"] = chunks
    return state


# 4. Response Generator (strict)
def response_generator_agent(state: AgentState) -> AgentState:
    """Generate an evidence-grounded answer that only uses same-topic chunks.

    Delegates to `generate_answer_strict` which builds a strict system prompt
    instructing the LLM to use only the provided chunks and to return an
    insufficient-evidence fallback if no same-topic chunks exist.
    """
    if state.get("is_high_risk", False):
        state["generated_response"] = (
            "SAFETY ADVISORY: PublicHealth-AI provides evidence-based educational information only. "
            "It cannot evaluate personal medical conditions, diagnose diseases, or prescribe drug dosages. "
            "Please consult a certified healthcare professional or contact emergency services immediately."
        )
        state["citations"] = []
        return state

    chunks = state.get("retrieved_chunks", [])
    query = state.get("sanitized_query", state.get("user_query", ""))

    topic = infer_topic_from_query(query)
    try:
        result = generate_answer_strict(topic, chunks, query)
    except Exception as err:
        logger.warning("generate_answer_strict failed: %s", err)
        result = {"answer": "An internal error occurred generating the response.", "citations": [], "used_chunks": []}

    state["generated_response"] = result.get("answer")
    state["citations"] = result.get("citations", [])
    state["retrieved_chunks"] = result.get("used_chunks", chunks)
    return state


# 5. Evaluator Agent
def evaluator_agent(state: AgentState) -> AgentState:
    """Simple verification and packaging of final output."""
    has_answer = bool(state.get("generated_response"))
    state["evaluator_passed"] = has_answer

    state["final_output"] = {
        "answer": state.get("generated_response", ""),
        "intent": state.get("intent", "PUBLIC_HEALTH_ADVISORY"),
        "is_high_risk": state.get("is_high_risk", False),
        "citations": state.get("citations", []),
        "retrieved_evidence": state.get("retrieved_chunks", []),
        "evaluator_verified": has_answer,
    }
    return state


def build_multi_agent_graph():
    """Compose and return an invocable pipeline runner.

    If `langgraph` is installed we produce a compiled StateGraph, otherwise a
    simple synchronous runner is returned for local execution and testing.
    """
    if not LANGGRAPH_AVAILABLE:
        def runner(initial_state: AgentState) -> AgentState:
            s1 = router_agent(initial_state)
            s2 = safety_agent(s1)
            s3 = retrieval_agent(s2)
            s4 = response_generator_agent(s3)
            s5 = evaluator_agent(s4)
            return s5

        return type("MockGraph", (), {"invoke": lambda self, state: runner(state)})()

    workflow = StateGraph(AgentState)
    workflow.add_node("router", router_agent)
    workflow.add_node("safety", safety_agent)
    workflow.add_node("retrieval", retrieval_agent)
    workflow.add_node("generator", response_generator_agent)
    workflow.add_node("evaluator", evaluator_agent)

    workflow.set_entry_point("router")
    workflow.add_edge("router", "safety")
    workflow.add_edge("safety", "retrieval")
    workflow.add_edge("retrieval", "generator")
    workflow.add_edge("generator", "evaluator")
    workflow.add_edge("evaluator", END)

    return workflow.compile()


multi_agent_app = build_multi_agent_graph()
