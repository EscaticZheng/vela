"""模型配置：支持用户添加多个 OpenAI 兼容模型服务，在设置页随时切换；也支持团队通过 vela.json 预置默认模型。

- 用户加的存在数据目录的 config.json：{"active": 模型 id, "models": [{id, name, base_url, ...}]}。
  兼容旧版单个 {"model": {...}} 格式。
- 可选通过 --preset vela.json 下发预置模型（只有配置了有效 base_url 和 model 时才会展示为预置项）。
- 环境变量 VELA_CONFIG 指的文件（评测、自动化用）按字段盖在最上面。
"""

from __future__ import annotations

import json
import os
import re
import secrets
from dataclasses import asdict, dataclass, field
from pathlib import Path

from .atomic import write_json


@dataclass
class ModelConfig:
    id: str = ""  # "builtin"（预置）或用户添加模型的编号
    name: str = ""  # 设置页里给人看的名字
    base_url: str = ""
    api_key: str = ""
    model: str = ""
    vision: bool = True
    # off | low | high | max | default（default = 不传参数，走端点默认）。
    # 轮次实际用的是界面上按模式选的 Prefs.think_chat / think_code（server 每轮套上去，默认对话关、代码高）；
    # 这里只是评测脚本之类直接读配置的默认
    thinking: str = "high"
    thinking_dialect: str = "deepseek"  # deepseek | none
    temperature: float | None = None  # None = 不传，走端点默认；对话模式未开思考时按语气隐式映射
    proxy: str = ""
    context_window: int = 128_000  # 上下文窗口（token）；每次发请求前估算，超过六成就从旧到新压到四成半（context.py）
    # 同时跑几个子会话（explore）。服务端限流较紧时可调小，避免排队挤占主会话
    max_parallel: int = 4
    extra_body: dict = field(default_factory=dict)

    @property
    def configured(self) -> bool:
        return bool(self.base_url and self.model)

    @property
    def builtin(self) -> bool:
        return self.id == BUILTIN_ID

    def public(self) -> dict:
        d = asdict(self)
        d["api_key"] = "已设置" if self.api_key else ""
        d["configured"] = self.configured
        d["builtin"] = self.builtin
        return d


_FIELDS = set(ModelConfig.__dataclass_fields__)

BUILTIN_ID = "builtin"
# 开源版默认不内置任何私有地址或密钥；如需团队预置，在安装包旁放置 vela.json（通过 --preset 传入）
BUILTIN: dict = {}
# 用户能在设置页里填的；别的字段（extra_body、proxy…）只在文件里改
_EDITABLE = ("name", "base_url", "model", "api_key")


def normalize_base_url(u: str) -> str:
    """规范化用户输入的服务地址：自动补齐协议头、去掉末尾斜杠或误贴的 /chat/completions。"""
    u = str(u or "").strip()
    if not u:
        return ""
    if not re.match(r"^https?://", u, re.I):
        u = "http://" + u
    u = re.sub(r"/chat/completions/?$", "", u.rstrip("/"), flags=re.I)
    return u.rstrip("/")


def _fields(d) -> dict:
    return {k: v for k, v in d.items() if k in _FIELDS} if isinstance(d, dict) else {}


def _read(path: Path | None) -> dict:
    """单个模型的文件（预置 vela.json、VELA_CONFIG）：{"model": {...}} 或直接就是字段。"""
    data = _read_json(path) if path else {}
    return _fields(data.get("model", data))


def default_name(base_url: str) -> str:
    m = re.match(r"^https?://([^/:]+)", base_url or "")
    return m.group(1) if m else "模型服务"


class ConfigStore:
    def __init__(self, data_dir: Path, preset: Path | None = None):
        self.user_path = data_dir / "config.json"
        self.preset = preset
        self.env_path = Path(os.environ["VELA_CONFIG"]) if os.environ.get("VELA_CONFIG") else None

    # ---- 文件 ----
    def _builtin(self) -> dict | None:
        merged = {**BUILTIN, **_read(self.preset)}
        if not (merged.get("base_url") and merged.get("model")):
            return None
        merged.setdefault("name", "预置模型")
        return {**merged, "id": BUILTIN_ID}

    def _default_active(self, models: list[dict]) -> str:
        if models:
            return models[0]["id"]
        return BUILTIN_ID if self._builtin() else ""

    def _user(self) -> tuple[str, list[dict]]:
        data = _read_json(self.user_path)
        has_builtin = self._builtin() is not None
        if isinstance(data.get("models"), list):
            models = [{**_fields(m), "id": str(m["id"])} for m in data["models"] if isinstance(m, dict) and m.get("id")]
            active = str(data.get("active") or "")
        else:  # 兼容单模型配置格式
            old = _fields(data.get("model", {}))
            models = [{**old, "id": "m1", "name": old.get("name") or default_name(old["base_url"])}] if old.get("base_url") else []
            active = "m1" if models else (BUILTIN_ID if has_builtin else "")
        valid_ids = {m["id"] for m in models} | ({BUILTIN_ID} if has_builtin else set())
        if active not in valid_ids:
            active = BUILTIN_ID if (has_builtin and not models) else self._default_active(models)
        return active, models

    def _write(self, active: str, models: list[dict]) -> None:
        legacy = next((m for m in models if m["id"] == active), models[0] if models else None)
        out: dict = {"active": active, "models": models}
        if legacy:
            out["model"] = {k: v for k, v in legacy.items() if k not in ("id", "name")}
        write_json(self.user_path, out)

    def _entry(self, mid: str) -> dict | None:
        if mid == BUILTIN_ID:
            return self._builtin()
        return next((m for m in self._user()[1] if m["id"] == mid), None)

    # ---- 读 ----
    def get(self, mid: str) -> ModelConfig | None:
        e = self._entry(mid)
        return ModelConfig(**e) if e else None

    def load(self) -> ModelConfig:
        """正在用的那个（环境变量指的文件盖在最上面）。"""
        active, _ = self._user()
        base = self._entry(active) or self._builtin() or {}
        return ModelConfig(**{**base, **_read(self.env_path)})

    def listing(self) -> dict:
        active, models = self._user()
        builtin = self._builtin()
        entries = ([builtin] if builtin else []) + models
        items = [ModelConfig(**e).public() for e in entries]
        for it in items:
            if it["builtin"]:
                it["base_url"] = ""  # 预置地址对外隐藏，不可在界面直接编辑
        return {"active": active, "items": items}

    # ---- 改 ----
    @staticmethod
    def _clean(patch: dict) -> dict:
        out = {}
        for k in _EDITABLE:
            if k not in patch:
                continue
            v = str(patch[k] or "").strip() if k != "api_key" else str(patch[k] or "")
            if k == "api_key" and v == "已设置":
                continue  # 前端回传的是遮罩，不是新值
            if k == "base_url":
                v = normalize_base_url(v)
            out[k] = v
        return out

    def add(self, patch: dict, activate: bool = True) -> str:
        active, models = self._user()
        e = self._clean(patch)
        if not e.get("base_url") or not e.get("model"):
            raise ValueError("服务地址和模型名都要填")
        e["name"] = e.get("name") or default_name(e["base_url"])
        mid = "m" + secrets.token_hex(3)
        models.append({**e, "id": mid})
        self._write(mid if (activate or not active) else active, models)
        return mid

    def update(self, mid: str, patch: dict) -> bool:
        active, models = self._user()
        for m in models:
            if m["id"] == mid:
                m.update(self._clean(patch))
                if not m.get("name"):
                    m["name"] = default_name(m.get("base_url", ""))
                self._write(active, models)
                return True
        return False

    def remove(self, mid: str) -> bool:
        active, models = self._user()
        left = [m for m in models if m["id"] != mid]
        if len(left) == len(models):
            return False
        next_active = active
        if active == mid:
            next_active = BUILTIN_ID if self._builtin() else (left[0]["id"] if left else "")
        self._write(next_active, left)
        return True

    def activate(self, mid: str) -> bool:
        active, models = self._user()
        if mid == BUILTIN_ID:
            if not self._builtin():
                return False
        elif not any(m["id"] == mid for m in models):
            return False
        self._write(mid, models)
        return True

    def save(self, patch: dict) -> ModelConfig:
        """兼容旧接口（PUT /api/config）：改正在用的模型；若尚无用户模型则新建并激活。"""
        active, _ = self._user()
        if not active or active == BUILTIN_ID:
            if self._clean(patch).get("base_url"):
                self.add({**patch, "model": patch.get("model") or "gpt-4o"})
        else:
            self.update(active, patch)
        return self.load()


class Prefs:
    """界面上的偏好（和模型连接分开存：config.json 每次保存会整份重写 model 那段）。

    perm = 新对话用哪种确认方式（ask / auto / bypass，见 store.PERMS）：就是上次在模式选择器里选的。
    """

    # explore = 代码模式的并行调查（子会话）：auto 模型按任务判断（查的拆、改的尽量不拆）/ always 要查的先拆 / never 不用
    # think_talk / think_chat / think_code = 三种模式各自的思考强度（deepseek 方言的 reasoning_effort；off 是关掉思考），每轮开始时读。
    # talk_web = 对话模式是否开启联网搜索（off / on）
    # talk_memory = 对话模式是否开启长期记忆（on / off）
    # talk_tone = 对话模式内置语气（natural / concise / warm / candid / pro）；talk_persona = 自定义角色 id（空串 = 用内置语气）
    _THINK = ("off", "low", "high", "max")
    _TONES = ("natural", "concise", "warm", "candid", "pro")
    _DEFAULTS = {"perm": "ask", "explore": "auto", "think_talk": "off", "think_chat": "off", "think_code": "high",
                 "talk_web": "off", "talk_memory": "on", "talk_tone": "natural", "talk_persona": ""}
    _CHOICES = {"perm": ("ask", "auto", "bypass"), "explore": ("auto", "always", "never"),
                "think_talk": _THINK, "think_chat": _THINK, "think_code": _THINK,
                "talk_web": ("off", "on"), "talk_memory": ("off", "on"), "talk_tone": _TONES}
    _STR_KEYS = ("talk_persona",)

    def __init__(self, data_dir: Path):
        self.path = data_dir / "prefs.json"
        saved = _read_json(self.path)
        self._cur = {}
        for k, d in self._DEFAULTS.items():
            if k in self._STR_KEYS:
                self._cur[k] = str(saved.get(k) or "").strip() if isinstance(saved.get(k), str) else d
            else:
                self._cur[k] = saved[k] if saved.get(k) in self._CHOICES[k] else d

    def get(self) -> dict:
        return dict(self._cur)

    def save(self, patch: dict) -> dict:
        for k, v in patch.items():
            if k in self._STR_KEYS and isinstance(v, str):
                self._cur[k] = v.strip()[:64]
            elif k in self._CHOICES and v in self._CHOICES[k]:
                self._cur[k] = v
        write_json(self.path, self._cur)
        return self.get()


def _read_json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}
