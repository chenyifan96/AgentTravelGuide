"""目的地与去过地点推断的单元测试（纯函数，不连库不调模型）。"""

from travel_guard.rules.destination import infer_destination, visited_places


def _it(*stops: tuple) -> dict:
    """每个元组是 (城市, 类型, 名称)，全部放在同一天。"""
    return {"days": [{"date": "2027-01-01", "stops": [
        {"city": c, "kind": k, "name": n} for c, k, n in stops]}]}


def test_destination_is_the_most_common_city():
    it = {"days": [
        {"stops": [{"city": "成都", "kind": "attraction", "name": "熊猫基地"},
                   {"city": "成都", "kind": "meal", "name": "火锅"}]},
        {"stops": [{"city": "成都", "kind": "attraction", "name": "人民公园"},
                   {"city": "上海", "kind": "attraction", "name": "外滩"}]},
    ]}
    assert infer_destination(it) == "成都"


def test_destination_tie_takes_the_first_seen():
    assert infer_destination(_it(("西安", "attraction", "a"), ("洛阳", "attraction", "b"))) == "西安"


def test_destination_normalizes_suffix_and_spaces():
    assert infer_destination(_it((" 上海市 ", "attraction", "外滩"))) == "上海"


def test_destination_absent_when_no_city():
    assert infer_destination(None) is None
    assert infer_destination({"days": []}) is None
    assert infer_destination(_it(("", "attraction", "没对齐的地点"))) is None


def test_visited_places_only_attractions_in_order_deduped():
    it = _it(("成都", "attraction", "熊猫基地"), ("成都", "meal", "火锅"), ("成都", "attraction", "人民公园"),
             ("成都", "hotel", "酒店"), ("成都", "station", "成都东站"), ("成都", "attraction", "熊猫基地"))
    assert visited_places(it) == ["熊猫基地", "人民公园"]


def test_visited_places_respects_limit():
    stops = [("北京", "attraction", f"景点{i}") for i in range(12)]
    assert len(visited_places(_it(*stops), limit=8)) == 8
