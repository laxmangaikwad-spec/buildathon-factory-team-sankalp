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
        for attempt in range(max(1, cfg["llm_retries"])):
            try:
                req = urllib.request.Request(url, data=data, headers=headers)
                with urllib.request.urlopen(req, timeout=cfg["request_timeout_s"]) as r:
                    body = json.loads(r.read().decode("utf-8", "replace"))
                return self._parse(body)
            except urllib.error.HTTPError as e:
                text = e.read().decode("utf-8", "replace")[:600]
                if e.code == 400 and tools and ("tool" in text.lower() or "function" in text.lower()):
                    raise ToolsUnsupported(text)
                if e.code in (429, 500, 502, 503, 504):
                    last = "HTTP %s %s" % (e.code, text)
                    time.sleep(2 * (attempt + 1))
                    continue
                raise LLMError("HTTP %s from the model server: %s" % (e.code, text))
            except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as e:
                last = str(e)
                time.sleep(2 * (attempt + 1))
        raise LLMError("model server not reachable after retries: %s" % last)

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
        try:
            r = self.chat("doctor", [{"role": "user", "content": "Reply with the single word: pong"}])
            return True, (r["content"] or "").strip()[:80]
        except Exception as e:
            return False, str(e)
