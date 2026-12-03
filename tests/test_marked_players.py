"""Human roster identity on an arrow, work filters and immutable export attribution."""

from uuid import uuid4

from test_highlight_api import playlist, wait_for_job

MARK = {"at_seconds": 0.5, "x": 0.4, "y": 0.6, "direction": "up"}


def edit(client, clip, **fields):
    response = client.patch(f"/api/clips/{clip['id']}", json={"version": clip["version"], **fields})
    assert response.status_code == 200, response.text
    return response.json()


def test_marker_identity_filters_and_historical_restore(client, import_clip):
    clip = import_clip(client)
    url = "/api/clips/" + clip["id"]
    player = client.post("/api/players", json={"name": "Example passer", "position": "QB"}).json()
    other = client.post("/api/players", json={"name": "Example receiver", "position": "WR"}).json()
    cut = client.post(
        f"/api/study/clips/{clip['id']}/views",
        json={
            "version": clip["version"],
            "title": "Second cut",
            "start_seconds": 0,
            "end_seconds": 1,
        },
    ).json()
    assert cut["arrow_status"] == clip["arrow_status"] == "needs_arrow"
    invalid = {**MARK, "player_id": str(uuid4())}
    assert client.patch(url, json={"version": 1, "highlight_marker": invalid}).status_code == 404
    anonymous = edit(client, clip, highlight_marker=MARK, player_ids=[other["id"]])
    assert anonymous["highlight_marker"] == MARK and anonymous["arrow_status"] == "unassigned"
    named = edit(client, anonymous, highlight_marker={**MARK, "player_id": player["id"]})
    assert set(named["player_ids"]) == {other["id"], player["id"]}
    assert named["highlight_marker"]["player_id"] == player["id"]
    assert named["arrow_status"] == "identified"
    assert client.get("/api/clips", params={"marked_position": "WR"}).json()["total"] == 0
    filters = {
        "marked_position": " qb ",
        "marked_player_id": player["id"],
        "arrow_status": "identified",
    }
    page = client.get("/api/clips", params={**filters, "offset": 1, "limit": 1}).json()
    assert page["total"] == 1 and not page["items"]
    search = client.post(
        "/api/study/searches", json={"title": "Identified passers", "filters": filters}
    )
    assert search.status_code == 201, search.text
    results = f"/api/study/searches/{search.json()['id']}/results"
    assert client.get(results).json()["items"][0]["id"] == clip["id"]
    # Existing clients may omit the new identity in an otherwise identical full-form save.
    compatible = edit(client, named, description="Follow-up", highlight_marker=MARK)
    assert compatible["highlight_marker"] == named["highlight_marker"]
    outside = edit(client, compatible, end_seconds=MARK["at_seconds"])
    assert outside["arrow_status"] == "outside_trim"
    assert client.get(results).json()["total"] == 0
    assert (
        client.get("/api/clips", params={**filters, "arrow_status": "outside_trim"}).json()["total"]
        == 1
    )
    restored = client.post(
        url + "/restore",
        json={"version": anonymous["version"], "current_version": outside["version"]},
    ).json()
    assert restored["highlight_marker"] == MARK and restored["arrow_status"] == "unassigned"
    assert restored["source_sha256"] == cut["source_sha256"]
    assert (
        client.get("/api/clips", params={"arrow_status": "needs_arrow"}).json()["items"][0]["id"]
        == cut["id"]
    )
    for key, bad in (("arrow_status", "guessed"), ("marked_player_id", "everyone")):
        assert client.get("/api/clips", params={key: bad}).status_code == 422


def test_removing_a_marked_player_keeps_the_arrow_and_batch_undo_restores_identity(
    client, import_clip
):
    clip = import_clip(client)
    player_id = client.post("/api/players", json={"name": "Passer"}).json()["id"]
    linked = edit(client, clip, highlight_marker={**MARK, "player_id": player_id})
    batch = {
        "changes": {"player_ids": []},
        "clips": [{"clip_id": clip["id"], "version": linked["version"]}],
    }
    preview = client.post("/api/study/batches/preview", json=batch).json()
    assert preview["clips"][0]["after"] == {"player_ids": [], "highlight_marker": MARK}
    receipt = client.post(
        "/api/study/batches", json={**batch, "preview_token": preview["preview_token"]}
    ).json()
    url = "/api/clips/" + clip["id"]
    unlinked = client.get(url).json()
    assert unlinked["arrow_status"] == "unassigned" and unlinked["player_ids"] == []
    assert unlinked["highlight_marker"] == MARK
    assert client.post(f"/api/study/batches/{receipt['id']}/undo", json={}).status_code == 200
    restored = client.get(url).json()
    assert restored["highlight_marker"] == linked["highlight_marker"]
    assert restored["player_ids"] == [player_id]
    detached = edit(client, restored, highlight_marker={**MARK, "player_id": None})
    assert detached["arrow_status"] == "unassigned" and detached["player_ids"] == [player_id]


def test_highlight_freezes_the_human_identity_and_roster_metadata(client, import_clip):
    clip = import_clip(client)
    profile = {
        "name": "Example passer",
        "jersey": "12",
        "position": "QB",
        "stat_line": "Week 1: 10/14",
    }
    player = client.post("/api/players", json=profile).json()
    marked = edit(client, clip, highlight_marker={**MARK, "player_id": player["id"]})
    jobs = client.app.state.work
    jobs.stop()
    queued = client.post(playlist(client, [clip["id"]]) + "/exports").json()
    expected = {"id": player["id"], **profile}
    assert queued["snapshot"]["segments"][0]["marked_player"] == expected
    edit(client, marked, highlight_marker=None)
    revised = client.patch(
        f"/api/players/{player['id']}",
        json={"version": player["version"], "jersey": "14", "stat_line": ""},
    )
    assert revised.status_code == 200, revised.text
    jobs.run_once()
    job = wait_for_job(client, queued["id"])
    assert job["status"] == "complete", job["error"]
    segment = job["result"]["manifest"]["segments"][0]
    assert segment["marked_player"] == expected
    assert (
        segment["arrow_freeze"]["player_id"]
        == segment["highlight_marker"]["player_id"]
        == player["id"]
    )
    assert segment["clip_id"] == clip["id"] and segment["source_sha256"] == clip["source_sha256"]
