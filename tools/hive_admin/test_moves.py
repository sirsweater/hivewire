#!/usr/bin/env python3
"""Offline test: a node moved to a different plant starts a new record (hive_admin.Store floors, Rollup.series, App.move_node, the CSV export).

A real throwaway database with readings from the old plant and the new, then every way the admin reads them back, before and after the move, after
a restart, for a node that never moved (it must not change), and for the failure paths (a restart with no config, a move twice, a bad id).

    python tools/hive_admin/test_moves.py
"""
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import hive_admin as H  # noqa: E402
import rollup as R  # noqa: E402

failed = 0


def check(cond, msg, detail=None):
    global failed
    if cond:
        print("ok: " + msg)
    else:
        failed += 1
        print("FAIL: %s %s" % (msg, "" if detail is None else detail))


tmp = tempfile.mkdtemp()
T0 = 1_800_000_000                     # the old plant: T0 .. T0+3h, then the move, then the new plant
MOVE = T0 + 3 * 3600
store = H.Store(os.path.join(tmp, "hive.db"))
rows = []
for node in (7, 8):                    # node 7 will move; node 8 never does
    for i in range(36):                # old plant: every 5 min for 3 h, soil 20
        rows.append((T0 + i * 300, node, 3, 20))
    for i in range(12):                # new plant: every 5 min for an hour, soil 60
        rows.append((MOVE + i * 300, node, 3, 60))
store.add_readings(rows)
end = MOVE + 3600


def vals(pts):
    return sorted({v for _, v in pts})


# --- before any move everything is visible -----------------------------------------------------------------
check(len(store.series(7, 3, 0, end)) == 48 and vals(store.series(7, 3, 0, end)) == [20, 60], "before a move the whole history is there")
check(store.floor(7) == 0 and store.floor(8) == 0, "no floor yet")

# --- the move ---------------------------------------------------------------------------------------------------
cfg = H.Config(os.path.join(tmp, "config.json"))
cfg.set_node(7, {"name": "Window", "notes": "cactus pot", "grow_stage": {"stage": "seedling"}, "soil_fc": 61.5})


class FakeApp:
    PLANT_SETTINGS = H.App.PLANT_SETTINGS
    move_node = H.App.move_node


app = FakeApp()
app.cfg, app.store = cfg, store
r = app.move_node(7, "  strawberry  ", ts=MOVE)
check(r["plant"] == "strawberry" and r["since"] == MOVE, "move_node tidies the name and stamps the move", r)
check(sorted(r["still_set"]) == ["grow_stage", "notes", "soil_fc"], "settings that belong to the old plant are reported, not changed", r["still_set"])
check(cfg.node(7).get("grow_stage") == {"stage": "seedling"} and cfg.node(7).get("soil_fc") == 61.5, "...and really are left alone")
check(cfg.node(7)["plant"] == "strawberry" and cfg.node(7)["plant_since"] == MOVE, "the node's config holds the plant and the date")
check(any("moved to strawberry" in e["text"] for e in store.events(20) if e["kind"] == "note"), "a note marker says where it moved")

# every read path now starts at the move for node 7 and is unchanged for node 8
check(vals(store.series(7, 3, 0, end)) == [60] and len(store.series(7, 3, 0, end)) == 12, "series: only the new plant's readings", store.series(7, 3, 0, end)[:3])
check(len(store.series(8, 3, 0, end)) == 48, "series: a node that never moved is unchanged")
check(store.series(7, 3, T0, MOVE - 1) == [], "series: a window wholly before the move is empty")
check(store.state_at(7, MOVE - 10) == {}, "state_at: nothing in force from before the move")
check(store.state_at(7, MOVE + 1) == {3: 60}, "state_at: the new plant's value after it", store.state_at(7, MOVE + 1))
check(store.state_at(8, MOVE - 10) == {3: 20}, "state_at: unchanged for the other node")
check(store.last_before(7, 3, MOVE) is None, "last_before: nothing before the move")
check(store.last_before(7, 3, MOVE + 1000)[1] == 60, "last_before: the new plant's last value")
check(len(store.rows_since(7, 0, end)) == 12, "rows_since (what uploads send): only the new plant", len(store.rows_since(7, 0, end)))
check(len(store.rows_since(8, 0, end)) == 48, "rows_since: unchanged for the other node")
ext = store.raw_extremes(7, 3, 0, held_s=60)
check(ext["min"]["value"] == 60 and ext["max"]["value"] == 60, "raw_extremes (calibration): the new plant only", ext)
check(store.latest(7) == {3: 60}, "latest: the current reading is untouched")

# the summaries
roll = R.Rollup(store, lambda n: {3: "mean"}, lambda n, s, v: True)
roll.roll_hours(now_ts=end + 7200, max_hours=24)
hours7 = roll.series(7, 3, 0, end + 7200)
hours8 = roll.series(8, 3, 0, end + 7200)
check(hours7 and all(h[0] >= MOVE - 3599 for h in hours7), "rollup.series: no hour from before the move", [h[0] - MOVE for h in hours7][:4])
check(len(hours8) > len(hours7), "rollup.series: the other node keeps its whole history", (len(hours7), len(hours8)))
check(all(abs(h[3] - 60) < 1e-6 for h in hours7 if h[0] >= MOVE), "rollup.series: the new plant's hours hold the new plant's values")

# the export
class Req:
    pass
exp_app = Req()
exp_app.store, exp_app.cfg = store, cfg
exp_app.kind_of = lambda n, slots: ""
exp_app.kinds = {}
import io
h = H.Handler.__new__(H.Handler)
h.app = exp_app
h.known_slots = lambda node: [3]
h.send_response = h.send_header = h.end_headers = lambda *a, **k: None
h.wfile = io.BytesIO()
H.Handler.export(h, {"from": "0", "to": str(end)})
lines = [l for l in h.wfile.getvalue().decode().splitlines() if l and not l.startswith("time,")]
check(sum(1 for l in lines if ",7," in l) == 12 and sum(1 for l in lines if ",8," in l) == 48, "export: a moved node's file starts at the move, the other's does not", (len(lines)))

# --- a restart keeps the floor; failure paths --------------------------------------------------------------
store2 = H.Store(os.path.join(tmp, "hive.db"))
check(store2.floor(7) == 0, "a fresh Store knows no floors until they are restored")
H.restore_floors(cfg, store2)
check(store2.floor(7) == MOVE and store2.floor(8) == 0, "restore_floors: a restart keeps the move")
check(vals(store2.series(7, 3, 0, end)) == [60], "...and the history still starts there after a restart")
cfg_empty = H.Config(os.path.join(tmp, "none.json"))
H.restore_floors(cfg_empty, H.Store(os.path.join(tmp, "x.db")))
check(True, "restore_floors with no nodes configured is harmless")
r2 = app.move_node(7, "", ts=MOVE + 1800)
check(r2["plant"] == "" and store.floor(7) == MOVE + 1800 and r2["was"] == "strawberry", "a second move (no name given) moves the floor on", r2)
check(len(store.series(7, 3, 0, end)) == 6, "...so only readings after the second move remain", len(store.series(7, 3, 0, end)))
check(cfg.node(7).get("plant") is None, "an empty plant name clears the name")
store.set_floor(7, 0)
check(len(store.series(7, 3, 0, end)) == 48, "clearing the floor shows the (still stored) history again: nothing was deleted")
try:
    app.move_node("abc")
    check(False, "a bad node id is rejected")
except ValueError:
    check(True, "a bad node id is rejected")

print("\n%s" % ("%d failure(s)" % failed if failed else "moves: all checks passed"))
sys.exit(1 if failed else 0)
