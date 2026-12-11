"""Shared LLM provider detection, environment loading, and HTTP/CLI client."""

import logging
import os
import shutil
import subprocess
import tempfile
import time
from typing import Any, Dict, Optional

import httpx

from src.core.config import RETIRED_LLM_MODELS, is_offline_mode

logger = logging.getLogger(__name__)


def load_env_if_needed() -> None:
    """Load .env file into os.environ if present, without overwriting existing environment."""
    if os.path.exists(".env"):
        with open(".env") as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    key = k.strip()
                    if key not in os.environ:
                        os.environ[key] = v.strip("\"'")


def is_valid_api_key(key: Optional[str]) -> bool:
    """Return True when key looks like a real credential rather than a template placeholder."""
    if not key or not key.strip():
        return False
    k = key.strip().lower()
    return not (
        k.startswith("your_") or k.startswith("<") or k == "placeholder" or "api_key_here" in k
    )


def strip_json_fences(text: str) -> str:
    """Strip surrounding ```json or ``` markdown code fences if present."""
    out = text.strip()
    if "```json" in out:
        return out.split("```json", 1)[1].split("```", 1)[0].strip()
    if "```" in out:
        return out.split("```", 1)[1].split("```", 1)[0].strip()
    return out


def ensure_certifi_ssl() -> None:
    """Ensure SSL_CERT_FILE points to certifi bundle if not already configured."""
    try:
        import certifi

        if not os.environ.get("SSL_CERT_FILE"):
            os.environ["SSL_CERT_FILE"] = certifi.where()
    except Exception:
        logger.debug("certifi unavailable; using system SSL certificate bundle.")


class LLMClient:
    """Unified multi-provider LLM client (Groq, OpenAI, Anthropic, Gemini, Claude CLI)."""

    def __init__(
        self,
        model: Optional[str] = None,
        api_key: Optional[str] = None,
        prefer_gemini_first: bool = False,
        offline_model: str = "none",
        http_client: Optional[httpx.Client] = None,
    ):
        load_env_if_needed()
        ensure_certifi_ssl()

        self._http_client = http_client

        gem_k = api_key or os.environ.get("GEMINI_API_KEY")
        self.gemini_key = gem_k if is_valid_api_key(gem_k) else None
        oai_k = api_key or os.environ.get("OPENAI_API_KEY")
        self.openai_key = oai_k if is_valid_api_key(oai_k) else None
        ant_k = os.environ.get("ANTHROPIC_API_KEY")
        self.anthropic_key = ant_k if is_valid_api_key(ant_k) else None
        groq_k = api_key or os.environ.get("GROQ_API_KEY")
        self.groq_key = groq_k if is_valid_api_key(groq_k) else None

        self.base_url: Optional[str] = None
        self._genai: Any = None

        if is_offline_mode():
            self.provider = "none"
            self.model = offline_model
        elif self.groq_key:
            self.provider = "groq"
            self.model = model or os.environ.get("GROQ_MODEL", "qwen/qwen3.8-27b")
            self.base_url = "https://api.groq.com/openai/v1"
        elif self.openai_key:
            self.provider = "openai"
            self.model = model or os.environ.get("OPENAI_MODEL", "gpt-4o-mini")
            self.base_url = os.environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1").rstrip(
                "/"
            )
        elif self.anthropic_key:
            self.provider = "anthropic"
            self.model = model or os.environ.get("ANTHROPIC_MODEL") or "claude-haiku-4-5-20251001"
            if self.model in RETIRED_LLM_MODELS:
                logger.warning(
                    "Configured Anthropic model '%s' is retired; recommended replacement is '%s'.",
                    self.model,
                    RETIRED_LLM_MODELS[self.model],
                )
        elif self.gemini_key:
            try:
                import google.generativeai as genai

                genai.configure(api_key=self.gemini_key)
                self._genai = genai
                self.provider = "gemini"
                self.model = model or os.environ.get("GEMINI_MODEL", "gemini-flash-latest")
            except ImportError:
                logger.warning(
                    "GEMINI_API_KEY is set, but 'google-generativeai' is not installed. "
                    "Install it with: pip install google-generativeai"
                )
                self.provider = "none"
                self.model = offline_model
        elif shutil.which("claude"):
            try:
                test_p = subprocess.run(
                    ["claude", "-p", "--model", "haiku", "hi"],
                    capture_output=True,
                    text=True,
                    timeout=3,
                )
                if test_p.returncode == 0 and "not logged in" not in test_p.stdout.lower():
                    self.provider = "claude-cli"
                    self.model = model or os.environ.get("CLAUDE_MODEL", "haiku")
                else:
                    self.provider = "none"
                    self.model = "none"
            except Exception:
                logger.debug("Claude CLI availability check failed; disabling CLI provider.")
                self.provider = "none"
                self.model = "none"
        else:
            self.provider = "none"
            self.model = "none"

    def _post_json(
        self,
        url: str,
        headers: Dict[str, str],
        payload: Dict[str, Any],
        timeout: float,
    ) -> httpx.Response:
        """Send a synchronous JSON POST request using an injected or ephemeral httpx.Client."""
        if self._http_client is not None:
            resp = self._http_client.post(url, headers=headers, json=payload, timeout=timeout)
            resp.raise_for_status()
            return resp
        with httpx.Client(timeout=timeout) as client:
            resp = client.post(url, headers=headers, json=payload)
            resp.raise_for_status()
            return resp

    def call_claude_cli(self, sys_prompt: str, user_prompt: str, timeout: int = 60) -> str:
        """Execute prompt via isolated Claude Code CLI."""
        with tempfile.TemporaryDirectory() as cwd:
            proc = subprocess.run(
                [
                    "claude",
                    "-p",
                    "--model",
                    self.model,
                    "--tools",
                    "",
                    "--setting-sources",
                    "",
                    "--strict-mcp-config",
                    "--disable-slash-commands",
                    "--no-session-persistence",
                    "--system-prompt",
                    sys_prompt,
                ],
                input=user_prompt,
                capture_output=True,
                text=True,
                timeout=timeout,
                cwd=cwd,
            )
        if proc.returncode != 0:
            raise RuntimeError(f"Claude CLI error: {proc.stderr[:200]}")
        return strip_json_fences(proc.stdout)

    def call_anthropic(self, sys_prompt: str, user_prompt: str, retries: int = 1) -> str:
        """Call Anthropic Messages API via httpx."""
        url = "https://api.anthropic.com/v1/messages"
        headers = {
            "Content-Type": "application/json",
            "x-api-key": self.anthropic_key or "",
            "anthropic-version": "2023-06-01",
            "User-Agent": "Chronexa/2.0",
        }
        body = {
            "model": self.model,
            "max_tokens": 1024,
            "system": sys_prompt,
            "messages": [{"role": "user", "content": user_prompt}],
            "temperature": 0.0,
        }
        for attempt in range(retries):
            try:
                resp = self._post_json(url, headers=headers, payload=body, timeout=60.0)
                data = resp.json()
                text = data["content"][0]["text"]
                if not isinstance(text, str):
                    raise ValueError("Anthropic response text field is not a string")
                return strip_json_fences(text)
            except (httpx.HTTPError, ValueError, KeyError, IndexError, TypeError) as e:
                if attempt == retries - 1:
                    raise RuntimeError(f"Anthropic API call failed: {e}") from e
                time.sleep(2 * (attempt + 1))
        raise RuntimeError("Failed after max retries")

    def call_openai(self, sys_prompt: str, user_prompt: str, retries: int = 2) -> str:
        """Call OpenAI-compatible chat completions API (OpenAI or Groq) via httpx."""
        url = f"{self.base_url}/chat/completions"
        auth_key = self.groq_key if self.provider == "groq" else self.openai_key
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {auth_key or ''}",
            "User-Agent": "Chronexa/2.0",
        }
        body = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": sys_prompt},
                {"role": "user", "content": user_prompt},
            ],
            "temperature": 0.0,
            "response_format": {"type": "json_object"},
        }
        for attempt in range(retries):
            try:
                resp = self._post_json(url, headers=headers, payload=body, timeout=30.0)
                data = resp.json()
                content = data["choices"][0]["message"]["content"]
                if not isinstance(content, str):
                    raise ValueError("OpenAI-compatible response content is not a string")
                return content
            except httpx.HTTPStatusError as e:
                status_code = e.response.status_code
                if status_code == 429 and attempt < retries - 1:
                    wait_s = 2.0 * (attempt + 1)
                    retry_after = e.response.headers.get("retry-after")
                    if retry_after is not None:
                        try:
                            wait_s = min(3.0, float(retry_after) + 0.5)
                        except ValueError:
                            logger.debug(
                                "Non-numeric retry-after header received; using backoff default."
                            )
                    time.sleep(min(4.0, wait_s))
                    continue
                if attempt == retries - 1:
                    raise RuntimeError(f"{self.provider} API HTTP {status_code} error") from e
                time.sleep(2 * (attempt + 1))
            except (httpx.RequestError, ValueError, KeyError, IndexError, TypeError) as e:
                if attempt == retries - 1:
                    raise RuntimeError(f"{self.provider} API call failed: {e}") from e
                time.sleep(2 * (attempt + 1))
        raise RuntimeError("Failed after max retries")

    def call_gemini(self, sys_prompt: str, user_prompt: str, retries: int = 1) -> str:
        """Call Google Gemini GenerativeModel API."""
        model = self._genai.GenerativeModel(
            self.model,
            generation_config={
                "response_mime_type": "application/json",
                "temperature": 0.0,
            },
            system_instruction=sys_prompt,
        )
        for attempt in range(retries):
            try:
                resp = model.generate_content(user_prompt)
                return resp.text
            except Exception as e:
                err_str = str(e)
                if "429" in err_str or "quota" in err_str.lower() or "ResourceExhausted" in err_str:
                    if attempt == retries - 1:
                        raise e
                    time.sleep(15 + (attempt * 5))
                else:
                    if attempt == retries - 1:
                        raise e
                    time.sleep(2)
        raise RuntimeError("Failed after max retries")

    def call(
        self,
        sys_prompt: str,
        user_prompt: str,
        anthropic_retries: int = 1,
        gemini_retries: int = 1,
        cli_timeout: int = 60,
    ) -> str:
        """Dispatch prompt to the active LLM provider."""
        if self.provider in ("openai", "groq"):
            return self.call_openai(sys_prompt, user_prompt)
        if self.provider == "anthropic":
            return self.call_anthropic(sys_prompt, user_prompt, retries=anthropic_retries)
        if self.provider == "gemini":
            return self.call_gemini(sys_prompt, user_prompt, retries=gemini_retries)
        if self.provider == "claude-cli":
            return self.call_claude_cli(sys_prompt, user_prompt, timeout=cli_timeout)
        return ""
