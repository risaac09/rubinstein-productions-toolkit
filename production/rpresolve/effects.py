"""
effects: the effects on timeline items, behind the MCP tools item_effects (read) and
item_effect_set (write), with the Resolve 21.2 scripting calls Resolve.GetEffectsList,
TimelineItem.AddEffect and GetEffects, and the Effect class (GetInfo, GetIsEnabled,
SetIsEnabled, GetIndex, SetIndex).

Measured on Resolve Studio 21.2.2 on 2026-12-25 (resolve-traps.md T69): AddEffect answers
False and adds nothing on a timeline that is not current; with its timeline current it adds
the effect, and GetEffects lists it at once. Ids are paths such as
"Resolve FX/Resolve FX Color/Dehaze", and an effect applied by hand is listed too. So every
write here makes the timeline current first and puts the UI back. SetIsEnabled and SetIndex
are not run live, and neither is whether they need it. Every write is read back through a
fresh GetEffects. That read decides whether a write took; what the call answered is only
reported beside it. A list that cannot be read is kept apart from an empty one, and no write
is planned on it.

Left out on purpose: TimelineItem.DeleteEffects (there is no remove action), and effect
settings. The Effect class has no setter for an OFX or audio effect's parameters, so an
added effect has its default settings and its settings are a screen step. The frozen
apply_effect tool is a different thing: it builds Fusion macros (cmd_effect).

The write keeps gradewrite's plan, snapshot, UI restore and leak check, with the effect
lists as what is compared.
"""

from rpresolve import api, snapshot
from rpresolve.gradewrite import _open, _out, _write
from rpresolve.workflows import Refused, _media_id, plan_sha

CATEGORIES = ("fusion", "ofx", "audio")
ACTIONS = ("add", "enable", "disable", "move")


def _live(item, category):
    """[(Effect, {category, index, id, name, enabled})] as GetEffects(category) lists them;
    index is Effect.GetIndex, 1-based within the category. None when GetEffects answers no
    list (the call failed or is missing): the effects were not read, and that is kept apart
    from an item with none."""
    got = api._safe_call(item, "GetEffects", category)
    if not isinstance(got, (list, tuple)):
        return None
    out = []
    for e in got:
        info = api._safe_call(e, "GetInfo")
        info = info if isinstance(info, dict) else {}
        out.append((e, {"category": category, "index": api._safe_call(e, "GetIndex"),
                        "id": info.get("id"), "name": info.get("name"),
                        "enabled": api._safe_call(e, "GetIsEnabled")}))
    return out


def _readable(item, n, category):
    """_live for a write, which rests on this read. Refused where GetEffects answers no list
    or an effect reads no id or no index number: item n could carry an effect this code
    does not see, and no change could be read back."""
    live = _live(item, category)
    if live is None or any(r["id"] is None or not isinstance(r["index"], (int, float))
                           for _, r in live):
        raise Refused(f"item {n}: this build does not read its {category} effects (GetEffects "
                      "answered no list, or an effect reads no id or index), so no change to "
                      "them can be planned or read back; look at the item in Resolve (a call "
                      "that names a category reads only that one)")
    return live


def read_effects(item, categories=CATEGORIES):
    """{category: [{index, id, name, enabled}]} for one timeline item. A category is None
    where GetEffects answered no list: not read, where [] is read and empty."""
    lists = {c: _live(item, c) for c in categories}
    return {c: live and [{k: v for k, v in row.items() if k != "category"} for _, row in live]
            for c, live in lists.items()}


def catalog(resolve, media_type="video"):
    """[{category, id, name}]: the effects Resolve.GetEffectsList offers for a media type."""
    return [{k: e.get(k) for k in ("category", "id", "name")}
            for e in api._safe_call(resolve, "GetEffectsList", media_type) or []
            if isinstance(e, dict)]


def _sig(item):
    """What an effect leak would change: every effect's place, id and enabled state."""
    return repr(read_effects(item))


def _select(item, n, category, effect_id, index):
    """[(Effect, row)] the call names on item n: every effect with the id (in one category,
    or in all three), or the one at a category's index. Refused when there is none, or
    when a category it looks in cannot be read."""
    live = [pair for c in ([category] if category else CATEGORIES)
            for pair in _readable(item, n, c)]
    if effect_id is not None:
        found = [p for p in live if p[1]["id"] == effect_id]
        missing = f"no {category + ' ' if category else ''}effect with id '{effect_id}'"
    else:
        found = [p for p in live if p[1]["index"] == index]
        missing = f"no {category} effect at index {index}"
    if not found:
        raise Refused(f"item {n} has {missing} (it has {len(live)}); item_effects lists them")
    return found


def effect_set(resolve, project_name, timeline, action, items, track=1, category=None,
               effect_id=None, index=None, to_index=None, dry_run=False, project_id=None,
               check_cancel=None, expect_sha=None):
    """One of, on named items of one video track: add (the effect `effect_id` of `category`,
    which Resolve.GetEffectsList('video') must list), enable, disable (the effects named by
    `effect_id`, or the one at `category` and `index`), move (that one effect to `to_index`
    within its category). Indexes are 1-based. Each write is read back through a fresh
    GetEffects, and that read decides ok; the call's own answer is in the detail as
    `returned`. The timeline is made current for the writes and the UI is put back (T69); the
    item and its effects are fetched again there, and an add is not made on an item whose
    effects then read differently from the plan. A move is checked against the category's
    whole id order (`want` in the plan). Refused: an id GetEffectsList does not list, an
    effect the item does not carry, effects that cannot be read, a move that names more than
    one effect or a to_index past the category's count. An item already in the asked state
    writes nothing. There is no remove, so an add that does not read back says to look at the
    item before any retry."""
    if action not in ACTIONS:
        raise Refused(f"action must be one of {', '.join(ACTIONS)}")
    if action == "add":
        if not (category and effect_id) or index is not None or to_index is not None:
            raise Refused("add takes category and effect_id (from GetEffectsList), no index")
    else:
        if (effect_id is None) == (index is None) or (index is not None and not category):
            raise Refused(f"{action} names the effect by effect_id, or by category and index")
        if (action == "move") != (to_index is not None):
            raise Refused("move needs to_index, and only move takes it")
    pm, project, pin, tl, all_items = _open(resolve, project_name, project_id, timeline, track,
                                            list(items), f"{action} an effect")
    policy = snapshot.not_auto(tl.GetName(), "the effect change")
    listed = None
    if action == "add":
        offered = catalog(resolve)
        listed = next((e for e in offered if (e["category"], e["id"]) == (category, effect_id)),
                      None)
        if not listed:
            raise Refused(f"GetEffectsList lists no {category} effect with id '{effect_id}' "
                          f"among its {len(offered)} for a video item; item_effects with "
                          "catalog true lists them")
    want = action == "enable"
    targets, unchanged = [], []
    for n in sorted(items):
        it = all_items[n - 1]
        row = {"index": n, "name": it.GetName(), "media_id": _media_id(it)}
        if action == "add":
            row["current"] = [r["id"] for _, r in _readable(it, n, category)]
            done, why = effect_id in row["current"], "the item already carries this effect"
        else:
            found = _select(it, n, category, effect_id, index)
            if action == "move":
                if len(found) != 1:
                    raise Refused(f"item {n} carries {len(found)} effects with id "
                                  f"'{effect_id}'; name one by category and index")
                cat = found[0][1]["category"]
                now = sorted((r for _, r in _readable(it, n, cat)), key=lambda r: r["index"])
                count = len(now)
                if to_index > count:
                    raise Refused(f"item {n} has {count} {cat} effect(s); to_index is from 1 "
                                  f"to {count}")
                # shortcut: the order is compared by id, so two effects with the same id
                # read the same in either order; compare a setting once the API reads one.
                row["want"] = [r["id"] for r in now]
                row["want"].insert(to_index - 1, row["want"].pop(
                    [r["index"] for r in now].index(found[0][1]["index"])))
                todo, why = found, "the effect is already at that index"
                done = found[0][1]["index"] == to_index
            else:
                todo = [p for p in found if p[1]["enabled"] is not want]
                done, why = not todo, f"already {action}d"
            row["effects"] = [r for _, r in (found if done else todo)]
        if done:
            unchanged.append({**row, "why": why})
        else:
            targets.append(row)
    sha = plan_sha("item_effect_set", pin.unique_id, tl.GetUniqueId(), track, action, category,
                   effect_id, index, to_index,
                   [(t["index"], t["name"], t.get("current"), t.get("effects"),
                     t.get("want")) for t in targets])
    out = _out(pin, tl, track, targets, unchanged, [], sha, dry_run, policy)
    out["action"] = action
    if listed:
        out["effect"] = listed
    if dry_run or not targets:
        return out
    if expect_sha and expect_sha != sha:
        raise Refused("the plan changed since the dry run; run the dry run again")

    def one(it, t):
        if action == "add":
            now = read_effects(it, [category])[category]
            if now is None or [r["id"] for r in now] != t["current"]:
                return False, {"read_back": now, "returned": None, "not_written":
                               f"with '{tl.GetName()}' current the item's {category} effects "
                               "read differently from the plan, so nothing was added; look at "
                               "the item in Resolve and run the dry run again"}
            said = bool(it.AddEffect(category, effect_id))
            back = read_effects(it, [category])[category]
            grew = None if back is None else len(back) - len(t["current"])
            ok = grew == 1 and sum(r["id"] == effect_id for r in back) == 1
            detail = {"read_back": back, "returned": said}
            if not ok and (said or grew != 0):  # AddEffect is not idempotent, nothing removes
                detail["before_any_retry"] = (
                    (f"an effect was added (the category grew by {grew})" if (grew or 0) > 0
                     else "an effect may have been added") +
                    f", and '{effect_id}' does not read back once: look at the item in "
                    "Resolve first, since a retry adds another copy")
            return ok, detail
        cats = sorted({r["category"] for r in t["effects"]})
        todo = [e for c in cats for e, r in _live(it, c) or []
                if any((r["category"], r["index"], r["id"]) ==
                       (w["category"], w["index"], w["id"]) for w in t["effects"])]
        said = [e.SetIndex(to_index) if action == "move" else e.SetIsEnabled(want) for e in todo]
        back = read_effects(it, cats)
        if action == "move":
            rows = back[t["effects"][0]["category"]] or []
            ok = (len(rows) == len(t["want"])
                  and {r["index"]: r["id"] for r in rows} == dict(enumerate(t["want"], 1)))
        else:
            ok = all(any((r["index"], r["id"], r["enabled"]) == (w["index"], w["id"], want)
                         for r in back[w["category"]] or []) for w in t["effects"])
        return ok, {"read_back": back, "returned": said}

    return _write(resolve, project, pm, pin, tl, all_items, targets, out, check_cancel, policy,
                  one, sig=_sig, current=True)
