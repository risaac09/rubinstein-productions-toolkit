"""
Shared fakes of the Resolve scripting objects for the MCP tool tests.

Every fake answers the getters the tools use. Any other method is still
callable, returns None and is recorded in CALLS, so a test can assert that
a read tool never reached for a setter (SetCurrentTimeline, OpenPage,
SetCurrentFolder, ...) that the fake does not implement. The setters the
write tools need are implemented, and record themselves in CALLS too.
"""

import atexit
import contextlib
import copy
import itertools
import json
import os
import shutil
import tempfile
from unittest import mock


CALLS = []

# Project snapshots (rpresolve.snapshot) go to a scratch folder for the whole test run, never
# beside the real write journal.
if not os.environ.get("RPRESOLVE_MCP_SNAPSHOTS"):
    os.environ["RPRESOLVE_MCP_SNAPSHOTS"] = tempfile.mkdtemp(prefix="rp-snapshots-")
    atexit.register(shutil.rmtree, os.environ["RPRESOLVE_MCP_SNAPSHOTS"], True)
MUTATING_PREFIXES = ("Set", "Open", "Load", "Create", "Delete", "Add", "Import", "Append",
                     "Start", "Stop", "Save", "Close", "Duplicate", "Apply", "Insert",
                     "Move", "Relink", "Export", "Refresh", "Clear", "Replace")


def mutating_calls():
    return [c for c in CALLS if c[1].startswith(MUTATING_PREFIXES)]


def _log(obj, name, *args):
    CALLS.append((type(obj).__name__, name, args))


def _put_env(name, value):
    if value is None:
        os.environ.pop(name, None)
    else:
        os.environ[name] = value


def set_env(test, name, value):
    """Set the environment variable `name` to `value` (None unsets it) for one
    test. The whole environment is put back when the test ends, so nothing
    leaks into the next one."""
    patcher = mock.patch.dict(os.environ)
    patcher.start()
    test.addCleanup(patcher.stop)
    _put_env(name, value)


@contextlib.contextmanager
def scoped_env(name, value):
    """`name` set to `value` (None unsets it) inside the block only; the whole
    environment is as it was after it."""
    with mock.patch.dict(os.environ):
        _put_env(name, value)
        yield


# path -> [(label, lut, tools)]: the graph ApplyGradeFromDRX leaves behind.
DRX_GRAPHS = {}


class Fake:
    def __getattr__(self, name):
        if name.startswith("_"):
            raise AttributeError(name)

        def unknown(*args):
            CALLS.append((type(self).__name__, name, args))
            return None
        return unknown


class Thumbnails:
    """ExportThumbnails, on Timeline, TimelineItem and MediaPoolItem (Resolve 21.2): writes the
    file and answers a near-square grid. Resolve Studio 21.2.2 keeps the sheet near square, not
    the grid: three 16:9 frames came as one column of three rows (2026-12-25)."""

    on_thumbnails = None  # on_thumbnails(frames, opts) -> an answer to give in its place

    def ExportThumbnails(self, frames, opts=None):
        _log(self, "ExportThumbnails", list(frames), dict(opts or {}))
        if self.on_thumbnails:
            return self.on_thumbnails(frames, opts)
        with open(opts["filePath"], "wb") as f:
            f.write(b"\xff\xd8 sheet" + repr((self.name, frames)).encode())
        columns = next(n for n in itertools.count(1) if n * n >= len(frames))
        rows = -(-len(frames) // columns)
        return {"success": True, "width": 320 * columns, "height": 180 * rows,
                "columns": columns, "rows": rows, "cellWidth": 320, "cellHeight": 180}


class Graph(Fake):
    def __init__(self, nodes, state=None):
        self.nodes = nodes  # [(label, lut, tools)]
        # (what, node index) -> value, once SetNodeEnabled, SetNodeColor or SetNodeCacheMode
        # wrote it (Resolve 21.2). Not seen live: a node never written reads enabled, no
        # colour, cache mode -1 (auto).
        self.state = dict(state or {})

    def GetNumNodes(self): return len(self.nodes)
    def GetNodeLabel(self, i): return self.nodes[i - 1][0]
    def GetLUT(self, i): return self.nodes[i - 1][1]
    def GetToolsInNode(self, i): return self.nodes[i - 1][2]
    def GetNodeEnabled(self, i): return self.state.get(("Enabled", i), True)
    def GetNodeColor(self, i): return self.state.get(("Color", i), "")
    def GetNodeCacheMode(self, i): return self.state.get(("CacheMode", i), -1)

    def _set(self, what, i, value):
        _log(self, "SetNode" + what, i, value)
        if not 1 <= i <= len(self.nodes):
            return False
        if what == "Label":
            self.nodes[i - 1] = (value, *self.nodes[i - 1][1:])
        else:
            self.state[what, i] = value
        return True

    def SetNodeLabel(self, i, label): return self._set("Label", i, label)
    def SetNodeEnabled(self, i, on): return self._set("Enabled", i, on)
    def SetNodeColor(self, i, color): return self._set("Color", i, color)
    def SetNodeCacheMode(self, i, mode): return self._set("CacheMode", i, mode)

    def SetLUT(self, i, path):
        _log(self, "SetLUT", i, path)
        if not 1 <= i <= len(self.nodes):
            return False
        label, _, _ = self.nodes[i - 1]
        self.nodes[i - 1] = (label, path, ["LUT: " + path.rsplit("/", 1)[-1]])
        return True

    def ApplyGradeFromDRX(self, path, mode):
        _log(self, "ApplyGradeFromDRX", path, mode)
        if path not in DRX_GRAPHS:
            return False
        self.nodes[:] = [tuple(n) for n in DRX_GRAPHS[path]]
        return True


class ColorGroup(Fake):
    """A colour group with its two shared graphs."""

    def __init__(self, name, pre=(), post=()):
        self.name = name
        self.pre, self.post = Graph(list(pre)), Graph(list(post))

    def GetName(self): return self.name
    def GetPreClipNodeGraph(self): return self.pre
    def GetPostClipNodeGraph(self): return self.post


class Clip(Thumbnails, Fake):
    mapping = None  # the track_mapping SetAudioMapping stored
    refuse_mapping = False  # SetAudioMapping answers False and changes nothing
    drift_mapping = False  # the mapping reads back muted, not as it was set

    def __init__(self, name, uid, props=None):
        self.name, self.uid, self.props = name, uid, dict(props or {})
        self.linked = None  # (audio clip, offset in timeline frames) after AutoSyncAudio
        self.audio_streams = 1  # Resolve spreads a source's streams over this many audio tracks

    def has(self, kind):
        """Whether the clip carries picture ('video') or sound ('audio'), from
        its Type property as Resolve reports it ("Video + Audio", "Audio")."""
        kind_prop = str(self.props.get("Type", "Video + Audio")).lower()
        return kind in kind_prop

    def GetName(self): return self.name
    def GetUniqueId(self): return self.uid

    def GetClipProperty(self, key=None):
        return dict(self.props) if key is None else self.props.get(key, "")

    def GetAudioMapping(self):
        """As Resolve 21.2 reads it: the track_mapping plus keys a setter ignores."""
        tracks = self.mapping or {
            str(n): {"channel_idx": [n], "mute": False, "type": "mono"}
            for n in range(1, self.audio_streams + 1)}
        if self.drift_mapping:
            tracks = {k: {**v, "mute": True} for k, v in tracks.items()}
        _log(self, "GetAudioMapping", self.name)
        return json.dumps({"embedded_audio_channels": self.audio_streams, "linked_audio": {},
                           "track_mapping": tracks})

    def SetAudioMapping(self, text):
        """Accepts a track_mapping; the clip then spills over as many tracks as it lists."""
        _log(self, "SetAudioMapping", self.name, text)
        if self.refuse_mapping:
            return False
        self.mapping = json.loads(text)["track_mapping"]
        self.audio_streams = len(self.mapping)
        return True


_ITEM_IDS = itertools.count(1)
# An untouched 3840x2160 timeline's output blanking as Resolve Studio 21.2.2 answered it on
# 2026-12-25: the picture's edges from the top left corner (T71).
NO_BLANKING = {"Top": 0, "Bottom": 2160, "Left": 0, "Right": 3840}
# What Item.CopyAttributes copies for a few of the stub's option names.
PASTED_PROPERTIES = {"position": ("Pan", "Tilt"), "opacity": ("Opacity",), "scaleX": ("ZoomX",),
                     "scaleY": ("ZoomY",), "flipH": ("FlipX",), "flipV": ("FlipY",)}


class Effect(Fake):
    """An effect on an item, as TimelineItem.GetEffects answers one (Resolve 21.2). The index
    is the stub's: the 1-based place among the item's effects of one category. On 21.2.2 an
    effect switched off read as off; switching one on and SetIndex are not seen live."""

    def __init__(self, item, category, id, name=None, enabled=True):
        self.item, self.category, self.id = item, category, id
        self.name, self.enabled = name or id, enabled

    def _siblings(self): return [e for e in self.item.effects if e.category == self.category]
    def GetInfo(self): return {"category": self.category, "id": self.id, "name": self.name}
    def GetIsEnabled(self): return self.enabled

    def SetIsEnabled(self, enabled):
        _log(self, "SetIsEnabled", self.id, enabled)
        self.enabled = enabled
        return True

    def GetIndex(self):
        same = self._siblings()
        return same.index(self) + 1 if self in same else None

    def SetIndex(self, index):
        _log(self, "SetIndex", self.id, index)
        same = self._siblings()
        if self not in same or not 1 <= index <= len(same):
            return False
        same.remove(self)
        same.insert(index - 1, self)
        self.item.effects = [e for e in self.item.effects if e.category != self.category] + same
        return True


class Item(Thumbnails, Fake):
    def __init__(self, name, start, end, clip=None, nodes=(("", "", None),), props=None,
                 source=(0, None), version=None):
        self.name, self.start, self.end, self.clip = name, start, end, clip
        self.graph = Graph(list(nodes)) if nodes is not None else None
        self.props = dict(props or {})
        self.source, self.version = source, version
        self.uid = "item-%d" % next(_ITEM_IDS)
        self.group = None  # a ColorGroup, or None
        self.stabilize_returns = True  # what Stabilize() answers; a raised Exception is also possible

    def GetUniqueId(self): return self.uid

    add_transition_returns = True  # False: AddTransition answers None, as Resolve does without handles

    def AddTransition(self, opts):
        _log(self, "AddTransition", self.uid, dict(opts))
        if not self.add_transition_returns:
            return None
        n = int(opts.get("duration") or 0)
        t = Item(opts.get("type", "Cross Dissolve"), self.end - n // 2, self.end - n // 2 + n, nodes=None)
        self.__dict__.setdefault("transitions", []).append(t)
        return t

    effects = ()  # Effect objects, every category together
    add_effect_returns = True  # False: AddEffect answers False and adds nothing

    def AddEffect(self, category, id):
        _log(self, "AddEffect", self.uid, category, id)
        hook = self.__dict__.get("on_add_effect")
        if hook:
            hook()
        # Live (Resolve Studio 21.2.2, 2026-12-25): False, and nothing added, on a timeline that
        # is not current. The timeline is the one that handed this item out.
        tl = self.__dict__.get("handed_out_by")
        project = tl.__dict__.get("project") if tl else None
        if not self.add_effect_returns or (project is not None and project.current is not tl):
            return False
        e = Effect(self, category, id)
        self.effects = [*self.effects, e]  # a new list: a copy made earlier keeps its own
        return e

    def GetEffects(self, category): return [e for e in self.effects if e.category == category]

    def DeleteEffects(self, effects):  # seen on 21.2.2: True, and it is gone
        _log(self, "DeleteEffects", self.uid, [e.id for e in effects])
        self.effects = [e for e in self.effects if e not in effects]
        return True

    # Auto colour (Resolve 21.2), as seen on 21.2.2: None for an item whose auto colour was
    # cleared, else whether it is enabled. The False for an item with none is not seen live.
    auto_color = None

    def GetAutoColorEnabled(self): return self.auto_color

    def ExportLUT(self, export_type, path):  # 21.2.2 wrote each .cube with all its rows
        _log(self, "ExportLUT", self.uid, export_type, path)
        n = {Resolve.EXPORT_LUT_17PTCUBE: 17, Resolve.EXPORT_LUT_33PTCUBE: 33,
             Resolve.EXPORT_LUT_65PTCUBE: 65}.get(export_type)
        with open(path, "w", encoding="utf-8") as f:
            f.write(f'TITLE "fake"\nLUT_3D_SIZE {n}\n\n' + "0.5 0.25 -0.01\n" * n ** 3
                    if n else "panasonic vlt\n")
        return True

    def ApplyAutoColor(self):
        _log(self, "ApplyAutoColor", self.uid)
        self.auto_color = True
        return True

    def SetAutoColorEnabled(self, enabled):
        _log(self, "SetAutoColorEnabled", self.uid, enabled)
        if self.auto_color is None:
            return False
        self.auto_color = enabled
        return True

    def ClearAutoColor(self):
        _log(self, "ClearAutoColor", self.uid)
        self.auto_color = None
        return True

    # CopyAttributes (Resolve 21.1.2) and what reads its attributes, as the stub describes them.
    # Seen on 21.2.2: scale, a grade and an OFX effect, which pasted twice stayed one (T73); the
    # rest is not seen live. paste_adds: the effects join the target's instead of replacing them.
    clip_color, flags, item_markers, speed, paste_adds = "", (), {}, 100.0, False

    def GetProperties(self): return dict(self.props)

    def SetProperties(self, properties):  # README.md: all are set or none is
        _log(self, "SetProperties", self.uid, dict(properties))
        if not set(properties) <= set(self.props):
            return False
        self.props = {**self.props, **properties}  # a new dict: a copy made earlier keeps its own
        return True

    def GetClipColor(self): return self.clip_color
    def GetFlagList(self): return list(self.flags)
    def GetMarkers(self): return dict(self.item_markers)
    def GetSpeed(self): return {"Percentage": self.speed}

    def CopyAttributes(self, targets, options):
        _log(self, "CopyAttributes", self.uid, [t.uid for t in targets], dict(options))
        resolve = self.handed_out_by.project.resolve
        if resolve.page not in ("edit", "cut"):  # the changelog names these two pages
            return False
        for t in targets:
            for name in options:
                for key in PASTED_PROPERTIES.get(name, ()):
                    t.props = {**t.props, key: self.props.get(key)}
            for name, attr in (("clipColor", "clip_color"), ("flags", "flags"),
                               ("markers", "item_markers"), ("retimeEffect", "speed")):
                # no colour on the source leaves the target's as it was (T73, seen live)
                if name in options and not (name == "clipColor" and not self.clip_color):
                    setattr(t, attr, getattr(self, attr))
            for name, category in (("videoPlugins", "ofx"), ("fusionEffects", "fusion")):
                if name in options:
                    t.effects = [e for e in t.effects
                                 if self.paste_adds or e.category != category] + [
                        Effect(t, category, e.id, e.name, e.enabled)
                        for e in self.effects if e.category == category]
            if "colorCorrection" in options:
                t.graph = Graph([tuple(n) for n in self.graph.nodes], self.graph.state)
                if "cdls" in self.__dict__:
                    t.cdls = dict(self.cdls)
        return True

    # Output blanking (Resolve 21.1), as the stub describes it and not seen live: an item uses
    # its timeline's until told otherwise, and answers an empty dict while it does.
    uses_timeline_blanking, own_blanking = True, None

    def GetUseTimelineForOutputBlanking(self): return self.uses_timeline_blanking

    def GetOutputBlanking(self):
        return {} if self.uses_timeline_blanking else dict(self.own_blanking or NO_BLANKING)

    def SetUseTimelineForOutputBlanking(self, use):
        _log(self, "SetUseTimelineForOutputBlanking", self.uid, use)
        self.uses_timeline_blanking = use
        return True

    def SetOutputBlanking(self, blanking):
        _log(self, "SetOutputBlanking", self.uid, dict(blanking))
        self.own_blanking = dict(blanking)
        return True

    # The render cache of an item's two outputs. Seen on 21.2.2: the getters answer the cache
    # constants' numbers, and the setters refuse the stub's bool and words (T74). That they take
    # the numbers is not seen live.
    color_cache, fusion_cache = 0, -1

    def GetIsColorOutputCacheEnabled(self): return self.color_cache
    def GetIsFusionOutputCacheEnabled(self): return self.fusion_cache

    def SetColorOutputCache(self, enabled):
        _log(self, "SetColorOutputCache", self.uid, enabled)
        if isinstance(enabled, bool) or enabled not in (0, 1):
            return False
        self.color_cache = enabled
        return True

    def SetFusionOutputCache(self, value):
        _log(self, "SetFusionOutputCache", self.uid, value)
        if isinstance(value, bool) or value not in (-1, 0, 1):
            return False
        self.fusion_cache = value
        return True

    mask_drawn = False  # a person has drawn a Magic Mask stroke on it

    def CreateMagicMask(self, mode):  # False at once where nobody has drawn (T21, seen live)
        _log(self, "CreateMagicMask", self.uid, mode)
        return self.mask_drawn

    def RegenerateMagicMask(self):  # False with no stroke, seen on 21.2.2; else not seen live
        _log(self, "RegenerateMagicMask", self.uid)
        return self.mask_drawn

    def Stabilize(self):
        _log(self, "Stabilize", self.uid)
        hook = self.__dict__.get("on_stabilize")
        if hook:
            hook()
        if isinstance(self.stabilize_returns, Exception):
            raise self.stabilize_returns
        return self.stabilize_returns

    def GetName(self): return self.name
    def GetStart(self): return self.start
    def GetEnd(self): return self.end
    def GetDuration(self): return self.end - self.start
    def GetLeftOffset(self): return 0
    def GetSourceStartFrame(self): return self.source[0]
    def GetSourceEndFrame(self): return self.source[1]
    clip_enabled = True
    linked = ()  # the items linked to this one

    def GetClipEnabled(self): return self.clip_enabled
    def GetLinkedItems(self): return list(self.linked)

    def SetClipEnabled(self, enabled):  # seen on 21.2.2: this item alone
        _log(self, "SetClipEnabled", self.uid, enabled)
        self.clip_enabled = enabled
        return True

    def GetMediaPoolItem(self): return self.clip
    def GetProperty(self, key=None): return dict(self.props) if key is None else self.props.get(key)

    def SetProperty(self, key, value):
        # A key in `ignored` answers True and keeps its old value, as a Resolve
        # with a modal dialog open does.
        _log(self, "SetProperty", key, value)
        if key not in self.__dict__.get("ignored", ()):
            self.props[key] = value
        return True

    def SetFades(self, fades):  # Resolve 21.2: True on picture and audio items, read back by GetFades
        _log(self, "SetFades", dict(fades))
        self.fades = {**self.GetFades(), **fades}
        return True

    def GetFades(self): return dict(self.__dict__.get("fades", {"FadeIn": 0, "FadeOut": 0}))

    def GetNodeGraph(self): return self.graph
    def GetColorGroup(self): return self.group
    def GetCurrentVersion(self): return self.version


class Timeline(Thumbnails, Fake):
    def __init__(self, name, uid, fps=25.0, start=86400, end=86400, tracks=None, settings=None):
        self.name, self.uid, self.fps, self.start, self.end = name, uid, fps, start, end
        self.tracks = tracks or {"video": [[]], "audio": [[]]}  # kind -> [track items]
        self.settings = dict(settings or {})
        self.playhead = "01:00:00:00"
        self.refuse_playhead = False  # SetCurrentTimecode answers False and does not move
        self.disabled = set()  # (kind, index) of tracks switched off
        # Caption items CreateSubtitlesFromAudio makes; 0 is a Resolve that
        # returns True and places nothing.
        self.auto_captions = 3
        self.subtypes = {}  # (kind, index) -> audio type of a track AddTrack made
        self.markers = {}   # float frame from the start -> marker dict, as GetMarkers gives
        self.refuse_add_track = False  # AddTrack returns True and adds nothing
        self.tc_start = False  # the start frame follows the rate (01:00:00:00), as a new timeline's

    def GetName(self): return self.name
    def GetUniqueId(self): return self.uid
    def GetStartFrame(self): return self.start
    def GetEndFrame(self): return self.end
    def GetTrackCount(self, kind): return len(self.tracks.get(kind, []))
    def GetIsTrackEnabled(self, kind, index):
        # Like Resolve 21.0.4.5: every track of a timeline that is not current reads False.
        project = getattr(self, "project", None)
        if project is not None and project.current is not self:
            return False
        return (kind, index) not in self.disabled

    def GetSetting(self, key=None):
        return self.fps if key == "timelineFrameRate" else self.settings.get(key)

    def GetCurrentTimecode(self): return self.playhead

    current_item = None  # the item under the playhead; a test sets it
    blanking = NO_BLANKING

    def GetOutputBlanking(self): return dict(self.blanking)

    def SetOutputBlanking(self, blanking):  # the stub's, not seen live
        _log(self, "SetOutputBlanking", self.uid, dict(blanking))
        self.blanking = dict(blanking)
        return True

    def GetCurrentVideoItem(self): return self.current_item

    def SetCurrentTimecode(self, tc):
        _log(self, "SetCurrentTimecode", tc)
        self.playhead = tc
        return not self.refuse_playhead

    def GetSettings(self):
        # As the 21.1 README says: the project's settings while the timeline follows them, its
        # own over them once it is custom. Unlogged, like the other getters. The project is read
        # through __dict__ because a Fake answers any other attribute name.
        project = self.__dict__.get("project")
        got = dict(project.settings) if project is not None else {}
        if self.settings.get("useCustomSettings") == "1":
            got.update(self.settings)
            got["timelineFrameRate"] = self.fps
        return got

    refuse_settings = ()  # keys SetSettings answers False for
    set_also = {}  # settings a SetSettings call changes besides

    def SetSettings(self, settings):
        # As README.md says: useCustomSettings first, the others one by one and only while it is
        # '1', what was applied before a failure kept. Seen on 21.2.2: beside a bad value the
        # good one is kept and the answer is False; the rest is not seen live.
        _log(self, "SetSettings", dict(settings))
        ok = True
        for key in sorted(settings, key=lambda k: k != "useCustomSettings"):
            if key in self.refuse_settings or (
                    key != "useCustomSettings" and self.settings.get("useCustomSettings") != "1"):
                ok = False
            elif key == "timelineFrameRate":
                self.fps = float(settings[key].split()[0])
                self.settings["timelineDropFrameTimecode"] = str(int("DF" in settings[key]))
            else:
                self.settings[key] = settings[key]
        self.settings.update(self.set_also)
        return ok

    def GetItemListInTrack(self, kind, index):
        tracks = self.tracks.get(kind, [])
        if not 1 <= index <= len(tracks):
            return None
        for it in tracks[index - 1]:
            it.handed_out_by = self  # Item.AddEffect asks whether this timeline is current
        return list(tracks[index - 1])

    def holds_items(self):
        return any(track for tracks in self.tracks.values() for track in tracks)

    def SetSetting(self, key, value):
        _log(self, "SetSetting", key, value)
        if key == "timelineFrameRate":
            # Fixed once the timeline holds a clip, as in Resolve.
            if self.holds_items():
                return False
            self.fps = float(value)
            if self.tc_start:
                self.start = self.end = int(round(3600 * self.fps))
        if key == "useCustomSettings" and str(value) == "1":
            # Opt-in, off by default: a project's flip_resets (a dict) is what a forum thread
            # reports Resolve changing the first time a timeline goes custom, and
            # flip_each_time makes a repeat write change it again. Neither is verified here.
            project = self.__dict__.get("project")
            flip = project.__dict__.get("flip_resets") if project is not None else None
            if flip and (not self.__dict__.get("flipped") or project.__dict__.get("flip_each_time")):
                self.settings.update(flip)
                self.flipped = True
        self.settings[key] = value
        return True

    def AddTrack(self, kind, *sub):
        _log(self, "AddTrack", kind, *sub)
        if self.refuse_add_track or kind not in ("video", "audio", "subtitle"):
            return True
        self.tracks.setdefault(kind, []).append([])
        if kind == "audio":  # mono when no type is given, as the README says
            self.subtypes[(kind, len(self.tracks[kind]))] = (sub[0] if sub and isinstance(
                sub[0], str) else "mono")
        return True

    def DeleteClips(self, items, ripple=False):
        _log(self, "DeleteClips", [i.name for i in items], ripple)
        for track in [t for kind in ("audio", "video", "subtitle") for t in self.tracks.get(kind, [])]:
            track[:] = [i for i in track if i not in items]
        return True

    def DeleteTrack(self, kind, index):
        _log(self, "DeleteTrack", kind, index)
        tracks = self.tracks.get(kind, [])
        if not (1 <= index <= len(tracks)) or tracks[index - 1]:
            return False
        del tracks[index - 1]
        return True

    def GetTrackSubType(self, kind, index):
        if kind != "audio":
            return ""
        return self.subtypes.get((kind, index), "stereo")

    def AddMarker(self, frame, color, name, note, duration, custom=""):
        # One marker per frame, a colour Resolve offers, inside the timeline.
        _log(self, "AddMarker", frame, color, name, note, duration, custom)
        f = float(frame)
        if (f in self.markers or color not in MARKER_COLORS or f < 0
                or f >= self.end - self.start or duration < 1):
            return False
        self.markers[f] = {"color": color, "duration": float(duration), "note": note,
                           "name": name, "customData": custom}
        return True

    def GetMarkers(self):
        return {k: dict(v) for k, v in self.markers.items()}

    def CreateSubtitlesFromAudio(self, settings=None):
        # Live (2026-09-29): on the current timeline, from the Edit page, it returns
        # True once the items are on a subtitle track; from the Deliver page it
        # returns False and makes nothing. Other pages, and a timeline that is not
        # current, are untried; this fake refuses both, so a test shows the caller
        # made the timeline current and opened the Edit page.
        _log(self, "CreateSubtitlesFromAudio", dict(settings or {}))
        project = self.__dict__.get("project")  # a Fake answers any other name
        if project is not None and project.current is not self:
            return False
        resolve = project.__dict__.get("resolve") if project is not None else None
        if resolve is not None and resolve.page != "edit":
            return False
        if not self.auto_captions:
            return True
        items = [Item(f"Caption {n}", self.start + 12 * n, self.start + 12 * n + 10, None,
                      nodes=None) for n in range(self.auto_captions)]
        subs = self.tracks.setdefault("subtitle", [])
        empty = next((t for t in subs if not t), None)
        if empty is None:
            subs.append(items)
        else:
            empty.extend(items)
        return True

    def DuplicateTimeline(self, name=None):
        _log(self, "DuplicateTimeline", name)
        project = getattr(self, "project", None)
        tracks = {k: [[_copy_item(it) for it in track] for track in v]
                  for k, v in self.tracks.items()}
        dup = Timeline(name or self.name + " copy", f"{self.uid}-dup{len(CALLS)}", self.fps,
                       self.start, self.end, tracks)
        if project is not None and project.__dict__.get("dup_copies_settings"):
            # Unverified: whether Resolve's copy of a custom timeline keeps its settings. Off by
            # default, which keeps the copy starting from the project's as it always did here.
            dup.settings = dict(self.settings)
            dup.flipped = self.__dict__.get("flipped", False)
        if project is not None:
            project.add(dup)
            project.current = dup  # Resolve makes the copy current (spike 18)
        return dup


def _copy_item(it):
    new = copy.copy(it)
    new.graph = Graph([tuple(n) for n in it.graph.nodes], it.graph.state) if it.graph else None
    new.props = dict(it.props)  # a duplicate's transform is its own, as in Resolve
    new.uid = "item-%d" % next(_ITEM_IDS)  # and so is its unique id
    new.effects = [Effect(new, e.category, e.id, e.name, e.enabled) for e in it.effects]
    return new


class Folder(Fake):
    def __init__(self, name, clips=(), subs=()):
        self.name, self.clips, self.subs = name, list(clips), list(subs)

    def GetName(self): return self.name
    def GetClipList(self): return list(self.clips)
    def GetSubFolderList(self): return list(self.subs)


MARKER_COLORS = ("Blue", "Cyan", "Green", "Yellow", "Red", "Pink", "Purple", "Fuchsia",
                 "Rose", "Lavender", "Sky", "Mint", "Lemon", "Sand", "Cocoa", "Cream")
# path -> clip properties ImportMedia gives the clip it makes for that file.
IMPORT_PROPS = {}


class Pool(Fake):
    def __init__(self, root, project=None):
        self.root, self.project, self.current = root, project, root
        self.autosync_separate = True  # the synced audio is an item of its own on a timeline
        self.autosync_offset = 0  # timeline frames: where the synced audio's start lands
        self.relink_ok = True  # RelinkClips says yes and moves the clips
        self.relink_stuck = False  # RelinkClips says yes and moves nothing
        self.relink_drift = {}  # properties every relinked clip then reads differently

    def GetRootFolder(self): return self.root
    def GetCurrentFolder(self): return self.current

    def SetCurrentFolder(self, folder):
        _log(self, "SetCurrentFolder", getattr(folder, "name", folder))
        self.current = folder
        return True

    def AddSubFolder(self, parent, name):
        _log(self, "AddSubFolder", getattr(parent, "name", parent), name)
        folder = Folder(name)
        parent.subs.append(folder)
        return folder

    move_ok = True  # MoveClips says yes and moves the clips
    move_stuck = False  # MoveClips says yes and moves nothing

    def MoveClips(self, clips, target):
        """Moves each clip out of whichever folder holds it into target."""
        _log(self, "MoveClips", [c.name for c in clips], getattr(target, "name", target))
        if not self.move_ok:
            return False
        if self.move_stuck:
            return True
        stack = [self.root]
        while stack:
            f = stack.pop()
            f.clips = [c for c in f.clips if c not in clips]
            stack.extend(f.subs)
        target.clips.extend(clips)
        return True

    def RelinkClips(self, clips, folder_path):
        _log(self, "RelinkClips", [c.name for c in clips], folder_path)
        if not self.relink_ok:
            return False
        if self.relink_stuck:
            return True
        for c in clips:  # Resolve updates the folder; the file name stays
            c.props["File Path"] = os.path.join(folder_path, os.path.basename(c.props["File Path"]))
            c.props.update(self.relink_drift)
        return True

    def ImportMedia(self, paths):
        _log(self, "ImportMedia", list(paths))
        clips = [Clip(p.rsplit("/", 1)[-1], f"import-{len(CALLS)}-{n}",
                      {"File Path": p, **IMPORT_PROPS.get(p, {})})
                 for n, p in enumerate(paths)]
        self.current.clips.extend(clips)
        return clips

    # path -> {"video": [[(name, record, frames[, props]), ...] per track], "audio": [...]}
    # that ImportTimelineFromFile places (set on the instance); props {"transition": True}
    # makes an item with no media-pool clip, as Resolve places a transition; an unlisted
    # path answers None (Resolve could not read the file). The clips land in the open bin.
    def ImportTimelineFromFile(self, path, options=None):
        _log(self, "ImportTimelineFromFile", path, dict(options or {}))
        layout = self.__dict__.get("import_layout", {}).get(path)
        if layout is None:
            return None
        # rename_import (set on the instance) is the name Resolve gives the timeline instead
        tl = self.CreateEmptyTimeline(self.__dict__.get("rename_import") or
                                      (options or {}).get("timelineName") or "Imported")

        def item(name, rec, n, props=None):
            props = dict(props or {})
            clip = None
            if not props.pop("transition", False):
                clip = Clip(name, f"imp-{name}", {"File Path": path})
                self.current.clips.append(clip)
            return Item(name, tl.start + rec, tl.start + rec + n, clip,
                        props={"ZoomX": 1.0, "ZoomY": 1.0, **props})

        tl.tracks = {kind: [[item(*row) for row in track] for track in tracks]
                     for kind, tracks in layout.items()}
        return tl

    def CreateEmptyTimeline(self, name):
        _log(self, "CreateEmptyTimeline", name)
        fps = float(self.project.settings.get("timelineFrameRate", 25)) if self.project else 25.0
        start = int(round(3600 * fps))
        tl = Timeline(name, f"new-{len(CALLS)}", fps, start, start,
                      tracks={"video": [[]], "audio": [[]]})
        tl.tc_start = True
        if self.project is not None:
            self.project.add(tl)
        return tl

    def AppendToTimeline(self, items):
        # Resolve 21.0.4.5 (spike 18): True for an imported .srt, and nothing placed.
        # A clipInfo lands on the current timeline, on its trackIndex only when that
        # track exists; the call is truthy whether or not anything was placed.
        _log(self, "AppendToTimeline", items)
        tl = self.project.current if self.project is not None else None
        placed = []
        for info in items or []:
            if not isinstance(info, dict) or tl is None:
                continue
            placed += _place(tl, info)
        return placed or True

    def AutoSyncAudio(self, items, settings):
        _log(self, "AutoSyncAudio", [getattr(i, "name", i) for i in items], dict(settings))
        video = [c for c in items if c.has("video")]
        audio = [c for c in items if not c.has("video")]
        if not video or not audio:
            return False
        video[0].linked = (audio[0], self.autosync_offset)
        video[0].props["Synced Audio"] = audio[0].name
        return True


def _place(tl, info):
    clip = info["mediaPoolItem"]
    kinds = [k for k, t in (("video", 1), ("audio", 2))
             if info.get("mediaType") in (None, t) and clip.has(k)]
    track = int(info.get("trackIndex", 1))
    s0, s1 = info.get("startFrame", 0), info.get("endFrame")
    clip_fps = float(str(clip.props.get("FPS") or tl.fps).split()[0])
    length = int(round((s1 - s0) * tl.fps / clip_fps))
    rec = int(info.get("recordFrame", tl.end))
    placed = []
    for kind in kinds:
        tracks = tl.tracks.setdefault(kind, [])
        if track > len(tracks):
            continue
        it = Item(clip.name, rec, rec + length, clip, nodes=None if kind == "audio" else
                  (("", "", None),), source=(s0, s1))
        tracks[track - 1].append(it)
        placed.append(it)
        tl.end = max(tl.end, it.end)
        for k in range(1, clip.audio_streams if kind == "audio" else 1):  # the spill
            while len(tracks) <= track - 1 + k:
                tracks.append([])
            extra = Item(clip.name, rec, rec + length, clip, nodes=None, source=(s0, s1))
            tracks[track - 1 + k].append(extra)
            placed.append(extra)
    pool = tl.project.pool if getattr(tl, "project", None) is not None else None
    if clip.linked and "audio" in kinds and pool is not None and pool.autosync_separate:
        audio, offset = clip.linked
        a_tracks = tl.tracks.get("audio", [])
        if track + 1 <= len(a_tracks):
            a_fps = float(str(audio.props.get("FPS") or tl.fps).split()[0])
            skip = max(0, -offset)
            a_len = int(audio.props.get("Frames", length)) * tl.fps / a_fps - skip
            start = rec + max(0, offset)
            end = min(rec + length, start + int(round(a_len)))
            it = Item(audio.name, start, end, audio, nodes=None,
                      source=(int(round(skip * a_fps / tl.fps)), None))
            a_tracks[track].append(it)
            placed.append(it)
    return placed


class Project(Fake):
    def __init__(self, name="RP Automation Sandbox", uid="sandbox-id", timelines=(),
                 current=None, root=None, jobs=(), rendering=False):
        self.name, self.uid = name, uid
        self.timelines = []
        for tl in timelines:
            self.add(tl)
        self.fmt = {"format": "mov", "codec": "ProRes422HQ"}
        self.render_settings = {}
        self._ids = itertools.count(1)
        self.current = current
        self.pool = Pool(root or Folder("Master"), self)
        self.jobs = [dict(j) for j in jobs]
        self.rendering = rendering
        self.groups = []  # the colour groups
        self.refuse_group = False  # AddColorGroup answers None and makes nothing
        self.refuse = set()  # SetRenderSettings keys this fake refuses
        self.render_mode = 1  # 0 Individual clips, 1 Single clip
        self.stuck_mode = False  # SetCurrentRenderMode says yes and changes nothing
        self.ignore_settings = set()  # project SetSetting keys a modal dialog swallows
        self.reset_on = {}  # project SetSetting key -> {other key: value} Resolve changes with it
        self.flip_resets = {}  # settings a timeline's first useCustomSettings write changes
        self.flip_each_time = False  # a repeat write changes them again
        self.dup_copies_settings = False  # DuplicateTimeline keeps a custom timeline's settings
        self.settings = {"colorScienceMode": "davinciYRGBColorManagedv2",
                         "timelineResolutionWidth": "3840", "timelineResolutionHeight": "2160",
                         "timelineFrameRate": "25"}

    def GetName(self): return self.name
    def GetUniqueId(self): return self.uid
    def GetTimelineCount(self): return len(self.timelines)

    def GetTimelineByIndex(self, i):
        return self.timelines[i - 1] if 1 <= i <= len(self.timelines) else None

    def GetCurrentTimeline(self): return self.current
    def GetMediaPool(self): return self.pool
    def GetColorGroupsList(self): return list(self.groups)

    def AddColorGroup(self, name):
        _log(self, "AddColorGroup", name)
        if self.refuse_group:
            return None
        self.groups.append(ColorGroup(name))
        return self.groups[-1]

    def DeleteColorGroup(self, group):  # seen on 21.2.2: its clips are ungrouped
        _log(self, "DeleteColorGroup", group.name)
        self.groups = [g for g in self.groups if g is not group]
        for tl in self.timelines:
            for it in (i for track in tl.tracks["video"] for i in track):
                it.group = None if it.group is group else it.group
        return True

    def GetSetting(self, key=None): return self.settings.get(key)
    def GetSettings(self): return dict(self.settings)

    def SetSetting(self, key, value):
        # Project-level settings, as a timeline's: the call says True. `ignore_settings` is a
        # Resolve with a modal dialog open, which swallows a write and still says True;
        # `reset_on` ({key: {other key: value}}) is a key whose write makes Resolve change another.
        _log(self, "SetSetting", key, value)
        if key not in self.ignore_settings:
            self.settings[key] = str(value)
            self.settings.update(self.reset_on.get(key, {}))
        return True

    refuse_settings = ()  # keys SetSettings answers False for

    def SetSettings(self, settings):  # as Timeline.SetSettings: one by one, not seen live
        _log(self, "SetSettings", dict(settings))
        for key, value in settings.items():
            if key not in self.refuse_settings:
                self.settings[key] = value
                self.settings.update(self.reset_on.get(key, {}))
        return not set(settings) & set(self.refuse_settings)

    def GetRenderJobList(self): return [dict(j) for j in self.jobs]

    def GetRenderJobStatus(self, job_id):
        job = next((j for j in self.jobs if j["JobId"] == job_id), None)
        return {"JobStatus": job.get("_status", "Ready"), "CompletionPercentage": 0} if job else {}

    def DeleteRenderJob(self, job_id):
        _log(self, "DeleteRenderJob", job_id)
        before = len(self.jobs)
        self.jobs = [j for j in self.jobs if j["JobId"] != job_id]
        return len(self.jobs) < before

    def IsRenderingInProgress(self): return self.rendering

    def GetCurrentRenderFormatAndCodec(self):
        return dict(self.fmt)

    def add(self, tl):
        tl.project = self
        self.timelines.append(tl)

    def SetCurrentTimeline(self, tl):
        _log(self, "SetCurrentTimeline", getattr(tl, "name", tl))
        self.current = tl
        return True

    def GetRenderFormats(self):
        return {"MP4": "mp4", "QuickTime": "mov"}

    def GetRenderCodecs(self, fmt):
        return {"mov": {"Apple ProRes 422 HQ": "ProRes422HQ"},
                "mp4": {"H.264": "H264", "H.265": "H265"}}.get(fmt, {})

    resolutions = ((1920, 1080), (3840, 2160))  # what GetRenderResolutions lists

    def GetRenderResolutions(self, fmt=None, codec=None):  # not seen live
        _log(self, "GetRenderResolutions", fmt, codec)
        return [{"Width": w, "Height": h} for w, h in self.resolutions]

    def SetCurrentRenderFormatAndCodec(self, fmt, codec):
        _log(self, "SetCurrentRenderFormatAndCodec", fmt, codec)
        if fmt == "unknown":
            return False
        self.fmt = {"format": fmt, "codec": codec}
        return True

    def GetCurrentRenderMode(self):
        return self.render_mode

    def SetCurrentRenderMode(self, mode):
        _log(self, "SetCurrentRenderMode", mode)
        if mode not in (0, 1):
            return False
        if not self.stuck_mode:
            self.render_mode = mode
        return True

    def SetRenderSettings(self, settings):
        # Resolve keeps every field until something sets it again.
        _log(self, "SetRenderSettings", settings)
        if self.refuse & set(settings):
            return False
        self.render_settings.update(settings)
        return True

    def RefreshLUTList(self):
        _log(self, "RefreshLUTList")
        return True

    def AddRenderJob(self):
        _log(self, "AddRenderJob")
        rs = self.render_settings
        jid = f"job-{next(self._ids)}"
        tl = self.current
        span = ((tl.GetStartFrame(),
                 tl.GetEndFrame() - 1 + tl.__dict__.get("range_overrun", 0))
                if rs.get("SelectAllFrames") else (rs.get("MarkIn"), rs.get("MarkOut")))
        self.jobs.append({"JobId": jid, "RenderJobName": f"Job {len(self.jobs) + 1}",
                          "MarkIn": span[0], "MarkOut": span[1],
                          "TimelineName": self.current.GetName(),
                          "TargetDir": rs.get("TargetDir"),
                          "OutputFilename": f"{rs.get('CustomName')}.{self.fmt['format']}",
                          "FormatWidth": rs.get("FormatWidth"),
                          "FormatHeight": rs.get("FormatHeight"),
                          "VideoFormat": self.fmt["format"], "VideoCodec": self.fmt["codec"],
                          **{k: rs[k] for k in ("FrameRate", "AudioCodec", "AudioSampleRate",
                                                "AudioBitDepth", "FlatPass",
                                                "DisableSizingAndBlankingOutput") if k in rs}})
        return jid


class ProjectManager(Fake):
    def __init__(self, project):
        self.project = project
        self.save_fails = False  # SaveProject answers False
        self.export_fails = False  # ExportProject answers False and writes nothing

    def GetCurrentProject(self): return self.project

    def SaveProject(self):
        _log(self, "SaveProject")
        return not self.save_fails

    def ExportProject(self, name, path, with_stills_and_luts=True):
        # Resolve 21.2.1 stub: ExportProject(projectName, filePath, withStillsAndLUTs=True) -> bool.
        _log(self, "ExportProject", name, path)
        if self.export_fails or name != self.project.GetName():
            return False
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"project": name, "timelines": [t.GetName() for t in self.project.timelines]}, f)
        return True


class Resolve(Fake):
    # Constants as Resolve 21.0.4.5 answers them (read live, 2026-09-29): floats.
    SUBTITLE_LANGUAGE = 0.0
    SUBTITLE_CAPTION_PRESET = 1.0
    SUBTITLE_CHARS_PER_LINE = 2.0
    SUBTITLE_LINE_BREAK = 3.0
    SUBTITLE_GAP = 4.0
    AUTO_CAPTION_AUTO = 0.0
    AUTO_CAPTION_ENGLISH = 3.0
    AUTO_CAPTION_SUBTITLE_DEFAULT = 0.0
    AUTO_CAPTION_LINE_SINGLE = 1.0
    AUTO_CAPTION_LINE_DOUBLE = 2.0
    # AutoSyncAudio's keys and values, named as in the scripting README's Audio Sync
    # Settings. The two channel values are the README's; the others are stand-ins that
    # no live Resolve has confirmed yet.
    AUDIO_SYNC_MODE = 10.0
    AUDIO_SYNC_CHANNEL_NUMBER = 11.0
    AUDIO_SYNC_RETAIN_EMBEDDED_AUDIO = 12.0
    AUDIO_SYNC_RETAIN_VIDEO_METADATA = 13.0
    AUDIO_SYNC_WAVEFORM = 20.0
    AUDIO_SYNC_TIMECODE = 21.0
    AUDIO_SYNC_CHANNEL_AUTOMATIC = -1
    AUDIO_SYNC_CHANNEL_MIX = -2
    # ExportLUT's types, named in the 21.2 stub; the values are stand-ins.
    EXPORT_LUT_17PTCUBE = 0.0
    EXPORT_LUT_33PTCUBE = 1.0
    EXPORT_LUT_65PTCUBE = 2.0
    EXPORT_LUT_PANASONICVLUT = 3.0
    # FlatPass's constants; the values are the stub's.
    FLAT_PASS_OFF = 0.0
    FLAT_PASS_WITH_CLIP_SETTINGS = 1.0
    FLAT_PASS_ALWAYS_ON = 2.0
    # Two of the stub's composite modes; the values are stand-ins.
    COMPOSITE_NORMAL = 0.0
    COMPOSITE_SCREEN = 5.0

    def __init__(self, project, page="edit"):
        self.pm, self.page = ProjectManager(project), page
        project.resolve = self

    def __getattr__(self, name):
        # An unknown resolve.CONSTANT reads as None, silently, as in Resolve.
        if name.isupper():
            return None
        return Fake.__getattr__(self, name)

    def GetProjectManager(self): return self.pm

    effects_list = {}  # media type -> [{category, id, name}]; a test sets its own on the instance

    def GetEffectsList(self, media_type=None):
        return [dict(e) for e in self.effects_list.get(media_type or "video", [])]

    def ValidateDCTL(self, source):  # the stub's: None for a good source, else the error
        _log(self, "ValidateDCTL", source)
        return None if "__DEVICE__" in source else "error: no transform function"

    def GetProductName(self): return "DaVinci Resolve Studio"
    def GetVersionString(self): return "21.0.4.5"
    def GetCurrentPage(self): return self.page

    def OpenPage(self, page):
        _log(self, "OpenPage", page)
        self.page = page
        return True


class Session:
    """Stands in for ResolveSession."""

    def __init__(self, resolve):
        self.resolve = resolve

    def get(self):
        return self.resolve

    def project(self):
        pm = self.resolve.GetProjectManager()
        return self.resolve, pm, pm.GetCurrentProject()


class SettingsReads:
    """Context manager: records each GetSettings() and each GetSetting() with
    no key on the fake timelines and projects, the two forms the settings guard
    reads with. A keyed GetSetting is the build's own read-back and is not
    counted. `calls` holds 'Timeline.GetSettings' style names."""

    def __init__(self):
        self.calls = []
        self._patches = []

    def __enter__(self):
        for cls in (Timeline, Project):
            for name in ("GetSettings", "GetSetting"):
                def spy(obj, *args, _real=getattr(cls, name), _cls=cls, _name=name, **kw):
                    key = args[0] if args else kw.get("key")
                    if _name == "GetSettings" or key is None:
                        self.calls.append(f"{_cls.__name__}.{_name}")
                    return _real(obj, *args, **kw)
                patch = mock.patch.object(cls, name, spy)
                patch.start()
                self._patches.append(patch)
        return self

    def __exit__(self, *exc):
        while self._patches:
            self._patches.pop().stop()
