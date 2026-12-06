"""Codex adapter: 扫描 .codex/sessions 下的 JSONL(新版 Codex / GPT-5 Codex)。

JSONL 事件结构(实测,2026-11-30 前后两种格式并存):

  通用头:
  type=session_meta  payload={ id, session_id, cwd, model_provider, cli_version, ... }
    - fork/继续会话的文件名形如 rollout-<ts>-<parentUUID>_<childUUID>.jsonl,
      其 session_meta.id 继承父线程 id -> 不能当唯一 key,唯一 key 必须取文件名 UUID 段。

  旧格式(~2026-11-30 前,时间线正文在 response_item):
  type=response_item payload.type in { message, reasoning, function_call,
                                       function_call_output, custom_tool_call, ... }
  type=event_msg     payload.type in { thread_name_updated(=title), user_message, ... }

  新格式(~2026-11-30 起,时间线正文几乎全在 event_msg/item_completed):
  type=event_msg payload.type=item_completed, item.type in {
      UserMessage / AgentMessage / Reasoning / CommandExecution /
      FileChange / McpToolCall / ContextCompaction }
    - 不再有 thread_name_updated 事件,会话名改存 ~/.codex/state_5.sqlite threads.name
    - developer 角色的内部指令(全局提示词/turn_aborted 包装/environment_context)
      只出现在 response_item,不进 item_completed -> 新格式天然干净

  元数据权威源(只读): ~/.codex/state_5.sqlite 的 threads 表
    (name/title, created_at_ms, updated_at_ms, cwd, model, rollout_path),
    另有 ~/.codex/archived_sessions/ 存放归档 rollout(仍可读)。

清洗规则:developer role 的所有消息不进时间线(全局提示词、<turn_aborted>、
<environment_context> 等内部噪声全在此角色);新格式只吃 item_completed。
"""
from __future__ import annotations
import json, os, glob, re, sqlite3
from .base import BaseAdapter, Session, Message, Part
from . import cache as cache_mod

ROOT = os.path.expanduser("~/.codex/sessions")
ARCHIVE_ROOT = os.path.expanduser("~/.codex/archived_sessions")
STATE_DB = os.path.expanduser("~/.codex/state_5.sqlite")


def _files():
    """sessions/ + archived_sessions/ 的全部 rollout(JSONL 明文 + .zst 压缩归档)。"""
    out = []
    for root in (ROOT, ARCHIVE_ROOT):
        if os.path.isdir(root):
            out += glob.glob(os.path.join(root, "**", "*.jsonl"), recursive=True)
            out += glob.glob(os.path.join(root, "**", "*.jsonl.zst"), recursive=True)
    return out


def _open_text(path: str):
    """明文 jsonl / zst 归档统一按文本行迭代打开(无 zstandard 时跳过 zst)。"""
    if path.endswith(".zst"):
        try:
            import zstandard
        except ImportError:
            return None
        raw = zstandard.ZstdDecompressor().stream_reader(open(path, "rb"))
        import io
        return io.TextIOWrapper(raw, encoding="utf-8", errors="replace")
    return open(path, "r", encoding="utf-8", errors="replace")


def _sid_from_path(path: str) -> str:
    """从文件名取唯一 UUID 段。

    rollout-2026-11-30T23-50-46-<parent>_<child>.jsonl -> <child>(fork 子会话)
    rollout-<ts>-<uuid>.jsonl                          -> <uuid>
    文件名 UUID 与 meta.id 解耦后,同线程多次 fork 的每个文件都有独立 key。
    """
    base = os.path.splitext(os.path.basename(path))[0]
    body = base[len("rollout-"):] if base.startswith("rollout-") else base
    # 取最后一段 UUID(下划线后段优先,兼容 fork 命名)
    tail = body.split("_")[-1]
    m = re.search(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", tail)
    return m.group(0) if m else tail


def _norm_db_path(p: str) -> str:
    """归一化 threads.rollout_path -> 磁盘可比较路径(剥 \\?\ 前缀;.zst 归一化为明文名)。"""
    if p.startswith("\\\\?\\"):
        p = p[4:]
    p = os.path.normpath(p).lower() if p else ""
    return p[:-4] if p.endswith(".zst") else p


def _thread_db_rows():
    """只读 state_5.sqlite,返回 {norm(rollout_path): row}。DB 不存在/损坏返回空。"""
    out = {}
    if not os.path.isfile(STATE_DB):
        return out
    try:
        con = sqlite3.connect(f"file:{STATE_DB.replace(chr(92), '/')}?mode=ro", uri=True)
        try:
            cur = con.cursor()
            cur.execute(
                "SELECT rollout_path, name, title, first_user_message, cwd, model,"
                " created_at_ms, updated_at_ms FROM threads")
            for r in cur.fetchall():
                key = _norm_db_path(r[0] or "")
                if key:
                    out[key] = {
                        "name": r[1] or "", "title": r[2] or "",
                        "first_user_message": r[3] or "", "cwd": r[4] or "",
                        "model": r[5] or "",
                        "created_at_ms": r[6] or 0, "updated_at_ms": r[7] or 0,
                    }
        finally:
            con.close()
    except Exception:
        pass
    return out


# 模块级一次一读 + mtime 失效(state_5.sqlite 频繁写,不能每请求都全表扫)
_db_cache = {"mtime": None, "rows": {}}


def _thread_rows_cached():
    try:
        mt = os.path.getmtime(STATE_DB)
    except OSError:
        return {}
    if _db_cache["mtime"] != mt:
        _db_cache["rows"] = _thread_db_rows()
        _db_cache["mtime"] = mt
    return _db_cache["rows"]


def _read_meta(path: str) -> dict:
    """读 session_meta 头(cwd/model);失败全空。只扫前几行。zst 归档也支持。"""
    cwd, model = "", ""
    try:
        f = _open_text(path)
        if f is None:
            return {"cwd": "", "model": ""}
        with f:
            for _ in range(10):
                line = f.readline()
                if not line:
                    break
                if '"session_meta"' not in line:
                    continue
                try:
                    ev = json.loads(line.strip())
                except Exception:
                    continue
                if ev.get("type") == "session_meta":
                    p = ev.get("payload", {})
                    cwd = p.get("cwd", "") or cwd
                    model = (p.get("model_provider") or p.get("model") or "") or model
                    break
    except Exception:
        pass
    return {"cwd": cwd, "model": model}


def _is_noise(text: str) -> bool:
    return any(text.startswith(p) for p in NOISE_PREFIXES)


# developer role 的内置指令消息(prefix),不进时间线
NOISE_PREFIXES = ("<permissions instructions", "<custom_instructions",
                  "<environment_context", "<turn_aborted>",
                  "# AGENTS.md instructions", "<user_instructions>",
                  "<codex_apps_client_time_context", "<skills_instructions",
                  "<collaboration_mode", "This is an incremental tools update",
                  "<tools>")


def _ts_ms(ts: str) -> int:
    # ISO zulu -> ms(粗略,够时间排序)
    try:
        import calendar, datetime
        s = ts.replace("Z", "+00:00")
        return int(calendar.timegm(datetime.datetime.fromisoformat(s).timetuple()) * 1000) if ts else 0
    except Exception:
        return 0


def _safe_json(s):
    if isinstance(s, (dict, list)):
        return s
    if not s:
        return {}
    try:
        return json.loads(s)
    except Exception:
        return {"raw": s}


def _trunc(s, n=8000):
    if not isinstance(s, str):
        try:
            s = json.dumps(s, ensure_ascii=False)
        except Exception:
            s = str(s)
    return s if len(s) <= n else s[:n] + f"\n...[truncated {len(s)-n} chars]"


def _text_from_content(content) -> str:
    """item_completed item.content / response_item content -> 纯文本。"""
    if isinstance(content, str):
        return content
    out = []
    for c in content or []:
        if isinstance(c, dict):
            tx = c.get("text", "")
            if tx:
                out.append(tx)
    return "\n".join(out)


class CodexAdapter(BaseAdapter):
    source = "codex"

    def __init__(self, root: str = ROOT):
        self.root = root

    def _files(self):
        return _files()

    @staticmethod
    def _read_header(path: str):
        """标题优先级:threads.name(DB) > threads.title > 首条 UserMessage > 文件名。

        cwd/model:DB 行(fork 子会话常无行)缺时回退文件内 session_meta。
        """
        sid = _sid_from_path(path)
        dbrow = _thread_rows_cached().get(_norm_db_path(path), {})
        first_user = ""
        meta = {"cwd": "", "model": ""}
        try:
            f = _open_text(path)
            if f is None:
                return {"title": "", "cwd": "", "model": "", "sid": sid, "_v": 3}
            with f:
                for _ in range(400):
                    line = f.readline()
                    if not line:
                        break
                    if '"session_meta"' in line and not meta["cwd"]:
                        try:
                            ev = json.loads(line)
                        except Exception:
                            ev = None
                        if ev and ev.get("type") == "session_meta":
                            p = ev.get("payload", {})
                            meta["cwd"] = p.get("cwd", "") or ""
                            meta["model"] = (p.get("model_provider") or p.get("model") or "") or ""
                            continue
                    if '"item_completed"' not in line:
                        continue
                    try:
                        ev = json.loads(line)
                    except Exception:
                        continue
                    p = ev.get("payload", {})
                    it = p.get("item", {})
                    if it.get("type") == "UserMessage":
                        tx = _text_from_content(it.get("content"))
                        if tx and not tx.startswith("<"):
                            first_user = tx[:80]
                            break
        except Exception:
            pass
        title = dbrow.get("name") or dbrow.get("title") or first_user
        cwd = (dbrow.get("cwd", "") or meta["cwd"]).lstrip("?").lstrip("\\") \
            if (dbrow.get("cwd", "") or meta["cwd"]).startswith("\\\\?\\") \
            else (dbrow.get("cwd", "") or meta["cwd"])
        return {"title": title, "cwd": cwd,
                "model": dbrow.get("model", "") or meta["model"],
                "sid": sid, "_v": 3}

    def _headers_cached(self, files: list) -> dict:
        """路径 -> 头信息,经 titleindex 缓存:只重读 mtime/size 变化过的文件。

        缓存 schema v3(2026-12-06):sid 改为文件名 UUID(fork 子会话不再共用
        父线程 id),cwd/model 增加文件内 session_meta 回退。旧条目 _v 不符或
        sid 与文件名解算不一致时按失效处理,强制重读该文件。
        """
        name = "titleindex_codex.json"
        idx = cache_mod.read_cache(name)
        if isinstance(idx, dict):
            stale = [p for p, h in idx.items()
                     if not isinstance(h, dict) or h.get("_v") != 3
                     or h.get("sid") != _sid_from_path(p)]
            if stale:
                for p in stale:
                    idx.pop(p, None)
                cache_mod.write_cache(name, idx)
        return cache_mod.title_index("codex", files, self._read_header)

    def list_sessions(self, q="", project="", limit=100, offset=0):
        files = self._files()
        headers = self._headers_cached(files)
        dbrows = _thread_rows_cached()
        sessions = []
        projects = set()
        for p in files:
            h = headers.get(p) or {}
            sid = h.get("sid") or _sid_from_path(p)
            dbrow = dbrows.get(_norm_db_path(p), {})
            cwd = dbrow.get("cwd", "") or h.get("cwd", "") or ""
            # \\?\D:\code\... -> D:\code\...
            if cwd.startswith("\\\\?\\"):
                cwd = cwd[4:]
            model = dbrow.get("model", "") or h.get("model", "")
            title = h.get("title") or dbrow.get("first_user_message", "")[:80] \
                or "Codex " + os.path.basename(p)[:24]
            projects.add(cwd)
            created = dbrow.get("created_at_ms") or 0
            updated = dbrow.get("updated_at_ms") or 0
            if not updated:
                try:
                    updated = int(os.path.getmtime(p) * 1000)
                except OSError:
                    updated = 0
            if not created:
                created = updated
            sessions.append(Session(id=sid, source=self.source,
                                    title=title, project=cwd, model=model,
                                    time_created=created, time_updated=updated).to_dict())
            sessions[-1]["filePath"] = p
        if project:
            sessions = [s for s in sessions if s["project"] == project]
        if q:
            q2 = q.lower()
            sessions = [s for s in sessions if q2 in s["title"].lower()
                        or q2 in s["id"].lower() or q2 in s["project"].lower()]
        sessions.sort(key=lambda s: s["time_updated"], reverse=True)
        total = len(sessions)
        sessions = sessions[offset:offset + limit]
        return {"sessions": sessions, "projects": sorted(p for p in projects if p),
                "total": total}

    # ---------- 时间线解析 ----------

    @staticmethod
    def _item_to_message(item: dict, ts_ms: int):
        """event_msg item_completed item -> Message(新格式主体)。非None类型返回 Message 或 None。"""
        it = item.get("type")
        if it == "UserMessage":
            tx = _text_from_content(item.get("content"))
            if not tx:
                return None
            return Message(role="user", time=ts_ms,
                           parts=[Part(type="text", text=tx).__dict__]).__dict__
        if it == "AgentMessage":
            tx = _text_from_content(item.get("content"))
            if not tx.strip():
                return None
            return Message(role="assistant", time=ts_ms,
                           parts=[Part(type="text", text=tx).__dict__]).__dict__
        if it == "Reasoning":
            texts = item.get("summary_text") or []
            if isinstance(texts, str):
                texts = [texts]
            tx = "\n".join(t for t in texts if t)
            if not tx and item.get("raw_content"):
                tx = _text_from_content(item.get("raw_content"))
            if not tx:
                return None
            return Message(role="assistant", time=ts_ms,
                           parts=[Part(type="reasoning", text=tx).__dict__]).__dict__
        if it == "CommandExecution":
            cmd = item.get("command") or item.get("parsed_cmd") or ""
            if isinstance(cmd, list):
                cmd = " ".join(str(x) for x in cmd)
            out = item.get("aggregated_output", "") or ""
            status = "completed" if item.get("status") in ("success", "completed", None) else "failed"
            state = {"status": status, "input": str(cmd)[:4000],
                     "output": _trunc(out), "meta": {}}
            ec = item.get("exit_code")
            if ec is not None:
                state["meta"]["exit_code"] = ec
            return Message(role="tool", time=ts_ms,
                           parts=[Part(type="tool", tool="shell", state=state).__dict__]).__dict__
        if it == "McpToolCall":
            state = {"status": "completed",
                     "input": _safe_json(item.get("arguments")),
                     "output": _trunc(item.get("output", ""))}
            return Message(role="tool", time=ts_ms,
                           parts=[Part(type="tool",
                                       tool=f"{item.get('server','')}:{item.get('tool','')}",
                                       state=state).__dict__]).__dict__
        if it == "FileChange":
            changes = item.get("changes") or {}
            brief = []
            for fp, ch in list(changes.items())[:20]:
                if isinstance(ch, dict):
                    brief.append({"file": fp, "type": ch.get("type", ""),
                                  "diff": (ch.get("unified_diff") or "")[:1500]})
            return Message(role="assistant", time=ts_ms,
                           parts=[Part(type="tool", tool="file_change",
                                       state={"status": "completed",
                                              "input": brief}).__dict__]).__dict__
        if it == "ContextCompaction":
            return Message(role="assistant", time=ts_ms,
                           parts=[Part(type="text",
                                       text=">[会话上下文已压缩 ContextCompaction]").__dict__]).__dict__
        return None

    def get_session(self, session_id: str):
        path = self.find_session_path(session_id)
        if not path:
            raise KeyError(session_id)
        dbrow = _thread_rows_cached().get(_norm_db_path(path), {})
        created = dbrow.get("created_at_ms") or int(os.path.getmtime(path) * 1000)
        updated = dbrow.get("updated_at_ms") or created
        cwd = dbrow.get("cwd", "") or ""
        if cwd.startswith("\\\\?\\"):
            cwd = cwd[4:]
        sess = Session(id=session_id, source=self.source,
                       title=dbrow.get("name") or dbrow.get("title") or "",
                       project=cwd,
                       model=dbrow.get("model", ""),
                       time_created=created, time_updated=updated).to_dict()
        fp = path
        if fp:
            sess["filePath"] = fp

        # 单遍同时收 event_msg/item_completed(新格式主体)与 response_item(旧格式主体)。
        # 两种流对同一内容各有副本:
        #   - assistant/reasoning:同 id(item.id == payload.id),id 去重即可;
        #   - user:id 不同(item.id 是独立 UUID),但同一 turn——UserMessage item 是
        #     编辑后的权威版(实测 6/76 turn 文本有差异,response_item 是发送时的原始
        #     输入),按 turn_id 去重,response_item 只渲染 UserMessage 未覆盖的 turn。
        messages = []
        seen_item_ids = set()
        um_turns = set()
        pending_ri = []  # response_item 消息暂存,二次过滤 user 重复

        def _flush_ri():
            for m, turn in pending_ri:
                if m["role"] == "user" and turn and turn in um_turns:
                    continue
                messages.append(m)

        f = _open_text(path)
        if f is None:
            return {"session": sess, "messages": []}
        with f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                except Exception:
                    continue
                t = ev.get("type")
                p = ev.get("payload", {})
                if t == "session_meta":
                    continue  # cwd/model/title 已从 DB 读
                if t == "event_msg":
                    pt = p.get("type")
                    if pt == "item_completed":
                        it = p.get("item", {})
                        iid = it.get("id")
                        if iid and iid in seen_item_ids:
                            continue
                        if iid:
                            seen_item_ids.add(iid)
                        ts = int(p.get("completed_at_ms") or p.get("started_at_ms") or 0)
                        if it.get("type") == "UserMessage" and p.get("turn_id"):
                            um_turns.add(p["turn_id"])
                        msg = self._item_to_message(it, ts)
                        if msg:
                            messages.append(msg)
                    # 其余 event_msg(token_count/task_*/thread_settings/turn_aborted)不进时间线
                    continue
                if t == "response_item":
                    pt = p.get("type")
                    ts = _ts_ms(ev.get("timestamp", "") or "")
                    turn = ""
                    if pt == "message":
                        role = p.get("role", "assistant")
                        if role == "developer":
                            continue  # 全局提示词/<turn_aborted>/环境上下文等内部噪声
                        parts = []
                        for c in p.get("content", []):
                            ct = c.get("type", "")
                            tx = c.get("text", "")
                            if ct in ("input_text", "output_text", "text"):
                                if role == "user" and tx.startswith("<"):
                                    # <environment_context>/<send_user_message...> 等包装噪声
                                    continue
                                if role == "assistant" and tx.lstrip().startswith(
                                        ("**当前任务**", "## Current Progress", "## 当前进展",
                                         "**当前进展**", "## Active task")):
                                    # 上下文压缩交接摘要(compaction handoff),折叠展示
                                    parts.append(Part(type="summary", text=tx).__dict__)
                                    continue
                                parts.append(Part(type="text", text=tx).__dict__)
                        if parts:
                            mid = p.get("id")
                            if mid and mid in seen_item_ids:
                                continue
                            if mid:
                                seen_item_ids.add(mid)
                            turn = (p.get("internal_chat_message_metadata_passthrough")
                                    or {}).get("turn_id", "")
                            m = Message(role=role, parts=parts, time=ts).__dict__
                            if turn:
                                pending_ri.append((m, turn))
                            else:
                                messages.append(m)
                    elif pt == "reasoning":
                        texts = [s.get("text", "") for s in (p.get("summary") or [])
                                 if isinstance(s, dict)]
                        txt = "\n".join(x for x in texts if x) or p.get("text") or ""
                        if txt and p.get("id") not in seen_item_ids:
                            seen_item_ids.add(p.get("id"))
                            messages.append(Message(role="assistant", time=ts,
                                parts=[Part(type="reasoning", text=txt).__dict__]).__dict__)
                    elif pt == "function_call":
                        messages.append(Message(role="assistant", time=ts,
                            parts=[Part(type="tool", tool=p.get("name", "shell"),
                                state={"status": "completed",
                                       "input": _safe_json(p.get("arguments", ""))}).__dict__]).__dict__)
                    elif pt == "function_call_output":
                        messages.append(Message(role="tool", time=ts,
                            parts=[Part(type="tool", tool="result",
                                state={"status": "completed",
                                       "output": _trunc(p.get("output", ""))}).__dict__]).__dict__)
                    elif pt in ("custom_tool_call", "web_search_call"):
                        messages.append(Message(role="assistant", time=ts,
                            parts=[Part(type="tool", tool=pt,
                                state={"status": "completed",
                                       "input": _safe_json(p.get("input", p.get("arguments", "")))}).__dict__]).__dict__)
                    elif pt in ("custom_tool_call_output",):
                        messages.append(Message(role="tool", time=ts,
                            parts=[Part(type="tool", tool="result",
                                state={"status": "completed",
                                       "output": _trunc(p.get("output", ""))}).__dict__]).__dict__)
        _flush_ri()
        return {"session": sess, "messages": messages}

    def get_raw(self, session_id: str) -> bytes:
        path = self.find_session_path(session_id)
        if path:
            with open(path, "rb") as f:
                return f.read()
        raise KeyError(session_id)

    def find_session_path(self, session_id: str):
        # 优先:文件名 UUID 精确匹配(唯一 key)
        for p in self._files():
            if _sid_from_path(p) == session_id:
                return p
        # 兼容旧链接(父线程 id/meta.id,可能对应多个 fork 文件):取 mtime 最新
        best, best_mt = None, -1
        for p in self._files():
            try:
                mt = os.path.getmtime(p)
            except OSError:
                continue
            if mt <= best_mt:
                continue
            if _read_meta_id_fast(p, session_id):
                best, best_mt = p, mt
        return best


def _read_meta_id_fast(path: str, want: str) -> bool:
    try:
        with _open_text(path) as f:
            for _ in range(5):
                line = f.readline()
                if not line:
                    break
                if '"session_meta"' in line and want in line:
                    return True
    except Exception:
        pass
    return False
