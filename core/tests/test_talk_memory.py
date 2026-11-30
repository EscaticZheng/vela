"""对话模式拟人长期记忆测试：遗忘曲线、角色隔离、基础背景共享、跨模式软桥接、无痕对话、后台提炼与摘要模板。"""
import asyncio
import sqlite3
import time

from fastapi.testclient import TestClient

from vela_core import agent, context, knowledge, talk_memory
from vela_core.config import ModelConfig
from vela_core.llm import StepResult
from vela_core.server import create_app
from vela_core.store import Store


class ScriptLLM:
    def __init__(self, script):
        self.script = list(script)
        self.calls: list[tuple[list[dict], list[dict]]] = []

    async def stream(self, messages, tools):
        self.calls.append(([dict(m) for m in messages], list(tools or [])))
        step = self.script.pop(0)
        if step.content:
            yield "text", step.content
        yield "done", step


def test_old_db_migrates_knowledge_and_persona_columns(tmp_path):
    db_path = tmp_path / "legacy.sqlite"
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE talk_personas (
          id TEXT PRIMARY KEY, name TEXT NOT NULL, prompt TEXT NOT NULL,
          created_at REAL NOT NULL, updated_at REAL NOT NULL
        );
        CREATE TABLE knowledge (
          id TEXT PRIMARY KEY, title TEXT NOT NULL, content TEXT NOT NULL,
          keywords TEXT NOT NULL DEFAULT '', scope TEXT NOT NULL DEFAULT '',
          source TEXT NOT NULL DEFAULT 'ai', created_at REAL NOT NULL, updated_at REAL NOT NULL
        );
        INSERT INTO talk_personas VALUES ('p1', '老友', '互怼', 100, 100);
        INSERT INTO knowledge VALUES ('k1', '单位', '统计局', '', '', 'ai', 100, 100);
        """
    )
    conn.commit()
    conn.close()

    st = Store(db_path)
    p = st.persona_get("p1")
    assert p is not None and p["share_profile"] is True
    k = st.kb_get("k1")
    assert k["kind"] == "fact" and k["importance"] == 3 and k["uses"] == 0


def test_human_like_decay_and_dormant_recall_and_pruning(tmp_path):
    st = Store(tmp_path / "db.sqlite")
    now = 1_800_000_000.0
    e_core = st.kb_save(title="换了新城市", content="去年刚搬到杭州工作", scope="talk", kind="milestone", importance=5)
    e_mid = st.kb_save(title="学吉他", content="计划今年学会弹民谣吉他", scope="talk", kind="preference", importance=3)
    e_triv = st.kb_save(title="中午吃面", content="今天中午吃了牛肉面", scope="talk", kind="recent", importance=1)
    e_user_triv = st.kb_save(title="用户手写小记", content="顺手记下的", scope="talk", kind="recent", importance=1, source="user")

    # 1. 第 1 天：全部常驻鲜活
    assert talk_memory.memory_state(e_core, now=e_core["updated_at"] + 3600) == "active"
    assert talk_memory.memory_state(e_triv, now=e_triv["updated_at"] + 3600) == "active"

    # 2. 过 10 天：1 分细枝末节进入可遗忘，用户手写的永不被自动清理，5 分核心仍常驻
    t10 = e_core["updated_at"] + 10 * 86400
    assert talk_memory.memory_state(e_core, now=t10) == "active"
    assert talk_memory.memory_state(e_triv, now=t10) == "prunable"
    assert talk_memory.memory_state(e_user_triv, now=t10) == "dormant"  # 非 prunable
    assert talk_memory.prune_decayed(st, "talk", now=t10) == 1
    assert st.kb_get(e_triv["id"]) is None
    assert st.kb_get(e_user_triv["id"]) is not None

    # 3. 过 120 天：5 分核心依然常驻；3 分「学吉他」沉入潜意识（不在常驻，但聊到「吉他」能突然想起来并强化）
    t120 = e_core["updated_at"] + 120 * 86400
    assert talk_memory.memory_state(e_core, now=t120) == "active"
    assert talk_memory.memory_state(e_mid, now=t120) == "dormant"

    stable, dyn = talk_memory.build_context(st, user_text="最近又想练吉他了", persona_id="", now=t120)
    assert "换了新城市" in stable
    assert "学吉他" not in stable
    assert "学吉他" in dyn  # 潜意识唤起
    recalled = st.kb_get(e_mid["id"])
    assert recalled["uses"] >= 1  # 回想强化


def test_five_tones_share_default_memory_and_custom_persona_is_isolated(tmp_path):
    st = Store(tmp_path / "db.sqlite")
    # 默认角色记忆（含基础背景 + 私人经历）
    st.kb_save(title="我的宠物", content="养了一只橘猫叫团子", scope="talk", kind="profile", importance=5)
    st.kb_save(title="深夜崩溃", content="和默认搭子吐槽过最近加班很焦虑", scope="talk", kind="milestone", importance=5)

    # 两个自定义角色：一个开启了解基础背景，一个纯白纸
    p_share = st.persona_create("嘴毒老友", "平时互怼", share_profile=True)
    p_blank = st.persona_create("异世界剑士", "中世纪骑士", share_profile=False)
    st.kb_save(title="老友黑话", content="约定输了请吃火锅", scope=f"talk:{p_share['id']}", kind="milestone", importance=5)
    st.kb_save(title="骑士暗号", content="王都酒馆见面", scope=f"talk:{p_blank['id']}", kind="milestone", importance=5)

    # 1. 默认角色：5 种语气共用 scope='talk'，不串入任何自定义角色记忆
    stable_def, _ = talk_memory.build_context(st, user_text="你好", persona_id="")
    assert "团子" in stable_def and "深夜崩溃" in stable_def
    assert "老友黑话" not in stable_def and "骑士暗号" not in stable_def

    # 2. 开启 share_profile 的自定义角色：看得到自己专属记忆 + 用户 profile，看不到默认角色的私密吐槽，也不串另一个角色
    stable_s, _ = talk_memory.build_context(st, user_text="你好", persona_id=p_share["id"], share_profile=True)
    assert "老友黑话" in stable_s
    assert "团子" in stable_s
    assert "深夜崩溃" not in stable_s
    assert "骑士暗号" not in stable_s

    # 3. 关闭 share_profile 的纯白纸角色：只看得到自己的专属记忆
    stable_b, _ = talk_memory.build_context(st, user_text="你好", persona_id=p_blank["id"], share_profile=False)
    assert "骑士暗号" in stable_b
    assert "团子" not in stable_b and "深夜崩溃" not in stable_b and "老友黑话" not in stable_b

    # 4. 删除角色时连带清理该角色的专属记忆
    assert st.persona_delete(p_share["id"]) is True
    assert st.kb_list_exact(f"talk:{p_share['id']}") == []


def test_soft_cross_mode_bridge_between_talk_and_work(tmp_path):
    st = Store(tmp_path / "db.sqlite")
    st.kb_save(title="我的身份", content="在杭州做产品经理", scope="talk", kind="profile", importance=5)
    st.kb_save(title="失恋吐槽", content="昨晚哭了一宿", scope="talk", kind="milestone", importance=5)
    st.kb_save(title="公文落款格式", content="右空四字，用阿拉伯数字", scope="", kind="fact", importance=3)
    st.kb_save(title="代码测试命令", content="pytest -q", scope="/repo/vela", kind="fact", importance=3)

    # 1. 对话模式闲聊无关话题：不灌入公文落款和代码仓库记忆
    stable1, dyn1 = talk_memory.build_context(st, user_text="今天晚霞好漂亮", persona_id="")
    assert "公文落款格式" not in stable1 and "公文落款格式" not in dyn1
    assert "代码测试命令" not in stable1 and "代码测试命令" not in dyn1

    # 2. 对话模式聊到「公文落款」：按需弱召回工作记忆，仍绝不串代码项目记忆
    _, dyn2 = talk_memory.build_context(st, user_text="今天写公文落款又被退回了好烦", persona_id="")
    assert "公文落款格式" in dyn2
    assert "代码测试命令" not in dyn2

    # 3. 通用模式（folder=''）：顺带了解用户 profile，但绝不漏私密吐槽
    chat_ctx = knowledge.context(st, "帮我写份自我介绍", folder="")
    assert "我的身份" in chat_ctx
    assert "失恋吐槽" not in chat_ctx

    # 4. 代码模式（folder='/repo/vela'）：保持纯净，不带对话记忆
    code_ctx = knowledge.context(st, "跑一下测试", folder="/repo/vela")
    assert "代码测试命令" in code_ctx
    assert "我的身份" not in code_ctx and "失恋吐槽" not in code_ctx


def test_incognito_session_reads_nothing_writes_nothing_and_skips_fts(tmp_path):
    st = Store(tmp_path / "db.sqlite")
    st.kb_save(title="我的名字", content="叫阿舟", scope="talk", kind="profile", importance=5)

    # 创建无痕对话并跑一轮
    s = st.create_session("talk")
    st.update_session(s["id"], meta={"incognito": True})
    t = st.create_turn(s["id"], "记住一个秘密口令：星辰大海999", "")
    llm = ScriptLLM([StepResult(content="收到，不会记下任何长期记忆。")])
    asyncio.run(agent.run_turn(
        llm=llm, store=st, session_id=s["id"], turn_id=t["id"],
        user_text="记住一个秘密口令：星辰大海999",
        ctl=agent.TurnControl(emit=lambda _: None),
        data_dir=tmp_path, vision=True,
    ))
    sys_prompt = llm.calls[0][0][0]["content"]
    assert "阿舟" not in sys_prompt  # 不读长期记忆
    assert talk_memory.should_extract(st, s["id"], "记住一个秘密口令", force=True) is False  # 不触发提炼
    # 不进 turns_fts，以后搜不到
    assert st.search_turns("星辰大海999") == []
    # 但会话本身保留在库里（折中策略，防手欠关掉丢灵感）
    assert st.get_session(s["id"]) is not None
    assert len(st.list_turns(s["id"])) == 1


def test_consolidate_adds_updates_forgets_and_sets_brief(tmp_path):
    st = Store(tmp_path / "db.sqlite")
    st.kb_save(title="求职状态", content="正在准备跳槽", scope="talk", kind="milestone", importance=4)
    st.kb_save(title="临时闹钟", content="明早七点起床", scope="talk", kind="recent", importance=2)

    s = st.create_session("talk")
    u1 = "太开心了！我刚拿到新公司的 offer，准备入职了，另外以后别给我灌鸡汤。"
    t1 = st.create_turn(s["id"], u1, "")
    st.finish_turn(t1["id"], display={"text": "恭喜上岸！放心，绝不灌鸡汤。"}, changes={}, status="done")

    assert talk_memory.should_extract(st, s["id"], u1) is True  # 命中即时触发词

    fake_json = (
        '{"session_brief": "拿到新公司 offer 并敲定聊天风格", "ops": ['
        '{"op": "update", "target": "求职状态", "title": "求职状态", "content": "已拿到新公司 offer 准备入职", "kind": "milestone", "importance": 5},'
        '{"op": "add", "title": "沟通雷区", "content": "不喜欢被灌鸡汤", "kind": "preference", "importance": 4, "keywords": "鸡汤 风格"},'
        '{"op": "forget", "target": "临时闹钟"}'
        ']}'
    )
    llm = ScriptLLM([StepResult(content=fake_json)])
    res = asyncio.run(talk_memory.consolidate(llm, st, s["id"]))
    assert res["saved"] == 2
    assert st.kb_find("求职状态", "talk")["content"] == "已拿到新公司 offer 准备入职"
    assert st.kb_find("求职状态", "talk")["importance"] == 5
    assert st.kb_find("沟通雷区", "talk")["content"] == "不喜欢被灌鸡汤"
    assert st.kb_find("临时闹钟", "talk") is None

    # 更新了同步游标和会话脉络，同一轮不会重复抽
    cur = st.get_session(s["id"])
    assert cur["meta"]["talk_brief"] == "拿到新公司 offer 并敲定聊天风格"
    assert talk_memory.should_extract(st, s["id"], force=True) is False


def test_talk_summary_request_uses_chat_template():
    req_talk = context.summary_request("", [{"role": "user", "content": "最近好累"}, {"role": "assistant", "content": "抱抱"}], lambda x: x, 128_000, mode="talk")
    req_chat = context.summary_request("", [{"role": "user", "content": "改一下报表"}], lambda x: x, 128_000, mode="chat")
    assert "聊天脉络" in req_talk[0]["content"] and "涉及的文件" not in req_talk[0]["content"]
    assert "涉及的文件" in req_chat[0]["content"]


def test_api_incognito_persona_share_profile_and_memory_star(tmp_path, monkeypatch):
    monkeypatch.setenv("VELA_NO_SCHEDULER", "1")
    monkeypatch.setattr("vela_core.config.ConfigStore.load",
                        lambda self: ModelConfig(base_url="http://x", model="m", thinking="off"))
    c = TestClient(create_app(tmp_path / "data", "tk"), headers={"x-vela-token": "tk"})

    # 1. 创建角色支持 share_profile 开关并可修改
    r1 = c.post("/api/talk/personas", json={"name": "树洞", "prompt": "安静倾听", "share_profile": False})
    assert r1.status_code == 200
    pid = r1.json()["item"]["id"]
    assert r1.json()["item"]["share_profile"] is False

    r2 = c.put(f"/api/talk/personas/{pid}", json={"name": "树洞", "prompt": "安静倾听", "share_profile": True})
    assert r2.status_code == 200 and r2.json()["item"]["share_profile"] is True

    # 2. 创建无痕对话并落库保留
    si = c.post("/api/sessions", json={"mode": "talk", "incognito": True}).json()
    assert si["mode"] == "talk" and si["meta"]["incognito"] is True
    assert c.post(f"/api/sessions/{si['id']}/flush-memory").json() == {"queued": False}

    # 3. 记忆创建支持 kind/importance，PATCH 可一键标星（永不忘）
    k = c.post("/api/knowledge", json={"title": "最爱咖啡", "content": "冰美式不加糖", "scope": "talk", "kind": "preference", "importance": 3}).json()
    assert k["importance"] == 3 and k["kind"] == "preference"
    k2 = c.patch(f"/api/knowledge/{k['id']}", json={"importance": 5}).json()
    assert k2["importance"] == 5

    # 4. prefs 支持全局开关 talk_memory
    pr = c.put("/api/prefs", json={"talk_memory": "off"})
    assert pr.status_code == 200 and pr.json()["talk_memory"] == "off"
