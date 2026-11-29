"""读依赖包里的类：本机 jar（有源码包读源码、没有就解析 .class）、按项目 pom 猜包、空壳包跟到子包、读不到时说清楚。"""
import io
import zipfile
from pathlib import Path

import pytest

from vela_core import dep_source as d

FIX = Path(__file__).parent / "fixtures" / "ExcelTypeEnum-easyexcel-2.2.10.class"
CLS = "com.alibaba.excel.support.ExcelTypeEnum"
SRC = 'package com.alibaba.excel.support;\npublic enum ExcelTypeEnum {\n    XLS(".xls"),\n    XLSX(".xlsx");\n}\n'


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    monkeypatch.setattr(d.Path, "home", lambda: tmp_path / "home")
    monkeypatch.setattr(d, "CACHE", tmp_path / "cache")
    monkeypatch.delenv("MAVEN_REPO_LOCAL", raising=False)
    monkeypatch.delenv("M2_REPO", raising=False)


def _jar(path: Path, entries: dict):
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as z:
        for k, v in entries.items():
            z.writestr(k, v)


def _jar_bytes(entries: dict) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for k, v in entries.items():
            z.writestr(k, v)
    return buf.getvalue()


def test_describe_class_shows_enum_values():
    out = d.describe_class(FIX.read_bytes())
    assert out.startswith("enum com.alibaba.excel.support.ExcelTypeEnum")
    assert "XLS、XLSX" in out and "public String getValue()" in out
    assert "'.xls'" in out and "'.xlsx'" in out
    assert "ExcelTypeEnum(String, int, String)" in out and "void ExcelTypeEnum" not in out


def test_local_source_jar_wins_over_class(tmp_path):
    repo = tmp_path / "home" / ".m2" / "repository" / "com" / "alibaba" / "easyexcel" / "2.2.10"
    _jar(repo / "easyexcel-2.2.10.jar", {"com/alibaba/excel/support/ExcelTypeEnum.class": FIX.read_bytes()})
    _jar(repo / "easyexcel-2.2.10-sources.jar", {"com/alibaba/excel/support/ExcelTypeEnum.java": SRC})
    out = d.read(CLS, [tmp_path / "proj"])
    assert out.startswith("[来源：本机") and "-sources.jar" in out and '4\t    XLSX(".xlsx");' in out


def test_local_binary_only_parses_class(tmp_path):
    proj = tmp_path / "proj"
    _jar(proj / "lib" / "easyexcel.jar", {"com/alibaba/excel/support/ExcelTypeEnum.class": FIX.read_bytes()})
    out = d.read(CLS, [proj])
    assert "只有编译后的 jar" in out and "'.xlsx'" in out


def test_pom_guess_and_shell_artifact_followed(tmp_path, monkeypatch):
    """项目 pom 里只有 com.alibaba:easyexcel、没写版本；最新版是空壳，类在 easyexcel-core 里。"""
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "pom.xml").write_text("""<project xmlns="http://maven.apache.org/POM/4.0.0"><dependencies>
      <dependency><groupId>com.alibaba</groupId><artifactId>easyexcel</artifactId></dependency>
      <dependency><groupId>com.sunny</groupId><artifactId>common-utils</artifactId><version>${sunny.version}</version></dependency>
    </dependencies><properties><sunny.version>1.2.3</sunny.version></properties></project>""")
    deps, _ = d.pom_info([proj])
    assert deps["easyexcel"] == ("com.alibaba", "") and deps["common-utils"] == ("com.sunny", "1.2.3")
    assert d._pom_guesses(CLS, deps) == [("com.alibaba", "easyexcel")]
    base = "com/alibaba"
    files = {
        f"{base}/easyexcel/maven-metadata.xml": b"<metadata><versioning><release>4.0.3</release></versioning></metadata>",
        f"{base}/easyexcel/4.0.3/easyexcel-4.0.3-sources.jar": _jar_bytes({"META-INF/MANIFEST.MF": ""}),
        f"{base}/easyexcel/4.0.3/easyexcel-4.0.3.jar": _jar_bytes({"META-INF/MANIFEST.MF": ""}),
        f"{base}/easyexcel/4.0.3/easyexcel-4.0.3.pom": b"""<project><dependencies>
            <dependency><groupId>com.alibaba</groupId><artifactId>easyexcel-core</artifactId><version>${project.version}</version></dependency>
            <dependency><groupId>junit</groupId><artifactId>junit</artifactId><scope>test</scope></dependency></dependencies></project>""",
        f"{base}/easyexcel-core/4.0.3/easyexcel-core-4.0.3-sources.jar": _jar_bytes({"com/alibaba/excel/support/ExcelTypeEnum.java": SRC}),
    }
    seen = []

    def fake_get(url):
        seen.append(url)
        for k, v in files.items():
            if url.endswith("/" + k):
                return v
        raise OSError("404")

    monkeypatch.setattr(d, "_get", fake_get)
    out = d.read(CLS, [proj])
    assert "easyexcel-core:4.0.3" in out and "com.alibaba:easyexcel:4.0.3 依赖的子包" in out
    assert "项目实际用的版本可能不同" in out and '"' in out and 'XLSX(".xlsx")' in out
    assert not any("search.maven.org" in u for u in seen)  # 按 pom 猜中了，不用去搜


def test_nothing_found_says_do_not_guess(tmp_path, monkeypatch):
    monkeypatch.setattr(d, "_get", lambda url: (_ for _ in ()).throw(TimeoutError()))
    out = d.read("com.sunny.common.util.OssUrlUtils", [tmp_path / "proj"])
    assert out.startswith("错误：没读到") and "不要换成你自己写的实现" in out and "groupId / artifactId" in out


def test_bad_class_name():
    assert d.read("ExcelTypeEnum", []).startswith("错误：class_name 要写完整类名")
