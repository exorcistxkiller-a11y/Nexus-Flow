#!/usr/bin/env python3
"""
Nexus Flow - Bilingual Parser, AST Calculator, Local Ollama Engine & Universal Command Router.
"""
import ast
import datetime
import html
import json
import operator
import re
import ssl
import subprocess
import threading
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

from config import NO_WINDOW, TAGS, clean_task_fields, log, notify


class SmartTaskParser:
    WORD_NUMS = {
        "ek": 1, "aik": 1, "one": 1, "an": 1, "a": 1, "do": 2, "two": 2, "teen": 3, "three": 3,
        "char": 4, "chaar": 4, "four": 4, "panch": 5, "paanch": 5, "five": 5, "chay": 6, "six": 6,
        "saat": 7, "seven": 7, "aath": 8, "eight": 8, "nau": 9, "nine": 9,
        "das": 10, "ten": 10, "pandra": 15, "pandrah": 15, "fifteen": 15,
        "bees": 20, "twenty": 20, "pachees": 25, "tees": 30, "thirty": 30,
    }
    NUM_ALT = "|".join(sorted(WORD_NUMS, key=len, reverse=True))
    WEEKDAYS = {
        "monday": 0, "mon": 0, "somwar": 0, "tuesday": 1, "tue": 1, "tues": 1, "mangal": 1,
        "wednesday": 2, "wed": 2, "budh": 2, "thursday": 3, "thu": 3, "thur": 3, "thurs": 3, "jumerat": 3,
        "friday": 4, "fri": 4, "jumma": 4, "juma": 4, "saturday": 5, "hafta": 5, "sunday": 6, "itwar": 6, "itwaar": 6,
    }
    WD_ALT = "|".join(sorted(WEEKDAYS, key=len, reverse=True))
    UNIT_ALT = r"min|mins|minute|minutes|mint|mints|m|ghanta|ghante|ghnty|hour|hours|hr|hrs"
    PERSONAL = {"pani", "paani", "water", "pina", "peena", "drink", "mom", "ami", "ammi", "call", "sleep",
                "dawai", "medicine", "khana", "food", "walk", "gym", "namaz", "prayer"}
    STUDY = {"sat", "physics", "math", "maths", "exam", "test", "study", "parhna", "parhai", "chapter", "khan",
             "lecture", "assignment", "homework", "revise", "revision", "quiz"}
    PROJECT = {"nexus", "code", "coding", "project", "app", "docs", "python", "github", "ram", "stock", "bug", "deploy"}
    REMINDER_WORDS = {"remind", "remainder", "reminder", "alarm", "yaad", "yad", "pani", "paani", "water",
                      "medicine", "dawai", "call"}

    @staticmethod
    def _strip_spans(text, spans):
        merged = []
        for s, e in sorted(spans):
            if merged and s <= merged[-1][1]:
                merged[-1][1] = max(merged[-1][1], e)
            else:
                merged.append([s, e])
        out, pos = [], 0
        for s, e in merged:
            out.append(text[pos:s])
            out.append(" ")
            pos = e
        out.append(text[pos:])
        return "".join(out)

    @classmethod
    def propose_task_details(cls, raw_text, selected_tag="Study"):
        original = str(raw_text or "").strip()[:300]
        lower = original.lower()
        tokens = set(re.findall(r"[a-z]+", lower))
        now = datetime.datetime.now()
        S = re.IGNORECASE
        spans, phrases = [], []

        def take(m):
            spans.append(m.span())
            p = original[m.start():m.end()].strip()
            if p and p not in phrases:
                phrases.append(p)

        target_dt = now + datetime.timedelta(minutes=5)
        explicit = False
        rel = False

        m = re.search(r"\b(?:in\s+)?(?:aadha|adha|aadhe|adhe|half\s+an?)\s*(?:ghanta|ghante|ghnty|hour|hr)s?\s*(?:ma|me|mein|mai|baad|bad|later)?\b", original, S)
        if m:
            target_dt = now + datetime.timedelta(minutes=30)
            take(m)
            rel = explicit = True
        if not rel:
            m = (re.search(rf"\b(?P<num>\d+|{cls.NUM_ALT})\s*(?P<unit>{cls.UNIT_ALT})\s*(?:ma|me|mein|mai|main|baad|bad|later|after|andar)\b", original, S)
                 or re.search(rf"\b(?:in|after)\s+(?P<num>\d+|{cls.NUM_ALT})\s*(?P<unit>{cls.UNIT_ALT})\b", original, S))
            if m:
                num = m.group("num").lower()
                val = int(num) if num.isdigit() else cls.WORD_NUMS.get(num, 1)
                val = max(1, min(val, 1000))
                unit = m.group("unit").lower()
                target_dt = now + (datetime.timedelta(hours=val) if unit.startswith(("gh", "h")) else datetime.timedelta(minutes=val))
                take(m)
                rel = explicit = True

        target_date = target_dt.date()
        date_set = False
        pm_hint = bool(tokens & {"sham", "shaam", "raat", "rat", "dopehar", "evening", "night", "afternoon", "tonight"})
        am_hint = bool(tokens & {"subha", "subah", "fajr", "morning"})

        for pat, add in [(r"\b(?:tonight|aaj\s+raat)\b", 0), (r"\b(?:tomorrow|tmrw|kal|kl)\b", 1),
                         (r"\b(?:parso|parson)\b", 2), (r"\b(?:today|aaj|aj)\b", 0)]:
            m = re.search(pat, original, S)
            if m:
                take(m)
                if not rel:
                    target_date = now.date() + datetime.timedelta(days=add)
                    date_set = True
                break
        if not date_set and not rel:
            m = re.search(rf"\b(?:(?:next|coming|agle)\s+)?(?P<wd>{cls.WD_ALT})\b", original, S)
            if m:
                delta = (cls.WEEKDAYS[m.group("wd").lower()] - now.weekday()) % 7 or 7
                target_date = now.date() + datetime.timedelta(days=delta)
                date_set = True
                take(m)

        proposed_time = target_dt.strftime("%H:%M")
        time_found = False
        if not rel:
            mer_re = r"(?P<mer>am|pm|a\.m\.|p\.m\.|baje|bjy|bje)"
            lead = r"(?:at|on|pe|par|pr|around|sham|shaam|raat|subha|subah|dopehar)?\s*"
            m1 = re.search(rf"\b{lead}(?P<h>\d{{1,2}})[:\.](?P<m>\d{{2}})(?!\d)\s*{mer_re}?", original, S)
            m2 = re.search(rf"\b{lead}(?P<h>\d{{1,2}})\s*{mer_re}", original, S)
            m3 = re.search(r"\bat\s+(?P<h>\d{1,2})\b(?![:\.]\d)(?!\s*(?:min|mins|minute|minutes|hr|hrs|hour|hours|m)\b)", original, S)
            m = m1 or m2 or m3
            if m:
                hh = int(m.group("h"))
                mm = int(m.group("m")) if "m" in m.groupdict() and m.groupdict().get("m") else 0
                mer = (m.groupdict().get("mer") or "").lower().replace(".", "")
                if mer == "pm" or (mer not in ("am", "pm") and pm_hint):
                    if hh < 12:
                        hh += 12
                elif mer == "am" or (mer not in ("am", "pm") and am_hint):
                    if hh == 12:
                        hh = 0
                elif hh < (8 if mer in ("baje", "bjy", "bje") else 7):
                    hh += 12
                if hh <= 23 and mm <= 59:
                    proposed_time = f"{hh:02d}:{mm:02d}"
                    time_found = explicit = True
                    take(m)
            if time_found and not date_set:
                cand = datetime.datetime.combine(target_date, datetime.time(hh, mm))
                if cand <= now:
                    target_date += datetime.timedelta(days=1)
                    phrases.append("next day")
            elif not time_found and target_date != now.date():
                proposed_time = "09:00"

        duration_min = 25
        m = re.search(r"\bfor\s+(?P<n>\d{1,3})\s*(?P<u>min|mins|minute|minutes|m|hr|hrs|hour|hours)\b", original, S)
        if not m and not rel:
            m = re.search(r"\b(?P<n>\d{1,3})\s*(?P<u>min|mins|minute|minutes|hr|hrs|hour|hours)\b", original, S)
        if m:
            n = int(m.group("n"))
            duration_min = max(1, min(600, n * 60 if m.group("u").lower().startswith("h") else n))
            take(m)

        repeat = "none"
        for pat, rule in [(r"\b(?:every\s*weekday|weekdays)\b", "weekdays"),
                          (r"\b(?:every\s*day|daily|roz|rozana|har\s*roz)\b", "daily"),
                          (r"\b(?:every\s*week|weekly|har\s*hafte)\b", "weekly")]:
            m = re.search(pat, original, S)
            if m:
                repeat = rule
                take(m)
                break

        cleaned = cls._strip_spans(original, spans)
        for rx in [
            r"^\s*(?:please|plz|yar|bhai)?\s*(?:set|make|add|create|put)?\s*(?:a\s+)?(?:reminder|remainder|remindar|task|alarm|timer)\s*(?:for|to|of|about|ka|ke|ki)?\s*",
            r"^\s*(?:remind|remainder|reminder)\s*(?:me\s+)?(?:to|for|about)?\s*",
            r"^\s*(?:i\s+got\s+a|i\s+gotta|i\s+have\s+to|i\s+need\s+to|i\s+want\s+to|wanna)\s*",
            r"^\s*(?:mujhe|mujay|mjhy|mere\s+ko|apne)\s+",
        ]:
            cleaned = re.sub(rx, "", cleaned, flags=S)
        for rx in [
            r"\s*(?:ka\s+lia|ke\s+liye|k\s+lia|k\s+liye|ka\s+liye|for)\s*(?:a\s+)?(?:task|reminder|remainder|alarm)?\s*(?:set|lagao|laga\s+do|add|create)?\s*(?:kro|karo|krdo|kar\s+do|kr\s+do|krna\s+ha|karna\s+hai|krna|karna|ha|hai)?\s*$",
            r"\s*(?:ka|ke|ki)?\s*(?:task|reminder|remainder|alarm)\s*(?:set|lagao|laga\s+do|add)?\s*(?:kro|karo|krdo|kar\s+do|kr\s+do|ha|hai)?\s*$",
            r"\s*(?:yaad|yad)\s*(?:dilana|dila\s+dena|krwana|karwana|rakhna)\s*$",
            r"\s*(?:krna|karna|krni|karni)\s*(?:ha|hai|he|hy|h|tha)?\s*$",
            r"\s+\b(?:ha|hai|he|hy|hain|h|plz|please)\s*$",
            r"\s+\b(?:at|on|in|for|pe|par|pr|ko|ka|ke|ki|ma|me|mein)\s*$",
        ]:
            cleaned = re.sub(rx, "", cleaned, flags=S)
        cleaned = re.sub(r"\s+", " ", cleaned).strip(" ,.-?!") or original or "Untitled"
        clean_label = (cleaned[0].upper() + cleaned[1:])[:200]

        item_type = "reminder" if (explicit or tokens & cls.REMINDER_WORDS) else "task"
        tag = selected_tag if selected_tag in TAGS else "Study"
        if tokens & cls.PERSONAL:
            tag = "Personal"
            if duration_min == 25:
                duration_min = 10
        elif tokens & cls.STUDY:
            tag = "Study"
        elif tokens & cls.PROJECT:
            tag = "Project"

        return {
            "raw_input": original, "clean_label": clean_label, "due_date": target_date.isoformat(),
            "due_time": proposed_time, "duration_min": duration_min, "tag": tag, "item_type": item_type,
            "repeat": repeat, "time_phrase": " · ".join(phrases) if phrases else f"Scheduled for {proposed_time}",
        }


SAFE_OPERATORS = {
    ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv, ast.Mod: operator.mod, ast.Pow: operator.pow,
    ast.USub: operator.neg, ast.UAdd: operator.pos,
}


def safe_calc_eval(node, depth=0):
    if depth > 30:
        raise ValueError("Too complex")
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
        return node.value
    if isinstance(node, ast.BinOp) and type(node.op) in SAFE_OPERATORS:
        left, right = safe_calc_eval(node.left, depth + 1), safe_calc_eval(node.right, depth + 1)
        if isinstance(node.op, ast.Pow) and (abs(right) > 100 or abs(left) > 1000):
            raise ValueError("Exponent too large")
        return SAFE_OPERATORS[type(node.op)](left, right)
    if isinstance(node, ast.UnaryOp) and type(node.op) in SAFE_OPERATORS:
        return SAFE_OPERATORS[type(node.op)](safe_calc_eval(node.operand, depth + 1))
    raise ValueError("Unsupported operation")


class OmnivoreResearchEngine:
    OFFLINE_KNOWLEDGE = {
        "audhd": "AuDHD: The co-occurrence of Autism and ADHD. Combines rapid associative thinking and novelty-seeking with a love for deep systems and structured clarity.",
        "llm": "LLM (Large Language Model): A deep-learning model trained on vast text datasets to understand, reason, and generate text or code locally or in the cloud.",
        "entropy": "Physics: Measure of disorder in a thermodynamic system (ΔS = ΔQ/T). Total entropy of an isolated system always increases.",
        "kinematics": "Physics Equations:\n• v = u + at\n• s = ut + ½at²\n• v² = u² + 2as",
        "newton": "Newton's Laws:\n1) Inertia\n2) F = ma\n3) Action & Reaction are equal and opposite.",
        "ohm": "Electricity: V = I × R (Voltage = Current × Resistance). Power P = V × I.",
    }
    STOPWORDS = {
        "what", "whats", "what's", "do", "u", "you", "think", "would", "will", "be", "the", "a", "an", "is", "are",
        "was", "were", "in", "on", "at", "to", "for", "of", "about", "tell", "me", "please", "how", "much", "can",
        "could", "should", "near", "next", "this", "that", "these", "those", "my", "your", "search", "explain",
    }
    CACHE_TTL = 300

    def __init__(self):
        self.ssl_ctx = ssl.create_default_context()
        self.local_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        self._cache = {}
        self._cache_lock = threading.Lock()

    def extract_search_keywords(self, raw_query):
        tokens = re.findall(r"[A-Za-z0-9\+\-\.]+", raw_query)
        keywords = [t for t in tokens if t.lower() not in self.STOPWORDS]
        return " ".join(keywords) if keywords else raw_query.strip("? ")

    def get_installed_ollama_models(self):
        models = []
        try:
            with self.local_opener.open(urllib.request.Request("http://127.0.0.1:11434/api/tags"), timeout=2.0) as r:
                models = [m["name"] for m in json.loads(r.read().decode("utf-8")).get("models", [])]
        except Exception:
            try:
                out = subprocess.check_output(["ollama", "list"], encoding="utf-8", errors="replace",
                                              timeout=5, creationflags=NO_WINDOW)
                models = [ln.split()[0] for ln in out.splitlines()[1:] if ln.split()]
            except Exception:
                pass
        preferred = ["llama3.2:1b", "qwen3:1.7b", "deepseek-r1:1.5b"]
        return [m for m in preferred if m in models] + [m for m in models if m not in preferred]

    @staticmethod
    def _clean_think_tags(raw_text):
        cleaned = re.sub(r"<think>.*?</think>", "", raw_text, flags=re.DOTALL).strip()
        if not cleaned:
            cleaned = raw_text.replace("<think>", "💭 Reasoning: ").replace("</think>", "\n\nAnswer: ").strip()
        return cleaned

    def _ollama_generate(self, model_name, system, prompt, num_predict=300, timeout=90.0):
        payload = json.dumps({"model": model_name, "system": system, "prompt": prompt, "stream": False,
                              "options": {"num_predict": num_predict, "temperature": 0.4}}).encode("utf-8")
        req = urllib.request.Request("http://127.0.0.1:11434/api/generate", data=payload,
                                     headers={"Content-Type": "application/json"})
        with self.local_opener.open(req, timeout=timeout) as resp:
            out = json.loads(resp.read().decode("utf-8", errors="replace"))
        return self._clean_think_tags(out.get("response", "").strip())

    def ask_local_ollama(self, prompt, chosen_model="", web_context=""):
        models = self.get_installed_ollama_models()
        if not models:
            return None, "No Ollama models detected."
        model_name = chosen_model if chosen_model in models else models[0]
        today_str = datetime.date.today().strftime("%B %Y")
        system = (f"Current date: {today_str}. You are Nexus Flow AI, a sharp, practical research assistant for "
                  "hardware, markets and academics. Never refuse with 'I cannot predict the future'; give a "
                  "practical estimate and say it is an estimate. Prefer the live web data when provided, never "
                  "invent exact prices or statistics, and say so briefly when you are unsure. Answer in 3-4 sentences.")
        if web_context:
            full = (f"LIVE WEB SEARCH DATA ({today_str}):\n{web_context}\n\nUSER QUESTION: {prompt}\n\n"
                    "Using the data above and your knowledge, give a direct, helpful answer:")
        else:
            full = f"User question: {prompt}\nGive a direct, practical, insightful answer:"
        try:
            ans = self._ollama_generate(model_name, system, full)
            if ans:
                label = f"🌐 Web Search + 🧠 {model_name}" if web_context else f"🧠 Local Ollama · {model_name}"
                return {"source": label, "answer": ans, "online": bool(web_context)}, None
        except Exception as e:
            log.warning("ollama failed: %s", e)
            return None, str(e)
        return None, "Empty response."

    def suggest_steps(self, task_title):
        models = self.get_installed_ollama_models()
        if not models:
            return None
        try:
            txt = self._ollama_generate(
                models[0], "You break tasks into tiny, concrete, ADHD-friendly steps.",
                f"Break '{task_title}' into exactly 3 tiny steps. Step 1 MUST be a 2-minute physical activation step "
                f"to beat initiation paralysis. Keep each under 12 words, one per line, no numbering, no extra text.",
                num_predict=100, timeout=25.0)
            lines = [re.sub(r"^[\s\-\*\d\.\)]+", "", ln).strip() for ln in txt.splitlines()]
            lines = [ln[:110] for ln in lines if ln]
            return lines[:3] if len(lines) >= 3 else None
        except Exception:
            return None

    def _http_get_text(self, url, timeout=4.5):
        req = urllib.request.Request(url, headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/124.0.0.0 Safari/537.36",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,application/json;q=0.8,*/*;q=0.7",
            "Accept-Language": "en-US,en;q=0.9"})
        with urllib.request.urlopen(req, timeout=timeout, context=self.ssl_ctx) as resp:
            return resp.read(2_000_000).decode("utf-8", errors="replace")

    def _fetch_live_web_snippets(self, raw_query):
        keywords = self.extract_search_keywords(raw_query)
        kw_list = [k.lower() for k in keywords.split() if len(k) >= 2]
        snippets = []
        try:
            page = self._http_get_text(f"https://html.duckduckgo.com/html/?q={urllib.parse.quote(keywords)}")
            titles = re.findall(r'<a[^>]*class="result__a"[^>]*>(.*?)</a>', page, flags=re.DOTALL)
            descs = re.findall(r'<a[^>]*class="result__snippet"[^>]*>(.*?)</a>', page, flags=re.DOTALL)
            for t_raw, d_raw in list(zip(titles, descs))[:3]:
                t = html.unescape(re.sub(r"<[^>]+>", "", t_raw)).strip()
                d = html.unescape(re.sub(r"<[^>]+>", "", d_raw)).strip()
                if t and d:
                    snippets.append(f"• {t}: {d}")
        except Exception as e:
            log.info("ddg failed: %s", e)
        try:
            xml_text = self._http_get_text(
                f"https://news.google.com/rss/search?q={urllib.parse.quote(keywords)}&hl=en-US&gl=US&ceid=US:en", 4.0)
            root = ET.fromstring(xml_text)
            for item in root.findall(".//item")[:4]:
                te, pe = item.find("title"), item.find("pubDate")
                if te is not None and te.text:
                    entry = f"• [News {pe.text[:16] if (pe is not None and pe.text) else ''}] {html.unescape(te.text.strip())}"
                    if entry not in snippets:
                        snippets.append(entry)
        except Exception as e:
            log.info("news failed: %s", e)
        try:
            if not (set(kw_list) & {"price", "prices", "cost", "buy", "cheap", "expensive", "stock", "stocks", "market"}):
                s_data = json.loads(self._http_get_text(
                    "https://en.wikipedia.org/w/api.php?action=query&list=search"
                    f"&srsearch={urllib.parse.quote(keywords)}&utf8=&format=json&srlimit=1", 3.5))
                hits = s_data.get("query", {}).get("search", [])
                if hits:
                    best = hits[0]["title"]
                    if any(k in best.lower() for k in kw_list if len(k) > 2):
                        w = json.loads(self._http_get_text(
                            "https://en.wikipedia.org/api/rest_v1/page/summary/"
                            f"{urllib.parse.quote(best.replace(' ', '_'))}", 3.5))
                        if w.get("extract"):
                            snippets.insert(0, f"• [Wikipedia: {best}] {w['extract']}")
        except Exception as e:
            log.info("wiki failed: %s", e)
        return snippets, keywords

    def query(self, raw_query, mode="auto", model_name=""):
        q = str(raw_query).strip()[:500]
        mode = mode if mode in ("auto", "offline") else "auto"
        if not q:
            return {"source": "⚠️ Status", "answer": "Type a question first.", "online": False}
        lower = q.lower()
        key = (q.lower(), mode, model_name)
        with self._cache_lock:
            hit = self._cache.get(key)
            if hit and time.time() - hit[0] < self.CACHE_TTL:
                return hit[1]
        res = self._query_uncached(q, lower, mode, model_name)
        if not res["source"].startswith("⚠️"):
            with self._cache_lock:
                if len(self._cache) > 50:
                    self._cache.clear()
                self._cache[key] = (time.time(), res)
        return res

    def _query_uncached(self, q, lower, mode, model_name):
        if re.match(r"^[\d\s\+\-\*\/\(\)\.\^%]+$", q):
            try:
                val = safe_calc_eval(ast.parse(q.replace("^", "**"), mode="eval").body)
                return {"source": "🧮 Secure Calculator", "answer": f"{q} = {val}", "online": False}
            except Exception:
                pass
        word = re.sub(r"^define\s+", "", lower).strip("? ")
        if " " not in word and re.match(r"^[a-z\-']{2,40}$", word) and mode == "auto":
            try:
                data = json.loads(self._http_get_text(
                    f"https://api.dictionaryapi.dev/api/v2/entries/en/{urllib.parse.quote(word)}", 3.0))
                if isinstance(data, list) and data:
                    meaning = data[0]["meanings"][0]
                    return {"source": f"🌐 Dictionary · {word} ({meaning.get('partOfSpeech', '')})",
                            "answer": meaning["definitions"][0]["definition"], "online": True}
            except Exception:
                pass
        if mode == "auto":
            snippets, kw = self._fetch_live_web_snippets(q)
            ctx = "\n".join(snippets[:5])
            res, _ = self.ask_local_ollama(q, model_name, web_context=ctx)
            if res:
                if snippets:
                    res["answer"] += "\n\n📡 Live Web Sources (" + kw + "):\n" + "\n".join(snippets[:3])
                return res
            if snippets:
                return {"source": f"🌐 Live Web Search · '{kw}'", "answer": "\n\n".join(snippets[:4]), "online": True}
        if mode == "offline":
            res, _ = self.ask_local_ollama(q, model_name)
            if res:
                return res
        for key, val in self.OFFLINE_KNOWLEDGE.items():
            if re.search(rf"\b{re.escape(key)}\b", lower):
                return {"source": f"📚 Built-in Knowledge · {key.upper()}", "answer": val, "online": False}
        return {"source": "⚠️ Status",
                "answer": f"Could not complete '{q}'. Check your Wi-Fi, or start Ollama (ollama.com) with: ollama pull llama3.2:1b",
                "online": False}


# ==============================================================================
# UNIVERSAL COMMAND BAR ROUTER (Intent Classification & Location Memory)
# ==============================================================================
def process_universal_command(db, raw_input, selected_tag="Study", research_engine=None, mode="auto", model_name=""):
    q = str(raw_input or "").strip()[:500]
    if not q:
        return {"intent": "empty", "source": "⚠️ Empty", "answer": "Type or speak anything first."}
    ql = q.lower()

    # 1. Explicit Prefixes (e.g., "note: ...", "thought: ...", "ask: ...", "task: ...")
    if ql.startswith("note:"):
        body = q[5:].strip()
        db.add_note("Quick Note", body)
        return {"intent": "note", "source": "📓 Saved to Notes", "answer": body}
    if ql.startswith(("thought:", "park:")):
        body = q.split(":", 1)[1].strip()
        db.add_thought(body)
        return {"intent": "thought", "source": "💭 Parked Thought", "answer": body}

    # 2. Location / Memory Lookup ("where are my keys?", "where did I put my passport?", "keys kidhar hain")
    if (re.search(r"^\s*(?:where|find\s+my|locate|lookup)\b", ql)
            or re.search(r"\b(?:where\s+(?:is|are|did\s+i)|kidhar\s+ha|kahan\s+rakha|kahan\s+ha)\b", ql)):
        ans = db.search_location_memory(q)
        return {"intent": "memory_lookup", "source": "📍 Location & Memory Search", "answer": ans}

    # 3. Location / Fact Statement ("my keys are on the desk", "I left my wallet in the jacket")
    loc_pat = (r"^(?:my\s+[\w\s]{1,35}\s+(?:is|are)\s+(?:in|on|under|inside|at|near|behind|next\s+to)\b|"
               r"i\s+(?:put|left|kept|stored|hid)\s+(?:my|the)\s+)")
    if re.search(loc_pat, ql) and not ql.endswith("?"):
        db.add_note("📍 Location Memory", q)
        return {"intent": "location_save", "source": "📍 Saved to Location Memory (Notes)",
                "answer": f"Remembered: \"{q}\". Ask 'where is my ...?' anytime to recall it!"}

    # 4. Safe Math Expression
    if re.match(r"^[\d\s\+\-\*\/\(\)\.\^%]+$", q) and any(ch.isdigit() for ch in q):
        try:
            val = safe_calc_eval(ast.parse(q.replace("^", "**"), mode="eval").body)
            return {"intent": "calc", "source": "🧮 Secure Calculator", "answer": f"{q} = {val}"}
        except Exception:
            pass

    # 5. Timed Reminder or Task Detection
    task_triggers = (
        r"\b(?:\d+\s*(?:min|mins|minute|minutes|mint|mints|hr|hrs|hour|hours|ghanta|ghante)|"
        r"aadha\s+ghanta|half\s+an\s+hour|tomorrow|tmrw|kal|parso|tonight|aaj\s+raat|"
        r"every\s+day|daily|roz|rozana|weekly|weekdays|remind|reminder|remainder|alarm|yaad|"
        r"at\s+\d{1,2}|\d{1,2}\s*(?:am|pm|baje|bjy)|:\d{2})\b"
    )
    if re.search(task_triggers, ql) or ql.startswith(("task:", "remind ", "set ", "todo:")):
        raw_clean = re.sub(r"^(?:task|todo):\s*", "", q, flags=re.IGNORECASE)
        prop = SmartTaskParser.propose_task_details(raw_clean, selected_tag)
        task_data = clean_task_fields({
            "label": prop["clean_label"], "due_date": prop["due_date"], "due_time": prop["due_time"],
            "duration_min": prop["duration_min"], "tag": prop["tag"], "item_type": prop["item_type"],
            "repeat": prop["repeat"], "raw_input": prop["raw_input"], "time_phrase": prop["time_phrase"]
        })
        tid = db.add_task(task_data)
        kind = "⏰ Reminder" if task_data["item_type"] == "reminder" else "📋 Task"
        notify(f"✓ {kind} Scheduled", f"{task_data['label']} · {task_data['due_date']} {task_data['due_time']}")
        return {
            "intent": "task", "task_id": tid, "proposal": prop,
            "source": f"✨ Auto-Scheduled {kind} ({task_data['tag']})",
            "answer": f"\"{task_data['label']}\" set for {task_data['due_date']} at {task_data['due_time']} ({task_data['time_phrase']})."
        }

    # 6. AI Research / Dictionary / Question Lookup
    q_triggers = r"^(?:what|whats|what's|why|how|who|when|which|define|explain|search|tell\s+me|compare|estimate)\b"
    if q.endswith("?") or re.search(q_triggers, ql):
        eng = research_engine or OmnivoreResearchEngine()
        res = eng.query(q, mode=mode, model_name=model_name)
        return {"intent": "research", "source": res["source"], "answer": res["answer"], "query": q}

    # 7. Action Verb Task vs. Parked Thought Fallback
    action_starts = (r"^(?:study|read|write|complete|finish|solve|practice|review|revise|call|buy|clean|"
                     r"email|submit|fix|build|code|prepare|pay|drink|wash|check|upload|send)\b")
    if re.search(action_starts, ql) or len(q.split()) <= 5:
        prop = SmartTaskParser.propose_task_details(q, selected_tag)
        task_data = clean_task_fields({
            "label": prop["clean_label"], "due_date": prop["due_date"], "due_time": "Anytime",
            "duration_min": prop["duration_min"], "tag": prop["tag"], "item_type": "task",
            "repeat": prop["repeat"], "raw_input": prop["raw_input"], "time_phrase": "Whenever you're ready"
        })
        tid = db.add_task(task_data)
        return {
            "intent": "task", "task_id": tid, "proposal": prop,
            "source": f"📋 Added to Tasks ({task_data['tag']})",
            "answer": f"Added \"{task_data['label']}\" (Anytime today). Click ✏️ on the task card to set a specific alarm time."
        }

    # Longer reflective sentences automatically park as Thoughts
    db.add_thought(q)
    return {"intent": "thought", "source": "💭 Parked in Thoughts Vault", "answer": f"Saved thought: \"{q}\""}