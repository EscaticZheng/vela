"""读依赖包里的类：项目代码 import 了、源码却不在文件夹里的那些（Maven / Gradle 依赖）。

为什么要它（11-01 E 题回放）：模型三次认定「EasyExcel 的 ExcelTypeEnum.getValue() 返回不带点的 xlsx」，
照着改了 4~13 处后缀比较——实际是 ".xlsx"，改完那几条导入全部报「非excel文件」。提示词里「改动依据必须读到原文」
拦不住：jar 的源码不在文件夹里，读不到，模型就按印象来。给它一个真能读到的地方，这条规则才有落点。

找的顺序：
1. 本机：Maven 本地仓库、Gradle 缓存、项目里的 lib/ 和 target/。同目录有 -sources.jar 就读源码。
2. 下载：~/.m2/settings.xml 里配的镜像、项目 pom 里写的仓库，最后是 Maven Central。版本取项目 pom 里写的；
   没写（父 pom 管的）就用仓库里的最新版，并在结果里说清楚「项目实际版本可能不同」。
3. 只有编译后的 jar（私有包常常不发源码）：直接解析 .class，列出字段、方法签名和字符串常量——
   「返回的是 .xlsx 还是 xlsx」这种问题看常量就够了。

只读，结果里写明来源；什么都没找到就明说，让模型在答复里写「没法确认」而不是按猜的改。
"""

from __future__ import annotations

import io
import json
import os
import re
import struct
import tempfile
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass
from pathlib import Path

CENTRAL = "https://repo1.maven.org/maven2"
CENTRAL_SEARCH = "https://search.maven.org/solrsearch/select"
CACHE = Path(tempfile.gettempdir()) / "vela-dep-cache"
SCAN_JARS_MAX = 6000
SCAN_SECONDS = 12
NET_TIMEOUT = 20
OUT_CAP = 32_000
_SKIP = {"node_modules", ".git", "__pycache__", ".venv", "venv", "dist", ".idea"}


@dataclass
class Found:
    text: str  # 源码，或 .class 的摘要
    where: str  # 给模型看的来源说明
    is_source: bool


# ---------------- 本机 ----------------

def _local_roots(folders: list[Path]) -> list[Path]:
    home = Path.home()
    roots = [home / ".m2" / "repository", home / ".gradle" / "caches" / "modules-2" / "files-2.1"]
    m2 = os.environ.get("MAVEN_REPO_LOCAL") or os.environ.get("M2_REPO")
    if m2:
        roots.insert(0, Path(m2))
    for f in folders:
        roots.append(f)  # 项目里的 lib/、target/、WEB-INF/lib 等，下面只收 .jar
    return [r for r in roots if r.exists()]


def _iter_jars(root: Path, deadline: float):
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in _SKIP]
        for fn in filenames:
            if fn.endswith(".jar") and not fn.endswith(("-javadoc.jar", "-tests.jar")):
                yield Path(dirpath) / fn
        if time.time() > deadline:
            return


def _entry(class_name: str, ext: str) -> str:
    outer = class_name.split("$")[0]
    return outer.replace(".", "/") + ext


def find_local(class_name: str, folders: list[Path]) -> Found | None:
    src_name, cls_name = _entry(class_name, ".java"), class_name.replace(".", "/") + ".class"
    deadline = time.time() + SCAN_SECONDS
    binary: tuple[Path, bytes] | None = None
    n = 0
    for root in _local_roots(folders):
        for jar in _iter_jars(root, deadline):
            n += 1
            if n > SCAN_JARS_MAX or time.time() > deadline:
                break
            try:
                with zipfile.ZipFile(jar) as z:
                    names = set(z.namelist())
                    if jar.name.endswith("-sources.jar"):
                        if src_name in names:
                            return Found(z.read(src_name).decode("utf-8", "replace"), f"本机 {jar}", True)
                        continue
                    if cls_name not in names:
                        continue
                    sib = jar.with_name(jar.stem + "-sources.jar")
                    if sib.exists():
                        with zipfile.ZipFile(sib) as zs:
                            if src_name in zs.namelist():
                                return Found(zs.read(src_name).decode("utf-8", "replace"), f"本机 {sib}", True)
                    if binary is None:
                        binary = (jar, z.read(cls_name))
            except (zipfile.BadZipFile, OSError, KeyError):
                continue
    if binary:
        jar, raw = binary
        return Found(describe_class(raw), f"本机 {jar}（只有编译后的 jar，没有源码包；下面是从 .class 里解析出来的）", False)
    return None


# ---------------- 项目 pom ----------------

def _strip_ns(root: ET.Element) -> ET.Element:
    for el in root.iter():
        if isinstance(el.tag, str) and "}" in el.tag:
            el.tag = el.tag.split("}", 1)[1]
    return root


def _poms(folders: list[Path]) -> list[ET.Element]:
    out = []
    for f in folders:
        for dirpath, dirnames, filenames in os.walk(f):
            dirnames[:] = [d for d in dirnames if d not in _SKIP and d not in ("target", "src")]
            if "pom.xml" in filenames:
                try:
                    out.append(_strip_ns(ET.parse(Path(dirpath) / "pom.xml").getroot()))
                except (ET.ParseError, OSError):
                    pass
            if len(out) > 200:
                return out
    return out


def pom_info(folders: list[Path]) -> tuple[dict[str, tuple[str, str]], list[str]]:
    """项目 pom 里出现过的依赖 {artifactId: (groupId, version)}（版本里的 ${属性} 尽量展开；没写为 ""），和写过的仓库地址。"""
    poms = _poms(folders)
    props: dict[str, str] = {}
    for p in poms:
        for pr in p.findall("properties"):
            for child in pr:
                if isinstance(child.tag, str) and child.text:
                    props.setdefault(child.tag, child.text.strip())
    deps: dict[str, tuple[str, str]] = {}
    repos: list[str] = []
    for p in poms:
        for d in p.iter("dependency"):
            a, g, v = (d.findtext("artifactId") or "").strip(), (d.findtext("groupId") or "").strip(), (d.findtext("version") or "").strip()
            if not a:
                continue
            v = re.sub(r"\$\{([^}]+)\}", lambda m: props.get(m.group(1), m.group(0)), v)
            if "${" in v:
                v = ""
            if a not in deps or (v and not deps[a][1]):
                deps[a] = (g, v)
        for r in p.iter("repository"):
            u = (r.findtext("url") or "").strip()
            if u.startswith("http") and u not in repos:
                repos.append(u)
    return deps, repos


def _settings_mirrors() -> list[str]:
    p = Path.home() / ".m2" / "settings.xml"
    try:
        root = _strip_ns(ET.parse(p).getroot())
    except (ET.ParseError, OSError):
        return []
    return [u.strip() for u in (m.findtext("url") or "" for m in root.iter("mirror")) if u.strip().startswith("http")]


# ---------------- 下载 ----------------

# 不走系统代理（同 llm.py 的 trust_env=False）：办公机的代理设置五花八门，Mac 上 urllib 还会读系统偏好里的代理；
# 内网私有 Maven 镜像直连才对
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _get(url: str) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "Vela"})
    with _OPENER.open(req, timeout=NET_TIMEOUT) as r:  # noqa: S310 — 只访问 Maven 仓库地址
        return r.read()


def _central_candidates(class_name: str) -> list[tuple[str, str, str]]:
    q = urllib.parse.urlencode({"q": f'fc:"{class_name}"', "rows": 40, "wt": "json"})
    data = json.loads(_get(f"{CENTRAL_SEARCH}?{q}"))
    return [(d["g"], d["a"], d["v"]) for d in data.get("response", {}).get("docs", [])]


def _pick(class_name: str, cands: list[tuple[str, str, str]], deps: dict[str, tuple[str, str]]) -> tuple[str, str] | None:
    """项目 pom 里出现过的 artifact 优先，其次 groupId 是类所在包的前缀（排掉别人 fork 上传的同名包）。"""
    pkg = class_name.rsplit(".", 1)[0]
    ga = list(dict.fromkeys((g, a) for g, a, _ in cands))
    for g, a in ga:
        if a in deps and (not deps[a][0] or deps[a][0] == g):
            return g, a
    pref = [(g, a) for g, a in ga if pkg.startswith(g)]
    return max(pref, key=lambda x: len(x[0])) if pref else None


def _latest(repos: list[str], g: str, a: str) -> str:
    for base in repos:
        try:
            root = ET.fromstring(_get(f"{base.rstrip('/')}/{g.replace('.', '/')}/{a}/maven-metadata.xml"))
        except Exception:  # noqa: BLE001 — 这个仓库没有 / 连不上，换下一个
            continue
        v = root.findtext("versioning/release") or root.findtext("versioning/latest")
        if v:
            return v.strip()
    return ""


def _pom_guesses(class_name: str, deps: dict[str, tuple[str, str]]) -> list[tuple[str, str]]:
    """项目 pom 里 groupId 是这个类所在包前缀的依赖（com.alibaba ↔ com.alibaba.excel.…），前缀越长越靠前。
    内网里按类名搜的服务（search.maven.org）多半连不上，私有的 Maven 仓库镜像却连得上——这条才是主路。"""
    pkg = class_name.rsplit(".", 1)[0]
    hits = [(g, a) for a, (g, _) in deps.items() if g and (pkg == g or pkg.startswith(g + "."))]
    # 包名里含 artifactId 的那个先试（com.alibaba.excel ↔ easyexcel）
    hits.sort(key=lambda ga: (-len(ga[0]), not any(part in ga[1] for part in pkg.split(".")[len(ga[0].split(".")):])))
    return hits[:6]


def _try_artifact(class_name: str, repos: list[str], deps, group: str, artifact: str, version: str,
                  _depth: int = 0, _via: str = "", _note: str = "") -> Found | str:
    note = _note
    if not version:
        version = deps.get(artifact, ("", ""))[1]
    if not version:
        version = _latest(repos, group, artifact)
        if not version:
            return f"{group}:{artifact} 的版本既不在项目 pom 里（多半由父 pom 管），仓库里也查不到最新版"
        note = f"项目 pom 里没写 {artifact} 的版本（多半由父 pom 统一管理），这里用的是仓库里的最新版 {version}，项目实际用的版本可能不同"
    path = f"{group.replace('.', '/')}/{artifact}/{version}/{artifact}-{version}"
    src_name, cls_name = _entry(class_name, ".java"), class_name.replace(".", "/") + ".class"
    CACHE.mkdir(parents=True, exist_ok=True)
    tried = []
    for kind in ("-sources.jar", ".jar"):
        cached = CACHE / f"{group}__{artifact}-{version}{kind}"
        raw = cached.read_bytes() if cached.exists() else None
        if raw is None:
            for base in repos:
                url = f"{base.rstrip('/')}/{path}{kind}"
                try:
                    raw = _get(url)
                    cached.write_bytes(raw)
                    break
                except Exception as e:  # noqa: BLE001
                    tried.append(f"{url}（{type(e).__name__}）")
        if raw is None:
            continue
        try:
            z = zipfile.ZipFile(io.BytesIO(raw))
        except zipfile.BadZipFile:
            continue
        where = f"{group}:{artifact}:{version}" + (f"（{_via} 依赖的子包）" if _via else "") + (f"。注意：{note}" if note else "")
        if kind == "-sources.jar" and src_name in z.namelist():
            return Found(z.read(src_name).decode("utf-8", "replace"), f"下载的源码包 {where}", True)
        if kind == ".jar" and cls_name in z.namelist():
            return Found(describe_class(z.read(cls_name)), f"下载的 jar {where}（没有源码包，下面是从 .class 里解析出来的）", False)
    if not _depth:
        # 包是空壳、类在它依赖的子包里（EasyExcel 4.x：easyexcel 只是壳，ExcelTypeEnum 在 easyexcel-core）：
        # 读这个版本的 pom，同 groupId 的依赖挨个试一层
        for sub in _same_group_deps(repos, path, group, version):
            r = _try_artifact(class_name, repos, deps, group, sub, version if sub.startswith(artifact) else "", _depth=1,
                              _via=f"{group}:{artifact}:{version}", _note=note)
            if isinstance(r, Found):
                return r
    return f"{group}:{artifact}:{version} 下载不到或里面没有这个类" + (f"（试过：{'；'.join(tried[:3])}）" if tried else "")


def _same_group_deps(repos: list[str], path: str, group: str, version: str) -> list[str]:
    for base in repos:
        try:
            root = _strip_ns(ET.fromstring(_get(f"{base.rstrip('/')}/{path}.pom")))
        except Exception:  # noqa: BLE001
            continue
        out = []
        for d in root.iter("dependency"):
            g, a = (d.findtext("groupId") or "").strip(), (d.findtext("artifactId") or "").strip()
            if a and g in (group, "${project.groupId}") and (d.findtext("scope") or "") not in ("test", "provided"):
                out.append(a)
        return out[:6]
    return []


def fetch_remote(class_name: str, folders: list[Path], group: str = "", artifact: str = "", version: str = "") -> Found | str:
    """返回 Found，或一句说明为什么没拿到（给模型看）。"""
    deps, pom_repos = pom_info(folders)
    repos = list(dict.fromkeys(_settings_mirrors() + pom_repos + [CENTRAL]))
    if artifact:
        group = group or deps.get(artifact, ("", ""))[0]
        if not group:
            return f"项目 pom 里没有写 {artifact} 的 groupId，传 group 再试。"
        return _try_artifact(class_name, repos, deps, group, artifact, version)
    why = []
    for g, a in _pom_guesses(class_name, deps):
        r = _try_artifact(class_name, repos, deps, g, a, version)
        if isinstance(r, Found):
            return r
        why.append(r)
    try:
        pick = _pick(class_name, _central_candidates(class_name), deps)
    except Exception as e:  # noqa: BLE001
        pick = None
        why.append(f"按类名在 Maven Central 查是哪个包没查成（{type(e).__name__}，内网里多半连不到）")
    if pick:
        r = _try_artifact(class_name, repos, deps, pick[0], pick[1], version)
        if isinstance(r, Found):
            return r
        why.append(r)
    elif not why:
        why.append("项目 pom 里没有包名对得上的依赖，Maven Central 上也没找到；它可能是内网私有依赖包")
    return "；".join(why) + "。从项目 pom 里找到这个类所属依赖的 groupId / artifactId（和版本）传进来再试。"


# ---------------- .class 解析 ----------------

_ACC = {0x0001: "public", 0x0002: "private", 0x0004: "protected", 0x0008: "static", 0x0010: "final", 0x0400: "abstract"}
_PRIM = {"B": "byte", "C": "char", "D": "double", "F": "float", "I": "int", "J": "long", "S": "short", "Z": "boolean", "V": "void"}


def _type(desc: str, i: int = 0) -> tuple[str, int]:
    dims = 0
    while desc[i] == "[":
        dims += 1
        i += 1
    if desc[i] == "L":
        j = desc.index(";", i)
        t = desc[i + 1:j].replace("/", ".").split(".")[-1]
        i = j + 1
    else:
        t = _PRIM.get(desc[i], desc[i])
        i += 1
    return t + "[]" * dims, i


def _method_sig(name: str, desc: str) -> str:
    i, args = 1, []
    while desc[i] != ")":
        t, i = _type(desc, i)
        args.append(t)
    ret, _ = _type(desc, i + 1)
    return f"{ret} {name}({', '.join(args)})"


def describe_class(raw: bytes) -> str:
    """不反编译，只把看得出的列出来：类名、父类、字段（含常量值）、方法签名、字符串常量（按出现顺序）。"""
    if raw[:4] != b"\xca\xfe\xba\xbe":
        return "（不是 class 文件）"
    pos = 8
    (count,) = struct.unpack_from(">H", raw, pos)
    pos += 2
    cp: list = [None] * count
    i = 1
    while i < count:
        tag = raw[pos]
        pos += 1
        if tag == 1:
            (ln,) = struct.unpack_from(">H", raw, pos)
            cp[i] = ("utf8", raw[pos + 2:pos + 2 + ln].decode("utf-8", "replace"))
            pos += 2 + ln
        elif tag in (3, 4):
            cp[i] = ("int" if tag == 3 else "float", struct.unpack_from(">i" if tag == 3 else ">f", raw, pos)[0])
            pos += 4
        elif tag in (5, 6):
            cp[i] = ("long" if tag == 5 else "double", struct.unpack_from(">q" if tag == 5 else ">d", raw, pos)[0])
            pos += 8
            i += 1
        elif tag in (7, 8, 16, 19, 20):
            cp[i] = ({7: "class", 8: "string", 16: "mtype", 19: "module", 20: "package"}[tag], struct.unpack_from(">H", raw, pos)[0])
            pos += 2
        elif tag in (9, 10, 11, 12, 17, 18):
            cp[i] = ("ref", struct.unpack_from(">HH", raw, pos))
            pos += 4
        elif tag == 15:
            cp[i] = ("handle", None)
            pos += 3
        else:
            return f"（class 文件格式没认出来：常量池第 {i} 项 tag={tag}）"
        i += 1

    def utf(k):
        return cp[k][1] if k and cp[k] and cp[k][0] == "utf8" else "?"

    def cls(k):
        return utf(cp[k][1]).replace("/", ".") if k and cp[k] else ""

    access, this, sup = struct.unpack_from(">HHH", raw, pos)
    pos += 6
    (n_if,) = struct.unpack_from(">H", raw, pos)
    pos += 2
    ifaces = [cls(struct.unpack_from(">H", raw, pos + 2 * k)[0]) for k in range(n_if)]
    pos += 2 * n_if

    def members():
        nonlocal pos
        (n,) = struct.unpack_from(">H", raw, pos)
        pos += 2
        out = []
        for _ in range(n):
            acc, ni, di, na = struct.unpack_from(">HHHH", raw, pos)
            pos += 8
            const = None
            for _ in range(na):
                ai, alen = struct.unpack_from(">HI", raw, pos)
                if utf(ai) == "ConstantValue":
                    (ci,) = struct.unpack_from(">H", raw, pos + 6)
                    c = cp[ci]
                    const = repr(utf(c[1])) if c and c[0] == "string" else (c[1] if c else None)
                pos += 6 + alen
            out.append((acc, utf(ni), utf(di), const))
        return out

    fields, methods = members(), members()
    name = cls(this)
    kind = "enum" if access & 0x4000 else "interface" if access & 0x0200 else "class"
    lines = [f"{kind} {name}" + (f" extends {cls(sup)}" if sup and cls(sup) not in ("java.lang.Object", "java.lang.Enum") else "")
             + (f" implements {', '.join(ifaces)}" if ifaces else "")]
    if kind == "enum":
        consts = [n for acc, n, _, _ in fields if acc & 0x4000]
        lines.append("枚举常量（按声明顺序）：" + "、".join(consts))
    lines.append("字段：")
    for acc, n, d, const in fields:
        if acc & 0x1000:  # 编译器生成的
            continue
        mods = " ".join(v for k, v in _ACC.items() if acc & k)
        lines.append(f"  {mods} {_type(d)[0]} {n}" + (f" = {const}" if const is not None else ""))
    lines.append("方法：")
    for acc, n, d, _ in methods:
        if acc & 0x1000 or n == "<clinit>":
            continue
        mods = " ".join(v for k, v in _ACC.items() if acc & k)
        sig = _method_sig(name.split(".")[-1] if n == "<init>" else n, d)
        if n == "<init>":
            sig = sig.split(" ", 1)[1]  # 构造方法没有返回类型
        lines.append(f"  {mods} {sig}".rstrip())
    strings = [utf(c[1]) for c in cp if c and c[0] == "string"]
    if strings:
        lines.append("代码里出现的字符串常量（按常量池顺序；枚举的构造参数通常就在这里，按声明顺序排在对应常量名后面）：")
        lines += [f"  {s!r}" for s in strings[:200]]
    lines.append("（这是从编译后的 class 里解析出的签名和常量，不含方法体逻辑。）")
    return "\n".join(lines)


# ---------------- 入口 ----------------

def read(class_name: str, folders: list[Path], group: str = "", artifact: str = "", version: str = "",
         start_line: int | None = None, end_line: int | None = None) -> str:
    class_name = class_name.strip().removesuffix(".java").removesuffix(".class")
    if not re.fullmatch(r"[A-Za-z_$][\w$]*(\.[A-Za-z_$][\w$]*)+", class_name):
        return "错误：class_name 要写完整类名，比如 com.alibaba.excel.support.ExcelTypeEnum（从 import 那一行抄）。"
    found = None if (group or artifact or version) else find_local(class_name, folders)
    if found is None:
        r = fetch_remote(class_name, folders, group, artifact, version)
        if isinstance(r, str):
            local = "本机的 Maven / Gradle 缓存和项目里都没有它。" if not (group or artifact or version) else ""
            return (f"错误：没读到 {class_name}。{local}{r}\n"
                    "读不到不等于它有问题：项目里现有的对它的调用照旧保留，不要换成你自己写的实现，也不要凭印象去改依赖它行为的代码。"
                    "在答复里写明这一点没法确认，以及用户怎么确认（比如在装了依赖的机器上看源码、跑一下）。")
        found = r
    text = found.text
    if found.is_source:
        lines = text.splitlines()
        s = max(int(start_line or 1), 1)
        e = int(end_line or len(lines))
        out, size = [], 0
        for i, ln in enumerate(lines[s - 1:e], start=s):
            row = f"{i}\t{ln}"
            if size + len(row) > OUT_CAP and out:
                out.append(f"…[后面还有，用 start_line={i} 续读]")
                break
            out.append(row)
            size += len(row) + 1
        text = "\n".join(out)
    return f"[来源：{found.where}]\n{text[:OUT_CAP + 200]}"
