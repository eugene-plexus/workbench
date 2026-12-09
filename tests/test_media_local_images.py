"""A local image model's own settings and its progress (row 67a-3).

The gateway lists what a local engine takes (`image_local`); the Images
screen offers those settings behind an expert disclosure, sends them as
`x_eugene_plexus.image`, and shows the engine's progress while it works.
Every test here fails against Workbench before row 67a-3, which listed no
local settings, sent none and never streamed an image request.
"""

from __future__ import annotations

import json
import time
from typing import Any

from .conftest import LOCAL_IMAGE_MODEL, Browser, World


def _local(world: World) -> None:
    world.gateway.image_models.append(LOCAL_IMAGE_MODEL)


def _make(person: Browser, **fields: Any) -> dict[str, Any]:
    body = {"model": "sd-turbo", "prompt": "a red barn", **fields}
    made = person.post("/api/media/images", json=body)
    assert made.status_code == 201, made.text
    return dict(made.json())


def _wait(person: Browser, media_id: str, seconds: float = 15) -> dict[str, Any]:
    deadline = time.perf_counter() + seconds
    while time.perf_counter() < deadline:
        item = person.get(f"/api/media/{media_id}").json()
        if item["status"] != "running":
            return dict(item)
        time.sleep(0.05)
    raise AssertionError("the image request did not finish")


def test_a_local_model_lists_its_engines_settings(world: World) -> None:
    _local(world)
    ada = world.browser()
    ada.sign_in("p-ada")
    models = {m["id"]: m for m in ada.get("/api/media/doors").json()["doors"]["images"]["models"]}
    local, cloud = models["sd-turbo"], models["openrouter/flux"]
    assert local["streaming"] is True and local["local"] == {
        "defaults": {
            "negativePrompt": "",
            "steps": 4,
            "cfg": 1.0,
            "sampler": "euler_a",
            "scheduler": "discrete",
            "strength": 0.75,
            "width": 512,
            "height": 512,
        },
        "samplers": ["euler", "euler_a", "dpm++2m"],
        "schedulers": ["discrete", "karras"],
        "loras": True,
        "progress": True,
        "maxWidth": 2048,
        "maxHeight": 2048,
    }
    # A cloud model has no local settings: the page shows no disclosure.
    assert cloud["local"] is None and cloud["streaming"] is False


def test_the_settings_go_to_the_gateway_as_its_extension(world: World) -> None:
    _local(world)
    ada = world.browser()
    ada.sign_in("p-ada")
    settings = {
        "negativePrompt": "blurry",
        "steps": 6,
        "cfg": 2.5,
        "seed": 42,
        "sampler": "euler",
        "scheduler": "karras",
    }
    item = _wait(ada, _make(ada, local=settings)["id"])
    assert item["status"] == "done", item
    [door, sent] = world.gateway.image_requests[-1]
    assert door == "generations" and sent == {
        "model": "sd-turbo",
        "prompt": "a red barn",
        "x_eugene_plexus": {
            "image": {
                "negative_prompt": "blurry",
                "steps": 6,
                "cfg": 2.5,
                "seed": 42,
                "sampler": "euler",
                "scheduler": "karras",
            }
        },
    }, "no stream unless progress is asked"
    # Kept as asked, so "Edit and send" puts the settings back.
    assert item["request"]["local"] == settings


def test_an_empty_disclosure_sends_nothing_extra(world: World) -> None:
    _local(world)
    ada = world.browser()
    ada.sign_in("p-ada")
    _wait(ada, _make(ada, local={})["id"])
    assert "x_eugene_plexus" not in world.gateway.image_requests[-1][1]


def test_a_setting_out_of_range_is_refused_before_anything_is_sent(world: World) -> None:
    _local(world)
    ada = world.browser()
    ada.sign_in("p-ada")
    for bad in ({"seed": 2**32}, {"steps": 0}, {"sampler": "euler; rm"}, {"cfg": -1}):
        answer = ada.post(
            "/api/media/images", json={"model": "sd-turbo", "prompt": "x", "local": bad}
        )
        assert answer.status_code == 422, (bad, answer.text)
    assert world.gateway.image_requests == []


def test_progress_and_a_preview_reach_the_tab_while_the_engine_works(world: World) -> None:
    _local(world)
    ada = world.browser()
    ada.sign_in("p-ada")
    heard: list[dict[str, Any]] = []
    with ada.http.stream("GET", "/api/media/events", headers=ada.headers(), timeout=10) as stream:
        lines = stream.iter_lines()
        assert next(lines) == ": watching"
        made = _make(ada, local={"steps": 3}, progress=True)
        for line in lines:
            if line.startswith("data: "):
                event = json.loads(line[6:])
                heard.append(event)
                if event.get("type") == "media" and event["item"]["status"] != "running":
                    break
    [_door, sent] = world.gateway.image_requests[-1]
    assert sent["stream"] is True and sent["partial_images"] == 2
    assert sent["x_eugene_plexus"] == {"image": {"steps": 3, "progress": True}}
    steps = [
        (e["progress"]["step"], e["progress"]["steps"])
        for e in heard
        if e.get("type") == "progress" and e.get("progress")
    ]
    assert steps == [(1, 3), (2, 3), (3, 3)], heard
    previews = [e["preview"] for e in heard if e.get("type") == "progress" and e.get("preview")]
    assert len(previews) == 1 and previews[0].startswith("data:image/png;base64,")
    assert all(e["id"] == made["id"] for e in heard if e.get("type") == "progress")
    item = _wait(ada, made["id"])
    assert item["status"] == "done" and len(item["files"]) == 1
    assert item["served"]["driver"] == "sd-cpp" and item["served"]["requestId"].startswith("req-")
    assert item["units"]["images"] == 1


def test_a_stream_that_fails_after_progress_says_why(world: World) -> None:
    _local(world)
    world.gateway.image_stream_failure = "sd-server stopped: out of memory"
    ada = world.browser()
    ada.sign_in("p-ada")
    item = _wait(ada, _make(ada, progress=True)["id"])
    assert item["status"] == "failed" and item["files"] == []
    assert "sd-server stopped: out of memory" in item["error"]["message"]
