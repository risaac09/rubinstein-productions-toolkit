"""footage-recall MCP server: search the footage index from any Claude Code session.

Results name private and client media: keep them local, out of commits, shared documents and cloud sessions."""
import os

from mcp.server.fastmcp import FastMCP

from . import edit, roots, search, shoot, store, story

mcp = FastMCP("footage-recall")


def _slim(r):
    return {"shot_id": r["id"], "path": roots.volume_path(r["relpath"]), "in_s": r["t_in"],
            "out_s": r["t_out"], "keyframe_s": r["t"], "thumb": r["thumb"], "camera": r["camera"],
            "profile": r["profile"], "fps": r["fps"], "faces": r["faces"], "motion": r["motion"],
            "client": bool(r["client"]), "caption": r["caption"], "score": r["score"]}


@mcp.tool()
def search_footage(query: str, limit: int = 10, include_client: bool = False, fps_min: float | None = None,
                   camera: str | None = None, project: str | None = None, faces: bool | None = None,
                   moving: bool | None = None) -> list[dict]:
    """Find shots by description ("slow push-in on hands chopping herbs, tele").
    Hybrid of SigLIP image similarity and caption text. Restricted (client) footage is left out unless include_client=True.
    fps_min 50 finds slow-motion material. Each result has the file path, in/out seconds and a local thumbnail
    you can Read to look at."""
    c = store.connect(readonly=True)
    return [_slim(r) for r in search.find(c, query, limit=limit, client=include_client, fps_min=fps_min,
                                          camera=camera, project=project, faces=faces, moving=moving)]


@mcp.tool()
def similar_to(shot_id: int, limit: int = 10, include_client: bool = False) -> list[dict]:
    """Shots that look like a given shot (by its SigLIP embedding). Restricted footage, as a seed or a result, only with
    include_client=True."""
    c = store.connect(readonly=True)
    return [_slim(r) for r in search.similar(c, shot_id, limit=limit, client=include_client)]


@mcp.tool()
def get_clip(path_contains: str, include_client: bool = False) -> list[dict]:
    """Clip metadata and every sampled shot for clips whose path contains the text. Restricted clips only with
    include_client=True."""
    c = store.connect(readonly=True)
    out = []
    vw, va = store.visible(col="relpath", flag="client", client=include_client)
    for cl in c.execute(f"SELECT * FROM clips WHERE relpath LIKE ? AND {vw} LIMIT 5", (f"%{path_contains}%", *va)):
        shots = [dict(s) for s in c.execute("SELECT s.*, cap.data AS caption FROM shots s LEFT JOIN captions cap "
                                            "ON cap.shot_id = s.id WHERE clip_id = ? ORDER BY t", (cl["id"],))]
        out.append({**dict(cl), "shots": shots})
    return out


@mcp.tool()
def profile_shoot(prefix: str, refresh: bool = False) -> dict:
    """Context tags for one shoot (a folder prefix such as "Shoots/harvest-day"): travel, event, outdoor,
    people, food, night, motion, portrait, nature, each with a 0-1 strength and its evidence, plus fps mix and shares."""
    return shoot.profile(store.connect(), prefix, refresh=refresh)


@mcp.tool()
def rank_edit_methods(prefix: str) -> dict:
    """The 3 edit methods (toolkit production/edit-methods/) that best fit a shoot: tag overlap plus the share of
    slots whose best in-shoot match clears the score floor, each with its 4 strongest slot thumbnails."""
    return edit.rank(store.connect(), prefix)


@mcp.tool()
def plan_edit(method_id: str, prefix: str, music: str | None = None, swap_slot: int | None = None,
              swap_letter: str | None = None) -> dict:
    """Fill every slot of a method (an id, or the path to a recipe .json from `decon recipe`) from one shoot; writes fills.json (and the v2 manifest when the toolkit has
    rpresolve.methods.to_manifest) to <edits_dir>/<shoot>-<method>/. swap_slot alone makes a lettered sheet of
    that slot's top 5; swap_slot with swap_letter puts that take in the slot."""
    c, m = store.connect(), edit.get_method(method_id)
    if swap_slot:
        return edit.swap(c, m, prefix, swap_slot, swap_letter)
    fills, d, wrote = edit.plan(c, m, prefix, music=music)
    return {"fills": fills, "dir": d, "wrote": wrote}


@mcp.tool()
def plan_variants(prefix: str, n: int = 6, music: str | None = None) -> dict:
    """n complete plans for one shoot that differ in method, slot fills, look and pacing (no two share more than
    half their takes), each in <edits_dir>/<shoot>-variants/vK-<method>/ with fills.json, method.json and the
    manifest, ranked against the taste profile (taste-profile.json / taste-profile.md) and the review log.
    rpresolve.drafts renders them."""
    vs, root = edit.variants(store.connect(), prefix, n, music=music)
    return {"dir": root, "variants": vs}


def _story_prefix(prefix, prefixes):
    """What story.find takes: the one prefix, or the list when prefixes names more folders."""
    return [*([prefix] if prefix else []), *(prefixes or [])] if prefixes else prefix or []


@mcp.tool()
def find_story(prefix: str | None = None, state: str | None = None, prefixes: list[str] | None = None, moves: bool = True) -> dict:
    """Find a story in one shoot's pictures alone (no speech needed), over every camera-original colour state unless one is
    named ("states" counts the shots each gave): scenes in order, six story shapes each with a 0-1
    strength and its evidence (journey, approach, day-arc, transformation are found only when capture order beats shuffled
    orders; return and parallel are shapes an editor could build), a mode that sets pacing, and lettered options, each with
    a strip of the shots it would use. Writes scene-NN.jpg, option-<letter>.jpg and story.json to <edits_dir>/<shoot>-story/.
    Read the sheets before rewriting an option's one-line story; a person picks the letter. found false means capture order
    showed no shape: the options are then any built shape strong enough to offer, and last the shoot in order. An option
    that would lay the same shots as a stronger one is under "skipped". A project spread over several card folders: name
    them all in prefixes (with or without prefix) and they are read as one shoot; "prefixes" in the result says how many
    gated shots each gave, and the folder is named from the first plus "-and-N-more-<hash>". The joins use camera movement where
    the files can be decoded ("moves" counts them); moves=False skips that and decodes nothing."""
    return story.find(store.connect(), _story_prefix(prefix, prefixes), state, moves=moves)


@mcp.tool()
def plan_story(pick: str, prefix: str | None = None, slots: int = 8, music: str | None = None, state: str | None = None,
               prefixes: list[str] | None = None, moves: bool = True) -> dict:
    """Write the plan for one option of find_story (its letter or shape name): a generated edit method, fills.json and
    manifest.json in <edits_dir>/<shoot>-story-<shape>/, cuts only, ready for check, swap and the draft renderer. Give the
    same prefix, prefixes and moves as the find_story call the letter came from."""
    fills, d, wrote = story.plan(store.connect(), _story_prefix(prefix, prefixes), pick, n=slots, music=music, state=state, moves=moves)
    return {"fills": fills, "dir": d, "wrote": wrote}


@mcp.tool()
def narrate_find(piece_dir: str, prefix: str, k: int = 3, gate: bool = True, strict_gate: bool = False) -> dict:
    """Candidate shots for written lines. piece_dir holds lines.md, one `LINE | PICTURE BRIEF` a row, written by a person.
    Writes picks.json (k candidates a beat from the shoot under prefix; "pick" chooses, 0 is the first) and sheet.jpg
    there. problems lists every reason the picks cannot be rendered yet. Each beat offers the gate's passes first, then up to k
    shots it failed, each with "gated" set to the reason; strict_gate offers passes only. "gate" counts what the gate
    considered, passed and dropped by reason, with a warning to read `gate --sheet` when it drops much."""
    from . import narrate
    beats = narrate.find(store.connect(readonly=True), piece_dir, prefix, k, gate=gate, strict=strict_gate)
    return {"beats": beats, "gate": beats[0]["gate"], "problems": narrate.check(beats), "sheet": os.path.join(piece_dir, "sheet.jpg")}


@mcp.tool()
def narrate_render(piece_dir: str, tag: str = "1", font: str | None = None, lut: str | None = None, music: str | None = None,
                   size: int | None = None, place: bool = False, aspect: str = "9x16", auto_crop: bool = False) -> dict:
    """Render a draft of a piece from its picks.json at 9x16 or 16x9: each line on screen over its shot, a voice guide,
    an .srt and a check sheet (one frame a beat; look at it). auto_crop uses macOS Vision saliency for 9x16 picks that
    carry no manual x. Refuses, naming the beat, on a repeated take, a clip shorter than its line or text outside the safe zone."""
    from . import narrate
    return narrate.render(piece_dir, tag, font, lut, music=music, size=size, place=place,
                          aspect=aspect, auto_crop=auto_crop)


@mcp.tool()
def narrate_manifest(piece_dir: str, fps: float = 30, music: str | None = None,
                     aspect: str = "9x16", overlays: bool = False, font: str | None = None) -> dict:
    """Write a piece's manifest.json (a span a beat, the draft's own times) for the resolve server's assemble_timeline
    to build as an [auto] timeline (1080x1920 for 9x16, 1920x1080 for 16x9), with a read and sidechain-ducked music
    mixed to bed.wav. Writes crops.json for 9x16 and, when overlays=True, renders transparent text PNG cards into
    manifest['overlays'] so assemble_timeline places the typography directly on the Resolve timeline."""
    from . import narrate
    return narrate.manifest(piece_dir, fps, music, aspect=aspect, overlays=overlays, font=font)


@mcp.tool()
def narrate_voice(piece_dir: str, take: str, words: str | None = None) -> dict:
    """Retime a piece's beats to a recording of its lines read aloud; pass words (a Whisper/wordalign JSON) for exact
    word-boundary alignment, else falls back to pause detection. The next narrate_render carries the read."""
    from . import narrate
    beats, problems = narrate.voice(piece_dir, take, words=words)
    return {"seconds": [narrate.hold_s(beats, i) for i in range(len(beats))], "problems": problems}


@mcp.tool()
def footage_stats() -> dict:
    """How much footage is indexed: clips, shots, vectors, captions."""
    return store.stats(store.connect(readonly=True))


if __name__ == "__main__":
    mcp.run()
