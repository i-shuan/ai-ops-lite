"""同輪防風暴（IPO-spec 第 9.11 節 D，R2 唯一例外）：同一輪裡，系統全被另一張事故的陪查範圍涵蓋的事故，附掛過去、不另外分析。
只決定要不要分析：事故照樣各自一張（failing_links 不變）、告警不丟、註記照寫。附掛記在事故上（attached_to），
成員變了或附掛的那張結案就解除、照常分析。

世界：service graph 上 amhs-mcs 呼叫 mq-broker（有失敗）、cim-eap 呼叫 mq-broker（沒有失敗）。三個都在告警 →
amhs-mcs＋mq-broker 併成一張；cim-eap 自己一張，但它是那張的一跳鄰居。"""
from __future__ import annotations

import json
from dataclasses import replace

import httpx

from src import db as dbmod
from tests.test_main import LLM_ANSWER, rows, world  # noqa: F401（fixture）
from tests.test_service_graph import alert_for

HUB = [("cim-eap", "mq-broker", 50, 0), ("amhs-mcs", "mq-broker", 50, 7)]


def by_services(w):
    return {tuple(json.loads(i["services"])): i for i in rows(w, dbmod.incidents)}


def storm(w):
    w.fake.service_graph = list(HUB)
    w.receive("firing_mq", "firing_cim", "firing_amhs")
    return w.run(64)


def test_a_connected_storm_is_analyzed_once_and_the_covered_incident_is_attached_not_merged(world):
    w = world
    out = storm(w)
    got = by_services(w)
    main, cim = got[("amhs-mcs", "mq-broker")], got[("cim-eap",)]
    assert out["open_incidents"] == 2                                   # 不合併（R2）
    assert len(w.llm_calls) == 1 and main["analyzed"] and not cim["analyzed"]
    assert cim["attached_to"] == main["uid"] and main["attached_to"] is None
    assert cim["summary"].startswith("[未經分析] 已納入同一輪事故") and cim["annotation_id"]   # 註記照寫、告警不丟


def test_an_attached_incident_is_not_analyzed_again_next_round(world):
    w = world
    storm(w)
    w.run(124)
    w.run(184)
    assert len(w.llm_calls) == 1 and by_services(w)[("cim-eap",)]["attached_to"]


def test_a_new_member_releases_the_attachment_and_it_gets_its_own_analysis(world):
    w = world
    storm(w)
    alert_for(w, "cim-eap", "fp-cim-2")                                # cim-eap 多一條規則響：成員變了
    w.run(124)
    cim = by_services(w)[("cim-eap",)]
    assert cim["attached_to"] is None and cim["analyzed"] and len(w.llm_calls) == 2


def test_partly_covered_incidents_are_analyzed_as_usual(world):
    """只要有一個系統沒被涵蓋就照常分析：陪查上限 1，誰先分析都只涵蓋對方的一個系統。"""
    w = world
    settings = replace(w.settings, evidence=replace(w.settings.evidence, max_neighbors=1))
    w.fake.service_graph = list(HUB) + [("cim-eap", "xyz-svc", 50, 9)]   # cim-eap 呼叫 xyz-svc 有失敗：這兩個併成一張
    w.receive("firing_mq", "firing_cim", "firing_amhs")
    alert_for(w, "xyz-svc", "fp-xyz")
    w.run(64, settings=settings)
    got = by_services(w)
    assert sorted(got) == [("amhs-mcs", "mq-broker"), ("cim-eap", "xyz-svc")]
    assert len(w.llm_calls) == 2 and not any(i["attached_to"] for i in got.values())


def test_nothing_is_attached_to_an_incident_whose_analysis_failed(world):
    """主事故的 LLM 沒成功，它的陪查不算數：被它涵蓋的事故照常分析（不然兩張都沒有分析）。"""
    w = world
    calls = []

    def first_fails(request):
        calls.append(json.loads(request.content))
        if len(calls) == 1:
            return httpx.Response(500, json={"error": "down"})
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(
            {**LLM_ANSWER, "summary": "mq-broker 佇列積壓可能是源頭", "ids": []}, ensure_ascii=False)}}]})

    w.fake.service_graph = list(HUB)
    w.receive("firing_mq", "firing_cim", "firing_amhs")
    w.run(64, llm=httpx.MockTransport(first_fails))
    assert not any(i["attached_to"] for i in by_services(w).values())
    assert len(calls) >= 2


def test_when_the_host_incident_closes_the_attached_one_gets_its_own_analysis(world):
    w = world
    storm(w)
    w.receive("resolved_amhs", "resolved_mq")                          # 主事故的告警都恢復，cim-eap 還在響
    w.run(124)
    w.run(124 + w.settings.close_after_seconds + 60)                  # 主事故結案
    got = by_services(w)
    assert got[("amhs-mcs", "mq-broker")]["status"] == "closed"
    cim = got[("cim-eap",)]
    assert cim["status"] == "open" and cim["attached_to"] is None and cim["analyzed"] and len(w.llm_calls) == 2
