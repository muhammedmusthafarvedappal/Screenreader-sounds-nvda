# -*- coding: utf-8 -*-
"""Huawei Sound Schemes: object sounds for NVDA using Huawei screen reader sounds."""
import array
import json
import os
import queue
import threading
import time
import wave

import api
import config
import controlTypes
import globalPluginHandler
import gui
import nvwave
import ui
import wx
from gui import guiHelper, nvdaControls
from gui.settingsDialogs import NVDASettingsDialog, SettingsPanel
from logHandler import log
from scriptHandler import script

_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "sounds")
_RATE, _CH = 44100, 2

# folder name -> label shown in the settings list
SCHEMES = [
    ("classic", "Classic"),
    ("concise", "Concise"),
    ("fashion2", "Fashion 2"),
    ("customer1", "Customer 1"),
    ("customer2", "Customer 2"),
    ("customer3", "Customer 3"),
]
SECTION = "huaweiSoundSchemes"
config.conf.spec[SECTION] = {
    "enabled": "boolean(default=True)",
    "scheme": "string(default='classic')",
    "volume": "integer(default=80, min=0, max=100)",
    "soundVolumes": "string(default='{}')",          # percent for single sounds, as JSON: {"hyperlink": 150}
}

# every sound the add-on plays: key -> what the person hears it for
EVENTS = [
    ("view_focused", "Moving to an ordinary object"),
    ("view_hover_enter_enabled", "Moving to a button or other control you can activate"),
    ("view_hover_enter", "Moving to an unavailable (disabled) control"),
    ("hyperlink", "Moving to a link"),
    ("enter_rotor", "Moving to a list, table, toolbar or dialog; opening a menu bar"),
    ("exit_rotor", "Closing a menu"),
    ("long_clicked", "Opening a context menu"),
    ("view_clicked", "Activating or changing a control (check box, button)"),
    ("view_scrolled", "Changing a slider or progress value"),
    ("view_text_changed", "Typing in an edit field"),
    ("notification_state_changed", "Alerts and notifications"),
    ("ready", "The sound for switching the scheme on"),
]


def _roles(*names):
    out = set()
    for n in names:
        r = getattr(controlTypes.Role, n, None)
        if r is not None:
            out.add(r)
    return out


ACTIONABLE = _roles("BUTTON", "TOGGLEBUTTON", "CHECKBOX", "RADIOBUTTON", "MENUITEM",
                    "CHECKMENUITEM", "RADIOMENUITEM", "TAB", "COMBOBOX", "SPINBUTTON",
                    "SPLITBUTTON", "DROPDOWNBUTTON", "MENUBUTTON", "TREEVIEWBUTTON")
LINKS = _roles("LINK", "BANNER_LINK") | set()
CONTAINERS = _roles("LIST", "TREEVIEW", "TABLE", "TOOLBAR", "MENUBAR", "TABCONTROL",
                    "DIALOG", "GROUPING", "TREEVIEWITEM_CONTAINER", "TABLEBODY")
EDITS = _roles("EDITABLETEXT", "PASSWORDEDIT", "TERMINAL")
SLIDERS = _roles("SLIDER", "SCROLLBAR", "PROGRESSBAR", "SPINBUTTON", "DIAL")
MENUS = _roles("MENU", "POPUPMENU")
ALERTS = _roles("ALERT", "TOOLTIP", "STATUSBAR")


def _state(name):
    return getattr(controlTypes.State, name, None)


class SoundEngine(object):
    """Loads the WAV files of the selected scheme and plays them at the chosen volume."""

    def __init__(self):
        self._raw = {}         # path -> array('h')
        self._scaled = {}      # (path, volume, level) -> bytes
        self._player = None
        self._last = {}
        self._q = queue.Queue()
        self._thread = None
        self._levels = {}

    # -- thread
    def _start(self):
        if self._thread is None or not self._thread.is_alive():
            self._thread = threading.Thread(target=self._run, daemon=True, name="huawei-sounds")
            self._thread.start()

    def _run(self):
        while True:
            item = self._q.get()
            if item is None:
                return
            # only the newest request counts: skipping through objects quickly must not build a queue
            try:
                while True:
                    item = self._q.get_nowait()
                    if item is None:
                        return
            except queue.Empty:
                pass
            kind = item[0]
            try:
                if kind == "play":
                    _, path, volume, level = item
                    player = self._open()
                    player.stop()
                    player.feed(self._data(path, volume, level))
                elif kind == "preload":
                    for path in item[1]:
                        self._load(path)
            except Exception:
                log.error("Huawei sound schemes: sound thread", exc_info=True)
                self.close()

    def _open(self):
        if self._player is not None:
            return self._player
        try:
            dev = config.conf["audio"]["outputDevice"]
        except Exception:
            dev = config.conf["speech"]["outputDevice"]
        kw = dict(channels=_CH, samplesPerSec=_RATE, bitsPerSample=16,
                  outputDevice=dev, wantDucking=False)
        try:
            kw["purpose"] = nvwave.AudioPurpose.SOUNDS
            self._player = nvwave.WavePlayer(**kw)
        except Exception:
            kw.pop("purpose", None)
            self._player = nvwave.WavePlayer(**kw)
        return self._player

    def close(self):
        if self._player is not None:
            try:
                self._player.close()
            except Exception:
                pass
            self._player = None

    def stop(self):
        self._q.put(None)
        self.close()
        self._thread = None

    def path(self, scheme, key):
        if key in ("hyperlink", "long_clicked", "ready", "keys"):
            p = os.path.join(_DIR, "common", key + ".wav")
        else:
            p = os.path.join(_DIR, scheme, key + ".wav")
        return p if os.path.isfile(p) else None

    def _load(self, path):
        raw = self._raw.get(path)
        if raw is None:
            with wave.open(path, "rb") as w:
                raw = array.array("h")
                raw.frombytes(w.readframes(w.getnframes()))
            self._raw[path] = raw
        return raw

    def _data(self, path, volume, level=100):
        k = (path, volume, level)
        d = self._scaled.get(k)
        if d is None:
            raw = self._load(path)
            f = max(0, min(100, volume)) / 100.0
            f = f * f * 1.6 * max(0, min(200, level)) / 100.0      # gentle curve; level = this sound's own percent
            d = array.array("h", [max(-32768, min(32767, int(x * f))) for x in raw]).tobytes()
            if len(self._scaled) > 400:
                self._scaled.clear()
            self._scaled[k] = d
        return d

    def preload(self, scheme):
        """Read the sounds of the scheme into memory in the background (the first play is then instant)."""
        paths = [p for p in (self.path(scheme, k) for k, _ in EVENTS) if p]
        self._start()
        self._q.put(("preload", paths))

    def levels(self):
        try:
            self._levels = {k: int(v) for k, v in json.loads(_cfg()["soundVolumes"] or "{}").items()}
        except Exception:
            self._levels = {}
        return self._levels

    def play(self, scheme, key, volume, throttle=0.03, level=None):
        now = time.time()
        if now - self._last.get(key, 0) < throttle:
            return
        self._last[key] = now
        p = self.path(scheme, key)
        if not p:
            return
        if level is None:
            level = self.levels().get(key, 100)
        self._start()
        self._q.put(("play", p, volume, level))


engine = SoundEngine()


def _cfg():
    return config.conf[SECTION]


# ---------------------------------------------------------------------- settings
class HuaweiSoundSchemesPanel(SettingsPanel):
    title = "Huawei Sound Schemes"

    def makeSettings(self, settingsSizer):
        h = guiHelper.BoxSizerHelper(self, sizer=settingsSizer)
        self.enableCheck = h.addItem(wx.CheckBox(self, label="&Enable Huawei sound schemes"))
        self.enableCheck.SetValue(bool(_cfg()["enabled"]))
        self.schemeList = h.addLabeledControl(
            "Sound &schemes (press Space to check one):",
            nvdaControls.CustomCheckListBox, choices=[n for _, n in SCHEMES])
        cur = _cfg()["scheme"]
        for i, (key, _) in enumerate(SCHEMES):
            self.schemeList.Check(i, key == cur)
        self.schemeList.SetSelection(max(0, [k for k, _ in SCHEMES].index(cur))
                                     if cur in [k for k, _ in SCHEMES] else 0)
        self.volume = h.addLabeledControl(
            "&Volume of the sound scheme:", wx.Slider,
            value=int(_cfg()["volume"]), minValue=0, maxValue=100)
        self._levels = dict(engine.levels())
        self.eventChoice = h.addLabeledControl(
            "Sound &event (each sound has its own volume):", wx.Choice, choices=[label for _, label in EVENTS])
        self.eventChoice.SetSelection(0)
        self.levelSlider = h.addLabeledControl(
            "Volume of the &selected sound (percent, 100 = normal, 0 = silent):", wx.Slider,
            value=self._levels.get(EVENTS[0][0], 100), minValue=0, maxValue=200)
        self.eventChoice.Bind(wx.EVT_CHOICE, self._onEvent)
        self.levelSlider.Bind(wx.EVT_SLIDER, self._onLevel)
        self.schemeList.Bind(wx.EVT_CHECKLISTBOX, self._onCheck)
        self.schemeList.Bind(wx.EVT_LISTBOX, self._onSelect)
        self.volume.Bind(wx.EVT_SLIDER, self._onVolume)

    def _currentKey(self):
        return EVENTS[max(0, self.eventChoice.GetSelection())][0]

    def _onEvent(self, evt):
        self.levelSlider.SetValue(self._levels.get(self._currentKey(), 100))
        self._previewEvent()
        evt.Skip()

    def _onLevel(self, evt):
        self._levels[self._currentKey()] = int(self.levelSlider.GetValue())
        self._previewEvent()
        evt.Skip()

    def _previewEvent(self):
        checked = [i for i in range(self.schemeList.GetCount()) if self.schemeList.IsChecked(i)]
        scheme = SCHEMES[checked[0]][0] if checked else _cfg()["scheme"] or SCHEMES[0][0]
        engine.play(scheme, self._currentKey(), self.volume.GetValue(), throttle=0,
                    level=self._levels.get(self._currentKey(), 100))

    def _preview(self, index):
        if 0 <= index < len(SCHEMES):
            key = SCHEMES[index][0]
            vol = self.volume.GetValue()
            engine.play(key, "view_focused", vol, throttle=0)
            wx.CallLater(180, engine.play, key, "view_clicked", vol, 0)

    def _onCheck(self, evt):
        i = evt.GetInt()
        if self.schemeList.IsChecked(i):               # only one scheme can be active
            for j in range(self.schemeList.GetCount()):
                if j != i:
                    self.schemeList.Check(j, False)
        self._preview(i)

    def _onSelect(self, evt):
        self._preview(self.schemeList.GetSelection())
        evt.Skip()

    def _onVolume(self, evt):
        idx = self.schemeList.GetSelection()
        checked = [i for i in range(self.schemeList.GetCount()) if self.schemeList.IsChecked(i)]
        self._preview(checked[0] if checked else max(idx, 0))
        evt.Skip()

    def onSave(self):
        checked = [i for i in range(self.schemeList.GetCount()) if self.schemeList.IsChecked(i)]
        _cfg()["scheme"] = SCHEMES[checked[0]][0] if checked else ""
        _cfg()["volume"] = int(self.volume.GetValue())
        _cfg()["enabled"] = bool(self.enableCheck.GetValue())
        _cfg()["soundVolumes"] = json.dumps({k: v for k, v in self._levels.items() if v != 100})
        if _cfg()["scheme"]:
            engine.preload(_cfg()["scheme"])


# ---------------------------------------------------------------------- plugin
class GlobalPlugin(globalPluginHandler.GlobalPlugin):
    def __init__(self):
        super().__init__()
        self._origSpeakTextInfo = None
        if HuaweiSoundSchemesPanel not in NVDASettingsDialog.categoryClasses:
            NVDASettingsDialog.categoryClasses.append(HuaweiSoundSchemesPanel)   # last category
        self._hookBrowseMode()
        if _cfg()["enabled"] and _cfg()["scheme"]:
            engine.preload(_cfg()["scheme"])

    def terminate(self):
        try:
            NVDASettingsDialog.categoryClasses.remove(HuaweiSoundSchemesPanel)
        except ValueError:
            pass
        self._unhookBrowseMode()
        engine.stop()
        super().terminate()

    # -- helpers
    def _active(self):
        c = _cfg()
        return bool(c["enabled"]) and bool(c["scheme"])

    def _play(self, key):
        c = _cfg()
        if not (c["enabled"] and c["scheme"]):
            return
        engine.play(c["scheme"], key, int(c["volume"]))

    def _hasState(self, obj, name):
        s = _state(name)
        try:
            return s is not None and s in obj.states
        except Exception:
            return False

    def _keyForObject(self, obj):
        try:
            role = obj.role
        except Exception:
            return "view_focused"
        if self._hasState(obj, "LINKED") or role in LINKS:
            return "hyperlink"
        if self._hasState(obj, "UNAVAILABLE"):
            return "view_hover_enter"
        if role in ACTIONABLE:
            return "view_hover_enter_enabled"
        if role in CONTAINERS:
            return "enter_rotor"
        return "view_focused"

    def _playForObject(self, obj):
        key = self._keyForObject(obj)
        c = _cfg()
        if key == "view_hover_enter_enabled" and not engine.path(c["scheme"], key):
            key = "view_focused"          # schemes without a special 'actionable' sound
        self._play(key)

    # -- NVDA events
    def event_gainFocus(self, obj, nextHandler):
        try:
            if self._active():
                self._playForObject(obj)
        except Exception:
            log.error("Huawei sound schemes: gainFocus", exc_info=True)
        nextHandler()

    def event_becomeNavigatorObject(self, obj, nextHandler, isFocus=False):
        try:
            if self._active() and not isFocus:
                self._playForObject(obj)
        except Exception:
            log.error("Huawei sound schemes: navigator", exc_info=True)
        nextHandler()

    def event_stateChange(self, obj, nextHandler):
        try:
            if self._active() and obj is api.getFocusObject() and obj.role in ACTIONABLE:
                self._play("view_clicked")
        except Exception:
            log.error("Huawei sound schemes: stateChange", exc_info=True)
        nextHandler()

    def event_valueChange(self, obj, nextHandler):
        try:
            if self._active() and obj is api.getFocusObject() and obj.role in SLIDERS:
                self._play("view_scrolled")
        except Exception:
            log.error("Huawei sound schemes: valueChange", exc_info=True)
        nextHandler()

    def event_typedCharacter(self, obj, nextHandler, ch=None):
        try:
            if self._active() and obj.role in EDITS:
                self._play("view_text_changed")
        except Exception:
            log.error("Huawei sound schemes: typed", exc_info=True)
        nextHandler()

    def event_menuStart(self, obj, nextHandler):
        try:
            if getattr(controlTypes.Role, "POPUPMENU", None) == obj.role:
                self._play("long_clicked")
            else:
                self._play("enter_rotor")
        except Exception:
            log.error("Huawei sound schemes: menuStart", exc_info=True)
        nextHandler()

    def event_menuEnd(self, obj, nextHandler):
        try:
            self._play("exit_rotor")
        except Exception:
            log.error("Huawei sound schemes: menuEnd", exc_info=True)
        nextHandler()

    def event_alert(self, obj, nextHandler):
        try:
            self._play("notification_state_changed")
        except Exception:
            log.error("Huawei sound schemes: alert", exc_info=True)
        nextHandler()

    def event_UIA_notification(self, obj, nextHandler, *args, **kwargs):
        try:
            self._play("notification_state_changed")
        except Exception:
            log.error("Huawei sound schemes: notification", exc_info=True)
        nextHandler()

    # -- browse mode (web pages, documents): sound for the element NVDA reads
    def _hookBrowseMode(self):
        try:
            import speech
            import speech.speech as sp
            import browseMode
            self._origSpeakTextInfo = sp.speakTextInfo
            plugin = self
            orig = sp.speakTextInfo

            def speakTextInfo(info, *a, **kw):
                try:
                    if plugin._active() and isinstance(
                            getattr(info, "obj", None), browseMode.BrowseModeTreeInterceptor):
                        reason = kw.get("reason")
                        if reason in (controlTypes.OutputReason.QUICKNAV, controlTypes.OutputReason.CARET):
                            plugin._playForObject(info.NVDAObjectAtStart)
                except Exception:
                    log.debugWarning("Huawei sound schemes: browse mode hook", exc_info=True)
                return orig(info, *a, **kw)

            sp.speakTextInfo = speakTextInfo
            if getattr(speech, "speakTextInfo", None) is orig:
                speech.speakTextInfo = speakTextInfo
            self._patched = speakTextInfo
        except Exception:
            log.error("Huawei sound schemes: cannot hook browse mode", exc_info=True)
            self._origSpeakTextInfo = None

    def _unhookBrowseMode(self):
        if self._origSpeakTextInfo is None:
            return
        try:
            import speech
            import speech.speech as sp
            if sp.speakTextInfo is getattr(self, "_patched", None):
                sp.speakTextInfo = self._origSpeakTextInfo
            if getattr(speech, "speakTextInfo", None) is getattr(self, "_patched", None):
                speech.speakTextInfo = self._origSpeakTextInfo
        except Exception:
            log.error("Huawei sound schemes: cannot unhook", exc_info=True)

    # -- toggle
    @script(
        description="Toggle the Huawei sound schemes on or off",
        category="Huawei Sound Schemes",
        gesture="kb:NVDA+shift+control+h",
    )
    def script_toggleHuaweiSounds(self, gesture):
        c = _cfg()
        c["enabled"] = not c["enabled"]
        if c["enabled"]:
            ui.message("Huawei sound schemes enabled")
            if c["scheme"]:
                engine.play(c["scheme"], "ready", int(c["volume"]), throttle=0)
        else:
            ui.message("Huawei sound schemes disabled")
