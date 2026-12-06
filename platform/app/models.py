"""Models: local models (Ollama download/delete) + cloud models (API key) → primary and fallback model.

Everything is written into OpenClaw's openclaw.json (hot-reloaded, no restart):
  agents.defaults.model.primary / fallbacks   primary and fallback model
  models.providers.ollama.models               local model list
  models.providers.<cloud>.apiKey              cloud API keys
The previous file is saved as openclaw.json.platform-bak before each write.
"""
import json
import logging
import os
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from .i18n import N_, tr
from .tasks import set_setting, setting

log = logging.getLogger("models")
router = APIRouter()
OLLAMA = os.environ.get("OLLAMA_URL", "http://ollama:11434")
CONF = Path(os.environ.get("OPENCLAW_DIR", "/openclaw")) / "openclaw.json"
MASK = "••••••"

# Suggested local models: (name, download GB, description, min VRAM GB). All support tool calling.
SUGGEST_LOCAL = [
    ("qwen3:4b", 2.6, N_("Smallest; runs on 6 GB of VRAM or even CPU. Good as a fallback."), 4),
    ("qwen3:8b", 5.2, N_("Fine for everyday chat and notes, fast."), 8),
    ("qwen3.5:9b", 6.6, N_("Newer than qwen3:8b, similar speed, smarter."), 10),
    ("qwen3:14b", 9.3, N_("Steadier, a bit slower."), 12),
    ("gpt-oss:20b", 13.8, N_("OpenAI's open-weight model, good reasoning."), 16),
    ("qwen3:30b", 18.6, N_("Mixture-of-experts: big but fast."), 24),
    ("qwen3.8:27b", 17.7, N_("The smartest tier that runs locally; slower."), 24),
]
# Cloud providers. cn=True: reachable from mainland China and payable there.
# base: OpenAI-compatible endpoint (OpenClaw knows these providers' model lists; it only needs URL and key).
CLOUD = {
    "openrouter": {"label": "OpenRouter", "desc": N_("One key for hundreds of models (GPT, Claude, Gemini, Llama, DeepSeek …), pay as you go. Easiest start."),
                   "site": "https://openrouter.ai/keys",
                   "suggest": ["openai/gpt-5.4", "anthropic/claude-sonnet-5.5", "deepseek/deepseek-v4.1-flash"]},
    "openai": {"label": "OpenAI (GPT)", "desc": N_("GPT models directly from OpenAI."), "site": "https://platform.openai.com/api-keys",
               "suggest": ["gpt-5.4", "gpt-5.6-luna"]},
    "anthropic": {"label": "Anthropic (Claude)", "desc": N_("Claude models directly from Anthropic."), "site": "https://console.anthropic.com/settings/keys",
                  "suggest": ["claude-sonnet-5-5", "claude-haiku-5-5"]},
    "deepseek": {"label": "DeepSeek", "cn": True, "desc": N_("Very cheap, strong in Chinese, reliable tool calling."),
                 "site": "https://platform.deepseek.com/api_keys",
                 "base": {"baseUrl": "https://api.deepseek.com", "api": "openai-completions"},
                 "suggest": ["deepseek-v4-flash", "deepseek-v4-pro"]},
    "qwen": {"label": "Qwen (Alibaba Cloud Model Studio)", "cn": True, "desc": N_("Alibaba's models; fast inside China, free credits for new users."),
             "site": "https://bailian.console.aliyun.com/?apiKey=1",
             "base": {"baseUrl": "https://dashscope.aliyuncs.com/compatible-mode/v1", "api": "openai-completions"},
             "suggest": ["qwen3.7-plus", "qwen3.5-plus"]},
    "moonshot": {"label": "Kimi (Moonshot)", "cn": True, "desc": N_("Strong with long text: long e-mails and documents."),
                 "site": "https://platform.moonshot.cn/console/api-keys",
                 "base": {"baseUrl": "https://api.moonshot.cn/v1", "api": "openai-completions"},
                 "suggest": ["kimi-k3", "kimi-k3.1-pro"]},
    "zai": {"label": "Zhipu GLM", "cn": True, "desc": N_("Good tool calling and Chinese."),
            "site": "https://open.bigmodel.cn/usercenter/apikeys",
            "base": {"baseUrl": "https://open.bigmodel.cn/api/paas/v4", "api": "openai-completions"},
            "suggest": ["glm-5.4", "glm-5.3-flash"]},
}
PULLS: dict[str, dict] = {}


# ---------------- openclaw.json ----------------
def load_conf() -> dict:
    return json.loads(CONF.read_text(encoding="utf-8"))


def save_conf(c: dict):
    st = CONF.stat()
    bak = CONF.with_name("openclaw.json.platform-bak")
    bak.write_bytes(CONF.read_bytes())
    tmp = CONF.with_name(".openclaw.json.platform-tmp")
    tmp.write_text(json.dumps(c, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.chmod(tmp, st.st_mode & 0o777)
    os.chown(tmp, st.st_uid, st.st_gid)
    os.chown(bak, st.st_uid, st.st_gid)
    os.replace(tmp, CONF)


def _path(c, *keys, default=None):
    for k in keys:
        if not isinstance(c, dict) or k not in c:
            return default
        c = c[k]
    return c


def _ensure(c, *keys):
    for k in keys:
        c = c.setdefault(k, {})
    return c


# ---------------- Ollama ----------------
def _ollama(path, body=None, method=None, timeout=30):
    req = urllib.request.Request(OLLAMA + path, data=json.dumps(body).encode() if body is not None else None,
                                 method=method or ("POST" if body is not None else "GET"),
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read() or b"{}")


def local_enabled() -> bool:
    """Local models (Ollama) are optional: enabled by the installer or `homeai local-models on`."""
    try:
        _ollama("/api/version", timeout=3)
        return True
    except Exception:
        return False


def primary_model() -> str:
    try:
        return _path(load_conf(), "agents", "defaults", "model", "primary", default="") or ""
    except Exception:
        return ""


def set_primary_if_empty(model: str) -> bool:
    """If no primary model is set yet, use the first one that works (saves new users a trip)."""
    c = load_conf()
    m = _ensure(c, "agents", "defaults", "model")
    if m.get("primary"):
        return False
    m["primary"] = model
    save_conf(c)
    return True


def local_models() -> list[dict]:
    try:
        tags = _ollama("/api/tags").get("models", [])
    except Exception as e:
        log.warning("ollama tags failed: %s", e)
        return []
    out = []
    for m in tags:
        info = {"name": m["name"], "size": round(m.get("size", 0) / 1e9, 1),
                "params": (m.get("details") or {}).get("parameter_size", "")}
        try:
            show = _ollama("/api/show", {"model": m["name"]})
            info["caps"] = show.get("capabilities", [])
            info["ctx"] = next((v for k, v in (show.get("model_info") or {}).items() if k.endswith(".context_length")), 0)
        except Exception:
            info["caps"], info["ctx"] = [], 0
        out.append(info)
    return out


def register_local(name: str):
    """Add a downloaded local model to OpenClaw's model list."""
    show = _ollama("/api/show", {"model": name})
    caps = show.get("capabilities", [])
    ctx = next((v for k, v in (show.get("model_info") or {}).items() if k.endswith(".context_length")), 32768) or 32768
    c = load_conf()
    prov = _ensure(c, "models", "providers", "ollama")
    prov.setdefault("baseUrl", "http://ollama:11434")
    prov.setdefault("api", "ollama")
    prov.setdefault("apiKey", "ollama-local")
    models = [m for m in prov.get("models", []) if m.get("id") != name]
    models.append({
        "id": name, "name": name, "reasoning": "thinking" in caps,
        "input": ["text", "image"] if "vision" in caps else ["text"],
        "cost": {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0},
        "contextWindow": int(ctx), "contextTokens": int(min(ctx, 32768)), "maxTokens": 8192,
        "compat": {"supportsTools": "tools" in caps},
    })
    prov["models"] = models
    c.setdefault("models", {}).setdefault("mode", "merge")
    save_conf(c)


def _pull(name: str):
    st = PULLS[name]
    try:
        req = urllib.request.Request(OLLAMA + "/api/pull", data=json.dumps({"model": name, "stream": True}).encode(),
                                     headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=3600) as r:
            for line in r:
                ev = json.loads(line)
                if ev.get("error"):
                    raise RuntimeError(ev["error"])
                st["status"] = ev.get("status", "")
                if ev.get("total"):
                    st["pct"] = int(ev.get("completed", 0) * 100 / ev["total"])
        register_local(name)
        first = set_primary_if_empty(f"ollama/{name}")
        st.update(done=True, status=tr("Done, set as primary model") if first else tr("Done, added to the model list"))
    except Exception as e:
        st.update(done=True, error=str(e))


# ---------------- pages ----------------
def _available(c, local):
    """Choosable models: downloaded local models with tool support + cloud models with a key."""
    opts = [(f"ollama/{m['name']}", f"{tr('Local')} · {m['name']}") for m in local if "tools" in m["caps"]]
    cloud = setting("cloud_models", {}) or {}
    for p, meta in CLOUD.items():
        if _path(c, "models", "providers", p, "apiKey"):
            for mid in cloud.get(p, meta["suggest"]):
                opts.append((f"{p}/{mid}", f"{meta['label']} · {mid}"))
    return opts


@router.get("/models", response_class=HTMLResponse)
def page(request: Request, msg: str = ""):
    from .main import page_auth, tpl
    page_auth(request)
    try:
        c = load_conf()
        err = ""
    except Exception as e:
        c, err = {}, tr("Cannot read the OpenClaw config: {e}", e=e)
    local_on = local_enabled()
    local = local_models() if local_on else []
    installed = {m["name"] for m in local}
    primary = _path(c, "agents", "defaults", "model", "primary", default="")
    fallbacks = _path(c, "agents", "defaults", "model", "fallbacks", default=[]) or []
    cloud_models = setting("cloud_models", {}) or {}
    providers = {p: {**meta, "has_key": bool(_path(c, "models", "providers", p, "apiKey")),
                     "models": "\n".join(cloud_models.get(p, meta["suggest"]))} for p, meta in CLOUD.items()}
    pulling = {k: v for k, v in PULLS.items() if not v.get("done") or time.time() - v["t"] < 60}
    return tpl.TemplateResponse(request, "models.html", {
        "msg": msg or err, "primary": primary, "fallback": fallbacks[0] if fallbacks else "",
        "options": _available(c, local), "local": local, "installed": installed, "suggest": SUGGEST_LOCAL,
        "providers": providers, "local_on": local_on, "pulling": pulling, "tests": setting("model_tests", {}) or {}, "MASK": MASK, "help": "models"})


def _back(msg, anchor=""):
    from urllib.parse import quote
    return RedirectResponse(f"/models?msg={quote(msg)}{anchor}", status_code=303)


@router.post("/models/choose")
def choose(request: Request, primary: str = Form(...), fallback: str = Form("")):
    from .main import page_auth
    page_auth(request)
    c = load_conf()
    m = _ensure(c, "agents", "defaults", "model")
    m["primary"] = primary
    if fallback and fallback != primary:
        m["fallbacks"] = [fallback]
    else:
        m.pop("fallbacks", None)
    save_conf(c)
    return _back(tr("Switched: primary {p}", p=primary) + (tr(", fallback {f}", f=fallback) if fallback and fallback != primary else "") + tr(". New conversations use it right away."))


@router.post("/models/pull")
def pull(request: Request, name: str = Form(...)):
    from .main import page_auth
    page_auth(request)
    name = name.strip()
    if not name:
        return _back(tr("Enter a model name"))
    if name in PULLS and not PULLS[name].get("done"):
        return _back(tr("{name} is already downloading", name=name))
    PULLS[name] = {"status": tr("Starting download"), "pct": 0, "done": False, "error": "", "t": time.time()}
    threading.Thread(target=_pull, args=(name,), daemon=True).start()
    return _back(tr("Downloading {name}. You can leave this page; it continues in the background.", name=name), "#local")


@router.post("/models/register")
def register(request: Request, name: str = Form(...)):
    from .main import page_auth
    page_auth(request)
    try:
        register_local(name)
        return _back(tr("{name} added to the model list", name=name), "#local")
    except Exception as e:
        return _back(tr("Could not add it: {e}", e=e), "#local")


@router.post("/models/delete")
def delete(request: Request, name: str = Form(...)):
    from .main import page_auth
    page_auth(request)
    c = load_conf()
    if _path(c, "agents", "defaults", "model", "primary") == f"ollama/{name}":
        return _back(tr("{name} is the primary model; switch to another one before deleting it", name=name), "#local")
    try:
        _ollama("/api/delete", {"model": name}, method="DELETE")
    except Exception as e:
        return _back(tr("Delete failed: {e}", e=e), "#local")
    prov = _path(c, "models", "providers", "ollama")
    if prov and prov.get("models"):
        prov["models"] = [m for m in prov["models"] if m.get("id") != name]
    fb = _path(c, "agents", "defaults", "model", "fallbacks")
    if fb and f"ollama/{name}" in fb:
        c["agents"]["defaults"]["model"]["fallbacks"] = [x for x in fb if x != f"ollama/{name}"]
    save_conf(c)
    return _back(tr("Deleted {name}", name=name), "#local")


@router.post("/models/cloud")
def cloud(request: Request, provider: str = Form(...), api_key: str = Form(""), models: str = Form("")):
    from .main import page_auth
    page_auth(request)
    if provider not in CLOUD:
        return _back(tr("Unknown provider"))
    c = load_conf()
    prov = _ensure(c, "models", "providers", provider)
    key = api_key.strip()
    if key and key != MASK:
        prov["apiKey"] = key
        for k, v in (CLOUD[provider].get("base") or {}).items():
            prov.setdefault(k, v)
    elif not key:
        prov.pop("apiKey", None)
        if set(prov) <= {"baseUrl", "api", "models"} and not prov.get("models"):
            c["models"]["providers"].pop(provider)
        # drop models of this provider from primary/fallback so the assistant never points at a model without a key
        m = _path(c, "agents", "defaults", "model", default={}) or {}
        if str(m.get("primary", "")).startswith(provider + "/"):
            m.pop("primary", None)
        if m.get("fallbacks"):
            m["fallbacks"] = [x for x in m["fallbacks"] if not x.startswith(provider + "/")]
    c.setdefault("models", {}).setdefault("mode", "merge")
    save_conf(c)
    cm = setting("cloud_models", {}) or {}
    cm[provider] = [x.strip() for x in models.splitlines() if x.strip()] or CLOUD[provider]["suggest"]
    set_setting("cloud_models", cm)
    first = key and key != MASK and set_primary_if_empty(f"{provider}/{cm[provider][0]}")
    return _back(tr("{p} saved", p=CLOUD[provider]["label"]) + ("" if key else tr(" (key removed)"))
                 + (tr(", and set as primary model: {m}", m=cm[provider][0]) if first else ""), "#cloud")


@router.post("/models/test")
def test(request: Request, model: str = Form(...)):
    from .assistant import ask_agent
    from .main import page_auth
    page_auth(request)
    res = ask_agent(tr("Test: reply with just the word OK."), f"platform-modeltest-{int(time.time())}", model=model, timeout=300)
    tests = setting("model_tests", {}) or {}
    tests[model] = {"ok": res["ok"], "s": res["seconds"], "text": (res["text"] or res["error"])[:200],
                    "at": time.strftime("%m-%d %H:%M")}
    set_setting("model_tests", tests)
    return _back(tr("{m}: {r} ({s} s)", m=model, r=tr("OK") if res["ok"] else tr("failed"), s=res["seconds"]) + ("" if res["ok"] else " " + res["error"][:200]))
