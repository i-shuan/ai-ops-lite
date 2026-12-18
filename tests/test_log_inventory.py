"""tools/log_inventory.py：只看資料、不手寫類型，能不能自己分出流程物件（批號）、資源（機台）、請求編號、狀態、動作。

資料是手寫的假資料（名稱都是虛構的），形狀照現場常見的三種日誌：
  gw   閘道的文字日誌，繁中 Windows 的 cp950 編碼、「下午 05:02:46」這種時間、例外的堆疊接在下一行
  svc  後端服務的文字日誌，行首只有時刻，日期在資料夾名稱（20261215）
  web  IIS 的 W3C 日誌，一台主機上有兩個應用（/AppA/、/AppB/），沒有批號
死區：門檻是起始值，只在這份假資料上驗過，未驗證泛化；真的現場日誌要另外跑一次看報告。
"""
from __future__ import annotations

from datetime import datetime, timedelta

from src import ontology
from tools import log_inventory as inv

START = datetime(2026, 12, 15, 17, 0, 0)
LOTS = [f"AB{100 + i}X" for i in range(50)]
TOOLS = [f"TOOL{i:02d}" for i in range(1, 26)]


def _ampm(t: datetime) -> str:
    hour = t.hour % 12 or 12
    return f"{t:%Y/%m/%d} {'下午' if t.hour >= 12 else '上午'} {hour:02d}:{t:%M:%S}"


def _events() -> list[tuple[datetime, str, str]]:
    """每個批號先進站、10 分鐘後出站；批號每 7 分鐘來一個。"""
    events = []
    for i, lot in enumerate(LOTS):
        t = START + timedelta(minutes=7 * i, seconds=i)
        events += [(t, "CHKIN", lot), (t + timedelta(minutes=10), "CHKOUT", lot)]
    return sorted(events)


def write_logs(tmp_path):
    gw, svc_dir, web = tmp_path / "gw", tmp_path / "svc" / "20261215", tmp_path / "web"
    for d in (gw, svc_dir, web):
        d.mkdir(parents=True)
    gw_lines, svc_lines = [], []
    for n, (t, op, lot) in enumerate(_events()):
        failed = 40 <= n < 46
        gw_lines.append(f"{_ampm(t)} [gw] {op} LOT={lot}~EQP={TOOLS[n % len(TOOLS)]}~REQ=r{n:04d} SvcCheck "
                        f"Result[{'ERROR' if failed else 'OK'}]")
        if failed:
            gw_lines += ["Return Error:[Exception: 權限要求失敗]", "   at Gate.Check()"]
        else:
            svc_lines.append(f"{(t + timedelta(milliseconds=300)):%H:%M:%S}.300 f_{op} LOT={lot} done")
    (gw / "gw.txt").write_bytes(("\r\n".join(gw_lines) + "\r\n").encode("cp950"))
    (svc_dir / "01.log").write_text("\n".join(svc_lines) + "\n", encoding="utf-8")
    rows = ["#Software: Microsoft Internet Information Services 10.0", "#Version: 1.0",
            "#Fields: date time s-computername s-ip cs-method cs-uri-stem cs-uri-query c-ip sc-status time-taken"]
    for n in range(40):
        t = START + timedelta(minutes=5 * n)
        app, status = ("/AppA/check.asmx", "200") if n % 4 else ("/AppB/page.aspx", "500" if n == 8 else "200")
        rows.append(f"{t:%Y-%m-%d %H:%M:%S} WEBHOST01 10.0.0.5 POST {app} - 10.0.0.9 {status} {10 + n}")
    (web / "u_ex261215.log").write_text("\n".join(rows) + "\n", encoding="utf-8")
    return gw, tmp_path / "svc", web


def run(tmp_path):
    gw, svc, web = write_logs(tmp_path)
    sources = [inv.read_source("gw", inv.expand(str(gw / "*.txt"))), inv.read_source("svc", inv.expand(str(svc))),
               inv.read_source("web", inv.expand(str(web / "*.log")))]
    return sources, ontology.analyse(sources)


def test_parsing_reads_each_shape_of_log(tmp_path):
    sources, _ = run(tmp_path)
    gw, svc, web = sources
    assert gw.files[0]["encoding"] == "cp950" and gw.files[0]["format"] == "text"
    assert gw.records == 100 and gw.multiline == 6                           # 例外的兩行併回那一筆
    assert gw.first == START and gw.with_ts == 100                           # 「下午 05:00:00」是 17 點
    assert svc.records == 94 and svc.first.date() == START.date()            # 日期從資料夾名稱來
    assert web.files[0]["format"] == "w3c" and web.records == 40
    assert set(web.apps) == {"appa", "appb"} and web.app_status["appb"]["5xx"] == 1
    assert gw.levels["error"] == 6


def test_roles_come_from_behaviour(tmp_path):
    sources, result = run(tmp_path)
    roles = result["roles"]
    assert roles[("gw", "LOT")][0] == "流程物件" and "svc.LOT" in roles[("gw", "LOT")][1]
    assert roles[("svc", "LOT")][0] == "流程物件"
    assert roles[("gw", "EQP")][0] == "資源"
    assert roles[("gw", "REQ")][0] == "請求／交易編號"
    assert roles[("gw", "Result")][0] == "狀態／列舉"
    assert roles[("web", "time-taken")][0] == "數值"


def test_same_entity_found_across_sources(tmp_path):
    _, result = run(tmp_path)
    lot_group = next(g for g in result["groups"] if ("gw", "LOT") in g)
    assert ("svc", "LOT") in lot_group
    assert not any(("gw", "EQP") in g for g in result["groups"])            # 機台只在 gw 出現，不跟別的欄位混在一起


def test_varying_word_in_templates_becomes_a_field(tmp_path):
    """CHKIN／CHKOUT 沒有 key、也不含數字：靠「幾個句型只差這一個字」認出它是一個欄位。"""
    sources, result = run(tmp_path)
    gw, svc = sources[0], sources[1]
    gw_slots = {name: set(gw.fields[name].values) for name in result["slots"]["gw"]}
    assert {"CHKIN", "CHKOUT"} in gw_slots.values()
    svc_slots = {name: set(svc.fields[name].values) for name in result["slots"]["svc"]}
    assert {"f_CHKIN", "f_CHKOUT"} in svc_slots.values()
    assert all(result["roles"][("gw", name)][0] == "動作／種類" for name in gw_slots)


def test_mentions_use_name_boundaries(tmp_path):
    """gw 的文字寫了 SvcCheck：svc 後面接大寫，算提到 svc。"""
    _, result = run(tmp_path)
    assert result["mentions"]["gw"]["svc"] == 100
    assert ontology.names_in("Message", {"mes": "x"}, "y") == []
    assert ontology.names_in("MESValidation", {"mes": "x"}, "y") == ["mes"]


def test_report_has_no_raw_values_unless_asked(tmp_path):
    sources, result = run(tmp_path)
    text = inv.render(sources, result, show_raw=False)
    for raw in ("AB100X", "TOOL01", "CHKIN", "WEBHOST01", "10.0.0.5", "/appa/", "權限要求失敗"):
        assert raw not in text
    assert "流程物件" in text and "資源" in text
    raw_text = inv.render(sources, result, show_raw=True)
    assert "CHKIN" in raw_text and "/appa/" in raw_text


def test_cli_writes_report(tmp_path):
    gw, svc, web = write_logs(tmp_path)
    out = tmp_path / "report.md"
    assert inv.main(["--source", f"gw={gw}", "--source", f"svc={svc}", "--source", f"web={web / '*.log'}", "--out", str(out)]) == 0
    assert out.read_text(encoding="utf-8").startswith("# 日誌盤點報告")


def test_timestamps():
    assert ontology.parse_stamp("2026/12/15 下午 11:16:09 x", None)[0] == datetime(2026, 12, 15, 23, 16, 9)
    assert ontology.parse_stamp("2026-12-15 12:05:01 AM x", None)[0] == datetime(2026, 12, 15, 0, 5, 1)
    assert ontology.parse_stamp("[2026-12-15T23:16:09.123] x", None)[0] == datetime(2026, 12, 15, 23, 16, 9, 123000)
    assert ontology.parse_stamp("12/15/2026 11:16:09 PM x", None)[0] == datetime(2026, 12, 15, 23, 16, 9)
    assert ontology.parse_stamp("   at Foo.Bar()", None) is None
    assert inv.day_from_path("D:/logs/svc/20261216/02.log") == datetime(2026, 12, 16)
    assert inv.day_from_path("u_ex261215.log") == datetime(2026, 12, 15)
