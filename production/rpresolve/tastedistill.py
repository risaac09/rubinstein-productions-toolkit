"""
Distil the review log (<project>/review/events.jsonl) into a taste profile.
Standard library only. See production/media-review-loop.md, "Recording the answers".

A question is the line's optional `question` key (warmth, skin, contrast, ...),
else its `step`; a line with a `noise_type` is a separate question per type,
never pooled. The direction an answer prefers is what the chosen label stood for
in `options` (a non-label choice such as `none` stands for itself). A line with
no choice (a reason only) is counted apart and not used.

A rule needs MIN_ANSWERS answers for one direction, a majority of the question's
answers, AND the repeat-pair check: lines sharing a `stimulus` key (one comparison
asked again, perhaps with its options shuffled) must agree in pairs at least
REPEAT_AGREEMENT of the time. A line with `repeat_of` (the `ts` of the line it
repeats) joins the group of the original that chain ends at, the original with
it. A line with neither key joins no repeat group: different clips offering the
same options are not repeats.
"""

import json
from collections import Counter, defaultdict

MIN_ANSWERS = 5
REPEAT_AGREEMENT = 0.8
EXEMPLARS = 3
NON_LABEL = {"none", "hold", "approve", "go"}
RATINGS = {"1", "2", "3", "4", "5"}  # a 1 to 5 rating logged as a string, on a line with no options

HEADER = """# Taste profile

Distilled from the review log. This profile orders options and never picks: it sets
the starting point and the order of the next proposal, and every decision stays
with the reviewer. A rule needs at least %d consistent answers and, where a pair
was asked again, at least %d%% agreement between the repeats. Denoise answers are
counted per noise type, never pooled.
""" % (MIN_ANSWERS, int(REPEAT_AGREEMENT * 100))


def read_events(path, bad=None):
    """(events, malformed): events are (line number, dict); bad, when a list, gets the
    number of each malformed line and a line that is not UTF-8 is one of them; malformed counts
    unreadable lines, non-objects, lines whose options are not an object, and
    a label choice the line's options do not decode (a "1" to "5" rating on a
    line with no options is kept)."""
    strict = bad is not None  # a caller that acts on bad lines: a replaced byte would make a file name match nothing
    events, bad = [], bad if strict else []
    with open(path, encoding="utf-8", errors="surrogateescape" if strict else "replace") as f:
        for n, line in enumerate(f, 1):
            if not line.strip():
                continue
            try:
                line.encode("utf-8")
                e = json.loads(line)
            except (ValueError, RecursionError):  # RecursionError: nesting deeper than json can parse
                bad.append(n)
                continue
            if isinstance(e, dict) and e.get("options") is None:
                e["options"] = {}
            if not isinstance(e, dict) or not isinstance(e["options"], dict):
                bad.append(n)
                continue
            c = e.get("choice")
            if isinstance(c, (dict, list)) or (isinstance(c, str) and c not in e["options"] and c not in NON_LABEL
                                               and not (not e["options"] and c in RATINGS)):
                bad.append(n)  # a label the line's own options cannot decode, empty options included
                continue
            events.append((n, e))
    return events, len(bad)


def _question(e):
    q = str(e.get("question") or e.get("step") or "unknown")
    return f"{q} [{e['noise_type']}]" if e.get("noise_type") else q


def _direction(e):
    """What the answer prefers, or None for a line-only answer."""
    c = e.get("choice")
    if c is None:
        return None
    return str(e["options"].get(c, c)) if isinstance(c, str) else str(c)


def _repeat_agreement(answers):
    """(agreeing pairs, pairs) over answers sharing a stimulus key."""
    groups = defaultdict(Counter)
    for _, _, key, d in answers:
        if key:
            groups[key][d] += 1
    agree = pairs = 0
    for c in groups.values():
        n = sum(c.values())
        pairs += n * (n - 1) // 2
        agree += sum(k * (k - 1) // 2 for k in c.values())
    return agree, pairs


def _repeat_keys(events):
    """{line number: repeat-group key}: the line's `stimulus`, else that of the
    original its `repeat_of` chain (by `ts`) ends at, else the original's `ts`
    when the line repeats or is repeated. Lines in no group are absent."""
    by_ts, cited = {}, set()
    for _, e in events:
        by_ts.setdefault(str(e.get("ts")), e)
        if e.get("repeat_of"):
            cited.add(str(e["repeat_of"]))
    keys = {}
    for n, e in events:
        seen = set()
        while not e.get("stimulus") and e.get("repeat_of") and id(e) not in seen:
            seen.add(id(e))
            ts = str(e["repeat_of"])
            e = by_ts.get(ts, {"ts": ts})  # an original missing from the log still groups its repeats
        if e.get("stimulus"):
            keys[n] = "stimulus:" + str(e["stimulus"])
        elif seen or str(e.get("ts")) in cited:
            keys[n] = "ts:" + str(e.get("ts"))
    return keys


def distill(events):
    """Per question: counts, the verdict and the evidence. Pure; no I/O."""
    by_q = defaultdict(list)
    keys = _repeat_keys(events)
    for n, e in events:
        d = _direction(e)
        if d is None:
            continue
        opts = tuple(sorted(str(v) for v in e["options"].values()))
        by_q[_question(e)].append((n, opts, keys.get(n), d))
    out = {}
    for q, answers in sorted(by_q.items()):
        counts = Counter(a[3] for a in answers)
        ranked = counts.most_common()
        top, top_n = ranked[0]
        majority = top_n * 2 > len(answers)
        agree, pairs = _repeat_agreement(answers)
        r = {"total": len(answers), "counts": ranked, "agree": agree, "pairs": pairs,
             "direction": top, "top_n": top_n}
        if top_n < MIN_ANSWERS:
            r["verdict"] = "not yet a rule"
        elif not majority:
            r["verdict"] = "no majority, no rule"
        elif pairs and agree / pairs < REPEAT_AGREEMENT:
            r["verdict"] = "inconsistent, no rule"
        else:
            r["verdict"] = "rule"
            offered = Counter()
            for _, opts, _, _ in answers:
                offered.update(set(opts))
            r["exemplars"] = [a[0] for a in answers if a[3] == top][:EXEMPLARS]
            r["contradictions"] = [a[0] for a in answers if a[3] != top]
            # offered at least MIN_ANSWERS times and never chosen
            r["never"] = sorted(o for o, k in offered.items() if k >= MIN_ANSWERS and not counts[o])
        out[q] = r
    return out


def render(result, answers, malformed, line_only=0):
    out = [HEADER, f"Read {answers} answers; {malformed} malformed lines skipped; "
                   f"{line_only} line-only answers (no choice) not counted.\n"]
    for q, r in result.items():
        counts = ", ".join(f"{d}: {k}" for d, k in r["counts"])
        out.append(f"## {q}\n")
        out.append(f"- Answers: {r['total']} ({counts})")
        out.append("- Repeat check: " + (f"{r['agree']} of {r['pairs']} repeat pairs agree"
                                         if r["pairs"] else "no repeated pairs yet"))
        v = r["verdict"]
        if v == "rule":
            out.append(f"- Rule: prefers {r['direction']} ({r['top_n']} of {r['total']})")
            out.append("- Never: " + (", ".join(r["never"]) or "none"))
            out.append("- Exemplar answers (log line): " + ", ".join(map(str, r["exemplars"])))
            out.append("- Contradicting answers (log line): "
                       + (", ".join(map(str, r["contradictions"])) or "none"))
        elif v == "not yet a rule":
            out.append(f"- {r['top_n']} of {MIN_ANSWERS} for {r['direction']}: not yet a rule")
        else:
            out.append(f"- {v.capitalize()}: {r['total']} answers, repeats {r['agree']} of {r['pairs']}")
        out.append("")
    return "\n".join(out)


def render_json(result, answers, malformed, line_only=0, updated_ts=None):
    """Structured taste-profile.json dict: version, updated_ts, rules, prefers, axes, counts."""
    from datetime import datetime, timezone
    ts = updated_ts or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    rules = []
    prefers = {}
    axes = {}
    for q, r in result.items():
        total = r["total"]
        wins = r["top_n"]
        conf = round(wins / total, 4) if total else 0.0
        axes[q] = {
            "verdict": r["verdict"],
            "direction": r["direction"],
            "wins": wins,
            "total": total,
            "confidence": conf,
            "repeat_agree": r["agree"],
            "repeat_pairs": r["pairs"],
        }
        if r["verdict"] == "rule":
            rules.append({
                "axis": q,
                "direction": r["direction"],
                "wins": wins,
                "total": total,
                "confidence": conf,
                "never": list(r.get("never") or []),
                "repeat_agree": r["agree"],
                "repeat_pairs": r["pairs"],
            })
            prefers[q] = r["direction"]
    return {
        "version": 1,
        "updated_ts": ts,
        "counts": {"answers": answers, "malformed": malformed, "line_only": line_only},
        "rules": rules,
        "prefers": prefers,
        "axes": axes,
    }


def build_json(path, updated_ts=None):
    """Distil `path` into the structured taste-profile.json dict."""
    events, malformed = read_events(path)
    line_only = sum(1 for _, e in events if _direction(e) is None)
    return render_json(distill(events), len(events) - line_only, malformed, line_only, updated_ts=updated_ts)


def build(path, json_out=None, any_git_tree=True, updated_ts=None):
    """Distil `path` into Markdown; when json_out is given, also write taste-profile.json."""
    events, malformed = read_events(path)
    line_only = sum(1 for _, e in events if _direction(e) is None)
    result = distill(events)
    answers = len(events) - line_only
    if json_out:
        from . import paths
        doc = render_json(result, answers, malformed, line_only, updated_ts=updated_ts)
        paths.write_private(json_out, json.dumps(doc, indent=2, ensure_ascii=False) + "\n",
                            any_git_tree=any_git_tree)
    return render(result, answers, malformed, line_only)


def build_files(path, md_out, json_out=None, any_git_tree=True, updated_ts=None):
    """Write both Markdown (`md_out`) and structured JSON (`json_out`, default `<stem>.json`
    beside `md_out`). Returns (md_text, profile_dict, json_path)."""
    import os
    from . import paths
    events, malformed = read_events(path)
    line_only = sum(1 for _, e in events if _direction(e) is None)
    result = distill(events)
    answers = len(events) - line_only
    md_text = render(result, answers, malformed, line_only)
    profile = render_json(result, answers, malformed, line_only, updated_ts=updated_ts)
    target_json = json_out or (os.path.splitext(md_out)[0] + ".json")
    paths.write_private(md_out, md_text, any_git_tree=any_git_tree)
    paths.write_private(target_json, json.dumps(profile, indent=2, ensure_ascii=False) + "\n",
                        any_git_tree=any_git_tree)
    return md_text, profile, target_json
