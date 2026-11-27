import json
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from llm_helper import call_chat_completion, get_llm_config


@dataclass
class MatchResult:
    """Result of matching a vacancy against pre-made resume profiles."""
    matched: bool
    resume: Optional[Dict[str, Any]] = None
    score: float = 0.0
    reason: str = ""
    matched_keywords: List[str] = field(default_factory=list)
    used_llm: bool = False


class ResumeMatcher:
    """
    Matches a job vacancy to the single best pre-made resume profile.
    Never generates resumes; only selects from configured pre-made resumes
    or rejects the vacancy if it hits stop-words/blacklists or lacks confidence.
    """

    def __init__(
        self,
        resumes: List[Dict[str, Any]],
        stop_words: Optional[List[str]] = None,
        company_blacklist: Optional[List[str]] = None,
        llm_config: Optional[Dict[str, Any]] = None,
    ):
        self.resumes = resumes or []
        self.stop_words = [w.lower().strip() for w in (stop_words or []) if str(w).strip()]
        self.company_blacklist = [c.lower().strip() for c in (company_blacklist or []) if str(c).strip()]
        self.llm_config = llm_config

    def _contains_term(self, text_lower: str, term_lower: str) -> bool:
        if not term_lower:
            return False
        # Use word-boundary matching for short alphanumeric tokens to avoid false positives (e.g., "c" or "go")
        if len(term_lower) <= 3 and re.fullmatch(r"[a-z0-9а-яё+#.]+", term_lower):
            pattern = r"(?<![a-z0-9а-яё])" + re.escape(term_lower) + r"(?![a-z0-9а-яё])"
            return bool(re.search(pattern, text_lower))
        return term_lower in text_lower

    def score_profile(
        self,
        profile: Dict[str, Any],
        title: str,
        description: str = "",
    ) -> Dict[str, Any]:
        """Deterministically scores a single pre-made resume against vacancy title & description."""
        title_l = (title or "").lower()
        desc_l = (description or "").lower()

        neg_keywords = [str(k).lower().strip() for k in profile.get("negative_keywords", []) if str(k).strip()]
        for neg in neg_keywords:
            if self._contains_term(title_l, neg):
                return {"score": -999.0, "matched": [], "disqualified": f"negative keyword in title: '{neg}'"}

        score = 0.0
        matched: List[str] = []

        # Target role phrases in title carry high weight
        for role in profile.get("target_roles", []):
            r_l = str(role).lower().strip()
            if self._contains_term(title_l, r_l):
                score += 4.0
                matched.append(str(role))

        # Skill/stack keywords: +2.0 in title, +1.0 in description
        for kw in profile.get("keywords", []):
            k_l = str(kw).lower().strip()
            if self._contains_term(title_l, k_l):
                score += 2.0
                if str(kw) not in matched:
                    matched.append(str(kw))
            elif self._contains_term(desc_l, k_l):
                score += 1.0
                if str(kw) not in matched:
                    matched.append(str(kw))

        # Penalize negative keywords found in description
        for neg in neg_keywords:
            if self._contains_term(desc_l, neg):
                score -= 2.5

        return {"score": score, "matched": matched, "disqualified": ""}

    def _llm_disambiguate(
        self,
        title: str,
        company: str,
        description: str,
        candidates: List[Dict[str, Any]],
    ) -> Optional[str]:
        """
        Asks local LM Studio to pick strictly one resume ID from candidates or 'none'.
        Returns None if LLM is unavailable or outputs an invalid response.
        """
        cfg = self.llm_config or get_llm_config()
        if not cfg.get("enabled", True):
            return None

        allowed_ids = [str(c["profile"]["id"]) for c in candidates if c["profile"].get("id")]
        if not allowed_ids:
            return None

        options_text = "\n".join(
            f"- {c['profile']['id']}: {c['profile'].get('title', c['profile']['id'])} "
            f"(стек: {', '.join(c['profile'].get('keywords', [])[:8])})"
            for c in candidates
        )

        prompt = (
            f"Вакансия: {title} ({company})\n"
            f"Описание: {(description or '')[:600]}\n\n"
            f"Доступные готовые резюме:\n{options_text}\n\n"
            f"Выбери ровно ОДИН id резюме из списка [{', '.join(allowed_ids)}] или 'none', если ни одно не подходит.\n"
            'Ответь строго JSON: {"resume_id": "<id или none>", "reason": "кратко"}'
        )
        messages = [
            {
                "role": "system",
                "content": "Ты строгий классификатор вакансий. Выбирай только из предложенных id резюме. Ничего не выдумывай.",
            },
            {"role": "user", "content": prompt},
        ]

        raw = call_chat_completion(messages, config=cfg, temperature=0.1)
        if not raw:
            return None

        try:
            match = re.search(r"\{[\s\S]*\}", raw)
            data = json.loads(match.group(0) if match else raw)
            picked = str(data.get("resume_id", "")).strip()
            if picked == "none":
                return "none"
            if picked in allowed_ids:
                return picked
        except Exception:
            pass
        return None

    def match(
        self,
        title: str,
        company: str = "",
        description: str = "",
        use_llm: bool = True,
    ) -> MatchResult:
        """
        Matches a vacancy to the best pre-made resume profile.
        Returns MatchResult(matched=False) if blocked or below min_score.
        """
        if not self.resumes:
            return MatchResult(matched=False, reason="No pre-made resumes configured")

        company_l = (company or "").lower()
        for blk in self.company_blacklist:
            if blk in company_l:
                return MatchResult(matched=False, reason=f"Company blacklisted: {blk}")

        title_l = (title or "").lower()
        for sw in self.stop_words:
            if self._contains_term(title_l, sw):
                return MatchResult(matched=False, reason=f"Stop-word in title: {sw}")

        scored: List[Dict[str, Any]] = []
        for profile in self.resumes:
            res = self.score_profile(profile, title, description)
            min_score = float(profile.get("min_score", 2.0))
            if not res["disqualified"] and res["score"] >= min_score:
                scored.append({"profile": profile, **res})

        if not scored:
            return MatchResult(matched=False, reason="No resume reached minimum match score")

        scored.sort(key=lambda x: x["score"], reverse=True)
        top = scored[0]

        # Use local LLM only when multiple resumes qualify closely or to verify top choice
        if use_llm and len(scored) > 1 and (scored[0]["score"] - scored[1]["score"]) <= 2.0:
            picked_id = self._llm_disambiguate(title, company, description, scored[:3])
            if picked_id == "none":
                return MatchResult(matched=False, reason="Local LLM rejected all candidate resumes", used_llm=True)
            if picked_id:
                for item in scored:
                    if str(item["profile"].get("id")) == picked_id:
                        return MatchResult(
                            matched=True,
                            resume=item["profile"],
                            score=item["score"],
                            reason=f"Matched '{item['profile'].get('id')}' (LLM tie-breaker)",
                            matched_keywords=item["matched"],
                            used_llm=True,
                        )

        return MatchResult(
            matched=True,
            resume=top["profile"],
            score=top["score"],
            reason=f"Matched '{top['profile'].get('id')}' (score={top['score']:.1f})",
            matched_keywords=top["matched"],
            used_llm=False,
        )

