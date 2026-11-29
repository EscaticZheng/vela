"""长文档（longdoc.py）：解析一次、按页读、文档内搜索、阅读账本。
以前每次续读都整份重新解析、只能按行号翻、文档里搜不了，压缩之后模型分不清读过哪些页。"""
import asyncio
import io
import json
import os
import re
import zlib

import docx
import pytest

from vela_core import agent, context, longdoc
from vela_core.changes import TurnChanges
from vela_core.code_tools import code_tools
from vela_core.llm import StepResult
from vela_core.scope import Scope
from vela_core.store import Store
from vela_core.tools import ToolContext, file_tools

from test_context_fit import FakeLLM, call

SCANNED = 12
NEEDLE_PAGE = 27


def make_pdf(pages: list[list[str] | None]) -> bytes:
    """手写一份最小的 PDF：每页几行 Helvetica 文字；None 的页只放一张图（当扫描件）。"""
    objs: list[bytes] = []

    def add(body: bytes) -> int:
        objs.append(body)
        return len(objs)

    font = add(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    img_data = zlib.compress(bytes([128]) * 4)
    img = add(b"<< /Type /XObject /Subtype /Image /Width 2 /Height 2 /ColorSpace /DeviceGray /BitsPerComponent 8 "
              b"/Filter /FlateDecode /Length " + str(len(img_data)).encode() + b" >>\nstream\n" + img_data + b"\nendstream")
    pages_id = len(objs) + 1 + 2 * len(pages)  # Pages 对象排在所有页后面
    kids = []
    for lines in pages:
        if lines is None:
            stream = b"q 400 0 0 600 100 100 cm /Im0 Do Q"
        else:
            parts = ["BT /F1 10 Tf 14 TL 50 780 Td"]
            for ln in lines:
                parts.append("(" + ln.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)") + ") Tj T*")
            parts.append("ET")
            stream = "\n".join(parts).encode("latin-1")
        c = add(b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n" + stream + b"\nendstream")
        kids.append(add(f"<< /Type /Page /Parent {pages_id} 0 R /MediaBox [0 0 595 842] /Contents {c} 0 R "
                        f"/Resources << /Font << /F1 {font} 0 R >> /XObject << /Im0 {img} 0 R >> >> >>".encode()))
    assert add(f"<< /Type /Pages /Kids [{' '.join(f'{k} 0 R' for k in kids)}] /Count {len(kids)} >>".encode()) == pages_id
    cat = add(f"<< /Type /Catalog /Pages {pages_id} 0 R >>".encode())
    out = io.BytesIO()
    out.write(b"%PDF-1.4\n")
    offs = []
    for i, body in enumerate(objs, 1):
        offs.append(out.tell())
        out.write(f"{i} 0 obj\n".encode() + body + b"\nendobj\n")
    xref = out.tell()
    out.write(f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode())
    for o in offs:
        out.write(f"{o:010d} 00000 n \n".encode())
    out.write(f"trailer\n<< /Size {len(objs) + 1} /Root {cat} 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode())
    return out.getvalue()


def big_pdf(n=40) -> bytes:
    pages = []
    for p in range(1, n + 1):
        if p == SCANNED:
            pages.append(None)
            continue
        lines = [f"Section {p} of the supply agreement between the parties, line {k}, ordinary filler text here." for k in range(12)]
        if p == NEEDLE_PAGE:
            lines[4] = "The penalty for late delivery is set at 3.75 percent of the liquidated"
            lines[5] = "damages cap per week of delay."
        pages.append(lines)
    return make_pdf(pages)


@pytest.fixture
def env(tmp_path, monkeypatch):
    longdoc._mem.clear()
    d = tmp_path / "docs"
    d.mkdir()
    pdf = d / "contract.pdf"
    pdf.write_bytes(big_pdf())
    ctx = ToolContext(Scope(folders=[str(d)]), TurnChanges(tmp_path / "snap"), read_cap=8000, cache_dir=tmp_path / "cache")
    parses = []
    real = longdoc.parse_pdf
    monkeypatch.setattr(longdoc, "parse_pdf", lambda *a, **k: (parses.append(1), real(*a, **k))[1])
    tools = {t.name: t for t in file_tools()}
    return ctx, tools, pdf, parses


def test_first_read_gives_card_whole_pages_and_progress(env):
    ctx, tools, pdf, parses = env
    text = tools["read_file"].run({"path": str(pdf)}, ctx).text
    assert len(text) <= ctx.read_cap  # 超了会被 agent 循环截掉末尾的续读提示
    assert text.startswith("[长文档：contract.pdf，共 40 页")
    assert f"第 {SCANNED} 页是扫描件" in text
    m = re.search(r'这次给了第 1–(\d+) 页；后面还有，用 pages="(\d+)-" 续读', text)
    assert m and int(m.group(2)) == int(m.group(1)) + 1  # 停在页的边界上
    last = int(m.group(1))
    assert f"--- 第 {last} 页 ---" in text and f"--- 第 {last + 1} 页 ---" not in text
    assert f"读过第 1–{last} 页，没读第 {last + 1}–40 页" in text
    # 续读：不再给文档卡，不重新解析
    text2 = tools["read_file"].run({"path": str(pdf), "pages": f"{last + 1}-"}, ctx).text
    assert not text2.startswith("[长文档") and f"--- 第 {last + 1} 页 ---" in text2
    assert len(parses) == 1


def test_pages_param_and_errors(env):
    ctx, tools, pdf, _ = env
    text = tools["read_file"].run({"path": str(pdf), "pages": str(NEEDLE_PAGE)}, ctx).text
    assert "3.75 percent" in text and f"--- 第 {NEEDLE_PAGE - 1} 页 ---" not in text and f"--- 第 {NEEDLE_PAGE + 1} 页 ---" not in text
    assert "后面还有" not in text
    assert f"读过第 {NEEDLE_PAGE} 页" in text
    assert tools["read_file"].run({"path": str(pdf), "pages": "41"}, ctx).text.startswith("错误：这份文档只有 40 页")
    assert tools["read_file"].run({"path": str(pdf), "pages": "abc"}, ctx).failed
    assert longdoc.parse_pages("84-", 300) == (84, 300) and longdoc.parse_pages("12–30", 300) == (12, 30)
    assert tools["read_file"].label({"path": str(pdf), "pages": "12-30"}) == "读了 contract.pdf 第 12–30 页"


def test_disk_cache_survives_restart_and_file_change_reparses(env):
    ctx, tools, pdf, parses = env
    tools["read_file"].run({"path": str(pdf), "pages": "1"}, ctx)
    longdoc._mem.clear()  # 相当于重启应用
    tools["read_file"].run({"path": str(pdf), "pages": "2"}, ctx)
    assert len(parses) == 1
    pdf.write_bytes(big_pdf(41))
    st = pdf.stat()
    os.utime(pdf, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))
    text = tools["read_file"].run({"path": str(pdf), "pages": "41"}, ctx).text
    assert len(parses) == 2 and "--- 第 41 页 ---" in text
    assert "读过第 41 页" in text and "第 1" not in text.split("阅读进度")[1].split("没读")[0]  # 文件改了，以前读的不算


def test_search_in_pdf_with_page_and_split_lines(env):
    ctx, tools, pdf, parses = env
    hit = tools["search_files"].run({"pattern": "3.75 percent", "path": str(pdf)}, ctx).text
    assert f"（第 {NEEDLE_PAGE} 页）" in hit and str(pdf) in hit
    # 被换行拆成两半的词也找得到
    hit = tools["search_files"].run({"pattern": "liquidated damages"}, ctx).text.replace("liquidated⏎damages", "X")
    assert f"（第 {NEEDLE_PAGE} 页）" in hit
    assert "of the X cap per week" in hit  # 命中的那一行带着下一行，半句话接得上
    miss = tools["search_files"].run({"pattern": "arbitration in Geneva", "path": str(pdf)}, ctx).text
    assert miss.startswith("没有找到") and f"第 {SCANNED} 页是扫描件" in miss
    assert len(parses) == 1
    # 代码模式的 search_files 走同一套
    code = code_tools()["search_files"].run({"pattern": "3.75 percent"}, ctx).text
    assert f"contract.pdf:" in code and f"（第 {NEEDLE_PAGE} 页）" in code


def test_all_scanned_pdf_says_so(tmp_path):
    longdoc._mem.clear()
    p = tmp_path / "scan.pdf"
    p.write_bytes(make_pdf([None, None]))
    ctx = ToolContext(Scope(folders=[str(tmp_path)]), TurnChanges(tmp_path / "snap"))
    assert "扫描件" in {t.name: t for t in file_tools()}["read_file"].run({"path": str(p)}, ctx).text


def test_short_docs_read_as_before(tmp_path):
    longdoc._mem.clear()
    p = tmp_path / "a.txt"
    p.write_text("第一行\n第二行\n", encoding="utf-8")
    ctx = ToolContext(Scope(folders=[str(tmp_path)]), TurnChanges(tmp_path / "snap"))
    read = {t.name: t for t in file_tools()}["read_file"]
    assert read.run({"path": str(p)}, ctx).text == "1\t第一行\n2\t第二行"
    assert read.run({"path": str(p), "start_line": 2}, ctx).text == "2\t第二行"
    assert ctx.reading.note() == ""  # 短文档不记账，不往提示里加东西


def test_long_docx_outline_and_line_ranges(tmp_path):
    longdoc._mem.clear()
    d = docx.Document()
    for ch in ("第一章 总则", "第二章 采购管理", "第三章 附则"):
        d.add_paragraph(ch)
        for k in range(60):
            d.add_paragraph(f"第{k + 1}条 各部门应当按照规定的流程办理相关手续，不得擅自变更。" * 3)
    p = tmp_path / "制度.docx"
    d.save(p)
    ctx = ToolContext(Scope(folders=[str(tmp_path)]), TurnChanges(tmp_path / "snap"), read_cap=8000)
    tools = {t.name: t for t in file_tools()}
    text = tools["read_file"].run({"path": str(p)}, ctx).text
    assert len(text) <= 8000 and "目录" in text
    assert re.search(r"第 62 行\s+第二章 采购管理", text)
    m = re.search(r"后面还有，用 start_line=(\d+) 续读", text)
    assert m and f"读过第 1–{int(m.group(1)) - 1} 行" in text
    assert tools["read_file"].run({"path": str(p), "pages": "3"}, ctx).text.startswith("错误：制度.docx 没有固定的页码")
    hit = tools["search_files"].run({"pattern": "第三章", "path": str(p)}, ctx).text
    assert ":123: ¶123 第三章 附则" in hit


def test_ledger_merges_and_roundtrips(env):
    ctx, tools, pdf, _ = env
    for pg in ("30-31", "1-2", "3"):
        tools["read_file"].run({"path": str(pdf), "pages": pg}, ctx)
    line = ctx.reading.line(str(pdf))
    assert "读过第 1–3、30–31 页，没读第 4–29、32–40 页" in line and f"第 {SCANNED} 页是扫描件" in line
    again = longdoc.Ledger(json.loads(json.dumps(ctx.reading.to_json())))
    assert again.line(str(pdf)) == line
    note = again.note()
    assert "contract.pdf" in note and "没读过的部分不要下结论" in note
    for a in range(1, 41, 4):
        tools["read_file"].run({"path": str(pdf), "pages": f"{a}-{a + 3}"}, ctx)
    assert "共 40 页，全部读过" in ctx.reading.line(str(pdf))


def test_progress_saved_in_session_and_told_next_turn(tmp_path):
    longdoc._mem.clear()
    d = tmp_path / "docs"
    d.mkdir()
    pdf = d / "contract.pdf"
    pdf.write_bytes(big_pdf())
    store = Store(tmp_path / "db.sqlite")
    sid = store.create_session()["id"]
    store.update_session(sid, scope={"folders": [str(d)], "files": []})

    def run(llm):
        t = store.create_turn(sid, "改", "")
        asyncio.run(agent.run_turn(llm=llm, store=store, session_id=sid, turn_id=t["id"], user_text="改",
                                   ctl=agent.TurnControl(emit=lambda e: None), data_dir=tmp_path, vision=True,
                                   context_window=128_000))

    run(FakeLLM([StepResult(tool_calls=[call("read_file", {"path": str(pdf), "pages": "1-5"})]), StepResult(content="读了前 5 页")]))
    saved = store.get_session(sid)["meta"]["reading"]
    assert list(saved) == [str(pdf)] or len(saved) == 1
    assert (tmp_path / "cache" / "docs").is_dir() and list((tmp_path / "cache" / "docs").glob("*.json"))
    llm = FakeLLM([StepResult(content="好")])
    run(llm)
    system = llm.seen[0][0]["content"]
    assert "长文档的阅读进度" in system and "读过第 1–5 页，没读第 6–40 页" in system


def test_compaction_note_carries_progress(tmp_path):
    longdoc._mem.clear()
    d = tmp_path / "docs"
    d.mkdir()
    pdf = d / "contract.pdf"
    pdf.write_bytes(big_pdf())
    reads = [call("read_file", {"path": str(pdf), "pages": f"{a}-{a + 5}"}, a) for a in (1, 13, 19, 30)]
    llm = FakeLLM([StepResult(tool_calls=reads), StepResult(content="读完了")])
    store = Store(tmp_path / "db.sqlite")
    sid = store.create_session()["id"]
    store.update_session(sid, scope={"folders": [str(d)], "files": []})
    t = store.create_turn(sid, "改", "")
    asyncio.run(agent.run_turn(llm=llm, store=store, session_id=sid, turn_id=t["id"], user_text="改",
                               ctl=agent.TurnControl(emit=lambda e: None), data_dir=tmp_path, vision=True, context_window=12_000))
    last = llm.seen[1][-1]["content"]
    assert last.startswith(context.COMPACT_NOTE) and "读过第 1–6、13–24、30–35 页" in last


def test_scanned_page_given_as_image_when_asked_by_page(env):
    ctx, tools, pdf, _ = env
    res = tools["read_file"].run({"path": str(pdf), "pages": f"{SCANNED - 1}-{SCANNED}"}, ctx)
    assert len(res.images) == 1 and res.images[0][:3] == b"\xff\xd8\xff"  # JPEG
    assert f"第 {SCANNED} 页是扫描件：页面的图片附在后面" in res.text and len(res.text) <= ctx.read_cap
    assert not tools["read_file"].run({"path": str(pdf)}, ctx).images  # 整份读不塞图
    ctx.vision = False
    assert not tools["read_file"].run({"path": str(pdf), "pages": str(SCANNED)}, ctx).images


def test_closing_check_catches_read_all_claim_on_partial_read(env):
    from vela_core import closing

    ctx, tools, pdf, _ = env
    tools["read_file"].run({"path": str(pdf), "pages": "1-5"}, ctx)
    unread = ctx.reading.unread()
    assert unread and "没读第 6–40 页" in unread[0]
    read = [closing.Call("read_file", "read", str(pdf), True)]
    nudge = closing.check(last_content="我把合同通读了一遍，没有仲裁条款。", calls=read, user_text="有仲裁条款吗", unread=unread)
    assert nudge and "通读" in nudge and "没读第 6–40 页" in nudge
    # 交代了只看了哪些 / 只是搜了全文 / 跑过脚本（可能整份过了一遍）：不追问
    ok = lambda text, calls=read: closing.check(last_content=text, calls=calls, user_text="有仲裁条款吗", unread=unread)  # noqa: E731
    assert ok("我只读了前 5 页，这部分没有仲裁条款，后面的还没读。") is None
    assert ok("全文搜索了「仲裁」「arbitration」，没有命中。") is None
    assert ok("通读完毕，没有仲裁条款。", read + [closing.Call("run_python", "write", "", True)]) is None
    # 读完了就不问；上一轮读的、这一轮没碰的也不问
    for a in range(1, 41, 4):
        tools["read_file"].run({"path": str(pdf), "pages": f"{a}-{a + 3}"}, ctx)
    assert ctx.reading.unread() == []
    assert longdoc.Ledger({str(pdf): {"sig": "x", "name": "a", "n": 100, "pages": [], "scanned": [], "read": [[1, 10]]}}).unread() == []


def test_chinese_query_on_foreign_doc_says_so(env):
    ctx, tools, pdf, _ = env
    miss = tools["search_files"].run({"pattern": "违约金", "path": str(pdf)}, ctx).text
    assert miss.startswith("没有找到") and "基本是外文的" in miss
    assert "外文" not in tools["search_files"].run({"pattern": "no such phrase", "path": str(pdf)}, ctx).text


def test_search_finds_phrase_split_across_page_break(tmp_path):
    longdoc._mem.clear()
    p = tmp_path / "x.pdf"
    p.write_bytes(make_pdf([["Opening line of the agreement.", "The warranty period shall be"], ["twenty four months from acceptance.", "Closing line."]]))
    ctx = ToolContext(Scope(folders=[str(tmp_path)]), TurnChanges(tmp_path / "snap"))
    tools = {t.name: t for t in file_tools()}
    hit = tools["search_files"].run({"pattern": "shall be twenty four", "path": str(p)}, ctx).text
    assert "（第 1 页）" in hit and "shall be⏎twenty four months" in hit
    assert tools["search_files"].run({"pattern": "第 2 页", "path": str(p)}, ctx).text.startswith("没有找到")  # 页标记不是正文


def test_step_label_says_pages_actually_given(env):
    ctx, tools, pdf, _ = env
    res = tools["read_file"].run({"path": str(pdf), "pages": "14-40"}, ctx)
    m = re.search(r"这次给了第 14–(\d+) 页", res.text)
    assert m and int(m.group(1)) < 40 and res.label == f"读了 contract.pdf 第 14–{m.group(1)} 页"
    assert tools["read_file"].run({"path": str(pdf), "pages": "7"}, ctx).label == "读了 contract.pdf 第 7 页"


def test_big_page_range_points_to_digest_and_summary_counts_one_file(env):
    ctx, tools, pdf, _ = env
    ctx.digest_at = 50_000
    text = tools["read_file"].run({"path": str(pdf), "pages": "1-40"}, ctx).text
    assert re.search(r'用 digest_document\(pages="\d+-40"\) 让程序分段摘记', text) and len(text) <= ctx.read_cap
    assert "digest_document" not in tools["read_file"].run({"path": str(pdf), "pages": "1-8"}, ctx).text  # 再读一次就完的不提
    steps = [{"label": "读了 contract.pdf 第 1–6 页"}, {"label": "读了 contract.pdf 第 7–12 页"}, {"label": "读了 a.txt"}]
    assert agent._summary(steps, [], 3).startswith("读了 2 个文件")
