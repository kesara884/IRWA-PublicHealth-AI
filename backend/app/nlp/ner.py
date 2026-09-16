"""
Medical Named Entity Recognition.

Uses a rule-based lexicon (primary) with optional spaCy enhancement when installed.
"""

from __future__ import annotations

import logging
import re
from typing import Dict, List, Set

from app.models.query import EntityResult

logger = logging.getLogger(__name__)

# Module-level cached spaCy/medSpaCy model (loaded lazily)
_nlp = None
_nlp_name = None
# Curated lexicons for prototype — extend with spaCy/medspaCy in production
DISEASES: Dict[str, str] = {
    "dengue": "dengue",
    "dengue fever": "dengue",
    "malaria": "malaria",
    "tuberculosis": "tuberculosis",
    "tb": "tuberculosis",
    "influenza": "influenza",
    "flu": "influenza",
    "covid": "covid-19",
    "covid-19": "covid-19",
    "coronavirus": "covid-19",
    "ebola": "ebola",
    "cholera": "cholera",
    "typhoid": "typhoid",
}

SYMPTOMS: Dict[str, str] = {
    "fever": "fever",
    "headache": "headache",
    "cough": "cough",
    "rash": "rash",
    "vomiting": "vomiting",
    "nausea": "nausea",
    "fatigue": "fatigue",
    "chills": "chills",
    "body ache": "body ache",
    "body aches": "body ache",
    "muscle pain": "muscle pain",
    "joint pain": "joint pain",
    "shortness of breath": "shortness of breath",
    "chest pain": "chest pain",
    "night sweats": "night sweats",
    "loss of taste": "loss of taste",
    "loss of smell": "loss of smell",
}

MEDICAL_TOPICS: Dict[str, str] = {
    "symptoms": "symptoms",
    "symptom": "symptoms",
    "warning signs": "warning signs",
    "warning sign": "warning signs",
    "prevention": "prevention",
    "prevent": "prevention",
    "transmission": "transmission",
    "transmit": "transmission",
    "transmitted": "transmission",
    "spread": "transmission",
    "treatment": "treatment",
    "treat": "treatment",
    "outbreak": "outbreak",
    "vaccine": "vaccination",
    "vaccination": "vaccination",
    "immunization": "vaccination",
    "hygiene": "hygiene",
    "handwashing": "hand hygiene",
}

MEDICATIONS: Dict[str, str] = {
    "paracetamol": "paracetamol",
    "acetaminophen": "paracetamol",
    "ibuprofen": "ibuprofen",
    "aspirin": "aspirin",
    "antibiotic": "antibiotic",
    "antibiotics": "antibiotic",
    "antiviral": "antiviral",
    "artemisinin": "artemisinin",
}

CONDITIONS: Dict[str, str] = {
    "hemorrhagic fever": "hemorrhagic fever",
    "respiratory illness": "respiratory illness",
    "infection": "infection",
}


def _find_lexicon_matches(text: str, lexicon: Dict[str, str]) -> List[str]:
    lowered = text.lower()
    found: Set[str] = set()
    # Longest phrases first to avoid partial overlaps
    for phrase in sorted(lexicon.keys(), key=len, reverse=True):
        if re.search(rf"\b{re.escape(phrase)}\b", lowered):
            found.add(lexicon[phrase])
    return sorted(found)


def _try_spacy_entities(text: str) -> EntityResult:
    """Optional spaCy pass — returns empty result if spaCy is unavailable."""
    global _nlp, _nlp_name
    try:
        if _nlp is None:
            try:
                import medspacy  # type: ignore
                try:
                    _nlp = medspacy.load()  # medSpaCy convenience loader
                    _nlp_name = "medspacy"
                except Exception:
                    _nlp = None
            except Exception:
                _nlp = None

            if _nlp is None:
                try:
                    import spacy  # type: ignore
                    # Try scientific/clinical models first, then fall back to small web model
                    for model in ("en_core_sci_sm", "en_core_sci_md", "en_core_web_sm"):
                        try:
                            _nlp = spacy.load(model)
                            _nlp_name = model
                            break
                        except Exception:
                            continue
                except Exception:
                    _nlp = None

        if _nlp is None:
            return EntityResult()

        doc = _nlp(text)
        diseases: Set[str] = set()
        conditions: Set[str] = set()
        medications: Set[str] = set()
        for ent in getattr(doc, "ents", []):
            lab = getattr(ent, "label_", "").upper()
            txt = ent.text.strip().lower()
            if lab in {"DISEASE", "CONDITION", "SYMPTOM", "PROBLEM"} or "disease" in lab.lower():
                diseases.add(txt)
            elif lab in {"DRUG", "MEDICATION", "PRODUCT", "CHEMICAL", "MED"} or "drug" in lab.lower():
                medications.add(txt)
            elif lab in {"ORG", "GPE", "NORP"}:
                # ignore organizational/location tags for disease extraction
                continue

        return EntityResult(
            disease=sorted(diseases),
            medical_condition=sorted(conditions),
            medication=sorted(medications),
        )
    except Exception as exc:
        logger.debug("spaCy/medSpaCy NER unavailable or failed: %s", exc)
        return EntityResult()


def extract_entities(text: str) -> EntityResult:
    """
    Extract medical entities from user text.
    Rule-based layer is always used; spaCy augments when available.
    """
    rule_result = EntityResult(
        disease=_find_lexicon_matches(text, DISEASES),
        symptom=_find_lexicon_matches(text, SYMPTOMS),
        medical_condition=_find_lexicon_matches(text, CONDITIONS),
        medical_topic=_find_lexicon_matches(text, MEDICAL_TOPICS),
        medication=_find_lexicon_matches(text, MEDICATIONS),
    )

    spacy_result = _try_spacy_entities(text)

    return EntityResult(
        disease=sorted(set(rule_result.disease + spacy_result.disease)),
        symptom=sorted(set(rule_result.symptom + spacy_result.symptom)),
        medical_condition=sorted(
            set(rule_result.medical_condition + spacy_result.medical_condition)
        ),
        medical_topic=rule_result.medical_topic,
        medication=rule_result.medication,
    )
