"""Model access. One interface, three providers: openai-compatible, cli, mock."""
import json
import time
import urllib.error
import urllib.request


class ToolsUnsupported(Exception):
    """The server rejected native tool calling; the agent should switch to text mode."""


class LLMError(Exception):
    pass


def _estimate(text):
    return max(1, len(text or "") // 4)


class LLM:
    def __init__(self, cfg, usage):
        self.cfg = cfg
        self.usage = usage
        self.tool_mode = cfg.get("tool_mode", "native")
        self.mock = None
        if cfg["provider"] == "mock":
            from .mock_llm import MockLLM
            self.mock = MockLLM()

    def model_for(self, role):
        return self.cfg["role_models"].get(role) or self.cfg["model"]

    def chat(self, role, messages, tools=None):
        """Return {"content": str, "tool_calls": [{"id","name","arguments"}]}."""
        t0 = time.time()
        if self.mock is not None:
            resp = self.mock.chat(role, messages, tools)
        else:
            resp = self._openai(role, messages, tools)
        tin = resp.get("usage", {}).get("in") or _estimate(json.dumps(messages)[:200000])
        tout = resp.get("usage", {}).get("out") or _estimate(resp.get("content", "") + json.dumps(resp.get("tool_calls", [])))
        self.usage.add(role, tin, tout, time.time() - t0)
        return resp

    # ------------------------------------------------------------------
    def _openai(self, role, messages, tools):
        cfg = self.cfg
        url = cfg["base_url"].rstrip("/") + "/chat/completions"
        payload = {
            "model": self.model_for(role), "messages": messages,
            "temperature": cfg["temperature"], "max_tokens": cfg["max_tokens"], "stream": False,
        }
        if tools:
            payload["tools"] = [{"type": "function", "function": t} for t in tools]
            payload["tool_choice"] = "auto"
        headers = {"Content-Type": "application/json", "User-Agent": "buildathon-factory/1.0"}
        if cfg.get("api_key"):
            headers["Authorization"] = "Bearer " + cfg["api_key"]
        data = json.dumps(payload).encode("utf-8")
        last = None
        tries = max(1, int(cfg.get("llm_retries", 6)))
        cap = float(cfg.get("llm_retry_max_wait_s", 60))

        def wait(attempt, retry_after=None):
            # growing waits (4, 8, 16, 32 s ... up to the cap); a server "Retry-After" wins when given
            w = min(cap, 4 * (2 ** attempt))
            try:
                if retry_after:
                    w = min(cap, max(1.0, float(retry_after)))
            except ValueError:
                pass
            if attempt < tries - 1:
                time.sleep(w)

        for attempt in range(tries):
            self._pace()
            try:
                req = urllib.request.Request(url, data=data, headers=headers)
                with urllib.request.urlopen(req, timeout=cfg["request_timeout_s"]) as r:
                    body = json.loads(r.read().decode("utf-8", "replace"))
                if isinstance(body, dict) and body.get("error") and not body.get("choices"):
                    # some gateways report an upstream failure inside a 200 reply
                    last = "server error in reply: %s" % json.dumps(body["error"])[:400]
                    wait(attempt)
                    continue
                return self._parse(body)
            except urllib.error.HTTPError as e:
                text = e.read().decode("utf-8", "replace")[:600]
                if e.code == 400 and tools and ("tool" in text.lower() or "function" in text.lower()):
                    raise ToolsUnsupported(text)
                if e.code in (408, 425, 429, 500, 502, 503, 504, 520, 522, 524, 529):
                    last = "HTTP %s %s" % (e.code, text)
                    wait(attempt, e.headers.get("Retry-After") if e.headers else None)
                    continue
                raise LLMError("HTTP %s from the model server: %s" % (e.code, text))
            except (urllib.error.URLError, TimeoutError, ConnectionError, OSError, ValueError) as e:
                last = str(e)
                wait(attempt)
        raise LLMError("model server not reachable after retries: %s" % last)

    def _pace(self):
        """Keep at least min_call_interval_s between calls (free-tier models limit calls per minute)."""
        gap = float(self.cfg.get("min_call_interval_s") or 0)
        if gap <= 0:
            return
        now = time.time()
        nxt = getattr(self, "_next_ok", 0)
        if now < nxt:
            time.sleep(nxt - now)
        self._next_ok = time.time() + gap

    @staticmethod
    def _parse(body):
        try:
            msg = body["choices"][0]["message"]
        except Exception:
            raise LLMError("unexpected response: %s" % json.dumps(body)[:300])
        calls = []
        for i, tc in enumerate(msg.get("tool_calls") or []):
            fn = tc.get("function", {})
            raw = fn.get("arguments")
            if isinstance(raw, dict):
                args = raw
            else:
                try:
                    args = json.loads(raw or "{}")
                except Exception:
                    args = {"_raw": raw}
            calls.append({"id": tc.get("id") or "call_%d" % i, "name": fn.get("name", ""), "arguments": args})
        u = body.get("usage") or {}
        return {"content": msg.get("content") or "", "tool_calls": calls,
                "usage": {"in": u.get("prompt_tokens"), "out": u.get("completion_tokens")}}

    def ping(self):
        """Doctor check: a tiny round trip. Returns (ok, message)."""
        full = self.cfg
        # a short reply limit: a broken server that streams junk must not keep the check busy for minutes
        # (thinking models need some room before the answer, so not too small)
        self.cfg = dict(full, max_tokens=min(int(full.get("max_tokens") or 4096), 1024), llm_retries=2)
        try:
            r = self.chat("doctor", [{"role": "user", "content": "Reply with the single word: pong"}])
            return True, (r["content"] or "").strip()[:80]
        except Exception as e:
            return False, str(e)
        finally:
            self.cfg = full
