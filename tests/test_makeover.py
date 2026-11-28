"""AI room makeover (backend/roomedit.py): OpenAI's image model re-draws a room photo with our tiles.
OpenAI itself is replaced by a fake here, so the tests cost nothing and need no key."""
import base64
import io

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from backend import main, roomedit, visual

client = TestClient(main.app)
ME, OTHER = "USR-1111111111", "USR-2222222222"


def jpeg(w=1200, h=900, colour=(200, 190, 180)) -> bytes:
    b = io.BytesIO()
    Image.new("RGB", (w, h), colour).save(b, "JPEG")
    return b.getvalue()


class FakeOpenAI:
    def __init__(self, answers=None):
        self.calls, self.answers = [], list(answers or [])

    def __call__(self, files, data, timeout):
        self.calls.append({"files": files, "data": data})
        if self.answers:
            return self.answers.pop(0)
        w, h = map(int, data["size"].split("x"))
        return 200, {"data": [{"b64_json": base64.b64encode(jpeg(w, h, (90, 90, 90))).decode()}]}


@pytest.fixture(autouse=True)
def setup(tmp_path, monkeypatch):
    monkeypatch.setattr(visual, "STORE", tmp_path)
    visual.limiter._hits.clear()
    roomedit.limiter._hits.clear()
    roomedit._day.update(date=None, count=0)
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.delenv("OPENAI_IMAGE_MODEL", raising=False)
    fake = FakeOpenAI()
    monkeypatch.setattr(roomedit, "_post", fake)
    return fake


def upload(who=ME, w=1200, h=900) -> str:
    r = client.post("/api/v1/visual/photos", content=jpeg(w, h), headers={"Content-Type": "image/jpeg", "X-User-Id": who})
    assert r.status_code == 200
    return r.json()["id"]


def make(body, who=ME):
    return client.post("/api/v1/makeover", json=body, headers={"X-User-Id": who})


def test_status_lists_our_tiles_and_whether_it_is_on(monkeypatch):
    d = client.get("/api/v1/makeover").json()
    assert d["on"] is True and any(t["sku"] == "CN001" and "floor" in t["surfaces"] for t in d["tiles"])
    monkeypatch.delenv("OPENAI_API_KEY")
    assert client.get("/api/v1/makeover").json()["on"] is False


def test_our_tile_pictures_and_sizes_go_to_the_ai(setup):
    r = make({"photo_id": upload(), "floor": "CN001", "wall": "CN007"})
    assert r.status_code == 200, r.text
    d = r.json()
    call = setup.calls[0]
    assert [f[0] for f in call["files"]] == ["image[]"] * 3            # room + floor tile + wall tile
    p = call["data"]["prompt"]
    assert "Arctic Pearl" in p and "60 x 60 cm" in p and "Ivory Mist" in p and "30 x 60 cm" in p
    assert "Keep everything else exactly as it is" in p
    assert call["data"]["size"] == "1536x1024" and call["data"]["quality"] == "medium"
    assert call["data"]["model"] == "gpt-image-2"
    assert d["tiles"] == "Arctic Pearl floor and Ivory Mist walls"
    # before and after are the same size, so the slider lines up
    before = Image.open(visual.STORE / (d["before"].split("/")[-1]))
    after = Image.open(visual.STORE / (d["after"].split("/")[-1]))
    assert before.size == after.size == (1536, 1024) and d["width"] == 1536
    assert d["share_url"].endswith(d["after"])


def test_words_alone_are_enough(setup):
    r = make({"photo_id": upload(w=900, h=1200), "request": "paint the walls   light grey"})
    assert r.status_code == 200
    call = setup.calls[0]
    assert len(call["files"]) == 1 and call["data"]["size"] == "1024x1536"
    assert '"paint the walls light grey"' in call["data"]["prompt"]                 # demo mode: drawn as asked
    assert r.json()["products"] == []


def test_errors_name_the_field():
    pid = upload()
    assert make({"photo_id": pid}).json()["detail"] == {"field": "request", "message": "Pick a floor or wall tile, or write what you'd like to change."}
    assert make({"photo_id": pid, "floor": "CN007"}).json()["detail"]["field"] == "floor"   # a wall-only tile
    assert make({"photo_id": pid, "wall": "CN001"}).json()["detail"]["field"] == "wall"
    assert make({"photo_id": pid, "request": "ab"}).json()["detail"]["field"] == "request"
    assert make({"photo_id": pid, "floor": "CN001"}, who=OTHER).status_code == 403          # someone else's photo


def test_off_without_a_key(monkeypatch, setup):
    monkeypatch.delenv("OPENAI_API_KEY")
    r = make({"photo_id": upload(), "floor": "CN001"})
    assert r.status_code == 503 and r.json()["detail"]["field"] == "general" and not setup.calls


def test_falls_back_to_the_older_model_only_when_the_model_is_missing(monkeypatch):
    fake = FakeOpenAI([(404, {"error": {"message": "The model gpt-image-2 does not exist"}})])
    monkeypatch.setattr(roomedit, "_post", fake)
    r = make({"photo_id": upload(), "floor": "CN003"})
    assert r.status_code == 200 and r.json()["model"] == "gpt-image-1.5"
    assert [c["data"]["model"] for c in fake.calls] == ["gpt-image-2", "gpt-image-1.5"]
    bad = FakeOpenAI([(401, {"error": {"message": "Incorrect API key"}})])
    monkeypatch.setattr(roomedit, "_post", bad)
    roomedit.limiter._hits.clear()
    r = make({"photo_id": upload(), "floor": "CN003"})
    assert r.status_code == 502 and "key is not valid" in r.json()["detail"]["message"] and len(bad.calls) == 1


def test_daily_cap_protects_the_bill(monkeypatch):
    monkeypatch.setenv("OPENAI_DAILY_IMAGES", "1")
    pid = upload()
    assert make({"photo_id": pid, "floor": "CN001"}).status_code == 200
    roomedit.limiter._hits.clear()
    r = make({"photo_id": pid, "floor": "CN002"})
    assert r.status_code == 429 and "used up" in r.json()["detail"]["message"]


def test_page_is_served():
    r = client.get("/makeover")
    assert r.status_code == 200 and "AI ROOM MAKEOVER" in r.text


def test_all_nine_sample_rooms_are_offered():
    page = client.get("/makeover").text
    for f in ("vis_living", "vis_tvroom", "vis_bedroom", "vis_kitchen", "vis_bathroom", "vis_spa", "vis_office",
              "vis_terrace", "showroom_lounge"):
        assert f'"{f}"' in page and (visual.ROOT / "images" / f"{f}.jpg").exists()


def test_a_view_from_a_360_or_3d_room_is_turned_into_a_real_photo(setup):
    r = make({"photo_id": upload(w=1600, h=900), "floor": "CN006", "source": "view"})
    assert r.status_code == 200
    p = setup.calls[0]["data"]["prompt"]
    assert p.startswith("The first image is one view inside a computer-made 3D model") and "Royal Calacatta" in p
    assert make({"photo_id": upload(), "floor": "CN006", "source": "video"}).status_code == 422


def test_a_visualiser_mockup_keeps_the_chosen_tiles_and_the_room(setup):
    """Old visualiser: the AI gets the picture with the tiles already laid and only makes it look real."""
    r = make({"photo_id": upload(w=1600, h=1000), "floor": "CN006", "wall": "CN008", "source": "mockup"})
    assert r.status_code == 200 and r.json()["before"] and r.json()["after"]
    call = setup.calls[0]
    p = call["data"]["prompt"]
    assert p.startswith("The first image is a preview of a real room") and "Keep them exactly as laid" in p
    assert "FLOOR" in p and "WALLS" in p and "Do not add, remove or move anything" in p
    assert len([f for f in call["files"] if f[0] == "image[]"]) == 3            # the mockup + both tile close-ups


# ------------------------------------------------------------------ only things we sell
def check(body, who=ME):
    return client.post("/api/v1/makeover/check", json=body, headers={"X-User-Id": who})


@pytest.fixture
def rules(monkeypatch):
    monkeypatch.setenv("MAKEOVER_READER", "rules")          # the keyword reader: no LLM needed in tests


def test_our_tiles_are_used_and_the_rest_is_labelled_not_offered(setup, rules):
    words = "I want the wall to be decored with dark wood with lights"
    r = make({"photo_id": upload(), "floor": "CN009", "request": words})
    assert r.status_code == 200, r.text
    p = setup.calls[0]["data"]["prompt"]
    assert "Terra Rustic" in p and words in p                                       # nothing is refused
    d = r.json()
    assert [x["sku"] for x in d["products"]] == ["CN009", "CN016"] and d["products"][0]["price"] > 0   # dark wood = Ebony Walnut
    off = [n["text"] for n in d["notes"] if n["kind"] == "not_offered"]
    assert any("Lights" in t and "don't offer" in t for t in off)


def test_check_uses_our_tiles_and_labels_the_rest(rules):
    assert check({"request": "Dark wood-look floor"}).json()["floor"] == "CN016"            # Ebony Walnut
    assert check({"request": "light oak wood floor"}).json()["floor"] == "CN003"
    assert check({"request": "dark wood on the walls"}).json()["wall"] == "CN016"
    d = check({"request": "marble floor and subway tiles on the wall"}).json()
    assert (d["floor"], d["wall"]) == ("CN006", "CN010")
    d = check({"request": "green carpet floor"}).json()
    miss = d["lines"][0]
    assert d["floor"] is None and miss["kind"] == "not_offered" and miss["suggest"] and "don't offer" in miss["text"]
    d = check({"floor": "CN001", "request": "dark wood floor"}).json()               # the picked tile wins
    assert d["floor"] == "CN001" and d["lines"][-1]["kind"] == "note"
    d = check({"request": "add a sofa and plants"}).json()
    assert [l["kind"] for l in d["lines"]] == ["not_offered", "not_offered"]
    assert check({"floor": "CN007"}).json()["detail"]["field"] == "floor"


def test_the_llm_reader_can_only_pick_tiles_that_fit(monkeypatch):
    from backend import makeover_plan as mp
    monkeypatch.setattr(mp, "_llm_on", lambda: True)
    monkeypatch.setattr(mp, "read_llm", lambda text: mp.Reading(asks=[
        mp.Ask(asked="oak walls", kind="tile", surface="wall", sku="CN003", match="same"),   # floor-only tile
        mp.Ask(asked="made-up", kind="tile", surface="floor", sku="XX999", match="same")]))
    mp._cache.clear()
    p = mp.make_plan("anything at all")
    assert p.floor is None and p.wall is None
    assert [l.kind for l in p.lines] == ["not_offered", "not_offered"]
