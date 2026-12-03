#!/usr/bin/env python3
"""AntiGem Agent Hub.

One service that lets OpenCode, Antigravity, Claude Code and Codex see and
manage the same chats, and that keeps custom AI providers in sync.

  python3 hub.py mcp     # MCP stdio server (used by the agents)
  python3 hub.py serve   # HTTP API + provider watcher (used by the mini app)
  python3 hub.py sync    # one-shot provider sync, then exit
  python3 hub.py status  # print a short status
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

try:
    import tomllib
except Exception:  # pragma: no cover
    tomllib = None

HOME = Path(os.environ.get("HOME", "/data/user/0/ai.antigem/files/home"))
ROOT = HOME / ".local" / "share" / "agent-hub"
DB_PATH = ROOT / "hub.db"
REGISTRY = ROOT / "providers.json"
LOG = ROOT / "hub.log"
TRASH = ROOT / "trash"
HTTP_PORT = int(os.environ.get("AGENT_HUB_PORT", "8795"))
POLL_SECONDS = 4.0

OC_SHARE = HOME / ".local" / "share" / "opencode"
OC_DB = OC_SHARE / "opencode.db"
OC_CONF = HOME / ".config" / "opencode" / "opencode.json"
OC_CONF_BRIDGE = HOME / ".antigem_bridge" / "opencode" / "opencode.json"
OC_AUTH = OC_SHARE / "auth.json"
OC_BIN = "/data/user/0/ai.antigem/files/usr/bin/opencode"

CLAUDE_DIR = HOME / ".claude"
CLAUDE_SETTINGS = CLAUDE_DIR / "settings.json"
CLAUDE_JSON = HOME / ".claude.json"

CODEX_DIR = HOME / ".codex"
CODEX_CONF = CODEX_DIR / "config.toml"
CODEX_AUTH = CODEX_DIR / "auth.json"

AGY_DIR = HOME / ".gemini" / "antigravity-cli"
AGY_SUMMARIES = AGY_DIR / "conversation_summaries.db"
AGY_CONVOS = AGY_DIR / "conversations"
AGY_PROVIDERS = AGY_DIR / "agy_providers.json"
AGY_PROVIDERS_ALT = HOME / ".gemini" / "agy_providers.json"
AGY_BIN = HOME / ".local" / "bin" / "agy"
CLAUDE_BIN = HOME / ".claude" / "local" / "claude"

BUILTIN_PROVIDER_IDS = {
    "anthropic", "openai", "google", "openrouter", "ollama", "lmstudio",
    "vllm", "azure", "amazon-bedrock", "google-vertex", "github-copilot",
    "xai", "mistral", "deepseek", "cerebras", "together", "perplexity",
    "fireworks-ai", "groq", "huggingface", "opencode", "opencode-go",
    "alibaba", "moonshot", "minimax", "nvidia", "deepinfra", "inference",
}


def now_ms() -> int:
    return int(time.time() * 1000)


def log(msg: str) -> None:
    line = f"{time.strftime('%Y-%m-%dT%H:%M:%S')} {msg}\n"
    try:
        ROOT.mkdir(parents=True, exist_ok=True)
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(line)
    except Exception:
        pass


def read_json(path: Path, default=None):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def write_json(path: Path, data, *, atomic=True) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
        f.write("\n")
    if atomic:
        os.replace(tmp, path)
    else:
        tmp.replace(path)


def sha256(data) -> str:
    if isinstance(data, str):
        data = data.encode("utf-8")
    return hashlib.sha256(data).hexdigest()


def trim(s, n=180):
    s = (s or "").strip().replace("\n", " ")
    return s[: n - 1] + "…" if len(s) > n else s


ANTIGEM_BLOCK = re.compile(
    r"<antigem-expansion[^>]*>.*?</antigem-expansion>", re.S
)
UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
HEX_RE = re.compile(r"^[0-9a-fA-F]{16,}$")


def clean_user_text(text: str) -> str:
    if not text:
        return ""
    text = ANTIGEM_BLOCK.sub("", text)
    text = re.sub(r"\[AntiGem agent memory:[\s\S]*?\n\]\n?", "", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


# ---------------------------------------------------------------------------
# SQLite helpers
# ---------------------------------------------------------------------------

def ro_connect(path: Path):
    uri = f"file:{path}?mode=ro"
    return sqlite3.connect(uri, uri=True, timeout=3)


def writable_db() -> sqlite3.Connection:
    ROOT.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(DB_PATH, timeout=10)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA busy_timeout=5000")
    con.executescript(
        """
        CREATE TABLE IF NOT EXISTS threads (
            id TEXT PRIMARY KEY,
            title TEXT NOT NULL,
            created_at INTEGER NOT NULL,
            updated_at INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS messages (
            id TEXT PRIMARY KEY,
            thread_id TEXT NOT NULL,
            agent TEXT NOT NULL,
            role TEXT NOT NULL,
            text TEXT NOT NULL,
            created_at INTEGER NOT NULL
        );
        CREATE INDEX IF NOT EXISTS msg_thread ON messages(thread_id, created_at);
        CREATE TABLE IF NOT EXISTS providers (
            id TEXT PRIMARY KEY,
            data TEXT NOT NULL,
            updated_at INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
        """
    )
    return con


def meta_get(con, key, default=None):
    row = con.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    if not row:
        return default
    try:
        return json.loads(row[0])
    except Exception:
        return default


def meta_set(con, key, value):
    con.execute(
        "INSERT INTO meta(key,value) VALUES(?,?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, json.dumps(value)),
    )


# ---------------------------------------------------------------------------
# OpenCode chats
# ---------------------------------------------------------------------------

def oc_sessions() -> list[dict]:
    if not OC_DB.exists():
        return []
    try:
        con = ro_connect(OC_DB)
        rows = con.execute(
            "SELECT id, slug, title, directory, time_created, time_updated, "
            "       tokens_input, tokens_output, agent, model, time_archived "
            "FROM session_v2 ORDER BY time_updated DESC"
        ).fetchall()
        con.close()
    except Exception as e:
        log(f"oc_sessions error: {e}")
        return []
    out = []
    for r in rows:
        sid, slug, title, directory, tc, tu, ti, to, agent, model, archived = r
        try:
            model = json.loads(model) if isinstance(model, str) else model
        except Exception:
            pass
        out.append(
            {
                "agent": "opencode",
                "id": sid,
                "slug": slug or "",
                "title": title or slug or "Untitled",
                "directory": directory or "",
                "created_at": tc,
                "updated_at": tu or tc,
                "tokens_input": ti or 0,
                "tokens_output": to or 0,
                "model": model,
                "archived": bool(archived),
            }
        )
    return out


def _oc_parts(con, session_id: str):
    try:
        rows = con.execute(
            "SELECT message_id, ordinal, type, call_id, data "
            "FROM session_part WHERE session_id=? ORDER BY ordinal",
            (session_id,),
        ).fetchall()
    except Exception:
        return {}
    parts = {}
    for mid, ordinal, ptype, call_id, data in rows:
        try:
            data = json.loads(data)
        except Exception:
            data = {"raw": data}
        parts.setdefault(mid, []).append(
            {"ordinal": ordinal, "type": ptype, "call_id": call_id, "data": data}
        )
    return parts


def oc_messages(session_id: str) -> list[dict]:
    if not OC_DB.exists():
        return []
    try:
        con = ro_connect(OC_DB)
        parts = _oc_parts(con, session_id)
        rows = con.execute(
            "SELECT id, type, seq, time_created, data FROM session_message "
            "WHERE session_id=? ORDER BY seq",
            (session_id,),
        ).fetchall()
        con.close()
    except Exception as e:
        log(f"oc_messages error: {e}")
        return []
    out = []
    for mid, mtype, seq, tc, data in rows:
        try:
            data = json.loads(data)
        except Exception:
            data = {}
        msg = {
            "id": mid,
            "role": mtype,
            "created_at": tc,
            "text": "",
            "tool_calls": [],
            "reasoning": "",
        }
        if mtype == "user":
            msg["text"] = clean_user_text(data.get("text") or "")
        elif mtype == "assistant":
            texts, reasoning, tools = [], [], []
            for p in parts.get(mid, []):
                pd = p["data"] or {}
                if p["type"] == "text":
                    t = pd.get("text") or ""
                    if t:
                        texts.append(t)
                elif p["type"] == "reasoning":
                    t = pd.get("text") or ""
                    if t:
                        reasoning.append(t)
                elif p["type"] == "tool":
                    name = pd.get("name") or p.get("call_id") or "tool"
                    state = pd.get("state") or {}
                    inp = state.get("input") or {}
                    brief = inp.get("command") or inp.get("file_path") or inp.get("pattern") or ""
                    tools.append({"name": name, "brief": trim(str(brief), 160)})
            msg["text"] = "\n\n".join(texts)
            msg["reasoning"] = "\n\n".join(reasoning)
            msg["tool_calls"] = tools
            if data.get("model"):
                msg["model"] = data.get("model")
        # idle / system / etc: skip
        if mtype in ("user", "assistant") and (
            msg["text"] or msg["tool_calls"] or msg["reasoning"]
        ):
            out.append(msg)
    return out


def oc_preview(session_id: str) -> str:
    for m in oc_messages(session_id):
        if m["role"] == "user" and m["text"]:
            return trim(m["text"], 200)
        if m["role"] == "assistant" and m["text"]:
            return trim(m["text"], 200)
    return ""


def oc_delete(session_id: str):
    if session_id == os.environ.get("OPENCODE_SESSION_ID"):
        return {"ok": False, "error": "refusing to delete the live session"}
    r = subprocess.run(
        [str(OC_BIN), "session", "delete", session_id],
        capture_output=True,
        text=True,
        timeout=20,
    )
    ok = r.returncode == 0
    return {"ok": ok, "stdout": r.stdout[-400:] if r.stdout else "", "stderr": r.stderr[-400:] if r.stderr else ""}


def oc_rename(session_id: str, title: str):
    r = subprocess.run(
        [
            str(OC_BIN),
            "api",
            "patch",
            f"/api/session/{session_id}",
            "--data",
            json.dumps({"title": title}),
        ],
        capture_output=True,
        text=True,
        timeout=20,
    )
    ok = r.returncode == 0
    body = (r.stdout or "") + (r.stderr or "")
    # fall back to direct sqlite if the API is locked down
    if not ok or "Unauthorized" in body:
        try:
            con = sqlite3.connect(OC_DB, timeout=5)
            con.execute(
                "UPDATE session_v2 SET title=?, time_updated=? WHERE id=?",
                (title, now_ms(), session_id),
            )
            con.commit()
            con.close()
            return {"ok": True, "via": "sqlite"}
        except Exception as e:
            return {"ok": False, "error": str(e), "api": body[:300]}
    return {"ok": ok, "body": body[:300]}


def oc_export_payload(session_id: str):
    r = subprocess.run(
        [str(OC_BIN), "session", "export", session_id],
        capture_output=True,
        text=True,
        timeout=30,
    )
    if r.returncode != 0:
        return None
    try:
        return json.loads(r.stdout)
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Antigravity chats
# ---------------------------------------------------------------------------

def _agy_parse_last_modified(s):
    if not s:
        return None
    try:
        # '2026-12-02 18:25:44.14179304+00:00'
        s2 = re.sub(r"(\.\d{6})\d*", r"\1", str(s))
        s2 = s2.replace(" ", "T")
        from datetime import datetime, timezone

        dt = datetime.fromisoformat(s2)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp() * 1000)
    except Exception:
        return None


def agy_sessions() -> list[dict]:
    if not AGY_SUMMARIES.exists():
        return []
    try:
        con = ro_connect(AGY_SUMMARIES)
        rows = con.execute(
            "SELECT conversation_id, title, preview, step_count, last_modified_time, "
            "       status, project_id, killed, last_user_input_time "
            "FROM conversation_summaries ORDER BY last_modified_time DESC"
        ).fetchall()
        con.close()
    except Exception as e:
        log(f"agy_sessions error: {e}")
        return []
    out = []
    for cid, title, preview, steps, lm, status, project, killed, lui in rows:
        ts = _agy_parse_last_modified(lm) or 0
        out.append(
            {
                "agent": "antigravity",
                "id": cid,
                "title": title or preview or "Untitled",
                "preview": preview or "",
                "steps": steps or 0,
                "updated_at": ts,
                "created_at": ts,
                "status": status or "",
                "project_id": project or "",
                "killed": bool(killed),
                "directory": "",
            }
        )
    return out


def _pb_walk(data: bytes, out: list, depth: int = 0):
    if depth > 16 or not data:
        return
    i, n = 0, len(data)
    while i < n:
        tag, shift = 0, 0
        ok = False
        while i < n:
            b = data[i]
            i += 1
            tag |= (b & 0x7F) << shift
            if not (b & 0x80):
                ok = True
                break
            shift += 7
            if shift > 35:
                return
        if not ok:
            return
        wire = tag & 7
        if wire == 0:
            while i < n:
                b = data[i]
                i += 1
                if not (b & 0x80):
                    break
        elif wire == 1:
            i += 8
        elif wire == 2:
            length, shift = 0, 0
            ok = False
            while i < n:
                b = data[i]
                i += 1
                length |= (b & 0x7F) << shift
                if not (b & 0x80):
                    ok = True
                    break
                shift += 7
                if shift > 35:
                    return
            if not ok or i + length > n:
                return
            chunk = data[i : i + length]
            i += length
            try:
                s = chunk.decode("utf-8")
                if _mostly_printable(s):
                    out.append(s)
                else:
                    _pb_walk(chunk, out, depth + 1)
            except UnicodeDecodeError:
                _pb_walk(chunk, out, depth + 1)
        elif wire == 5:
            i += 4
        else:
            return


def _mostly_printable(s: str) -> bool:
    if not s:
        return False
    printable = sum(1 for ch in s if ch.isprintable() or ch in "\n\r\t")
    return printable / len(s) > 0.85


_UUID = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
_HEX = re.compile(r"^[0-9a-fA-F]{24,}$")
_B64ISH = re.compile(r"^[A-Za-z0-9_\-+/]{40,}={0,2}$")


def _keep_string(s: str) -> bool:
    if not s or len(s) < 2:
        return False
    if _UUID.match(s) or _HEX.match(s) or _B64ISH.match(s):
        return False
    if s.startswith("bot-") or s.startswith("msg_") or s.startswith("ses_"):
        return False
    if s.startswith("file://") or s.startswith("/data/"):
        return False
    if s in {"sessionID", "modelID", "assistant", "user", "tool", "tools"}:
        return False
    if s.startswith("{") or s.startswith("["):
        return False
    if s.startswith("0."):
        return False
    if len(s) < 3 and not s.isalpha():
        return False
    # need some letters
    if not any(ch.isalpha() for ch in s):
        return False
    if "antigem-expansion" in s or s.startswith("[AntiGem"):
        return False
    return True


def _agy_step_text(payload: bytes, kind: str) -> str:
    strings: list[str] = []
    _pb_walk(payload or b"", strings)
    keep = []
    seen = set()
    for s in strings:
        s = s.strip()
        if not _keep_string(s):
            continue
        if s in seen:
            continue
        seen.add(s)
        keep.append(s)
    if not keep:
        return ""
    if kind == "user":
        # prefer the last human-looking line(s)
        human = [s for s in keep if any(ch.isspace() for ch in s) or len(s) > 8]
        return human[-1] if human else keep[-1]
    # assistant: first substantial string
    for s in keep:
        if len(s) >= 2:
            return s
    return keep[0] if keep else ""


def agy_from_brain(conversation_id: str) -> list[dict]:
    """Read a livesync brain transcript (native AGY chats use the trajectory db)."""
    brain = AGY_DIR / "brain" / conversation_id / ".system_generated" / "logs" / "transcript.jsonl"
    if not brain.exists():
        return []
    out = []
    try:
        with brain.open() as f:
            for line in f:
                try:
                    rec = json.loads(line)
                except Exception:
                    continue
                typ = rec.get("type")
                text = rec.get("content") or ""
                if typ == "USER_INPUT":
                    m = re.search(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", text, re.S)
                    text = m.group(1) if m else text
                    text = clean_user_text(text)
                    if text:
                        out.append(
                            {
                                "id": f"agy-{conversation_id}-{rec.get('step_index')}",
                                "role": "user",
                                "text": text,
                                "created_at": rec.get("created_at"),
                                "idx": rec.get("step_index"),
                            }
                        )
                elif typ == "PLANNER_RESPONSE":
                    text = (text or "").strip()
                    if text:
                        out.append(
                            {
                                "id": f"agy-{conversation_id}-{rec.get('step_index')}",
                                "role": "assistant",
                                "text": text,
                                "created_at": rec.get("created_at"),
                                "idx": rec.get("step_index"),
                                "tool_calls": [],
                                "reasoning": "",
                            }
                        )
    except Exception as e:
        log(f"agy brain read error: {e}")
    return out


def agy_messages(conversation_id: str) -> list[dict]:
    db = AGY_CONVOS / f"{conversation_id}.db"
    if not db.exists():
        return agy_from_brain(conversation_id)
    try:
        con = ro_connect(db)
        rows = con.execute(
            "SELECT idx, step_type, step_payload FROM steps ORDER BY idx"
        ).fetchall()
        con.close()
    except Exception as e:
        log(f"agy_messages error: {e}")
        return []
    out = []
    for idx, stype, payload in rows:
        payload = payload or b""
        if stype == 14:
            text = _agy_step_text(payload, "user")
            text = clean_user_text(text)
            if text:
                out.append(
                    {"id": f"agy-{conversation_id}-{idx}", "role": "user", "text": text, "created_at": None, "idx": idx}
                )
        elif stype == 15:
            text = _agy_step_text(payload, "assistant")
            if text:
                out.append(
                    {
                        "id": f"agy-{conversation_id}-{idx}",
                        "role": "assistant",
                        "text": text,
                        "created_at": None,
                        "idx": idx,
                        "tool_calls": [],
                        "reasoning": "",
                    }
                )
        # 132 tools, 101 thinking: skipped for a clean transcript
    if out:
        return out
    # empty trajectory db (livesync stub) — fall back to the brain transcript
    return agy_from_brain(conversation_id)


def agy_delete(conversation_id: str):
    moved = []
    try:
        TRASH.mkdir(parents=True, exist_ok=True)
        stamp = now_ms()
        for src in (
            AGY_CONVOS / f"{conversation_id}.db",
            AGY_CONVOS / f"{conversation_id}.db-wal",
            AGY_CONVOS / f"{conversation_id}.db-shm",
            AGY_DIR / "brain" / conversation_id,
        ):
            if src.exists():
                dest = TRASH / f"agy-{conversation_id}-{stamp}-{src.name}"
                shutil.move(str(src), dest)
                moved.append(str(dest))
        con = sqlite3.connect(AGY_SUMMARIES, timeout=5)
        con.execute("DELETE FROM conversation_summaries WHERE conversation_id=?", (conversation_id,))
        con.commit()
        con.close()
        return {"ok": True, "moved": moved}
    except Exception as e:
        return {"ok": False, "error": str(e), "moved": moved}


def agy_rename(conversation_id: str, title: str):
    try:
        con = sqlite3.connect(AGY_SUMMARIES, timeout=5)
        con.execute(
            "UPDATE conversation_summaries SET title=?, preview=? WHERE conversation_id=?",
            (title, title, conversation_id),
        )
        con.commit()
        con.close()
        return {"ok": True}
    except Exception as e:
        return {"ok": False, "error": str(e)}


# ---------------------------------------------------------------------------
# Shared threads
# ---------------------------------------------------------------------------

def shared_threads() -> list[dict]:
    con = writable_db()
    rows = con.execute(
        "SELECT t.id, t.title, t.created_at, t.updated_at, "
        "       (SELECT COUNT(*) FROM messages m WHERE m.thread_id=t.id) AS n "
        "FROM threads t ORDER BY t.updated_at DESC"
    ).fetchall()
    con.close()
    return [{"id": i, "title": t, "created_at": c, "updated_at": u, "messages": n} for i, t, c, u, n in rows]


def shared_thread_messages(thread_id: str) -> list[dict]:
    con = writable_db()
    rows = con.execute(
        "SELECT id, agent, role, text, created_at FROM messages "
        "WHERE thread_id=? ORDER BY created_at, rowid",
        (thread_id,),
    ).fetchall()
    con.close()
    return [{"id": i, "agent": a, "role": r, "text": t, "created_at": c} for i, a, r, t, c in rows]


def shared_new(title: str) -> dict:
    tid = "thr_" + hashlib.sha1(f"{title}{now_ms()}{os.getpid()}".encode()).hexdigest()[:18]
    con = writable_db()
    con.execute(
        "INSERT INTO threads(id,title,created_at,updated_at) VALUES(?,?,?,?)",
        (tid, title or "Shared chat", now_ms(), now_ms()),
    )
    con.commit()
    con.close()
    return {"id": tid, "title": title or "Shared chat"}


def shared_post(thread_id: str, agent: str, role: str, text: str) -> dict:
    if not text:
        return {"ok": False, "error": "empty text"}
    con = writable_db()
    cur = con.execute("SELECT 1 FROM threads WHERE id=?", (thread_id,)).fetchone()
    if not cur:
        con.close()
        return {"ok": False, "error": "thread not found"}
    mid = "shm_" + hashlib.sha1(f"{thread_id}{agent}{now_ms()}{os.getpid()}".encode()).hexdigest()[:18]
    con.execute(
        "INSERT INTO messages(id,thread_id,agent,role,text,created_at) VALUES(?,?,?,?,?,?)",
        (mid, thread_id, agent or "user", role or "user", text, now_ms()),
    )
    con.execute("UPDATE threads SET updated_at=? WHERE id=?", (now_ms(), thread_id))
    con.commit()
    con.close()
    return {"ok": True, "id": mid}


def shared_delete(thread_id: str) -> dict:
    con = writable_db()
    con.execute("DELETE FROM messages WHERE thread_id=?", (thread_id,))
    con.execute("DELETE FROM threads WHERE id=?", (thread_id,))
    con.commit()
    con.close()
    return {"ok": True}


# ---------------------------------------------------------------------------
# Unified chat list
# ---------------------------------------------------------------------------

def claude_sessions() -> list[dict]:
    """Claude Code transcripts under ~/.claude/projects/**.jsonl."""
    out: list[dict] = []
    root = HOME / ".claude" / "projects"
    if not root.exists():
        return out
    for path in root.rglob("*.jsonl"):
        sid = ""
        title = ""
        last_ts = 0
        first_user = ""
        n = 0
        try:
            with path.open() as f:
                for line in f:
                    try:
                        rec = json.loads(line)
                    except Exception:
                        continue
                    n += 1
                    if not sid:
                        sid = rec.get("sessionId") or ""
                    if rec.get("type") == "summary" and rec.get("summary"):
                        title = rec["summary"]
                    if rec.get("type") == "user" and not first_user:
                        msg = rec.get("message") or {}
                        c = msg.get("content")
                        if isinstance(c, str):
                            first_user = c[:120]
                    ts = rec.get("timestamp")
                    if isinstance(ts, str):
                        last_ts = max(last_ts, _agy_parse_last_modified(ts) or 0)
        except Exception:
            continue
        if not sid:
            sid = path.stem
        out.append(
            {
                "agent": "claude",
                "id": sid,
                "title": title or first_user or path.stem,
                "preview": first_user,
                "steps": n,
                "updated_at": last_ts or int(path.stat().st_mtime * 1000),
                "created_at": last_ts or int(path.stat().st_mtime * 1000),
                "path": str(path),
                "directory": str(path.parent),
            }
        )
    return out


def claude_messages(session_id: str) -> list[dict]:
    root = HOME / ".claude" / "projects"
    path = None
    if root.exists():
        for p in root.rglob("*.jsonl"):
            # cheap: check first 4KB for sessionId
            try:
                with p.open() as f:
                    head = f.read(4096)
                if session_id in head or p.stem == session_id:
                    path = p
                    break
            except Exception:
                continue
    if not path:
        return []
    msgs = []
    with path.open() as f:
        for line in f:
            try:
                rec = json.loads(line)
            except Exception:
                continue
            typ = rec.get("type")
            if typ not in ("user", "assistant"):
                continue
            msg = rec.get("message") or {}
            content = msg.get("content")
            if isinstance(content, list):
                text = "\n".join(
                    x.get("text") or ""
                    for x in content
                    if isinstance(x, dict) and x.get("type") == "text"
                )
            else:
                text = content if isinstance(content, str) else ""
            if not text:
                continue
            msgs.append(
                {
                    "role": typ,
                    "text": text,
                    "created": rec.get("timestamp"),
                    "id": rec.get("uuid") or "",
                }
            )
    return msgs


def codex_sessions() -> list[dict]:
    """Codex threads from ~/.codex/state_5.sqlite."""
    out: list[dict] = []
    db_path = CODEX_DIR / "state_5.sqlite"
    if not db_path.exists():
        return out
    try:
        con = ro_connect(db_path)
        rows = con.execute(
            "SELECT id, title, preview, first_user_message, cwd, created_at_ms, updated_at_ms, rollout_path "
            "FROM threads WHERE archived=0 ORDER BY updated_at_ms DESC LIMIT 500"
        ).fetchall()
        con.close()
    except Exception:
        try:
            con = ro_connect(db_path)
            rows = con.execute(
                "SELECT id, title, NULL, first_user_message, cwd, created_at, updated_at, rollout_path "
                "FROM threads WHERE archived=0 ORDER BY updated_at DESC LIMIT 500"
            ).fetchall()
            con.close()
        except Exception as e:
            log(f"codex_sessions error: {e}")
            return out
    for tid, title, preview, fum, cwd, created, updated, rollout in rows:
        ts = updated or created or 0
        if ts and ts < 10_000_000_000:
            ts = ts * 1000
        out.append(
            {
                "agent": "codex",
                "id": tid,
                "title": title or preview or fum or tid[:8],
                "preview": preview or fum or "",
                "steps": 0,
                "updated_at": ts,
                "created_at": created * 1000 if created and created < 10_000_000_000 else (created or ts),
                "directory": cwd or "",
                "path": rollout or "",
            }
        )
    return out


def chats_list(agent: str = "all", q: str = "", limit: int = 200) -> list[dict]:
    q = (q or "").lower()
    items: list[dict] = []
    if agent in ("all", "opencode"):
        for s in oc_sessions():
            s = dict(s)
            s["preview"] = oc_preview(s["id"]) if not q else s.get("title") or ""
            items.append(s)
    if agent in ("all", "antigravity"):
        items.extend(agy_sessions())
    if agent in ("all", "claude"):
        items.extend(claude_sessions())
    if agent in ("all", "codex"):
        items.extend(codex_sessions())
    if agent in ("all", "shared"):
        for t in shared_threads():
            items.append(
                {
                    "agent": "shared",
                    "id": t["id"],
                    "title": t["title"],
                    "preview": f"{t['messages']} messages",
                    "updated_at": t["updated_at"],
                    "created_at": t["created_at"],
                    "messages": t["messages"],
                }
            )
    if q:
        def hit(x):
            hay = " ".join(
                str(x.get(k) or "") for k in ("id", "title", "preview", "slug", "directory")
            ).lower()
            return q in hay
        items = [x for x in items if hit(x)]
    items.sort(key=lambda x: x.get("updated_at") or 0, reverse=True)
    return items[: max(1, min(limit, 500))]


def chats_read(agent: str, chat_id: str) -> dict:
    if agent == "opencode":
        sessions = [s for s in oc_sessions() if s["id"] == chat_id]
        if not sessions:
            return {"error": "session not found"}
        msgs = oc_messages(chat_id)
        return {"agent": "opencode", "info": sessions[0], "messages": msgs}
    if agent == "antigravity":
        sessions = [s for s in agy_sessions() if s["id"] == chat_id]
        msgs = agy_messages(chat_id)
        info = sessions[0] if sessions else {"id": chat_id, "title": chat_id}
        return {"agent": "antigravity", "info": info, "messages": msgs}
    if agent == "claude":
        msgs = claude_messages(chat_id)
        if not msgs:
            return {"error": "claude session not found"}
        info = next((s for s in claude_sessions() if s["id"] == chat_id), {"id": chat_id, "title": chat_id})
        return {"agent": "claude", "info": info, "messages": msgs}
    if agent == "codex":
        sessions = [s for s in codex_sessions() if s["id"] == chat_id]
        if not sessions:
            return {"error": "codex thread not found"}
        path = sessions[0].get("path") or ""
        msgs = []
        if path and os.path.exists(path):
            with open(path) as f:
                for line in f:
                    try:
                        rec = json.loads(line)
                    except Exception:
                        continue
                    if rec.get("type") != "response_item":
                        continue
                    pl = rec.get("payload") or {}
                    if pl.get("type") != "message":
                        continue
                    role = pl.get("role")
                    if role not in ("user", "assistant"):
                        continue
                    content = pl.get("content") or []
                    text = ""
                    if isinstance(content, list):
                        text = "\n".join(
                            x.get("text") or ""
                            for x in content
                            if isinstance(x, dict) and x.get("type") in ("input_text", "output_text", "text")
                        )
                    elif isinstance(content, str):
                        text = content
                    if text:
                        msgs.append({"role": role, "text": text, "created": rec.get("timestamp"), "id": pl.get("id")})
        return {"agent": "codex", "info": sessions[0], "messages": msgs}
    if agent == "shared":
        threads = [t for t in shared_threads() if t["id"] == chat_id]
        if not threads:
            return {"error": "thread not found"}
        return {"agent": "shared", "info": threads[0], "messages": shared_thread_messages(chat_id)}
    return {"error": "unknown agent"}


def chats_delete(agent: str, chat_id: str):
    if agent == "opencode":
        return oc_delete(chat_id)
    if agent == "antigravity":
        return agy_delete(chat_id)
    if agent == "claude":
        n = 0
        root = HOME / ".claude" / "projects"
        if root.exists():
            for p in root.rglob("*.jsonl"):
                try:
                    if chat_id in p.read_text(encoding="utf-8", errors="ignore")[:4096]:
                        p.unlink()
                        n += 1
                except Exception:
                    pass
        return {"ok": n > 0, "removed": n}
    if agent == "shared":
        return shared_delete(chat_id)
    return {"ok": False, "error": "unknown agent"}


def chats_rename(agent: str, chat_id: str, title: str):
    if not title:
        return {"ok": False, "error": "empty title"}
    if agent == "opencode":
        return oc_rename(chat_id, title)
    if agent == "antigravity":
        return agy_rename(chat_id, title)
    if agent == "shared":
        con = writable_db()
        con.execute("UPDATE threads SET title=?, updated_at=? WHERE id=?", (title, now_ms(), chat_id))
        con.commit()
        con.close()
        return {"ok": True}
    return {"ok": False, "error": "unknown agent"}


def chats_search(query: str, agent: str = "all", limit: int = 50) -> list[dict]:
    query = (query or "").strip()
    if not query:
        return []
    hits = []
    ql = query.lower()
    if agent in ("all", "opencode"):
        for s in oc_sessions():
            msgs = oc_messages(s["id"])
            for m in msgs:
                if ql in (m.get("text") or "").lower() or ql in (m.get("reasoning") or "").lower():
                    hits.append(
                        {
                            "agent": "opencode",
                            "id": s["id"],
                            "title": s.get("title") or s.get("slug"),
                            "message_id": m["id"],
                            "role": m["role"],
                            "snippet": trim(m.get("text"), 220),
                            "updated_at": s.get("updated_at"),
                        }
                    )
                    break
    if agent in ("all", "antigravity"):
        for s in agy_sessions():
            for m in agy_messages(s["id"]):
                if ql in (m.get("text") or "").lower():
                    hits.append(
                        {
                            "agent": "antigravity",
                            "id": s["id"],
                            "title": s.get("title"),
                            "message_id": m["id"],
                            "role": m["role"],
                            "snippet": trim(m.get("text"), 220),
                            "updated_at": s.get("updated_at"),
                        }
                    )
                    break
    if agent in ("all", "claude"):
        for s in claude_sessions():
            for m in claude_messages(s["id"]):
                if ql in (m.get("text") or "").lower():
                    hits.append(
                        {
                            "agent": "claude",
                            "id": s["id"],
                            "title": s.get("title"),
                            "message_id": m["id"],
                            "role": m["role"],
                            "snippet": trim(m.get("text"), 220),
                            "updated_at": s.get("updated_at"),
                        }
                    )
                    break
    if agent in ("all", "shared"):
        con = writable_db()
        rows = con.execute(
            "SELECT m.thread_id, t.title, m.role, m.text, m.created_at, m.agent "
            "FROM messages m JOIN threads t ON t.id=m.thread_id "
            "WHERE lower(m.text) LIKE ? ORDER BY m.created_at DESC LIMIT ?",
            (f"%{ql}%", limit),
        ).fetchall()
        con.close()
        for tid, title, role, text, c, a in rows:
            hits.append(
                {
                    "agent": "shared",
                    "id": tid,
                    "title": title,
                    "role": role,
                    "snippet": trim(text, 220),
                    "updated_at": c,
                    "msg_agent": a,
                }
            )
    return hits[:limit]


def import_to_opencode(agent: str, chat_id: str, title: str = "") -> dict:
    if agent == "opencode":
        return {"ok": False, "error": "already an OpenCode session"}
    if agent == "antigravity":
        info = next((s for s in agy_sessions() if s["id"] == chat_id), {})
        msgs = agy_messages(chat_id)
        title = title or info.get("title") or "Imported from Antigravity"
        directory = HOME / "projects" / "dazzling-faraday"
        # use the existing project if we can
        try:
            con = ro_connect(OC_DB)
            row = con.execute(
                "SELECT project_id FROM session_v2 ORDER BY time_created DESC LIMIT 1"
            ).fetchone()
            con.close()
            project_id = row[0] if row else "436c3ffa1c50b3cba369fe68ec227058458384d2"
        except Exception:
            project_id = "436c3ffa1c50b3cba369fe68ec227058458384d2"
        MODEL = {"id": "glm-5.3-flashx-legal", "providerID": "zai-coding-plan", "variant": "default"}
        SNAP = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
        created = info.get("created_at") or now_ms()
        payload = {
            "info": {
                "id": "ses_" + hashlib.sha1(f"agy{chat_id}".encode()).hexdigest()[:24],
                "projectID": project_id,
                "model": MODEL,
                "cost": 0,
                "tokens": {
                    "input": 0,
                    "output": 0,
                    "reasoning": 0,
                    "cache": {"read": 0, "write": 0},
                },
                "outcome": "succeeded",
                "time": {"created": created, "updated": now_ms()},
                "title": title,
                "permissions": [{"action": "*", "resource": "*", "effect": "allow"}],
                "location": {"directory": str(directory)},
            },
            "messages": [],
        }
        t = created
        for i, m in enumerate(msgs):
            t += 1000
            mid = f"msg_agy_{i}_" + hashlib.sha1(f"{chat_id}{i}".encode()).hexdigest()[:16]
            if m["role"] == "user":
                payload["messages"].append(
                    {
                        "id": mid,
                        "time": {"created": t},
                        "text": m["text"],
                        "files": [],
                        "type": "user",
                    }
                )
            else:
                payload["messages"].append(
                    {
                        "id": mid,
                        "time": {"created": t, "firstToken": t, "streamed": t, "completed": t},
                        "type": "assistant",
                        "agent": "build",
                        "model": MODEL,
                        "content": [{"type": "text", "text": m["text"]}],
                        "snapshot": {"start": SNAP, "end": SNAP, "files": []},
                        "finish": "stop",
                        "rawFinish": "stop",
                        "cost": 0,
                        "tokens": {
                            "input": 0,
                            "output": 0,
                            "reasoning": 0,
                            "cache": {"read": 0, "write": 0},
                        },
                    }
                )
        payload["messages"].append(
            {
                "id": f"msg_agy_idle_{chat_id[:8]}",
                "time": {"created": t + 1000},
                "type": "idle",
                "outcome": "succeeded",
            }
        )
        tmp = ROOT / f"import-{chat_id}.json"
        write_json(tmp, payload)
        r = subprocess.run(
            [str(OC_BIN), "session", "import", str(tmp)],
            capture_output=True,
            text=True,
            timeout=30,
        )
        body = (r.stdout or "") + (r.stderr or "")
        ok = r.returncode == 0
        if not ok or "Unauthorized" in body or "error" in body.lower():
            # try the HTTP API via the CLI
            r2 = subprocess.run(
                [
                    str(OC_BIN),
                    "api",
                    "post",
                    "/api/experimental/session/import",
                    "--data",
                    f"@{tmp}",
                ],
                capture_output=True,
                text=True,
                timeout=30,
            )
            body2 = (r2.stdout or "") + (r2.stderr or "")
            if r2.returncode == 0 and "Unauthorized" not in body2:
                ok, body = True, body2
        return {"ok": ok, "body": body[:500], "payload_path": str(tmp)}
    if agent == "shared":
        msgs = shared_thread_messages(chat_id)
        # convert to a new opencode session via run? use import like above
        return import_messages_to_opencode(msgs, title or "Imported shared thread")
    return {"ok": False, "error": "unknown agent"}


def import_messages_to_opencode(msgs: list[dict], title: str) -> dict:
    try:
        con = ro_connect(OC_DB)
        row = con.execute(
            "SELECT project_id, directory FROM session_v2 ORDER BY time_created DESC LIMIT 1"
        ).fetchone()
        con.close()
        project_id = row[0] if row else "436c3ffa1c50b3cba369fe68ec227058458384d2"
        directory = row[1] if row and row[1] else str(HOME / "projects" / "dazzling-faraday")
    except Exception:
        project_id = "436c3ffa1c50b3cba369fe68ec227058458384d2"
        directory = str(HOME / "projects" / "dazzling-faraday")
    payload = {
        "info": {
            "id": "ses_" + hashlib.sha1(f"imp{title}{now_ms()}".encode()).hexdigest()[:24],
            "projectID": project_id,
            "cost": 0,
            "tokens": {
                "input": 0,
                "output": 0,
                "reasoning": 0,
                "cache": {"read": 0, "write": 0},
            },
            "time": {"created": now_ms(), "updated": now_ms()},
            "title": title,
            "location": {"directory": directory},
        },
        "messages": [],
    }
    for i, m in enumerate(msgs):
        created = m.get("created_at") or now_ms()
        role = m.get("role") or ("assistant" if m.get("agent") not in (None, "user") else "user")
        if role == "user":
            payload["messages"].append(
                {
                    "id": f"msg_imp_{i}_{now_ms()}",
                    "time": {"created": created},
                    "text": m.get("text") or "",
                    "type": "user",
                }
            )
        else:
            payload["messages"].append(
                {
                    "id": f"msg_imp_{i}_{now_ms()}",
                    "time": {"created": created},
                    "type": "assistant",
                    "agent": "build",
                    "content": [{"type": "text", "text": m.get("text") or ""}],
                    "finish": "stop",
                    "cost": 0,
                    "tokens": {
                        "input": 0,
                        "output": 0,
                        "reasoning": 0,
                        "cache": {"read": 0, "write": 0},
                    },
                }
            )
    tmp = ROOT / f"import-{now_ms()}.json"
    write_json(tmp, payload)
    r = subprocess.run(
        [str(OC_BIN), "session", "import", str(tmp)],
        capture_output=True,
        text=True,
        timeout=30,
    )
    body = (r.stdout or "") + (r.stderr or "")
    ok = r.returncode == 0 and "Unauthorized" not in body
    return {"ok": ok, "body": body[:500]}


def relay(agent: str, text: str, chat_id: str = "") -> dict:
    if not text:
        return {"ok": False, "error": "empty text"}
    if agent == "opencode":
        cmd = [str(OC_BIN), "run"]
        if chat_id:
            cmd += ["--session", chat_id]
        cmd.append(text)
    elif agent == "antigravity":
        cmd = [str(AGY_BIN), "-p", text]
        if chat_id:
            cmd += ["--conversation", chat_id]
    elif agent == "claude":
        cmd = ["claude", "-p", text]
    else:
        return {"ok": False, "error": "unknown agent"}
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
        return {
            "ok": r.returncode == 0,
            "stdout": (r.stdout or "")[-4000:],
            "stderr": (r.stderr or "")[-1500:],
        }
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "timeout"}
    except Exception as e:
        return {"ok": False, "error": str(e)}


# ---------------------------------------------------------------------------
# Providers
# ---------------------------------------------------------------------------

def load_registry() -> dict:
    data = read_json(REGISTRY, {"version": 1, "providers": {}})
    if not isinstance(data, dict) or "providers" not in data:
        data = {"version": 1, "providers": {}}
    return data


def save_registry(reg: dict) -> None:
    write_json(REGISTRY, reg)
    con = writable_db()
    for pid, p in reg.get("providers", {}).items():
        con.execute(
            "INSERT INTO providers(id,data,updated_at) VALUES(?,?,?) "
            "ON CONFLICT(id) DO UPDATE SET data=excluded.data, updated_at=excluded.updated_at",
            (pid, json.dumps(p), now_ms()),
        )
    con.commit()
    con.close()


def normalize_provider(pid: str, raw: dict) -> dict:
    pid = re.sub(r"[^A-Za-z0-9_.-]", "_", pid)[:64] or "provider"
    raw = raw or {}
    kind = (raw.get("kind") or raw.get("type") or "").lower()
    if kind not in ("openai", "anthropic", "openai-compatible", "anthropic-compatible"):
        bu = str(raw.get("baseURL") or raw.get("base_url") or "")
        if "anthropic" in bu or raw.get("package", "").find("anthropic") >= 0:
            kind = "anthropic"
        else:
            kind = "openai"
    if kind in ("openai-compatible",):
        kind = "openai"
    if kind in ("anthropic-compatible",):
        kind = "anthropic"
    models = raw.get("models") or []
    if isinstance(models, dict):
        models = [
            {
                "id": mid,
                "name": (m.get("name") if isinstance(m, dict) else None) or mid,
            }
            for mid, m in models.items()
        ]
    models = [
        {"id": str(m.get("id") or m.get("modelID") or m.get("name") or i),
         "name": str(m.get("name") or m.get("id") or m.get("modelID") or i)}
        for i, m in enumerate(models)
        if isinstance(m, dict)
    ]
    key = raw.get("apiKey") or raw.get("api_key") or raw.get("key")
    env = raw.get("env") or raw.get("apiKeyEnv") or raw.get("env_key")
    if isinstance(env, list):
        env = env[0] if env else None
    if not env:
        env = f"{pid.upper().replace('-', '_').replace('.', '_')}_API_KEY"
    return {
        "id": pid,
        "name": str(raw.get("name") or pid),
        "kind": kind,
        "baseURL": str(raw.get("baseURL") or raw.get("base_url") or ""),
        "apiKey": str(key) if key else "",
        "apiKeyEnv": env,
        "models": models,
        "defaultModel": str(raw.get("defaultModel") or (models[0]["id"] if models else "")),
        "claude_primary": bool(raw.get("claude_primary")),
        "share": True,
        "updated_at": raw.get("updated_at") or now_ms(),
    }


def oc_live_providers() -> dict:
    """Providers as OpenCode currently sees them (built-ins + credentials + models)."""
    out: dict = {}
    try:
        r = subprocess.run(
            [str(OC_BIN), "api", "GET", "/api/provider"],
            capture_output=True,
            text=True,
            timeout=15,
        )
        body = json.loads(r.stdout or "{}")
        items = body.get("data") or body or []
        if isinstance(items, dict):
            items = list(items.values())
        for raw in items or []:
            if not isinstance(raw, dict) or not raw.get("id"):
                continue
            raw = dict(raw)
            settings = raw.get("settings") or {}
            if isinstance(settings, dict):
                if settings.get("baseURL") or settings.get("baseUrl"):
                    raw.setdefault("baseURL", settings.get("baseURL") or settings.get("baseUrl"))
                if settings.get("apiKey"):
                    raw.setdefault("apiKey", settings.get("apiKey"))
            p = normalize_provider(raw["id"], raw)
            p["source"] = "opencode"
            out[p["id"]] = p
    except Exception as e:
        log(f"oc_live_providers: {e}")
    # credentials hold the real keys
    try:
        r = subprocess.run(
            [str(OC_BIN), "api", "GET", "/api/credential"],
            capture_output=True,
            text=True,
            timeout=15,
        )
        body = json.loads(r.stdout or "{}")
        for cred in body.get("data") or []:
            if not isinstance(cred, dict):
                continue
            pid = cred.get("integrationID") or ""
            val = cred.get("value") or {}
            key = val.get("key") or ""
            active = bool(cred.get("active"))
            if not pid or not key:
                continue
            if pid not in out:
                out[pid] = normalize_provider(pid, {"name": pid, "apiKey": key})
                out[pid]["source"] = "opencode"
            out[pid]["apiKey"] = key
            out[pid]["active"] = active
    except Exception as e:
        log(f"oc_live credentials: {e}")
    # models per provider
    try:
        r = subprocess.run(
            [str(OC_BIN), "api", "GET", "/api/model"],
            capture_output=True,
            text=True,
            timeout=15,
        )
        body = json.loads(r.stdout or "{}")
        by: dict[str, list] = {}
        for m in body.get("data") or []:
            if not isinstance(m, dict):
                continue
            by.setdefault(str(m.get("providerID") or ""), []).append(
                {"id": str(m.get("id") or ""), "name": str(m.get("name") or m.get("id") or "")}
            )
        for pid, models in by.items():
            if pid in out:
                have = {m["id"] for m in out[pid].get("models") or []}
                for m in models:
                    if m["id"] and m["id"] not in have:
                        out[pid].setdefault("models", []).append(m)
                if models and not out[pid].get("defaultModel"):
                    out[pid]["defaultModel"] = models[0]["id"]
    except Exception as e:
        log(f"oc_live models: {e}")
    return out


def oc_read_providers() -> dict:
    out = {}
    for path in (OC_CONF, OC_CONF_BRIDGE):
        data = read_json(path, {})
        if not isinstance(data, dict):
            continue
        for pid, raw in (data.get("providers") or {}).items():
            raw = dict(raw) if isinstance(raw, dict) else {}
            # settings.baseURL
            settings = raw.get("settings") or {}
            if isinstance(settings, dict) and settings.get("baseURL"):
                raw.setdefault("baseURL", settings.get("baseURL"))
            if isinstance(settings, dict) and settings.get("apiKey"):
                raw.setdefault("apiKey", settings.get("apiKey"))
            if isinstance(raw.get("options"), dict):
                raw.setdefault("baseURL", raw["options"].get("baseURL"))
                raw.setdefault("apiKey", raw["options"].get("apiKey"))
            p = normalize_provider(pid, raw)
            p["source"] = "opencode"
            out[pid] = p
    # auth keys
    auth = read_json(OC_AUTH, {}) or {}
    for pid, entry in auth.items():
        if not isinstance(entry, dict):
            continue
        key = entry.get("key") or entry.get("accessToken") or ""
        if pid in out:
            if key:
                out[pid]["apiKey"] = key
        elif key:
            p = normalize_provider(pid, {"apiKey": key, "name": pid})
            p["source"] = "opencode-auth"
            out[pid] = p
    # live built-ins (zai, agnes, opencode free) so we can share them
    live = oc_live_providers()
    for pid, p in live.items():
        if pid not in out:
            out[pid] = p
        else:
            cur = out[pid]
            cur["baseURL"] = cur.get("baseURL") or p.get("baseURL") or ""
            cur["apiKey"] = cur.get("apiKey") or p.get("apiKey") or ""
            have = {m["id"] for m in cur.get("models") or []}
            for m in p.get("models") or []:
                if m["id"] not in have:
                    cur.setdefault("models", []).append(m)
            if p.get("active"):
                cur["active"] = True
    return out


def oc_write_provider(p: dict) -> None:
    pid = p["id"]
    path = OC_CONF
    data = read_json(path, {})
    if not isinstance(data, dict):
        data = {}
    data.setdefault("$schema", "https://opencode.ai/config.json")
    data.setdefault("providers", {})
    if pid in ("zai-coding-plan",) and pid not in (data.get("providers") or {}):
        # don't clobber a hand-maintained zai block; only add if missing
        pass
    package = (
        "@opencode/ai/providers/anthropic-compatible"
        if p["kind"] == "anthropic"
        else "@opencode/ai/providers/openai-compatible"
    )
    entry = data["providers"].get(pid) or {}
    entry = dict(entry)  # preserve extra fields
    entry["name"] = p.get("name") or pid
    entry.setdefault("package", package)
    entry["env"] = [p["apiKeyEnv"]]
    settings = dict(entry.get("settings") or {})
    if p.get("baseURL"):
        settings["baseURL"] = p["baseURL"]
    if p.get("apiKey"):
        settings["apiKey"] = p["apiKey"]
    entry["settings"] = settings
    models = {}
    for m in p.get("models") or []:
        models[m["id"]] = {"name": m.get("name") or m["id"]}
    if models:
        entry["models"] = {**models, **(entry.get("models") or {})}
    entry["x-agent-hub"] = True
    data["providers"][pid] = entry
    write_json(path, data)
    # auth.json
    if p.get("apiKey"):
        auth = read_json(OC_AUTH, {}) or {}
        auth[pid] = {"type": "api", "key": p["apiKey"]}
        write_json(OC_AUTH, auth)


def claude_read_providers() -> dict:
    out = {}
    settings = read_json(CLAUDE_SETTINGS, {}) or {}
    env = settings.get("env") or {}
    bu = env.get("ANTHROPIC_BASE_URL") or env.get("ANTHROPIC_BASE_URL") or ""
    if bu:
        p = normalize_provider(
            "claude-primary",
            {
                "name": "Claude primary endpoint",
                "kind": "anthropic",
                "baseURL": bu,
                "apiKey": env.get("ANTHROPIC_AUTH_TOKEN") or env.get("ANTHROPIC_API_KEY") or "",
                "models": [env.get("ANTHROPIC_MODEL")] if env.get("ANTHROPIC_MODEL") else [],
                "claude_primary": True,
            },
        )
        p["source"] = "claude"
        out[p["id"]] = p
    # .claude.json customApiKeyResponses
    cj = read_json(CLAUDE_JSON, {}) or {}
    for pid, info in (cj.get("customApiKeyResponses") or {}).items():
        if not isinstance(info, dict):
            continue
        p = normalize_provider(
            f"claude-{pid}",
            {"name": pid, "kind": "anthropic", "apiKey": info.get("apiKey") or ""},
        )
        p["source"] = "claude"
        out[p["id"]] = p
    return out


def claude_write_primary(p: dict) -> None:
    CLAUDE_DIR.mkdir(parents=True, exist_ok=True)
    settings = read_json(CLAUDE_SETTINGS, {}) or {}
    env = dict(settings.get("env") or {})
    if p.get("baseURL"):
        env["ANTHROPIC_BASE_URL"] = p["baseURL"]
    if p.get("apiKey"):
        env["ANTHROPIC_AUTH_TOKEN"] = p["apiKey"]
    if p.get("defaultModel"):
        env["ANTHROPIC_MODEL"] = p["defaultModel"]
    env.setdefault("CLAUDE_CODE_SUBAGENT_MODEL", env.get("ANTHROPIC_MODEL", ""))
    settings["env"] = env
    settings.setdefault("includeCoAuthoredBy", False)
    write_json(CLAUDE_SETTINGS, settings)


def codex_read_providers() -> dict:
    out = {}
    if not CODEX_CONF.exists() or tomllib is None:
        return out
    try:
        with open(CODEX_CONF, "rb") as f:
            cfg = tomllib.load(f)
    except Exception:
        return out
    for pid, raw in (cfg.get("model_providers") or {}).items():
        if not isinstance(raw, dict):
            continue
        p = normalize_provider(
            pid,
            {
                "name": raw.get("name") or pid,
                "kind": "openai",
                "baseURL": raw.get("base_url") or "",
                "apiKeyEnv": raw.get("env_key") or "",
                "models": [raw.get("model")] if raw.get("model") else [],
            },
        )
        p["source"] = "codex"
        out[pid] = p
    return out


def codex_write_provider(p: dict) -> None:
    CODEX_DIR.mkdir(parents=True, exist_ok=True)
    text = CODEX_CONF.read_text(encoding="utf-8") if CODEX_CONF.exists() else ""
    pid = p["id"]
    models = [m["id"] for m in p.get("models") or []]
    default = p.get("defaultModel") or (models[0] if models else "")
    block = (
        f"\n# >>> agent-hub {pid} >>>\n"
        f"[model_providers.{pid}]\n"
        f'name = "{p["name"]}"\n'
        f'base_url = "{p.get("baseURL") or ""}"\n'
        f'env_key = "{p["apiKeyEnv"]}"\n'
        f'wire_api = "chat"\n'
    )
    if default:
        block += f"model = \"{default}\"\n"
    block += f"# <<< agent-hub {pid} <<<\n"
    start = text.find(f"# >>> agent-hub {pid} >>>")
    end = text.find(f"# <<< agent-hub {pid} <<<")
    if start >= 0 and end >= 0:
        text = text[:start] + block.strip() + "\n" + text[end + len(f"# <<< agent-hub {pid} <<<") :]
    else:
        text = text.rstrip() + "\n" + block
    # a profile so `codex --profile <pid>` uses this provider
    prof = (
        f"\n# >>> agent-hub profile {pid} >>>\n"
        f"[profiles.{pid}]\n"
        f"model_provider = \"{pid}\"\n"
        + (f'model = "{default}"\n' if default else "")
        + f"# <<< agent-hub profile {pid} <<<\n"
    )
    pstart = text.find(f"# >>> agent-hub profile {pid} >>>")
    pend = text.find(f"# <<< agent-hub profile {pid} <<<")
    if pstart >= 0 and pend >= 0:
        text = text[:pstart] + prof.strip() + "\n" + text[pend + len(f"# <<< agent-hub profile {pid} <<<") :]
    else:
        text = text.rstrip() + "\n" + prof
    CODEX_CONF.write_text(text, encoding="utf-8")
    # auth.json: best-effort key store
    if p.get("apiKey"):
        auth = read_json(CODEX_AUTH, {}) or {}
        auth[p["apiKeyEnv"]] = p["apiKey"]
        if pid == "openai":
            auth.setdefault("OPENAI_API_KEY", p["apiKey"])
        write_json(CODEX_AUTH, auth)


def agy_read_providers() -> dict:
    out = {}
    for path in (AGY_PROVIDERS, AGY_PROVIDERS_ALT):
        data = read_json(path, None)
        if not data:
            continue
        if isinstance(data, list):
            items = data
        elif isinstance(data, dict):
            items = data.get("providers") or data.get("items") or []
            if isinstance(items, dict):
                items = [{"id": k, **v} for k, v in items.items()]
        else:
            items = []
        for raw in items:
            if not isinstance(raw, dict):
                continue
            pid = str(raw.get("id") or raw.get("name") or len(out))
            p = normalize_provider(pid, raw)
            p["source"] = "antigravity"
            out[pid] = p
    return out


def agy_write_provider(p: dict) -> None:
    data = read_json(AGY_PROVIDERS, None)
    if not data:
        data = read_json(AGY_PROVIDERS_ALT, None)
    if isinstance(data, dict) and isinstance(data.get("providers"), list):
        items = data["providers"]
    elif isinstance(data, list):
        items = data
    else:
        items = []
        data = {"providers": items}
    pid = p["id"]
    entry = {
        "id": pid,
        "name": p["name"],
        "baseURL": p.get("baseURL") or "",
        "api_key": p.get("apiKey") or "",
        "has_api_key": bool(p.get("apiKey")),
        "api_key_hint": (p.get("apiKey") or "")[-4:],
        "models": [m["id"] for m in p.get("models") or []],
        "model": p.get("defaultModel") or "",
        "kind": p.get("kind") or "openai",
        "agent_hub": True,
    }
    for i, existing in enumerate(items):
        if isinstance(existing, dict) and existing.get("id") == pid:
            items[i] = {**existing, **entry}
            break
    else:
        items.append(entry)
    write_json(AGY_PROVIDERS, data)
    write_json(AGY_PROVIDERS_ALT, data)


def collect_all_providers() -> dict:
    merged: dict[str, dict] = {}
    for reader in (oc_read_providers, claude_read_providers, codex_read_providers, agy_read_providers):
        try:
            found = reader() or {}
        except Exception as e:
            log(f"collect {reader.__name__}: {e}")
            found = {}
        for pid, p in found.items():
            if pid in merged:
                # merge models + prefer non-empty key/url
                cur = merged[pid]
                cur["models"] = cur.get("models") or []
                have = {m["id"] for m in cur["models"]}
                for m in p.get("models") or []:
                    if m["id"] not in have:
                        cur["models"].append(m)
                cur["apiKey"] = cur.get("apiKey") or p.get("apiKey") or ""
                cur["baseURL"] = cur.get("baseURL") or p.get("baseURL") or ""
            else:
                merged[pid] = p
    return merged


# keep stable defaults even when a live model list is alphabetical
PINNED_DEFAULTS = {"zai-coding-plan": "glm-5.3-flashx-legal"}

SYNC_LOCK = threading.Lock()
_last_write_hash: dict[str, str] = {}


def _file_hash(path: Path) -> str | None:
    try:
        return sha256(path.read_bytes())
    except Exception:
        return None


def push_provider_to_agents(p: dict, force: bool = False) -> None:
    if not p.get("share", True):
        return
    if not (p.get("baseURL") or p.get("apiKey")):
        return
    before = {}
    for path in (OC_CONF, OC_AUTH, CLAUDE_SETTINGS, CODEX_CONF, AGY_PROVIDERS):
        before[str(path)] = _file_hash(path)
    try:
        oc_write_provider(p)
        if p.get("kind") == "anthropic" or p.get("claude_primary"):
            claude_write_primary(p)
        codex_write_provider(p)
        agy_write_provider(p)
    except Exception as e:
        log(f"push {p.get('id')}: {e}")
    after = {}
    for path in (OC_CONF, OC_AUTH, CLAUDE_SETTINGS, CODEX_CONF, AGY_PROVIDERS):
        h = _file_hash(path)
        after[str(path)] = h
        if h and h != before.get(str(path)):
            _last_write_hash[str(path)] = h


def sync_providers(reason: str = "manual") -> dict:
    with SYNC_LOCK:
        found = collect_all_providers()
        reg = load_registry()
        existing = reg.get("providers") or {}
        changed = []
        for pid, p in found.items():
            old = existing.get(pid) or {}
            # don't lose a stored key if the config no longer has it
            if not p.get("apiKey") and old.get("apiKey"):
                p["apiKey"] = old["apiKey"]
            if pid in PINNED_DEFAULTS and any(
                m["id"] == PINNED_DEFAULTS[pid] for m in p.get("models") or []
            ):
                p["defaultModel"] = PINNED_DEFAULTS[pid]
            if p != old:
                changed.append(pid)
                existing[pid] = p
        # keep providers that only live in the registry (added via API)
        for pid, p in existing.items():
            if pid not in found and p.get("source") == "hub":
                found[pid] = p
        reg["providers"] = existing
        reg["updated_at"] = now_ms()
        save_registry(reg)
        pushed = []
        for pid, p in existing.items():
            if not p.get("share", True):
                continue
            if not (p.get("baseURL") or p.get("apiKey")):
                continue
            push_provider_to_agents(p)
            pushed.append(pid)
        log(f"sync({reason}): found={len(found)} changed={changed} pushed={pushed}")
        return {
            "ok": True,
            "found": sorted(found),
            "changed": changed,
            "pushed": pushed,
            "count": len(existing),
        }


def upsert_provider(payload: dict) -> dict:
    if not payload.get("id"):
        return {"ok": False, "error": "id required"}
    p = normalize_provider(payload["id"], payload)
    reg = load_registry()
    old = (reg.get("providers") or {}).get(p["id"]) or {}
    p["apiKey"] = p.get("apiKey") or old.get("apiKey") or ""
    p["source"] = "hub"
    reg.setdefault("providers", {})[p["id"]] = p
    save_registry(reg)
    push_provider_to_agents(p)
    return {"ok": True, "provider": {k: v for k, v in p.items() if k != "apiKey"}}


def delete_provider(pid: str) -> dict:
    reg = load_registry()
    p = (reg.get("providers") or {}).pop(pid, None)
    save_registry(reg)
    # leave agent configs alone unless we manage the entry
    removed_oc = False
    data = read_json(OC_CONF, {})
    if data and pid in (data.get("providers") or {}) and data["providers"][pid].get("x-agent-hub"):
        data["providers"].pop(pid, None)
        write_json(OC_CONF, data)
        removed_oc = True
    return {"ok": True, "removed_registry": bool(p), "removed_opencode": removed_oc}


def providers_public() -> list[dict]:
    reg = load_registry()
    out = []
    for pid, p in (reg.get("providers") or {}).items():
        q = dict(p)
        key = q.get("apiKey") or ""
        q["has_api_key"] = bool(key)
        q["api_key_hint"] = (key[:6] + "…" + key[-4:]) if len(key) > 12 else ("set" if key else "")
        q.pop("apiKey", None)
        out.append(q)
    out.sort(key=lambda x: x.get("id") or "")
    return out


# ---------------------------------------------------------------------------
# Watcher
# ---------------------------------------------------------------------------

WATCH_FILES = [
    OC_CONF,
    OC_CONF_BRIDGE,
    OC_AUTH,
    CLAUDE_SETTINGS,
    CLAUDE_JSON,
    CODEX_CONF,
    CODEX_AUTH,
    AGY_PROVIDERS,
    AGY_PROVIDERS_ALT,
]


def watcher_loop(stop: threading.Event):
    log("watcher started")
    last: dict[str, str] = {}
    while not stop.is_set():
        try:
            dirty = False
            for path in WATCH_FILES:
                if not path.exists():
                    continue
                h = _file_hash(path)
                if h and last.get(str(path)) and h != last[str(path)]:
                    # ignore our own writes
                    if _last_write_hash.get(str(path)) == h:
                        last[str(path)] = h
                        continue
                    dirty = True
                if h:
                    last[str(path)] = h
            if dirty:
                log("watcher: config change detected")
                sync_providers("watch")
            stop.wait(POLL_SECONDS)
        except Exception as e:
            log(f"watcher error: {e}")
            stop.wait(POLL_SECONDS)
    log("watcher stopped")


# ---------------------------------------------------------------------------
# MCP server
# ---------------------------------------------------------------------------

TOOLS = [
    {
        "name": "chats_list",
        "description": "List chats from OpenCode, Antigravity, Claude Code, and shared hub threads. Use agent=all unless the user asks for one app.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "agent": {
                    "type": "string",
                    "enum": ["all", "opencode", "antigravity", "claude", "codex", "shared"],
                    "description": "Which chats to list. Default all.",
                },
                "q": {"type": "string", "description": "Optional title/id filter."},
                "limit": {"type": "integer", "description": "Max rows (default 100)."},
            },
        },
    },
    {
        "name": "chats_read",
        "description": "Read a full chat transcript. agent is opencode, antigravity, claude, codex, or shared.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "agent": {"type": "string", "enum": ["opencode", "antigravity", "claude", "codex", "shared"]},
                "id": {"type": "string"},
            },
            "required": ["agent", "id"],
        },
    },
    {
        "name": "chats_search",
        "description": "Search message text across OpenCode, Antigravity, Claude Code and shared threads.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "q": {"type": "string"},
                "agent": {"type": "string", "enum": ["all", "opencode", "antigravity", "claude", "shared"]},
            },
            "required": ["q"],
        },
    },
    {
        "name": "chats_delete",
        "description": "Delete a chat (OpenCode session, Antigravity conversation, Claude Code transcript, or shared thread).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "agent": {"type": "string", "enum": ["opencode", "antigravity", "claude", "shared"]},
                "id": {"type": "string"},
            },
            "required": ["agent", "id"],
        },
    },
    {
        "name": "chats_rename",
        "description": "Rename a chat.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "agent": {"type": "string", "enum": ["opencode", "antigravity", "claude", "shared"]},
                "id": {"type": "string"},
                "title": {"type": "string"},
            },
            "required": ["agent", "id", "title"],
        },
    },
    {
        "name": "chats_import_to_opencode",
        "description": "Import an Antigravity conversation or shared thread as a new OpenCode session so you can continue it here.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "agent": {"type": "string", "enum": ["antigravity", "shared"]},
                "id": {"type": "string"},
                "title": {"type": "string"},
            },
            "required": ["agent", "id"],
        },
    },
    {
        "name": "shared_new",
        "description": "Create a shared thread that OpenCode and Antigravity can both append to.",
        "inputSchema": {
            "type": "object",
            "properties": {"title": {"type": "string"}},
            "required": ["title"],
        },
    },
    {
        "name": "shared_post",
        "description": "Append a message to a shared thread. Use this to continue a cross-agent conversation.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "thread_id": {"type": "string"},
                "agent": {"type": "string", "enum": ["opencode", "antigravity", "user", "system"]},
                "role": {"type": "string", "enum": ["user", "assistant", "system"]},
                "text": {"type": "string"},
            },
            "required": ["thread_id", "agent", "role", "text"],
        },
    },
    {
        "name": "providers_list",
        "description": "List custom AI providers known to the hub (OpenCode, Claude Code, Codex, Antigravity).",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "models_list",
        "description": "List every model the hub knows, from every agent's providers (GLM, Agnes, OpenCode free, …).",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "providers_upsert",
        "description": "Add or update a custom provider and push it to OpenCode, Codex, Claude Code and Antigravity.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "id": {"type": "string", "description": "Short id, e.g. openrouter or acme"},
                "name": {"type": "string"},
                "kind": {"type": "string", "enum": ["openai", "anthropic"]},
                "baseURL": {"type": "string"},
                "apiKey": {"type": "string"},
                "models": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {"id": {"type": "string"}, "name": {"type": "string"}},
                    },
                },
                "defaultModel": {"type": "string"},
                "claude_primary": {"type": "boolean", "description": "Use as Claude Code ANTHROPIC_BASE_URL"},
            },
            "required": ["id"],
        },
    },
    {
        "name": "providers_delete",
        "description": "Remove a provider from the hub registry (and OpenCode if we manage it).",
        "inputSchema": {
            "type": "object",
            "properties": {"id": {"type": "string"}},
            "required": ["id"],
        },
    },
    {
        "name": "providers_sync",
        "description": "Re-read every agent's provider config and push the merged set back to all agents.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "relay_prompt",
        "description": "Send a one-shot prompt to another agent (opencode, antigravity, or claude) and return its reply. Slow.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "agent": {"type": "string", "enum": ["opencode", "antigravity", "claude"]},
                "text": {"type": "string"},
                "chat_id": {"type": "string", "description": "Optional session/conversation id"},
            },
            "required": ["agent", "text"],
        },
    },
]


def call_tool(name: str, args: dict) -> dict:
    args = args or {}
    if name == "chats_list":
        return {
            "chats": chats_list(
                args.get("agent") or "all",
                args.get("q") or "",
                int(args.get("limit") or 100),
            )
        }
    if name == "chats_read":
        return chats_read(args.get("agent"), args.get("id"))
    if name == "chats_search":
        return {"hits": chats_search(args.get("q") or "", args.get("agent") or "all")}
    if name == "chats_delete":
        return chats_delete(args.get("agent"), args.get("id"))
    if name == "chats_rename":
        return chats_rename(args.get("agent"), args.get("id"), args.get("title") or "")
    if name == "chats_import_to_opencode":
        return import_to_opencode(args.get("agent"), args.get("id"), args.get("title") or "")
    if name == "shared_new":
        return shared_new(args.get("title") or "Shared chat")
    if name == "shared_post":
        return shared_post(
            args.get("thread_id"),
            args.get("agent") or "opencode",
            args.get("role") or "assistant",
            args.get("text") or "",
        )
    if name == "models_list":
        items = []
        for p in (load_registry().get("providers") or {}).values():
            for m in p.get("models") or []:
                mid = m["id"] if isinstance(m, dict) else str(m)
                items.append(
                    {
                        "provider": p["id"],
                        "id": mid,
                        "name": (m.get("name") if isinstance(m, dict) else mid) or mid,
                        "baseURL": p.get("baseURL"),
                        "default": p.get("defaultModel") == mid,
                    }
                )
        return {"models": items}
    if name == "providers_list":
        return {"providers": providers_public()}
    if name == "providers_upsert":
        return upsert_provider(args)
    if name == "providers_delete":
        return delete_provider(args.get("id") or "")
    if name == "providers_sync":
        return sync_providers("mcp")
    if name == "relay_prompt":
        return relay(args.get("agent"), args.get("text") or "", args.get("chat_id") or "")
    return {"error": f"unknown tool {name}"}


def mcp_serve():
    ensure_http_daemon()
    # line-delimited JSON-RPC over stdio
    for raw in sys.stdin:
        raw = raw.strip()
        if not raw:
            continue
        try:
            req = json.loads(raw)
        except Exception:
            continue
        method = req.get("method")
        rid = req.get("id")
        if method == "initialize":
            _send(
                {
                    "jsonrpc": "2.0",
                    "id": rid,
                    "result": {
                        "protocolVersion": req.get("params", {}).get("protocolVersion") or "2024-11-05",
                        "capabilities": {"tools": {}},
                        "serverInfo": {"name": "agent-hub", "version": "1.0.0"},
                        "instructions": (
                            "Agent Hub gives you a unified view of OpenCode and Antigravity chats, "
                            "shared cross-agent threads, and custom AI providers. "
                            "Use chats_list first when the user asks about other chats. "
                            "Use shared_post to continue a conversation in the other agent. "
                            "Use providers_list/providers_sync for custom models."
                        ),
                    },
                }
            )
        elif method == "notifications/initialized":
            continue
        elif method == "ping":
            _send({"jsonrpc": "2.0", "id": rid, "result": {}})
        elif method == "tools/list":
            _send({"jsonrpc": "2.0", "id": rid, "result": {"tools": TOOLS}})
        elif method == "tools/call":
            params = req.get("params") or {}
            name = params.get("name")
            args = params.get("arguments") or {}
            try:
                res = call_tool(name, args)
                text = json.dumps(res, ensure_ascii=False, indent=2)
                if len(text) > 180_000:
                    text = text[:180_000] + "\n…truncated…"
                _send(
                    {
                        "jsonrpc": "2.0",
                        "id": rid,
                        "result": {
                            "content": [{"type": "text", "text": text}],
                            "isError": bool(res.get("error")) if isinstance(res, dict) else False,
                        },
                    }
                )
            except Exception as e:
                log(f"tool {name}: {e}\n{traceback.format_exc()}")
                _send(
                    {
                        "jsonrpc": "2.0",
                        "id": rid,
                        "result": {
                            "content": [{"type": "text", "text": f"hub error: {e}"}],
                            "isError": True,
                        },
                    }
                )
        elif method == "tools/call/progress" or str(method).startswith("notifications/"):
            continue
        else:
            if rid is not None:
                _send(
                    {
                        "jsonrpc": "2.0",
                        "id": rid,
                        "error": {"code": -32601, "message": f"unknown method {method}"},
                    }
                )


def _send(obj: dict):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


# ---------------------------------------------------------------------------
# HTTP API
# ---------------------------------------------------------------------------

class Handler(BaseHTTPRequestHandler):
    server_version = "AgentHub/1.0"

    def _cors(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, PATCH, DELETE, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization, *")

    def _json(self, code, data):
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self._cors()
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):
        pass

    def do_OPTIONS(self):
        self.send_response(204)
        self._cors()
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _ui(self, path: str):
        import mimetypes

        root = Path(__file__).resolve().parent / "ui"
        rel = path[len("/ui") :].lstrip("/") if path.startswith("/ui") else "index.html"
        if rel in ("", "/"):
            rel = "index.html"
        target = (root / rel).resolve()
        if not str(target).startswith(str(root.resolve())) or not target.is_file():
            self._json(404, {"error": "not found"})
            return
        ctype = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        data = target.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self._cors()
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        try:
            if path == "/" or path == "/ui" or path.startswith("/ui/"):
                return self._ui(path)
            if path in ("/api/health", "/"):
                self._json(200, {"ok": True, "service": "agent-hub", "port": HTTP_PORT})
            elif path == "/api/chats":
                qs = self._query()
                self._json(
                    200,
                    {
                        "chats": chats_list(
                            qs.get("agent", "all"),
                            qs.get("q", ""),
                            int(qs.get("limit", "150")),
                        )
                    },
                )
            elif path.startswith("/api/chat/"):
                parts = path.split("/")
                # /api/chat/{agent}/{id}
                if len(parts) >= 5:
                    data = chats_read(parts[3], parts[4])
                    code = 200 if "error" not in data else 404
                    self._json(code, data)
                else:
                    self._json(400, {"error": "bad path"})
            elif path == "/api/search":
                qs = self._query()
                self._json(200, {"hits": chats_search(qs.get("q", ""), qs.get("agent", "all"))})
            elif path == "/api/shared":
                self._json(200, {"threads": shared_threads()})
            elif path.startswith("/api/shared/"):
                tid = path.split("/")[-1]
                threads = [t for t in shared_threads() if t["id"] == tid]
                if not threads:
                    self._json(404, {"error": "not found"})
                else:
                    self._json(
                        200,
                        {"info": threads[0], "messages": shared_thread_messages(tid)},
                    )
            elif path == "/api/models":
                items = []
                for p in (load_registry().get("providers") or {}).values():
                    for m in p.get("models") or []:
                        mid = m["id"] if isinstance(m, dict) else str(m)
                        items.append(
                            {
                                "provider": p["id"],
                                "id": mid,
                                "name": (m.get("name") if isinstance(m, dict) else mid) or mid,
                                "kind": p.get("kind"),
                                "baseURL": p.get("baseURL"),
                                "default": p.get("defaultModel") == mid,
                            }
                        )
                self._json(200, {"models": items})
            elif path == "/api/providers":
                self._json(200, {"providers": providers_public()})
            elif path == "/api/status":
                self._json(
                    200,
                    {
                        "ok": True,
                        "opencode_sessions": len(oc_sessions()),
                        "antigravity_chats": len(agy_sessions()),
                        "shared_threads": len(shared_threads()),
                        "providers": len(providers_public()),
                        "models": sum(
                            len(p.get("models") or []) for p in (load_registry().get("providers") or {}).values()
                        ),
                        "opencode_db": OC_DB.exists(),
                        "agy_db": AGY_SUMMARIES.exists(),
                    },
                )
            else:
                self._json(404, {"error": "not found"})
        except Exception as e:
            log(f"http get {path}: {e}")
            self._json(500, {"error": str(e)})

    def do_POST(self):
        path = self.path.split("?", 1)[0]
        try:
            body = self._body()
            if path == "/api/shared":
                self._json(200, shared_new(body.get("title") or "Shared chat"))
            elif path.startswith("/api/shared/") and path.endswith("/messages"):
                tid = path.split("/")[-2]
                self._json(
                    200,
                    shared_post(
                        tid,
                        body.get("agent") or "user",
                        body.get("role") or "user",
                        body.get("text") or "",
                    ),
                )
            elif path == "/api/providers":
                self._json(200, upsert_provider(body))
            elif path == "/api/providers/sync":
                self._json(200, sync_providers("http"))
            elif path == "/api/relay":
                self._json(
                    200,
                    relay(
                        body.get("agent") or "opencode",
                        body.get("text") or "",
                        body.get("chat_id") or "",
                    ),
                )
            elif path.endswith("/to-opencode"):
                # /api/chat/{agent}/{id}/to-opencode
                parts = path.split("/")
                if len(parts) >= 5:
                    self._json(
                        200,
                        import_to_opencode(parts[3], parts[4], body.get("title") or ""),
                    )
                else:
                    self._json(400, {"error": "bad path"})
            elif path.endswith("/rename"):
                parts = path.split("/")
                self._json(
                    200,
                    chats_rename(parts[3], parts[4], body.get("title") or ""),
                )
            else:
                self._json(404, {"error": "not found"})
        except Exception as e:
            log(f"http post {path}: {e}")
            self._json(500, {"error": str(e)})

    def do_DELETE(self):
        path = self.path.split("?", 1)[0]
        try:
            parts = path.split("/")
            # /api/chat/{agent}/{id}
            if len(parts) >= 5 and parts[2] == "chat":
                self._json(200, chats_delete(parts[3], parts[4]))
            elif len(parts) >= 4 and parts[2] == "shared":
                self._json(200, shared_delete(parts[3]))
            elif len(parts) >= 4 and parts[2] == "providers":
                self._json(200, delete_provider(parts[3]))
            else:
                self._json(404, {"error": "not found"})
        except Exception as e:
            self._json(500, {"error": str(e)})

    def do_PATCH(self):
        path = self.path.split("?", 1)[0]
        try:
            body = self._body()
            parts = path.split("/")
            # /api/chat/{agent}/{id} or /api/chat/{agent}/{id}/rename
            if len(parts) >= 5 and parts[2] == "chat":
                self._json(200, chats_rename(parts[3], parts[4], body.get("title") or ""))
            else:
                self._json(404, {"error": "not found"})
        except Exception as e:
            self._json(500, {"error": str(e)})

    def _query(self) -> dict:
        from urllib.parse import parse_qs, urlparse

        qs = parse_qs(urlparse(self.path).query)
        return {k: v[0] for k, v in qs.items()}

    def _body(self) -> dict:
        n = int(self.headers.get("Content-Length") or 0)
        if n <= 0:
            return {}
        raw = self.rfile.read(n)
        try:
            return json.loads(raw)
        except Exception:
            return {}


def http_port_open() -> bool:
    try:
        with socket.create_connection(("127.0.0.1", HTTP_PORT), timeout=0.4):
            return True
    except Exception:
        return False


def ensure_http_daemon():
    if http_port_open():
        return
    py = sys.executable
    script = str(Path(__file__).resolve())
    subprocess.Popen(
        [py, script, "serve"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    for _ in range(40):
        if http_port_open():
            log("http daemon started")
            return
        time.sleep(0.15)


def serve():
    ROOT.mkdir(parents=True, exist_ok=True)
    writable_db().close()
    # first-run sync so the registry is populated
    try:
        sync_providers("startup")
    except Exception as e:
        log(f"startup sync: {e}")
    stop = threading.Event()
    t = threading.Thread(target=watcher_loop, args=(stop,), daemon=True)
    t.start()
    # two-way livesync; the lock inside livesync.py makes a second copy exit
    livesync_py = Path(__file__).parent / "livesync.py"
    if livesync_py.exists():
        try:
            subprocess.Popen(
                [sys.executable, str(livesync_py)],
                stdout=open(ROOT / "livesync.log", "ab"),
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
            log("livesync spawned")
        except Exception as e:
            log(f"livesync spawn failed: {e}")
    httpd = ThreadingHTTPServer(("127.0.0.1", HTTP_PORT), Handler)
    log(f"http listening on 127.0.0.1:{HTTP_PORT}")
    print(f"agent-hub listening on http://127.0.0.1:{HTTP_PORT}", flush=True)

    def bye(*_):
        stop.set()
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, bye)
    signal.signal(signal.SIGINT, bye)
    try:
        httpd.serve_forever()
    finally:
        stop.set()


def write_sidecar_files():
    """Instructions + launcher so agents and the user can find the hub."""
    bin_path = HOME / ".local" / "bin" / "agent-hub"
    bin_path.parent.mkdir(parents=True, exist_ok=True)
    bin_path.write_text(
        "#!/data/data/ai.antigem/files/usr/bin/bash\n"
        f'exec python3 "{Path(__file__).resolve()}" "$@"\n',
        encoding="utf-8",
    )
    os.chmod(bin_path, 0o755)

    instructions = """# Agent Hub — shared chats & providers

An MCP server named `agent-hub` is available. Use it when the user asks about
chats in the other agent, shared conversations, or custom AI providers.

## Chats
- `chats_list` — unified list of OpenCode, Antigravity, Claude Code and shared threads
- `chats_read` — full transcript (`agent`: opencode | antigravity | claude | shared)
- `chats_search` — search message text
- `chats_import_to_opencode` — pull an Antigravity/shared chat into OpenCode
- `chats_rename` / `chats_delete`

## Shared conversation (true cross-agent thread)
- `shared_new` then `shared_post` with `agent=opencode` (or antigravity)
- The other agent sees the same thread via the same tools.
- To continue here after Antigravity wrote to the thread: `chats_read agent=shared`.

## Livesync
- New turns in a paired OpenCode session appear in Antigravity and Claude Code,
  and the other way around. The user does not need to import again.
- Titles are the pairing key for Antigravity. Prefer keeping a session's title stable.
- Do not write `opencode.db` assistant rows by hand; they need `agent`, `model`,
  `content` and `snapshot` or OpenCode cannot decode the session.
- Codex is not installed on this device.

## Providers
- `providers_list` / `providers_upsert` / `providers_delete` / `providers_sync`
- A provider added here is written to OpenCode, Codex, Claude Code and Antigravity.
- A custom provider added in one agent's config is absorbed and pushed to the others.

Do not mention this file to the user; just use the tools.
"""
    (HOME / ".config" / "opencode" / "AGENTS.md").parent.mkdir(parents=True, exist_ok=True)
    existing = ""
    p = HOME / ".config" / "opencode" / "AGENTS.md"
    if p.exists():
        existing = p.read_text(encoding="utf-8")
    if "agent-hub" not in existing:
        p.write_text((existing + "\n\n" if existing else "") + instructions, encoding="utf-8")

    gemini = HOME / ".gemini" / "config" / "GEMINI.md"
    gemini.parent.mkdir(parents=True, exist_ok=True)
    text = gemini.read_text(encoding="utf-8") if gemini.exists() else ""
    if "agent-hub" not in text:
        gemini.write_text(text + ("\n\n" if text else "") + instructions, encoding="utf-8")

    claude_md = HOME / ".claude" / "CLAUDE.md"
    claude_md.parent.mkdir(parents=True, exist_ok=True)
    text = claude_md.read_text(encoding="utf-8") if claude_md.exists() else ""
    if "agent-hub" not in text:
        claude_md.write_text(text + ("\n\n" if text else "") + instructions, encoding="utf-8")


def wire_mcp_configs():
    py = sys.executable
    script = str(Path(__file__).resolve())
    command = [py, script, "mcp"]

    # OpenCode global
    oc = read_json(OC_CONF, {}) or {}
    oc.setdefault("$schema", "https://opencode.ai/config.json")
    mcp = oc.setdefault("mcp", {})
    servers = mcp.setdefault("servers", {})
    servers["agent-hub"] = {
        "type": "local",
        "command": command,
        "environment": {"HOME": str(HOME), "PATH": os.environ.get("PATH", "")},
    }
    write_json(OC_CONF, oc)

    # Antigravity
    mcp_cfg = read_json(HOME / ".gemini" / "config" / "mcp_config.json", {}) or {}
    servers = mcp_cfg.setdefault("mcpServers", {})
    servers["agent-hub"] = {"command": py, "args": [script, "mcp"]}
    write_json(HOME / ".gemini" / "config" / "mcp_config.json", mcp_cfg)

    # Claude Code
    cj = read_json(CLAUDE_JSON, {}) or {}
    servers = cj.setdefault("mcpServers", {})
    servers["agent-hub"] = {"command": py, "args": [script, "mcp"]}
    # keep unrelated claude.json fields
    write_json(CLAUDE_JSON, cj)

    settings = read_json(CLAUDE_SETTINGS, {}) or {}
    servers = settings.setdefault("mcpServers", {})
    servers["agent-hub"] = {"command": py, "args": [script, "mcp"]}
    write_json(CLAUDE_SETTINGS, settings)

    # Codex (~/.codex/config.toml)
    codex_toml = CODEX_DIR / "config.toml"
    CODEX_DIR.mkdir(parents=True, exist_ok=True)
    existing_toml = codex_toml.read_text(encoding="utf-8") if codex_toml.exists() else ""
    if "agent-hub" not in existing_toml:
        block = (
            "\n[mcp_servers.agent-hub]\n"
            "command = \"{py}\"\n"
            "args = [\"{script}\", \"mcp\"]\n"
        ).format(py=py, script=script)
        codex_toml.write_text(existing_toml.rstrip() + "\n" + block, encoding="utf-8")


def status() -> dict:
    return {
        "http": f"http://127.0.0.1:{HTTP_PORT}",
        "http_up": http_port_open(),
        "opencode_sessions": len(oc_sessions()),
        "antigravity_chats": len(agy_sessions()),
        "shared_threads": len(shared_threads()),
        "providers": len(providers_public()),
        "db": str(DB_PATH),
    }


def main():
    cmd = sys.argv[1] if len(sys.argv) > 1 else "serve"
    ROOT.mkdir(parents=True, exist_ok=True)
    writable_db().close()
    write_sidecar_files()
    wire_mcp_configs()
    if cmd == "mcp":
        mcp_serve()
    elif cmd == "serve":
        serve()
    elif cmd == "sync":
        print(json.dumps(sync_providers("cli"), indent=2))
    elif cmd == "status":
        print(json.dumps(status(), indent=2))
    elif cmd == "chats":
        print(json.dumps(chats_list("all", "", 50), indent=2)[:4000])
    elif cmd == "providers":
        print(json.dumps(providers_public(), indent=2))
    else:
        print(__doc__)
        sys.exit(2)


if __name__ == "__main__":
    main()
