"""src/graph.py 的 access_calls（純函式）：存取日誌的來源位址只在對到唯一一個系統時才記成呼叫關係。"""
from __future__ import annotations

from src import graph


def test_access_logs_only_name_a_caller_when_the_source_address_belongs_to_exactly_one_service():
    owners = {"10.0.0.1": {"gw"}, "10.0.0.2": {"web", "api"}, "10.0.0.3": {"svc"}, "batch-01": {"batch"}}
    rows = {"svc": [{"client.address": "10.0.0.1:50211"}, {"client.address": "10.0.0.1"},   # gw → svc（同一條只記一次）
                    {"client.address": "10.0.0.2"},                                          # 一台主機兩個服務：分不出是誰
                    {"client.address": "10.0.0.3"},                                          # 自己（健康檢查）
                    {"client.address": "192.168.9.9"},                                       # 負載平衡器／使用者：對不到
                    {"client.address": "BATCH-01"},                                          # 寫主機名稱也對得到
                    {"message": "no address"}],
            "gw": [{"message": "no access log"}]}
    pairs, coverage = graph.access_calls(rows, owners, "client.address")
    assert pairs == [("gw", "svc"), ("batch", "svc")]
    assert coverage == {"svc": {"matched": 3, "self": 1, "ambiguous": 1, "no_owner": 1}}   # 沒有來源位址的列不算
