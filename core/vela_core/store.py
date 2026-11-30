"""本机 SQLite：对话、每轮的展示记录与改动记录。

两份历史分开存：`history` 是发给模型的消息（OpenAI 形状，图片已换成文字占位）；`turns` 是给人看的，
每轮一行（用户原话、步骤、回复、产出文件、撤销状态）。重载对话只读 turns，不从模型消息里倒推界面。

另有两样给模型查的：`knowledge` 是它记下的事（单位、格式、常用文件在哪…），`*_fts` 是全文索引
（切词见 search.py，按 BM25 排）。
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
import uuid
from pathlib import Path

from .search import cjk_prefilter_query, index_text, match_query

_SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
  id TEXT PRIMARY KEY,
  title TEXT NOT NULL DEFAULT '',
  mode TEXT NOT NULL DEFAULT 'chat',
  scope TEXT NOT NULL DEFAULT '{}',
  history TEXT NOT NULL DEFAULT '[]',
  auto_allow INTEGER NOT NULL DEFAULT 0,  -- 确认方式：0 手动 / 1 自动 / 2 跳过权限确认（见 PERMS）
  meta TEXT NOT NULL DEFAULT '{}',
  pinned_at REAL NOT NULL DEFAULT 0,      -- >0 表示置顶（时间戳越大越靠前）
  archived_at REAL NOT NULL DEFAULT 0,    -- >0 表示已归档
  group_id TEXT NOT NULL DEFAULT '',      -- 通用模式的自定义分组（session_groups.id）
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS session_groups (  -- 通用模式的单层会话分组（可选，不绑定磁盘目录）
  id TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS talk_personas (  -- 对话模式的自定义角色预设
  id TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  prompt TEXT NOT NULL,
  share_profile INTEGER NOT NULL DEFAULT 1,  -- 1 = 了解用户的基础背景（profile）；0 = 完全白纸
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS turns (
  id TEXT PRIMARY KEY,
  session_id TEXT NOT NULL,
  seq INTEGER NOT NULL,
  user_text TEXT NOT NULL,
  attach_label TEXT NOT NULL DEFAULT '',
  display TEXT NOT NULL DEFAULT '{}',
  changes TEXT NOT NULL DEFAULT '{}',
  status TEXT NOT NULL DEFAULT 'running',
  started_at REAL NOT NULL,
  ended_at REAL,
  undone INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS turns_by_session ON turns(session_id, seq);
CREATE TABLE IF NOT EXISTS folders (  -- 代码模式打开过的文件夹：自己存一份，不随对话删光而消失
  path TEXT PRIMARY KEY,
  writable TEXT,              -- 仓库勾选（JSON 名字清单）；NULL = 还没勾过，新对话要问
  added_at REAL NOT NULL,
  used_at REAL NOT NULL,
  hidden INTEGER NOT NULL DEFAULT 0  -- 「从列表移除」只是藏起来：再打开时仓库勾选还在，不用重选
);
CREATE TABLE IF NOT EXISTS knowledge (
  id TEXT PRIMARY KEY,
  title TEXT NOT NULL,
  content TEXT NOT NULL,
  keywords TEXT NOT NULL DEFAULT '',
  scope TEXT NOT NULL DEFAULT '',  -- '' = 工作通用；'talk' = 对话默认角色；'talk:<pid>' = 自定义角色专属；其余 = 代码项目文件夹
  kind TEXT NOT NULL DEFAULT 'fact',  -- fact | profile | milestone | preference | recent
  importance INTEGER NOT NULL DEFAULT 3,  -- 1~5：5 核心永不忘，3~4 重要按月衰减，1~2 细节按天自然淡忘
  last_used_at REAL NOT NULL DEFAULT 0,  -- 最近一次被提及/唤起的时间（0 回退 updated_at）
  uses INTEGER NOT NULL DEFAULT 0,  -- 被回想/强化的次数
  source TEXT NOT NULL DEFAULT 'ai',  -- ai | user（在设置页里手写 / 改过）
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL
);
CREATE VIRTUAL TABLE IF NOT EXISTS knowledge_fts USING fts5(head, body, kid UNINDEXED);
CREATE TABLE IF NOT EXISTS procedures (  -- 学会的做法（procedures.py）
  id TEXT PRIMARY KEY,
  title TEXT NOT NULL,
  when_text TEXT NOT NULL,
  steps TEXT NOT NULL,
  script TEXT NOT NULL DEFAULT '',
  uses INTEGER NOT NULL DEFAULT 0,
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS routines (  -- 例行任务：学会的做法 + 时间（routines.py）
  id TEXT PRIMARY KEY,
  title TEXT NOT NULL,
  instruction TEXT NOT NULL,       -- 每次到点当成用户的话发出去
  proc_id TEXT NOT NULL DEFAULT '',  -- 照哪条学会的做法做
  schedule TEXT NOT NULL,          -- {"repeat": workdays|daily|weekly|monthly, "time": "09:00", "weekday"?, "day"?}
  scope TEXT NOT NULL DEFAULT '{}',  -- 设的时候那个对话的文件范围，每次运行原样带上
  enabled INTEGER NOT NULL DEFAULT 1,
  runs INTEGER NOT NULL DEFAULT 0,   -- 做完了几次（前几次做完都提醒用户看一眼）
  next_at REAL,
  last_at REAL,
  last_status TEXT NOT NULL DEFAULT '',  -- running | done | ask | denied | error | missed …（同 turns.status）
  last_session TEXT NOT NULL DEFAULT '',
  last_error TEXT NOT NULL DEFAULT '',
  missed_at REAL NOT NULL DEFAULT 0,  -- 错过了、正在问用户要不要补做的那一次（0 = 没在问）
  watch TEXT NOT NULL DEFAULT '{}',  -- 新文件触发：{"seen": {文件名: [修改时间, 大小]}, "pending": {...}, "error": ""}
  source_session TEXT NOT NULL DEFAULT '',
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL
);
CREATE VIRTUAL TABLE IF NOT EXISTS turns_fts USING fts5(body, turn_id UNINDEXED, session_id UNINDEXED);
"""


# 确认方式，下标就是 sessions.auto_allow 存的数
#   ask    手动：改文件、运行命令之前都问
#   auto   自动：撤得回的直接做，撤不回的（卡片带 always）才问
#   bypass 跳过权限确认：都不问，撤不回的也直接做
PERMS = ("ask", "auto", "bypass")


def new_id() -> str:
    return uuid.uuid4().hex[:12]


class Store:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        with self._lock:
            self._db.execute("PRAGMA journal_mode=WAL")
            self._db.executescript(_SCHEMA)
            cols = {r[1] for r in self._db.execute("PRAGMA table_info(sessions)")}
            if "meta" not in cols:  # 早于代码模式的库
                self._db.execute("ALTER TABLE sessions ADD COLUMN meta TEXT NOT NULL DEFAULT '{}'")
            if "pinned_at" not in cols:
                self._db.execute("ALTER TABLE sessions ADD COLUMN pinned_at REAL NOT NULL DEFAULT 0")
            if "archived_at" not in cols:
                self._db.execute("ALTER TABLE sessions ADD COLUMN archived_at REAL NOT NULL DEFAULT 0")
            if "group_id" not in cols:
                self._db.execute("ALTER TABLE sessions ADD COLUMN group_id TEXT NOT NULL DEFAULT ''")
            self._db.execute(
                "CREATE INDEX IF NOT EXISTS sessions_list_idx ON sessions(mode, archived_at, pinned_at DESC, updated_at DESC)"
            )
            rcols = {r[1] for r in self._db.execute("PRAGMA table_info(routines)")}
            if "missed_at" not in rcols:  # 第 1 期的库
                self._db.execute("ALTER TABLE routines ADD COLUMN missed_at REAL NOT NULL DEFAULT 0")
            if "watch" not in rcols:  # 第 1、2 期的库
                self._db.execute("ALTER TABLE routines ADD COLUMN watch TEXT NOT NULL DEFAULT '{}'")
            fcols = {r[1] for r in self._db.execute("PRAGMA table_info(folders)")}
            if "hidden" not in fcols:
                self._db.execute("ALTER TABLE folders ADD COLUMN hidden INTEGER NOT NULL DEFAULT 0")
            pcols = {r[1] for r in self._db.execute("PRAGMA table_info(talk_personas)")}
            if "share_profile" not in pcols:
                self._db.execute("ALTER TABLE talk_personas ADD COLUMN share_profile INTEGER NOT NULL DEFAULT 1")
            kcols = {r[1] for r in self._db.execute("PRAGMA table_info(knowledge)")}
            if "kind" not in kcols:
                self._db.execute("ALTER TABLE knowledge ADD COLUMN kind TEXT NOT NULL DEFAULT 'fact'")
            if "importance" not in kcols:
                self._db.execute("ALTER TABLE knowledge ADD COLUMN importance INTEGER NOT NULL DEFAULT 3")
            if "last_used_at" not in kcols:
                self._db.execute("ALTER TABLE knowledge ADD COLUMN last_used_at REAL NOT NULL DEFAULT 0")
            if "uses" not in kcols:
                self._db.execute("ALTER TABLE knowledge ADD COLUMN uses INTEGER NOT NULL DEFAULT 0")
        self._backfill_turn_index()

    def _q(self, sql: str, args: tuple = ()) -> list[sqlite3.Row]:
        with self._lock:
            return self._db.execute(sql, args).fetchall()

    # ---- sessions ----
    def create_session(self, mode: str = "chat") -> dict:
        sid, now = new_id(), time.time()
        self._q("INSERT INTO sessions(id, mode, created_at, updated_at) VALUES (?,?,?,?)", (sid, mode, now, now))
        return self.get_session(sid)

    def get_session(self, sid: str) -> dict | None:
        rows = self._q("SELECT * FROM sessions WHERE id=?", (sid,))
        if not rows:
            return None
        r = dict(rows[0])
        r["scope"] = json.loads(r["scope"])
        r["history"] = json.loads(r["history"])
        r["meta"] = json.loads(r.get("meta") or "{}")
        r["auto_allow"] = int(r["auto_allow"] or 0)
        r["perm"] = PERMS[min(r["auto_allow"], len(PERMS) - 1)]
        r["pinned_at"] = float(r.get("pinned_at") or 0)
        r["archived_at"] = float(r.get("archived_at") or 0)
        r["group_id"] = str(r.get("group_id") or "")
        return r

    def list_sessions(
        self, mode: str | None = None, *, archived: str = "all",
        limit: int = 500, offset: int = 0,
    ) -> list[dict]:
        """archived: 'active' 只看未归档 | 'only' 只看已归档 | 'all' 全部。"""
        sql = "SELECT id, title, mode, scope, meta, pinned_at, archived_at, group_id, updated_at, created_at FROM sessions"
        where: list[str] = []
        args: list = []
        if mode:
            where.append("mode=?")
            args.append(mode)
        if archived == "active":
            where.append("archived_at = 0")
        elif archived == "only":
            where.append("archived_at > 0")
        if where:
            sql += " WHERE " + " AND ".join(where)
        order = "archived_at DESC, updated_at DESC" if archived == "only" else "(pinned_at > 0) DESC, pinned_at DESC, updated_at DESC"
        lim = max(1, min(int(limit), 2000))
        off = max(0, int(offset))
        args.extend([lim, off])
        return [self._row(r) for r in self._q(f"{sql} ORDER BY {order} LIMIT ? OFFSET ?", tuple(args))]

    def session_counts(self, mode: str | None = None) -> dict[str, int]:
        sql = ("SELECT "
               "COALESCE(SUM(CASE WHEN archived_at = 0 THEN 1 ELSE 0 END), 0) AS active, "
               "COALESCE(SUM(CASE WHEN archived_at = 0 AND pinned_at > 0 THEN 1 ELSE 0 END), 0) AS pinned, "
               "COALESCE(SUM(CASE WHEN archived_at > 0 THEN 1 ELSE 0 END), 0) AS archived "
               "FROM sessions")
        args: tuple = ()
        if mode:
            sql += " WHERE mode=?"
            args = (mode,)
        r = self._q(sql, args)[0]
        return {"active": int(r["active"]), "pinned": int(r["pinned"]), "archived": int(r["archived"])}

    # ---- 通用模式的会话分组 ----
    def group_list(self) -> list[dict]:
        rows = self._q(
            "SELECT g.id, g.name, g.created_at, g.updated_at, "
            "COALESCE(SUM(CASE WHEN s.mode='chat' AND s.archived_at=0 THEN 1 ELSE 0 END), 0) AS count "
            "FROM session_groups g LEFT JOIN sessions s ON s.group_id=g.id "
            "GROUP BY g.id ORDER BY g.created_at ASC"
        )
        return [{**dict(r), "count": int(r["count"])} for r in rows]

    def group_get(self, gid: str) -> dict | None:
        rows = self._q("SELECT id, name, created_at, updated_at FROM session_groups WHERE id=?", (gid,))
        return dict(rows[0]) if rows else None

    def group_find_by_name(self, name: str) -> dict | None:
        rows = self._q("SELECT id, name, created_at, updated_at FROM session_groups WHERE name=?", (name.strip(),))
        return dict(rows[0]) if rows else None

    def group_create(self, name: str) -> dict:
        gid, now = new_id(), time.time()
        self._q("INSERT INTO session_groups(id, name, created_at, updated_at) VALUES (?,?,?,?)", (gid, name.strip(), now, now))
        return {**self.group_get(gid), "count": 0}

    def group_rename(self, gid: str, name: str) -> dict | None:
        if not self.group_get(gid):
            return None
        self._q("UPDATE session_groups SET name=?, updated_at=? WHERE id=?", (name.strip(), time.time(), gid))
        return self.group_get(gid)

    def group_delete(self, gid: str) -> bool:
        if not self.group_get(gid):
            return False
        self._q("UPDATE sessions SET group_id='' WHERE group_id=?", (gid,))
        self._q("DELETE FROM session_groups WHERE id=?", (gid,))
        return True

    # ---- 对话模式的自定义角色预设 ----
    @staticmethod
    def _persona(r: sqlite3.Row) -> dict:
        d = dict(r)
        d["share_profile"] = bool(d.get("share_profile", 1))
        return d

    def persona_list(self) -> list[dict]:
        rows = self._q("SELECT id, name, prompt, share_profile, created_at, updated_at FROM talk_personas ORDER BY updated_at DESC")
        return [self._persona(r) for r in rows]

    def persona_get(self, pid: str) -> dict | None:
        rows = self._q("SELECT id, name, prompt, share_profile, created_at, updated_at FROM talk_personas WHERE id=?", (pid,))
        return self._persona(rows[0]) if rows else None

    def persona_create(self, name: str, prompt: str, *, share_profile: bool = True) -> dict:
        pid, now = new_id(), time.time()
        self._q("INSERT INTO talk_personas(id, name, prompt, share_profile, created_at, updated_at) VALUES (?,?,?,?,?,?)",
                (pid, name.strip(), prompt.strip(), 1 if share_profile else 0, now, now))
        return self.persona_get(pid)

    def persona_update(self, pid: str, name: str, prompt: str, *, share_profile: bool | None = None) -> dict | None:
        cur = self.persona_get(pid)
        if not cur:
            return None
        sp = cur["share_profile"] if share_profile is None else bool(share_profile)
        self._q("UPDATE talk_personas SET name=?, prompt=?, share_profile=?, updated_at=? WHERE id=?",
                (name.strip(), prompt.strip(), 1 if sp else 0, time.time(), pid))
        return self.persona_get(pid)

    def persona_delete(self, pid: str) -> bool:
        if not self.persona_get(pid):
            return False
        self.kb_delete_scope(f"talk:{pid}")
        self._q("DELETE FROM talk_personas WHERE id=?", (pid,))
        return True

    @staticmethod
    def _row(r: sqlite3.Row) -> dict:
        d = dict(r)
        if "scope" in d:
            d["scope"] = json.loads(d["scope"] or "{}")
        if "meta" in d:
            d["meta"] = json.loads(d["meta"] or "{}")
        if "pinned_at" in d:
            d["pinned_at"] = float(d["pinned_at"] or 0)
        if "archived_at" in d:
            d["archived_at"] = float(d["archived_at"] or 0)
        if "group_id" in d:
            d["group_id"] = str(d["group_id"] or "")
        return d

    def update_session(self, sid: str, *, touch: bool = True, **fields) -> None:
        if not fields:
            return
        sets, args = [], []
        for k, v in fields.items():
            if k in ("scope", "history", "meta"):
                v = json.dumps(v, ensure_ascii=False)
            elif k == "auto_allow":
                v = int(v)  # True/False 也认：老调用方按开关传
            elif k in ("pinned_at", "archived_at"):
                v = float(v or 0)
            elif k == "group_id":
                v = str(v or "")
            sets.append(f"{k}=?")
            args.append(v)
        if touch:
            sets.append("updated_at=?")
            args.append(time.time())
        self._q(f"UPDATE sessions SET {', '.join(sets)} WHERE id=?", (*args, sid))

    def delete_session(self, sid: str) -> None:
        self._q("DELETE FROM turns_fts WHERE session_id=?", (sid,))
        self._q("DELETE FROM turns WHERE session_id=?", (sid,))
        self._q("DELETE FROM sessions WHERE id=?", (sid,))

    def search(self, text: str, mode: str | None = None, limit: int = 50, *, archived: str = "all") -> list[dict]:
        # 只搜人看得见的：标题、用户的话、回复正文。display 里还有用量、步骤这些，整段 LIKE 会让「105」命中 token 数
        like = f"%{text}%"
        arch_sql = ""
        if archived == "active":
            arch_sql = " AND s.archived_at = 0"
        elif archived == "only":
            arch_sql = " AND s.archived_at > 0"
        # 有 ≥2 字连续中文时，先用 turns_fts 倒排索引缩小候选轮次再做精确 LIKE，千级会话下可从百毫秒降至几毫秒
        fts_q = cjk_prefilter_query(text)
        if fts_q:
            rows = self._q(
                "WITH cand_turns AS ("
                "  SELECT t.session_id FROM turns_fts f JOIN turns t ON t.id = f.turn_id "
                "  WHERE turns_fts MATCH ? AND (t.user_text LIKE ? OR json_extract(t.display, '$.text') LIKE ?)"
                "), incog_hits AS ("
                "  SELECT DISTINCT s2.id AS session_id FROM sessions s2 JOIN turns t2 ON t2.session_id = s2.id "
                "  WHERE json_extract(s2.meta, '$.incognito') = 1 "
                "    AND (t2.user_text LIKE ? OR json_extract(t2.display, '$.text') LIKE ?)"
                ") "
                "SELECT s.id, s.title, s.mode, s.scope, s.meta, s.pinned_at, s.archived_at, s.group_id, s.updated_at "
                "FROM sessions s "
                f"WHERE (? IS NULL OR s.mode=?){arch_sql} "
                "  AND (s.title LIKE ? OR s.id IN (SELECT session_id FROM cand_turns) OR s.id IN (SELECT session_id FROM incog_hits)) "
                "ORDER BY (s.archived_at > 0) ASC, (s.pinned_at > 0) DESC, s.pinned_at DESC, s.updated_at DESC LIMIT ?",
                (fts_q, like, like, like, like, mode, mode, like, limit))
            return [self._row(r) for r in rows]
        rows = self._q(
            "SELECT DISTINCT s.id, s.title, s.mode, s.scope, s.meta, s.pinned_at, s.archived_at, s.group_id, s.updated_at "
            "FROM sessions s LEFT JOIN turns t ON t.session_id=s.id "
            f"WHERE (s.title LIKE ? OR t.user_text LIKE ? OR json_extract(t.display, '$.text') LIKE ?) AND (? IS NULL OR s.mode=?){arch_sql} "
            "ORDER BY (s.archived_at > 0) ASC, (s.pinned_at > 0) DESC, s.pinned_at DESC, s.updated_at DESC LIMIT ?",
            (like, like, like, mode, mode, limit))
        return [self._row(r) for r in rows]

    # ---- 批量导入（外部聊天记录迁移） ----
    def find_imported_sessions(self, source: str) -> dict[str, dict]:
        """返回 {import_id: {id, mode, updated_at, import_updated_at, turn_ids}} 供去重和增量更新。"""
        rows = self._q(
            "SELECT id, mode, updated_at, archived_at, meta FROM sessions "
            "WHERE json_extract(meta, '$.import_source') = ?",
            (source,),
        )
        out: dict[str, dict] = {}
        for r in rows:
            meta = json.loads(r["meta"] or "{}")
            iid = str(meta.get("import_id") or "")
            if not iid:
                continue
            out[iid] = {
                "id": r["id"],
                "mode": r["mode"],
                "updated_at": float(r["updated_at"] or 0),
                "archived_at": float(r["archived_at"] or 0),
                "import_updated_at": float(meta.get("import_updated_at") or 0),
            }
        return out

    def list_turn_ids_for_sessions(self, sids: list[str]) -> list[str]:
        if not sids:
            return []
        out: list[str] = []
        # SQLite 参数上限 999，分批查
        for i in range(0, len(sids), 400):
            chunk = sids[i:i + 400]
            ph = ",".join("?" for _ in chunk)
            out.extend(r["id"] for r in self._q(f"SELECT id FROM turns WHERE session_id IN ({ph})", tuple(chunk)))
        return out

    def import_sessions_batch(self, items: list[dict], *, replace_ids: list[str] | None = None) -> None:
        """在单个事务里批量写入会话、轮次与 FTS 索引。调用方须已在锁外算好 fts_body 与 JSON 字符串。"""
        if not items and not replace_ids:
            return
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                if replace_ids:
                    for i in range(0, len(replace_ids), 400):
                        chunk = replace_ids[i:i + 400]
                        ph = ",".join("?" for _ in chunk)
                        self._db.execute(f"DELETE FROM turns_fts WHERE session_id IN ({ph})", tuple(chunk))
                        self._db.execute(f"DELETE FROM turns WHERE session_id IN ({ph})", tuple(chunk))
                        self._db.execute(f"DELETE FROM sessions WHERE id IN ({ph})", tuple(chunk))
                if items:
                    sess_rows = []
                    turn_rows = []
                    fts_rows = []
                    for it in items:
                        sess_rows.append((
                            it["id"], it["title"], it["mode"], it["scope_json"], it["history_json"],
                            int(it.get("auto_allow", 0)), it["meta_json"],
                            float(it.get("pinned_at", 0.0)), float(it.get("archived_at", 0.0)),
                            str(it.get("group_id", "")),
                            float(it["created_at"]), float(it["updated_at"]),
                        ))
                        for t in it["turns"]:
                            turn_rows.append((
                                t["id"], it["id"], int(t["seq"]), t["user_text"], t["attach_label"],
                                t["display_json"], t["changes_json"], t["status"],
                                float(t["started_at"]), t["ended_at"], 0,
                            ))
                            if t.get("fts_body"):
                                fts_rows.append((t["fts_body"], t["id"], it["id"]))
                    self._db.executemany(
                        "INSERT INTO sessions(id, title, mode, scope, history, auto_allow, meta, pinned_at, "
                        "archived_at, group_id, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                        sess_rows,
                    )
                    if turn_rows:
                        self._db.executemany(
                            "INSERT INTO turns(id, session_id, seq, user_text, attach_label, display, changes, "
                            "status, started_at, ended_at, undone) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                            turn_rows,
                        )
                    if fts_rows:
                        self._db.executemany(
                            "INSERT INTO turns_fts(body, turn_id, session_id) VALUES (?,?,?)",
                            fts_rows,
                        )
                self._db.execute("COMMIT")
            except Exception:
                self._db.execute("ROLLBACK")
                raise

    # ---- turns ----
    def create_turn(self, sid: str, user_text: str, attach_label: str) -> dict:
        tid, now = new_id(), time.time()
        seq = self._q("SELECT COALESCE(MAX(seq), -1) + 1 AS n FROM turns WHERE session_id=?", (sid,))[0]["n"]
        self._q("INSERT INTO turns(id, session_id, seq, user_text, attach_label, started_at) VALUES (?,?,?,?,?,?)",
                (tid, sid, seq, user_text, attach_label, now))
        return {"id": tid, "seq": seq}

    def _is_incognito(self, sid: str) -> bool:
        rows = self._q("SELECT meta FROM sessions WHERE id=?", (sid,))
        if not rows:
            return False
        try:
            return bool(json.loads(rows[0]["meta"] or "{}").get("incognito"))
        except (TypeError, ValueError):
            return False

    def finish_turn(self, tid: str, *, display: dict, changes: dict, status: str) -> None:
        self._q("UPDATE turns SET display=?, changes=?, status=?, ended_at=? WHERE id=?",
                (json.dumps(display, ensure_ascii=False), json.dumps(changes, ensure_ascii=False), status, time.time(), tid))
        t = self.get_turn(tid)
        if t and not self._is_incognito(t["session_id"]):
            self._index_turn(t)

    # ---- 以前的对话：全文检索 ----
    def _index_turn(self, t: dict) -> None:
        body = index_text(t["user_text"], (t.get("display") or {}).get("text") or "")
        self._q("DELETE FROM turns_fts WHERE turn_id=?", (t["id"],))
        self._q("INSERT INTO turns_fts(body, turn_id, session_id) VALUES (?,?,?)", (body, t["id"], t["session_id"]))

    def _backfill_turn_index(self) -> None:
        """早于检索功能的库：一次性把已有的轮次补进索引（跳过无痕对话）。"""
        if self._q("SELECT 1 FROM turns_fts LIMIT 1") or not self._q("SELECT 1 FROM turns LIMIT 1"):
            return
        for r in self._q("SELECT * FROM turns WHERE status != 'running'"):
            t = self._turn(r)
            if not self._is_incognito(t["session_id"]):
                self._index_turn(t)

    def search_turns(self, text: str, limit: int = 8, exclude_session: str = "",
                     *, mode: str | None = None, persona_id: str | None = None) -> list[dict]:
        q = match_query(text)
        if not q:
            return []
        where = ["turns_fts MATCH ?", "t.session_id != ?"]
        args: list = [q, exclude_session]
        if mode:
            where.append("s.mode = ?")
            args.append(mode)
        fetch_lim = limit * 4 if persona_id is not None else limit + 4
        rows = self._q(
            "SELECT t.*, s.title AS session_title, s.mode AS session_mode, s.meta AS session_meta FROM turns_fts f "
            "JOIN turns t ON t.id = f.turn_id JOIN sessions s ON s.id = t.session_id "
            f"WHERE {' AND '.join(where)} ORDER BY bm25(turns_fts) LIMIT ?",
            (*args, fetch_lim))
        out = []
        for r in rows:
            meta = json.loads(r["session_meta"] or "{}")
            if meta.get("incognito"):
                continue
            if persona_id is not None and str(meta.get("persona_id") or "") != persona_id:
                continue
            d = self._turn(r)
            d["session_title"], d["session_mode"] = r["session_title"], r["session_mode"]
            out.append(d)
            if len(out) >= limit:
                break
        return out

    def recent_talk_sessions(self, *, exclude_session: str = "", persona_id: str = "", limit: int = 4) -> list[dict]:
        """同一角色视角下最近的非无痕对话，用于跨会话连续感（「上次聊过什么」）。"""
        rows = self._q(
            "SELECT id, title, meta, updated_at FROM sessions "
            "WHERE mode='talk' AND archived_at=0 AND id != ? ORDER BY updated_at DESC LIMIT 40",
            (exclude_session,))
        out = []
        for r in rows:
            meta = json.loads(r["meta"] or "{}")
            if meta.get("incognito"):
                continue
            if str(meta.get("persona_id") or "") != persona_id:
                continue
            brief = str(meta.get("talk_brief") or "").strip()
            title = str(r["title"] or "").strip()
            if not brief and not title:
                continue
            out.append({"id": r["id"], "title": title, "brief": brief, "updated_at": float(r["updated_at"] or 0)})
            if len(out) >= limit:
                break
        return out

    # ---- 学会的做法 ----
    def proc_list(self) -> list[dict]:
        return [dict(r) for r in self._q("SELECT * FROM procedures ORDER BY updated_at DESC")]

    def proc_find(self, title: str) -> dict | None:
        rows = self._q("SELECT * FROM procedures WHERE title=?", (title.strip(),))
        return dict(rows[0]) if rows else None

    def proc_save(self, *, title: str, when_text: str, steps: str, script: str = "", pid: str | None = None) -> dict:
        now = time.time()
        if pid and self._q("SELECT 1 FROM procedures WHERE id=?", (pid,)):
            self._q("UPDATE procedures SET title=?, when_text=?, steps=?, script=?, updated_at=? WHERE id=?",
                    (title, when_text, steps, script, now, pid))
        else:
            pid = new_id()
            self._q("INSERT INTO procedures(id, title, when_text, steps, script, created_at, updated_at) VALUES (?,?,?,?,?,?,?)",
                    (pid, title, when_text, steps, script, now, now))
        return dict(self._q("SELECT * FROM procedures WHERE id=?", (pid,))[0])

    def proc_used(self, pid: str) -> None:
        self._q("UPDATE procedures SET uses = uses + 1 WHERE id=?", (pid,))

    def proc_delete(self, pid: str) -> None:
        self._q("DELETE FROM procedures WHERE id=?", (pid,))

    # ---- 例行任务 ----
    @staticmethod
    def _routine(r: sqlite3.Row) -> dict:
        d = dict(r)
        d["schedule"] = json.loads(d["schedule"])
        d["scope"] = json.loads(d["scope"] or "{}")
        d["watch"] = json.loads(d.get("watch") or "{}")
        d["enabled"] = bool(d["enabled"])
        return d

    def routine_list(self) -> list[dict]:
        return [self._routine(r) for r in self._q("SELECT * FROM routines ORDER BY created_at")]

    def routine_get(self, rid: str) -> dict | None:
        rows = self._q("SELECT * FROM routines WHERE id=?", (rid,))
        return self._routine(rows[0]) if rows else None

    def routine_find(self, title: str) -> dict | None:
        rows = self._q("SELECT * FROM routines WHERE title=?", (title.strip(),))
        return self._routine(rows[0]) if rows else None

    def routine_save(self, *, title: str, instruction: str, schedule: dict, scope: dict, proc_id: str,
                     next_at: float | None, source_session: str = "", rid: str | None = None,
                     watch: dict | None = None) -> dict:
        now = time.time()
        sched, sc = json.dumps(schedule, ensure_ascii=False), json.dumps(scope, ensure_ascii=False)
        w = json.dumps(watch or {}, ensure_ascii=False)
        if rid and self.routine_get(rid):
            self._q("UPDATE routines SET title=?, instruction=?, schedule=?, scope=?, proc_id=?, next_at=?, enabled=1, "
                    "watch=?, missed_at=0, updated_at=? WHERE id=?", (title, instruction, sched, sc, proc_id, next_at, w, now, rid))
        else:
            rid = new_id()
            self._q("INSERT INTO routines(id, title, instruction, proc_id, schedule, scope, next_at, source_session, "
                    "watch, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    (rid, title, instruction, proc_id, sched, sc, next_at, source_session, w, now, now))
        return self.routine_get(rid)

    _ROUTINE_FIELDS = {"enabled", "next_at", "last_at", "last_status", "last_session", "last_error", "runs", "missed_at",
                       "watch"}

    def routine_update(self, rid: str, **fields) -> None:
        bad = set(fields) - self._ROUTINE_FIELDS
        if bad:
            raise ValueError(f"routines 没有这些可改的列：{bad}")
        if not fields:
            return
        sets = ", ".join(f"{k}=?" for k in fields)
        self._q(f"UPDATE routines SET {sets}, updated_at=? WHERE id=?",
                (*[int(v) if isinstance(v, bool) else json.dumps(v, ensure_ascii=False) if isinstance(v, dict) else v
                   for v in fields.values()], time.time(), rid))

    def routine_finished(self, rid: str, session_id: str, status: str) -> None:
        """一次运行收尾：只在最后一次还是这个对话时才记（期间用户又点了「现在做一次」就以新的为准）。"""
        self._q("UPDATE routines SET last_status=?, runs = runs + ?, updated_at=? WHERE id=? AND last_session=?",
                (status, 1 if status == "done" else 0, time.time(), rid, session_id))

    def routine_delete(self, rid: str) -> None:
        self._q("DELETE FROM routines WHERE id=?", (rid,))

    # ---- 记住的事 ----
    def kb_list(self, folder: str | None = None) -> list[dict]:
        """folder 为 None：全部（设置页用）；否则：工作通用的 + 这个文件夹的。"""
        if folder is None:
            rows = self._q("SELECT * FROM knowledge ORDER BY updated_at DESC")
        else:
            rows = self._q("SELECT * FROM knowledge WHERE scope='' OR scope=? ORDER BY created_at", (folder,))
        return [dict(r) for r in rows]

    def kb_list_exact(self, scope: str, *, kind: str | None = None) -> list[dict]:
        if kind is None:
            rows = self._q("SELECT * FROM knowledge WHERE scope=? ORDER BY created_at", (scope,))
        else:
            rows = self._q("SELECT * FROM knowledge WHERE scope=? AND kind=? ORDER BY created_at", (scope, kind))
        return [dict(r) for r in rows]

    def kb_get(self, kid: str) -> dict | None:
        rows = self._q("SELECT * FROM knowledge WHERE id=?", (kid,))
        return dict(rows[0]) if rows else None

    def kb_find(self, title: str, scope: str) -> dict | None:
        rows = self._q("SELECT * FROM knowledge WHERE title=? AND scope=?", (title.strip(), scope))
        return dict(rows[0]) if rows else None

    def kb_save(self, *, title: str, content: str, keywords: str = "", scope: str = "", source: str = "ai",
                kid: str | None = None, kind: str | None = None, importance: int | None = None,
                touch_used: bool = True) -> dict:
        now = time.time()
        title, content, keywords = title.strip(), content.strip(), keywords.strip()
        old = self.kb_get(kid) if kid else None
        k_val = (kind.strip() if isinstance(kind, str) and kind.strip() else None) or (old["kind"] if old else "fact")
        if importance is None:
            imp_val = int(old["importance"]) if old else 3
        else:
            imp_val = max(1, min(5, int(importance)))
        if old:
            last_used = now if touch_used else float(old.get("last_used_at") or old["updated_at"])
            uses_val = int(old.get("uses") or 0) + (1 if touch_used else 0)
            self._q(
                "UPDATE knowledge SET title=?, content=?, keywords=?, scope=?, kind=?, importance=?, "
                "last_used_at=?, uses=?, source=?, updated_at=? WHERE id=?",
                (title, content, keywords, scope, k_val, imp_val, last_used, uses_val, source, now, kid))
        else:
            kid = new_id()
            self._q(
                "INSERT INTO knowledge(id, title, content, keywords, scope, kind, importance, last_used_at, uses, source, created_at, updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (kid, title, content, keywords, scope, k_val, imp_val, now, 0, source, now, now))
        self._q("DELETE FROM knowledge_fts WHERE kid=?", (kid,))
        self._q("INSERT INTO knowledge_fts(head, body, kid) VALUES (?,?,?)",
                (index_text(title, keywords), index_text(content), kid))
        return self.kb_get(kid)

    def kb_touch(self, kids: list[str]) -> None:
        """记忆被回想命中时刷新活跃时间并累加回想次数（间隔强化）。"""
        if not kids:
            return
        now = time.time()
        with self._lock:
            for kid in kids:
                self._db.execute("UPDATE knowledge SET last_used_at=?, uses = uses + 1 WHERE id=?", (now, kid))

    def kb_delete(self, kid: str) -> None:
        self._q("DELETE FROM knowledge_fts WHERE kid=?", (kid,))
        self._q("DELETE FROM knowledge WHERE id=?", (kid,))

    def kb_delete_scope(self, scope: str) -> None:
        ids = [r["id"] for r in self._q("SELECT id FROM knowledge WHERE scope=?", (scope,))]
        for kid in ids:
            self._q("DELETE FROM knowledge_fts WHERE kid=?", (kid,))
        self._q("DELETE FROM knowledge WHERE scope=?", (scope,))

    def kb_search(self, text: str, folder: str = "", limit: int = 30) -> list[dict]:
        """标题和关键词的权重是正文的 4 倍：作者直说了这条是关于什么的。"""
        q = match_query(text)
        if not q:
            return []
        rows = self._q(
            "SELECT k.*, bm25(knowledge_fts, 4.0, 1.0) AS score FROM knowledge_fts f JOIN knowledge k ON k.id = f.kid "
            "WHERE knowledge_fts MATCH ? AND (k.scope='' OR k.scope=?) ORDER BY score LIMIT ?", (q, folder, limit))
        return [dict(r) for r in rows]

    def kb_search_scopes(self, text: str, scopes: list[str], *, kind: str | None = None, limit: int = 10) -> list[dict]:
        q = match_query(text)
        if not q or not scopes:
            return []
        ph = ",".join("?" for _ in scopes)
        sql = (
            "SELECT k.*, bm25(knowledge_fts, 4.0, 1.0) AS score FROM knowledge_fts f JOIN knowledge k ON k.id = f.kid "
            f"WHERE knowledge_fts MATCH ? AND k.scope IN ({ph})"
        )
        args: list = [q, *scopes]
        if kind is not None:
            sql += " AND k.kind = ?"
            args.append(kind)
        sql += " ORDER BY score LIMIT ?"
        args.append(limit)
        return [dict(r) for r in self._q(sql, tuple(args))]

    def get_turn(self, tid: str) -> dict | None:
        rows = self._q("SELECT * FROM turns WHERE id=?", (tid,))
        return self._turn(rows[0]) if rows else None

    def list_turns(self, sid: str) -> list[dict]:
        return [self._turn(r) for r in self._q("SELECT * FROM turns WHERE session_id=? ORDER BY seq", (sid,))]

    def delete_turns_from(self, sid: str, seq: int) -> None:
        """「从这里重来」：这一轮和它之后的都删掉。"""
        ids = [r["id"] for r in self._q("SELECT id FROM turns WHERE session_id=? AND seq>=?", (sid, seq))]
        for tid in ids:
            self._q("DELETE FROM turns_fts WHERE turn_id=?", (tid,))
        self._q("DELETE FROM turns WHERE session_id=? AND seq>=?", (sid, seq))

    # ---- 代码模式的文件夹 ----
    def folder_list(self) -> list[dict]:
        return [self._folder(r) for r in self._q("SELECT * FROM folders WHERE hidden=0 ORDER BY used_at DESC")]

    def folder_get(self, path: str) -> dict | None:
        rows = self._q("SELECT * FROM folders WHERE path=?", (path,))
        return self._folder(rows[0]) if rows else None

    def folder_touch(self, path: str, at: float | None = None) -> None:
        now = at or time.time()
        self._q("INSERT INTO folders(path, added_at, used_at) VALUES (?,?,?) "
                "ON CONFLICT(path) DO UPDATE SET used_at=MAX(used_at, excluded.used_at), hidden=0", (path, now, now))

    def folder_set_writable(self, path: str, names: list[str] | None) -> None:
        now = time.time()
        self._q("INSERT OR IGNORE INTO folders(path, added_at, used_at) VALUES (?,?,?)", (path, now, now))
        self._q("UPDATE folders SET writable=? WHERE path=?",
                (None if names is None else json.dumps(sorted(names), ensure_ascii=False), path))

    def folder_remove(self, path: str) -> None:
        self._q("UPDATE folders SET hidden=1 WHERE path=?", (path,))

    @staticmethod
    def _folder(r: sqlite3.Row) -> dict:
        d = dict(r)
        d["writable"] = json.loads(d["writable"]) if d["writable"] is not None else None
        d.pop("hidden", None)
        return d

    def mark_undone(self, tid: str) -> None:
        self._q("UPDATE turns SET undone=1 WHERE id=?", (tid,))

    def mark_interrupted(self) -> int:
        """进程重启时还标着 running 的轮次：它们已经死了。"""
        rows = self._q("SELECT id FROM turns WHERE status='running'")
        self._q("UPDATE turns SET status='interrupted', ended_at=? WHERE status='running'", (time.time(),))
        return len(rows)

    @staticmethod
    def _turn(r: sqlite3.Row) -> dict:
        d = dict(r)
        d["display"] = json.loads(d["display"])
        d["changes"] = json.loads(d["changes"])
        d["undone"] = bool(d["undone"])
        return d
