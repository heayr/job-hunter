#!/usr/bin/env python3
"""
Local AI (LM Studio) + BrowserOS MCP Daily Job Hunter Runner.
Designed for short ~15-minute daily sessions:
- Connects to BrowserOS via MCP (default: http://127.0.0.1:9200/mcp)
- Uses pre-made role-specific resumes (no LLM resume generation)
- Matches each vacancy to the exact right resume without mixing them up
- Selects that resume & fills cover letter in BrowserOS
"""

import argparse
import json
import os
import random
import re
import sys
import time
import urllib.parse
from typing import Any, Dict, List, Optional

from agents.mcp_browser import MCPBrowserClient, MCPBrowserError
from filter.resume_matcher import MatchResult, ResumeMatcher
from llm_helper import clean_cover_letter, call_chat_completion, get_llm_config
from tracker.history import (
    get_daily_applied_count,
    is_already_processed,
    record_apply_attempt,
)


def load_config(path: str = "config.json") -> Dict[str, Any]:
    if not os.path.exists(path):
        example_path = os.path.join(os.path.dirname(__file__), "config.example.json")
        if os.path.exists(example_path):
            with open(example_path, "r", encoding="utf-8") as f:
                return json.load(f)
        return {}
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


HH_EXTRACT_CARDS_JS = """() => {
  const cards = Array.from(document.querySelectorAll('[data-qa="vacancy-serp__vacancy"]'));
  return cards.map(c => {
    const titleEl = c.querySelector('[data-qa="serp-item__title"]');
    const empEl = c.querySelector('[data-qa="vacancy-serp__vacancy-employer"]');
    const appliedEl = c.querySelector('[data-qa="vacancy-response-link-view-topic"]');
    const text = (c.innerText || '');
    return {
      title: titleEl ? titleEl.innerText.trim() : '',
      url: titleEl ? (titleEl.getAttribute('href') || '') : '',
      company: empEl ? empEl.innerText.trim() : 'Компания на HH',
      snippet: text.slice(0, 600),
      already_applied: Boolean(appliedEl) || text.includes('Вы откликнулись')
    };
  }).filter(x => x.title && x.url);
}"""

HABR_EXTRACT_CARDS_JS = """() => {
  const cards = Array.from(document.querySelectorAll('.vacancy-card'));
  return cards.map(c => {
    const titleEl = c.querySelector('.vacancy-card__title a');
    const empEl = c.querySelector('.vacancy-card__company-title a');
    const text = (c.innerText || '');
    return {
      title: titleEl ? titleEl.innerText.trim() : '',
      url: titleEl ? (titleEl.getAttribute('href') || '') : '',
      company: empEl ? empEl.innerText.trim() : 'Хабр Компания',
      snippet: text.slice(0, 600),
      already_applied: text.includes('Вы откликнулись') || text.includes('Отклик отправлен')
    };
  }).filter(x => x.title && x.url);
}"""


def _build_hh_apply_js(hh_resume_title: str, cover_letter: str, auto_submit: bool) -> str:
    """Generates JS to open HH response modal, pick the exact resume, fill letter, and optionally submit."""
    resume_json = json.dumps(hh_resume_title or "")
    letter_json = json.dumps(cover_letter or "")
    submit_flag = "true" if auto_submit else "false"
    return f"""() => {{
  const targetResume = {resume_json}.toLowerCase().trim();
  const letterText = {letter_json};
  const shouldSubmit = {submit_flag};

  const bodyText = document.body ? document.body.innerText : '';
  if (bodyText.includes('Вы откликнулись') || bodyText.includes('Отклик отправлен')) {{
    return {{ success: true, already_applied: true }};
  }}

  const openBtn = document.querySelector('[data-qa="vacancy-response-link-top"], [data-qa="vacancy-response-link-bottom"]');
  if (openBtn) openBtn.click();

  if (targetResume) {{
    const resumeItems = Array.from(document.querySelectorAll('[data-qa="resume-item"], [data-qa="vacancy-response-resume-item"], label'));
    for (const item of resumeItems) {{
      if ((item.innerText || '').toLowerCase().includes(targetResume)) {{
        item.click();
        break;
      }}
    }}
  }}

  const toggle = document.querySelector('[data-qa="vacancy-response-letter-toggle"], [data-qa="vacancy-response-popup-letter-toggle"]');
  if (toggle) toggle.click();

  const ta = document.querySelector('[data-qa="vacancy-response-popup-form-letter-input"], textarea[name="message"], .vacancy-response-popup-form textarea');
  if (ta) {{
    ta.focus();
    ta.value = letterText;
    ta.dispatchEvent(new Event('input', {{ bubbles: true }}));
    ta.dispatchEvent(new Event('change', {{ bubbles: true }}));
  }}

  if (shouldSubmit) {{
    const submitBtn = document.querySelector('[data-qa="vacancy-response-submit-popup"], button[data-qa="vacancy-response-popup-submit"], .vacancy-response-popup-form button[type="submit"]');
    if (!submitBtn) return {{ success: false, error: 'Submit button not found' }};
    submitBtn.click();
    return {{ success: true, submitted: true }};
  }}
  return {{ success: true, submitted: false, stage: 'FILLED_DRY_RUN' }};
}}"""


def _build_habr_apply_js(cover_letter: str, auto_submit: bool) -> str:
    letter_json = json.dumps(cover_letter or "")
    submit_flag = "true" if auto_submit else "false"
    return f"""() => {{
  const letterText = {letter_json};
  const shouldSubmit = {submit_flag};

  const bodyText = document.body ? document.body.innerText : '';
  if (bodyText.includes('Вы откликнулись') || bodyText.includes('Отклик отправлен')) {{
    return {{ success: true, already_applied: true }};
  }}

  const openBtn = document.querySelector('button.button-comp--appearance-primary, [data-test="apply-button"]');
  if (openBtn && (openBtn.innerText || '').toLowerCase().includes('отклик')) {{
    openBtn.click();
  }}

  const ta = document.querySelector('textarea[name="letter"], textarea[name="body"], textarea');
  if (ta) {{
    ta.focus();
    ta.value = letterText;
    ta.dispatchEvent(new Event('input', {{ bubbles: true }}));
    ta.dispatchEvent(new Event('change', {{ bubbles: true }}));
  }}

  if (shouldSubmit) {{
    const submitBtn = document.querySelector('button[type="submit"]');
    if (!submitBtn) return {{ success: false, error: 'Submit button not found' }};
    submitBtn.click();
    return {{ success: true, submitted: true }};
  }}
  return {{ success: true, submitted: false, stage: 'FILLED_DRY_RUN' }};
}}"""


class MCPDailyRunner:
    """
    Time-boxed daily job application runner powered by BrowserOS MCP + LM Studio.
    Matches vacancies to pre-made resumes and applies safely within the daily budget.
    """

    def __init__(
        self,
        config: Dict[str, Any],
        mcp_client: Optional[MCPBrowserClient] = None,
        matcher: Optional[ResumeMatcher] = None,
        dry_run: bool = False,
        use_llm: bool = True,
        duration_minutes: Optional[float] = None,
        max_applies: Optional[int] = None,
    ):
        self.config = config
        mcp_cfg = config.get("mcp", {})
        safety_cfg = config.get("safety", {})
        search_cfg = config.get("search", {})

        self.mcp = mcp_client or MCPBrowserClient(
            mcp_url=mcp_cfg.get("url", os.environ.get("BROWSEROS_MCP_URL", "http://127.0.0.1:9200/mcp")),
            timeout=float(mcp_cfg.get("timeout_seconds", 20.0)),
        )
        self.resumes: List[Dict[str, Any]] = config.get("resumes", [])
        self.dry_run = dry_run
        self.use_llm = use_llm and config.get("llm", {}).get("enabled", True)

        self.duration_minutes = float(
            duration_minutes if duration_minutes is not None else safety_cfg.get("max_duration_minutes", 15)
        )
        self.max_applies = int(
            max_applies if max_applies is not None else safety_cfg.get("max_daily_applies", 25)
        )
        self.delay_min = float(safety_cfg.get("delay_min_seconds", 10))
        self.delay_max = float(safety_cfg.get("delay_max_seconds", 22))
        self.default_letter = config.get("cover_letter", {}).get("default_text", "")

        llm_cfg = get_llm_config()
        if "llm" in config:
            llm_cfg.update(config["llm"])
        self.llm_cfg = llm_cfg

        self.matcher = matcher or ResumeMatcher(
            resumes=self.resumes,
            stop_words=search_cfg.get("stop_words", []),
            company_blacklist=search_cfg.get("company_blacklist", []),
            llm_config=self.llm_cfg,
        )

    def _is_time_exceeded(self, deadline: float) -> bool:
        return time.monotonic() >= deadline

    def _sleep_within_budget(self, seconds: float, deadline: float) -> None:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return
        time.sleep(min(seconds, remaining))

    def _build_cover_letter(self, match: MatchResult, title: str, company: str, snippet: str) -> str:
        """Uses the pre-made resume's cover letter template, optionally lightly personalized by LM Studio."""
        resume = match.resume or {}
        template = resume.get("cover_letter_template") or self.default_letter
        rendered = template.replace("{title}", title).replace("{company}", company)

        if not self.use_llm:
            return rendered

        prompt = (
            f"Адаптируй готовое сопроводительное письмо под вакансию '{title}' в '{company}'.\n"
            f"Резюме кандидата: {resume.get('title', resume.get('id', ''))}\n"
            f"Ключевые требования: {snippet[:400]}\n"
            f"Шаблон письма:\n{rendered}\n\n"
            "Правила: 2-3 коротких предложения на русском, без выдумывания навыков, без буллетов."
        )
        messages = [
            {"role": "system", "content": "Ты редактируешь готовое сопроводительное письмо. Не выдумывай факты."},
            {"role": "user", "content": prompt},
        ]
        generated = call_chat_completion(messages, config=self.llm_cfg, temperature=0.3)
        cleaned = clean_cover_letter(generated) if generated else ""
        return cleaned if len(cleaned) >= 25 else rendered

    def _parse_cards_from_eval(self, eval_res: Dict[str, Any]) -> List[Dict[str, Any]]:
        if not eval_res.get("success"):
            return []
        text = eval_res.get("text", "")
        if not text:
            raw = eval_res.get("raw", {})
            if isinstance(raw, list):
                return raw
            return []
        try:
            data = json.loads(text)
            return data if isinstance(data, list) else []
        except Exception:
            m = re.search(r"\[[\s\S]*\]", text)
            if m:
                try:
                    data = json.loads(m.group(0))
                    return data if isinstance(data, list) else []
                except Exception:
                    return []
        return []

    def _extract_hh_vacancies(self, query: str) -> List[Dict[str, Any]]:
        encoded = urllib.parse.quote_plus(query)
        url = f"https://hh.ru/search/vacancy?text={encoded}&search_field=name&order_by=publication_time"
        if self.config.get("search", {}).get("schedule") == "remote":
            url += "&schedule=remote"

        nav = self.mcp.navigate(url)
        if not nav.get("success"):
            print(f"  ⚠️ Не удалось открыть HH поиск через MCP: {nav.get('error')}")
            return []
        time.sleep(1.5)
        eval_res = self.mcp.evaluate_js(HH_EXTRACT_CARDS_JS)
        return self._parse_cards_from_eval(eval_res)

    def _extract_habr_vacancies(self, query: str) -> List[Dict[str, Any]]:
        encoded = urllib.parse.quote_plus(query)
        url = f"https://career.habr.com/vacancies?q={encoded}&type=all&sort=date"
        nav = self.mcp.navigate(url)
        if not nav.get("success"):
            print(f"  ⚠️ Не удалось открыть Habr поиск через MCP: {nav.get('error')}")
            return []
        time.sleep(1.5)
        eval_res = self.mcp.evaluate_js(HABR_EXTRACT_CARDS_JS)
        return self._parse_cards_from_eval(eval_res)

    def _apply_on_hh(self, url: str, hh_resume_title: str, cover_letter: str) -> Dict[str, Any]:
        nav = self.mcp.navigate(url)
        if not nav.get("success"):
            return {"success": False, "error": nav.get("error", "Navigation failed")}
        time.sleep(1.2)
        js = _build_hh_apply_js(hh_resume_title, cover_letter, auto_submit=not self.dry_run)
        res = self.mcp.evaluate_js(js)
        if not res.get("success"):
            return {"success": False, "error": res.get("error", "JS execution failed")}
        try:
            return json.loads(res.get("text") or "{}")
        except Exception:
            return {"success": True, "submitted": not self.dry_run}

    def _apply_on_habr(self, url: str, cover_letter: str) -> Dict[str, Any]:
        nav = self.mcp.navigate(url)
        if not nav.get("success"):
            return {"success": False, "error": nav.get("error", "Navigation failed")}
        time.sleep(1.2)
        js = _build_habr_apply_js(cover_letter, auto_submit=not self.dry_run)
        res = self.mcp.evaluate_js(js)
        if not res.get("success"):
            return {"success": False, "error": res.get("error", "JS execution failed")}
        try:
            return json.loads(res.get("text") or "{}")
        except Exception:
            return {"success": True, "submitted": not self.dry_run}

    def run(self, platform: str = "all") -> Dict[str, Any]:
        """Executes a time-boxed (default 15m) daily apply session via BrowserOS MCP."""
        if not self.resumes:
            print("❌ В конфиге нет готовых резюме (ключ 'resumes').")
            return {"applied": 0, "skipped": 0, "errors": 0, "stopped_reason": "no_resumes"}

        if not self.mcp.is_available():
            print(f"❌ BrowserOS MCP недоступен по адресу {self.mcp.mcp_url}. Запусти BrowserOS и включи MCP server.")
            return {"applied": 0, "skipped": 0, "errors": 1, "stopped_reason": "mcp_unavailable"}

        deadline = time.monotonic() + (self.duration_minutes * 60.0)
        platforms = ["hh", "habr"] if platform == "all" else [platform]

        # Collect unique search queries across all pre-made resumes
        queries: List[str] = []
        for r in self.resumes:
            for q in r.get("search_queries", []):
                if q not in queries:
                    queries.append(q)
        if not queries:
            default_q = self.config.get("search", {}).get("query", "")
            if default_q:
                queries = [default_q]

        applied_total = 0
        skipped_total = 0
        error_total = 0
        stopped_reason = "completed"

        for plat in platforms:
            already_today = get_daily_applied_count(plat)
            if already_today >= self.max_applies:
                print(f"🛑 Дневной лимит для {plat} уже достигнут ({already_today}/{self.max_applies}).")
                continue

            for query in queries:
                if self._is_time_exceeded(deadline):
                    stopped_reason = "time_budget_reached"
                    break
                if applied_total >= self.max_applies:
                    stopped_reason = "session_limit_reached"
                    break

                print(f"\n🔍 [{plat.upper()}] Поиск: {query}")
                cards = (
                    self._extract_hh_vacancies(query)
                    if plat == "hh"
                    else self._extract_habr_vacancies(query)
                )
                print(f"   Найдено карточек: {len(cards)}")

                for card in cards:
                    if self._is_time_exceeded(deadline):
                        stopped_reason = "time_budget_reached"
                        break
                    if applied_total >= self.max_applies:
                        stopped_reason = "session_limit_reached"
                        break

                    title = card.get("title", "").strip()
                    company = card.get("company", "").strip()
                    url = card.get("url", "").strip()
                    if plat == "habr" and url.startswith("/"):
                        url = f"https://career.habr.com{url}"

                    id_match = re.search(r"/(?:vacancy|vacancies)/(\d+)", url)
                    vac_id = id_match.group(1) if id_match else str(abs(hash(url)))

                    if card.get("already_applied") or is_already_processed(plat, vac_id):
                        skipped_total += 1
                        continue

                    match = self.matcher.match(
                        title=title,
                        company=company,
                        description=card.get("snippet", ""),
                        use_llm=self.use_llm,
                    )
                    if not match.matched or not match.resume:
                        print(f"   ⏭ Пропуск '{title}' ({company}): {match.reason}")
                        skipped_total += 1
                        continue

                    resume_id = str(match.resume.get("id", ""))
                    hh_resume_title = str(match.resume.get("hh_resume_title", match.resume.get("title", "")))
                    cover_letter = self._build_cover_letter(match, title, company, card.get("snippet", ""))

                    print(f"   🎯 [{resume_id}] {title} @ {company} ({match.reason})")

                    if self.dry_run:
                        print(f"      [DRY-RUN] Резюме: '{hh_resume_title}' | Письмо: {cover_letter[:80]}...")
                        applied_total += 1
                        continue

                    res = (
                        self._apply_on_hh(url, hh_resume_title, cover_letter)
                        if plat == "hh"
                        else self._apply_on_habr(url, cover_letter)
                    )

                    if res.get("already_applied"):
                        record_apply_attempt(plat, vac_id, "already_applied", title, company, url, resume_id=resume_id)
                        skipped_total += 1
                    elif res.get("success"):
                        record_apply_attempt(plat, vac_id, "applied", title, company, url, resume_id=resume_id)
                        applied_total += 1
                        print(f"      ✅ Отклик отправлен с резюме '{hh_resume_title}'!")
                    else:
                        err = res.get("error", "Unknown error")
                        record_apply_attempt(plat, vac_id, "error", title, company, url, resume_id=resume_id, message=err)
                        error_total += 1
                        print(f"      ❌ Ошибка: {err}")

                    self._sleep_within_budget(random.uniform(self.delay_min, self.delay_max), deadline)

        print(f"\n🏁 Сессия завершена ({stopped_reason}). Отправлено: {applied_total}, пропущено: {skipped_total}, ошибок: {error_total}")
        return {
            "applied": applied_total,
            "skipped": skipped_total,
            "errors": error_total,
            "stopped_reason": stopped_reason,
        }


def main():
    parser = argparse.ArgumentParser(description="Daily 15-min Job Hunter via BrowserOS MCP + LM Studio")
    parser.add_argument("--config", default="config.json", help="Путь к config.json")
    parser.add_argument("--platform", choices=["hh", "habr", "all"], default="hh", help="Площадка")
    parser.add_argument("--duration-minutes", type=float, default=None, help="Лимит времени в минутах (по умолчанию 15)")
    parser.add_argument("--limit", type=int, default=None, help="Максимум откликов за сессию")
    parser.add_argument("--mcp-url", default=None, help="URL BrowserOS MCP (по умолчанию http://127.0.0.1:9200/mcp)")
    parser.add_argument("--dry-run", action="store_true", help="Тестовый прогон без отправки откликов")
    parser.add_argument("--no-llm", action="store_true", help="Отключить LM Studio и использовать только шаблоны/правила")

    args = parser.parse_args()
    config = load_config(args.config)
    if args.mcp_url:
        config.setdefault("mcp", {})["url"] = args.mcp_url

    runner = MCPDailyRunner(
        config=config,
        dry_run=args.dry_run,
        use_llm=not args.no_llm,
        duration_minutes=args.duration_minutes,
        max_applies=args.limit,
    )
    runner.run(platform=args.platform)


if __name__ == "__main__":
    main()

