# This file is part of Linux Show Player
#
# Copyright 2024
#
# Linux Show Player is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# Linux Show Player is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with Linux Show Player.  If not, see <http://www.gnu.org/licenses/>.

import json
import logging
import math
from dataclasses import dataclass
from enum import Enum
from threading import Event, Lock, Thread
from time import perf_counter

from PyQt5.QtCore import QT_TRANSLATE_NOOP, Qt
from PyQt5.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QPlainTextEdit,
    QPushButton,
    QSpinBox,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from lisp.application import Application
from lisp.core.decorators import async_function
from lisp.core.fade_functions import FadeInType, FadeOutType, ntime
from lisp.core.properties import Property
from lisp.cues.cue import Cue, CueAction, CueState
from lisp.cues.media_cue import MediaCue
from lisp.ui.cuelistdialog import CueSelectDialog
from lisp.ui.settings.cue_settings import CueSettingsRegistry
from lisp.ui.settings.pages import SettingsPage
from lisp.ui.ui_utils import translate
from lisp.ui.widgets import FadeComboBox

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class EffectDescriptor:
    id: str
    label: str
    element: str
    property_name: str
    minimum: float
    maximum: float
    default: float
    step: float = 0.01


class ModulationMode(Enum):
    Instant = "instant"
    Fade = "fade"
    Spline = "spline"
    LFO = "lfo"
    Python = "python"


EQ_LABELS = [
    QT_TRANSLATE_NOOP("EffectCue", "EQ band 1"),
    QT_TRANSLATE_NOOP("EffectCue", "EQ band 2"),
    QT_TRANSLATE_NOOP("EffectCue", "EQ band 3"),
    QT_TRANSLATE_NOOP("EffectCue", "EQ band 4"),
    QT_TRANSLATE_NOOP("EffectCue", "EQ band 5"),
    QT_TRANSLATE_NOOP("EffectCue", "EQ band 6"),
    QT_TRANSLATE_NOOP("EffectCue", "EQ band 7"),
    QT_TRANSLATE_NOOP("EffectCue", "EQ band 8"),
    QT_TRANSLATE_NOOP("EffectCue", "EQ band 9"),
    QT_TRANSLATE_NOOP("EffectCue", "EQ band 10"),
]


EFFECT_DESCRIPTORS = [
    EffectDescriptor(
        id="pan",
        label=QT_TRANSLATE_NOOP("EffectCue", "Panning"),
        element="AudioPan",
        property_name="pan",
        minimum=-1.0,
        maximum=1.0,
        default=0.0,
        step=0.01,
    ),
    EffectDescriptor(
        id="pitch",
        label=QT_TRANSLATE_NOOP("EffectCue", "Pitch"),
        element="Pitch",
        property_name="pitch",
        minimum=0.5,
        maximum=2.0,
        default=1.0,
        step=0.01,
    ),
    EffectDescriptor(
        id="tempo",
        label=QT_TRANSLATE_NOOP("EffectCue", "Tempo"),
        element="Speed",
        property_name="speed",
        minimum=0.25,
        maximum=4.0,
        default=1.0,
        step=0.01,
    ),
    EffectDescriptor(
        id="reverb",
        label=QT_TRANSLATE_NOOP("EffectCue", "Reverb mix"),
        element="Reverb",
        property_name="wet",
        minimum=0.0,
        maximum=1.0,
        default=0.3,
        step=0.01,
    ),
]

for band, label in enumerate(EQ_LABELS):
    EFFECT_DESCRIPTORS.append(
        EffectDescriptor(
            id=f"eq_band_{band}",
            label=label,
            element="Equalizer10",
            property_name=f"band{band}",
            minimum=-24.0,
            maximum=24.0,
            default=0.0,
            step=0.5,
        )
    )

EFFECT_MAP = {descriptor.id: descriptor for descriptor in EFFECT_DESCRIPTORS}


class EffectCue(Cue):
    Name = QT_TRANSLATE_NOOP("CueName", "Effect Cue")
    Category = QT_TRANSLATE_NOOP("CueCategory", "Action cues")

    target_ids = Property(default=[])
    apply_to_all = Property(default=False)
    effect_id = Property(default="pan")
    modulation_mode = Property(default=ModulationMode.Instant.value)
    end_value = Property(default=0.0)
    start_value = Property(default=0.0)
    use_start_value = Property(default=False)
    fade_curve = Property(default=FadeInType.Linear.name)
    spline_points = Property(default=[])
    lfo_frequency = Property(default=0.5)
    lfo_depth = Property(default=0.25)
    lfo_offset = Property(default=0.0)
    lfo_step = Property(default=50)
    python_function = Property(
        default="lambda t, duration, start, end: end"
    )
    python_step = Property(default=50)
    step_resolution = Property(default=25)
    hold_final_value = Property(default=True)

    CueActions = (
        CueAction.Default,
        CueAction.Start,
        CueAction.Stop,
        CueAction.Interrupt,
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.name = translate("CueName", self.Name)

        self._stop_event = Event()
        self._threads = []
        self._controllers = []
        self._controllers_lock = Lock()

    def __start__(self, fade=False):
        executions = self._build_executions()
        if not executions:
            self._ended()
            return False

        self._stop_event.clear()
        self._run_targets(executions)
        return False

    def __stop__(self, fade=False):
        self._stop_event.set()
        for thread in list(self._threads):
            thread.join(timeout=0.1)
        self._threads.clear()
        self._reset_controllers()
        return True

    __interrupt__ = __stop__

    def _descriptor(self):
        return EFFECT_MAP.get(self.effect_id, EFFECT_DESCRIPTORS[0])

    def _build_executions(self):
        targets = []
        if self.apply_to_all:
            for cue in Application().cue_model.filter(MediaCue):
                if cue.state & CueState.IsRunning:
                    targets.append(cue)
        else:
            for cue_id in self.target_ids:
                cue = Application().cue_model.get(cue_id)
                if (
                    isinstance(cue, MediaCue)
                    and cue not in targets
                    and cue.state & CueState.IsRunning
                ):
                    targets.append(cue)

        descriptor = self._descriptor()
        executions = []
        for cue in targets:
            element = cue.media.element(descriptor.element)
            if element is None:
                logger.warning(
                    "Cue %s has no %s element for effect %s",
                    cue.name,
                    descriptor.element,
                    descriptor.id,
                )
                continue
            executions.append((cue, element, descriptor))

        return executions

    @async_function
    def _run_targets(self, executions):
        threads = []
        for execution in executions:
            thread = Thread(
                target=self._run_single_execution,
                args=execution,
                daemon=True,
            )
            thread.start()
            threads.append(thread)

        self._threads = list(threads)

        for thread in threads:
            thread.join()

        self._threads.clear()
        self._ended()

    def _clamp(self, descriptor, value):
        return max(descriptor.minimum, min(descriptor.maximum, value))

    def _current_value(self, element, descriptor):
        try:
            return getattr(element, descriptor.property_name)
        except AttributeError:
            return descriptor.default

    def _run_single_execution(self, cue, element, descriptor):
        try:
            start_value = (
                self.start_value if self.use_start_value else self._current_value(
                    element, descriptor
                )
            )
            start_value = self._clamp(descriptor, start_value)
            target_value = self._clamp(descriptor, self.end_value)

            mode = ModulationMode(self.modulation_mode)
            duration_ms = max(0, int(self.duration))

            if mode == ModulationMode.Instant or duration_ms == 0:
                setattr(element, descriptor.property_name, target_value)
                return

            points = self._generate_control_points(
                mode, descriptor, start_value, target_value, duration_ms
            )

            if not points:
                setattr(element, descriptor.property_name, target_value)
                return

            self._apply_control_points(
                element, descriptor.property_name, points, start_value
            )
        except Exception:  # pragma: no cover - fail-safe
            logger.exception("Error executing Effect Cue")
            self._error()

    def _generate_control_points(
        self, mode, descriptor, start_value, target_value, duration_ms
    ):
        if mode == ModulationMode.Fade:
            return self._fade_points(
                descriptor, start_value, target_value, duration_ms
            )

        if mode == ModulationMode.Spline:
            return self._spline_points(descriptor, start_value)

        if mode == ModulationMode.LFO:
            return self._lfo_points(descriptor, duration_ms)

        if mode == ModulationMode.Python:
            return self._python_points(
                descriptor, start_value, target_value, duration_ms
            )

        return []

    def _fade_points(self, descriptor, start, target, duration_ms):
        if start == target:
            return []

        resolution = max(5, int(self.step_resolution))
        steps = max(2, duration_ms // resolution)
        fade_type = (
            FadeInType[self.fade_curve]
            if target >= start
            else FadeOutType[self.fade_curve]
        )
        functor = fade_type.value
        value_diff = target - start

        points = []
        for step in range(steps + 1):
            position = step / steps
            time_ms = duration_ms * position
            value = round(
                functor(
                    ntime(step, 0, steps),
                    value_diff,
                    start,
                ),
                6,
            )
            points.append((time_ms, self._clamp(descriptor, value)))
        return points

    def _spline_points(self, descriptor, start_value):
        points = []
        data = self.spline_points or []
        if not data:
            return points

        for entry in data:
            try:
                time_ms, value = entry
            except (TypeError, ValueError):
                continue

            points.append((max(0, float(time_ms)), self._clamp(descriptor, value)))

        if points and points[0][0] != 0:
            points.insert(0, (0.0, start_value))

        return sorted(points, key=lambda item: item[0])

    def _lfo_points(self, descriptor, duration_ms):
        resolution = max(5, int(self.lfo_step))
        steps = max(1, duration_ms // resolution)
        points = []
        frequency = max(0.01, float(self.lfo_frequency))
        depth = float(self.lfo_depth)
        offset = float(self.lfo_offset)

        for step in range(steps + 1):
            time_ms = step * resolution
            radians = 2 * math.pi * frequency * (time_ms / 1000.0)
            value = offset + depth * math.sin(radians)
            points.append((time_ms, self._clamp(descriptor, value)))

        return points

    def _python_points(
        self, descriptor, start_value, target_value, duration_ms
    ):
        expression = (self.python_function or "").strip()
        if not expression:
            return []

        try:
            func = eval(
                expression,
                {"__builtins__": {}},
                {"math": math},
            )
        except Exception:
            logger.exception("Invalid python function for Effect Cue")
            return []

        if not callable(func):
            logger.error("Python expression is not callable")
            return []

        resolution = max(5, int(self.python_step))
        steps = max(1, duration_ms // resolution)
        points = []
        duration_sec = duration_ms / 1000.0

        for step in range(steps + 1):
            time_ms = step * resolution
            time_sec = time_ms / 1000.0
            try:
                value = func(time_sec, duration_sec, start_value, target_value)
            except Exception:
                logger.exception("Error evaluating python function")
                break

            points.append((time_ms, self._clamp(descriptor, float(value))))

        return points

    def _apply_control_points(
        self, element, property_name, points, start_value
    ):
        controller = getattr(element, "get_controller", lambda name: None)(
            property_name
        )
        final_value = points[-1][1]

        interrupted = False
        if controller is not None:
            self._register_controller(controller)
            try:
                controller.set({time: value for time, value in points})
                delay = getattr(controller, "delay", 0)
                total = (points[-1][0] + delay) / 1000.0
                interrupted = self._stop_event.wait(total)
            finally:
                controller.reset()
                self._unregister_controller(controller)
        else:
            start = perf_counter()
            for time_ms, value in points:
                wait_time = (time_ms / 1000.0) - (perf_counter() - start)
                if wait_time > 0 and self._stop_event.wait(wait_time):
                    interrupted = True
                    break
                setattr(element, property_name, value)

        if interrupted or not self.hold_final_value:
            setattr(element, property_name, start_value)
        else:
            setattr(element, property_name, final_value)

    def _register_controller(self, controller):
        with self._controllers_lock:
            if controller not in self._controllers:
                self._controllers.append(controller)

    def _unregister_controller(self, controller):
        with self._controllers_lock:
            if controller in self._controllers:
                self._controllers.remove(controller)

    def _reset_controllers(self):
        with self._controllers_lock:
            controllers = list(self._controllers)
            self._controllers.clear()

        for controller in controllers:
            try:
                controller.reset()
            except Exception:
                logger.debug("Controller reset failed", exc_info=True)


class EffectCueSettings(SettingsPage):
    Name = QT_TRANSLATE_NOOP("SettingsPageName", "Effect Cue")

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.setLayout(QVBoxLayout())
        self.layout().setAlignment(Qt.AlignTop)

        self._selected_targets = []
        cues = Application().cue_model.filter(MediaCue)
        self.cueDialog = CueSelectDialog(
            cues=cues,
            selection_mode=QAbstractItemView.ExtendedSelection,
            parent=self,
        )

        self.targetsGroup = QGroupBox(self)
        self.targetsGroup.setLayout(QVBoxLayout())
        self.layout().addWidget(self.targetsGroup)

        self.applyAllCheck = QCheckBox(self.targetsGroup)
        self.applyAllCheck.toggled.connect(self._toggle_target_selection)
        self.targetsGroup.layout().addWidget(self.applyAllCheck)

        self.targetList = QListWidget(self.targetsGroup)
        self.targetsGroup.layout().addWidget(self.targetList)

        self.selectTargetsButton = QPushButton(self.targetsGroup)
        self.selectTargetsButton.clicked.connect(self._select_targets)
        self.targetsGroup.layout().addWidget(self.selectTargetsButton)

        # Effect configuration
        self.effectGroup = QGroupBox(self)
        self.effectGroup.setLayout(QFormLayout())
        self.layout().addWidget(self.effectGroup)

        self.effectCombo = QComboBox(self.effectGroup)
        for descriptor in EFFECT_DESCRIPTORS:
            self.effectCombo.addItem(
                translate("EffectCue", descriptor.label), descriptor.id
            )
        self.effectCombo.currentIndexChanged.connect(self._update_ranges)
        self.effectGroup.layout().addRow(
            translate("EffectCue", "Effect"), self.effectCombo
        )

        self.durationSpin = QSpinBox(self.effectGroup)
        self.durationSpin.setRange(0, 3_600_000)
        self.durationSpin.setSuffix(" ms")
        self.effectGroup.layout().addRow(
            translate("EffectCue", "Duration"), self.durationSpin
        )

        self.useStartCheck = QCheckBox(self.effectGroup)
        self.useStartCheck.toggled.connect(self._toggle_start_spin)
        self.effectGroup.layout().addRow(
            translate("EffectCue", "Use custom start value"),
            self.useStartCheck,
        )

        self.startValueSpin = QDoubleSpinBox(self.effectGroup)
        self.startValueSpin.setDecimals(6)
        self.effectGroup.layout().addRow(
            translate("EffectCue", "Start value"), self.startValueSpin
        )

        self.endValueSpin = QDoubleSpinBox(self.effectGroup)
        self.endValueSpin.setDecimals(6)
        self.effectGroup.layout().addRow(
            translate("EffectCue", "Target value"), self.endValueSpin
        )

        self.modeCombo = QComboBox(self.effectGroup)
        for mode in ModulationMode:
            self.modeCombo.addItem(mode.name.title(), mode.value)
        self.modeCombo.currentIndexChanged.connect(self._update_mode_page)
        self.effectGroup.layout().addRow(
            translate("EffectCue", "Modulation"), self.modeCombo
        )

        self.holdValueCheck = QCheckBox(self.effectGroup)
        self.effectGroup.layout().addRow(
            translate("EffectCue", "Hold final value"), self.holdValueCheck
        )

        self.resolutionSpin = QSpinBox(self.effectGroup)
        self.resolutionSpin.setRange(5, 1000)
        self.resolutionSpin.setSuffix(" ms")
        self.effectGroup.layout().addRow(
            translate("EffectCue", "Resolution"), self.resolutionSpin
        )

        self.modeStack = QStackedWidget(self)
        self.layout().addWidget(self.modeStack)

        # Instant placeholder
        self.instantPage = QWidget(self.modeStack)
        self.instantPage.setLayout(QVBoxLayout())
        self.instantPage.layout().addWidget(
            QLabel(translate("EffectCue", "Instant change."), self.instantPage)
        )
        self.modeStack.addWidget(self.instantPage)

        # Fade page
        self.fadePage = QWidget(self.modeStack)
        self.fadePage.setLayout(QFormLayout())
        self.fadeTypeCombo = FadeComboBox(self.fadePage, mode=FadeComboBox.Mode.FadeIn)
        self.fadePage.layout().addRow(
            translate("EffectCue", "Fade curve"), self.fadeTypeCombo
        )
        self.modeStack.addWidget(self.fadePage)

        # Spline page
        self.splinePage = QWidget(self.modeStack)
        self.spline_points = []
        self.splinePage.setLayout(QVBoxLayout())
        self.splineEdit = QPlainTextEdit(self.splinePage)
        self.splinePage.layout().addWidget(self.splineEdit)
        self.modeStack.addWidget(self.splinePage)

        # LFO page
        self.lfoPage = QWidget(self.modeStack)
        self.lfoPage.setLayout(QFormLayout())
        self.lfoFrequencySpin = QDoubleSpinBox(self.lfoPage)
        self.lfoFrequencySpin.setRange(0.01, 20.0)
        self.lfoFrequencySpin.setDecimals(3)
        self.lfoPage.layout().addRow(
            translate("EffectCue", "Frequency (Hz)"), self.lfoFrequencySpin
        )
        self.lfoDepthSpin = QDoubleSpinBox(self.lfoPage)
        self.lfoDepthSpin.setRange(-10.0, 10.0)
        self.lfoDepthSpin.setDecimals(4)
        self.lfoPage.layout().addRow(
            translate("EffectCue", "Depth"), self.lfoDepthSpin
        )
        self.lfoOffsetSpin = QDoubleSpinBox(self.lfoPage)
        self.lfoOffsetSpin.setRange(-10.0, 10.0)
        self.lfoOffsetSpin.setDecimals(4)
        self.lfoPage.layout().addRow(
            translate("EffectCue", "Offset"), self.lfoOffsetSpin
        )
        self.lfoStepSpin = QSpinBox(self.lfoPage)
        self.lfoStepSpin.setRange(5, 1000)
        self.lfoStepSpin.setSuffix(" ms")
        self.lfoPage.layout().addRow(
            translate("EffectCue", "Step"), self.lfoStepSpin
        )
        self.modeStack.addWidget(self.lfoPage)

        # Python page
        self.pythonPage = QWidget(self.modeStack)
        self.pythonPage.setLayout(QVBoxLayout())
        self.pythonEdit = QPlainTextEdit(self.pythonPage)
        self.pythonPage.layout().addWidget(self.pythonEdit)
        pythonStepLayout = QHBoxLayout()
        pythonStepLabel = QLabel(
            translate("EffectCue", "Step"), self.pythonPage
        )
        self.pythonStepSpin = QSpinBox(self.pythonPage)
        self.pythonStepSpin.setRange(5, 1000)
        self.pythonStepSpin.setSuffix(" ms")
        pythonStepLayout.addWidget(pythonStepLabel)
        pythonStepLayout.addWidget(self.pythonStepSpin)
        self.pythonPage.layout().addLayout(pythonStepLayout)
        self.modeStack.addWidget(self.pythonPage)

        self.retranslateUi()
        self._update_ranges()
        self._update_mode_page()
        self._toggle_target_selection()

    def retranslateUi(self):
        self.targetsGroup.setTitle(translate("EffectCue", "Targets"))
        self.applyAllCheck.setText(
            translate("EffectCue", "Apply to all running media cues")
        )
        self.selectTargetsButton.setText(
            translate("EffectCue", "Select cues…")
        )
        self.effectGroup.setTitle(translate("EffectCue", "Effect"))
        self.splineEdit.setPlaceholderText(
            translate(
                "EffectCue",
                "One time,value pair per line (milliseconds,value)",
            )
        )
        self.pythonEdit.setPlaceholderText(
            translate(
                "EffectCue",
                "Python callable, e.g. lambda t, duration, start, end: end",
            )
        )

    def enableCheck(self, enabled):
        self.setGroupEnabled(self.targetsGroup, enabled)
        self.setGroupEnabled(self.effectGroup, enabled)
        self.modeStack.setEnabled(enabled)

    def loadSettings(self, settings):
        self.applyAllCheck.setChecked(settings.get("apply_to_all", False))
        self.target_ids = list(settings.get("target_ids", []))
        self._refresh_target_list()
        self._toggle_target_selection()

        effect_id = settings.get("effect_id", "pan")
        index = max(0, self.effectCombo.findData(effect_id))
        self.effectCombo.setCurrentIndex(index)

        self.durationSpin.setValue(settings.get("duration", 0))
        self.useStartCheck.setChecked(settings.get("use_start_value", False))
        self.startValueSpin.setValue(settings.get("start_value", 0.0))
        self.endValueSpin.setValue(settings.get("end_value", 0.0))

        mode_value = settings.get("modulation_mode", ModulationMode.Instant.value)
        mode_index = max(0, self.modeCombo.findData(mode_value))
        self.modeCombo.setCurrentIndex(mode_index)

        self.fadeTypeCombo.setCurrentType(settings.get("fade_curve", "Linear"))
        self.spline_points = settings.get("spline_points", [])
        self.splineEdit.setPlainText(self._serialize_spline())

        self.lfoFrequencySpin.setValue(settings.get("lfo_frequency", 0.5))
        self.lfoDepthSpin.setValue(settings.get("lfo_depth", 0.25))
        self.lfoOffsetSpin.setValue(settings.get("lfo_offset", 0.0))
        self.lfoStepSpin.setValue(settings.get("lfo_step", 50))

        self.pythonEdit.setPlainText(settings.get("python_function", ""))
        self.pythonStepSpin.setValue(settings.get("python_step", 50))

        self.resolutionSpin.setValue(settings.get("step_resolution", 25))
        self.holdValueCheck.setChecked(settings.get("hold_final_value", True))

    def getSettings(self):
        settings = {
            "apply_to_all": self.applyAllCheck.isChecked(),
            "target_ids": self.target_ids,
            "effect_id": self.effectCombo.currentData(),
            "duration": self.durationSpin.value(),
            "use_start_value": self.useStartCheck.isChecked(),
            "start_value": self.startValueSpin.value(),
            "end_value": self.endValueSpin.value(),
            "modulation_mode": self.modeCombo.currentData(),
            "fade_curve": self.fadeTypeCombo.currentType(),
            "spline_points": self._parse_spline(),
            "lfo_frequency": self.lfoFrequencySpin.value(),
            "lfo_depth": self.lfoDepthSpin.value(),
            "lfo_offset": self.lfoOffsetSpin.value(),
            "lfo_step": self.lfoStepSpin.value(),
            "python_function": self.pythonEdit.toPlainText(),
            "python_step": self.pythonStepSpin.value(),
            "step_resolution": self.resolutionSpin.value(),
            "hold_final_value": self.holdValueCheck.isChecked(),
        }

        return settings

    @property
    def target_ids(self):
        return self._selected_targets

    @target_ids.setter
    def target_ids(self, value):
        self._selected_targets = list(value)

    def _select_targets(self):
        if self.cueDialog.exec() == self.cueDialog.Accepted:
            self._selected_targets = []
            for cue in self.cueDialog.selected_cues():
                self._selected_targets.append(cue.id)
            self._refresh_target_list()

    def _refresh_target_list(self):
        self.targetList.clear()
        for cue_id in self._selected_targets:
            cue = Application().cue_model.get(cue_id)
            text = cue.name if cue is not None else cue_id
            item = QListWidgetItem(text, self.targetList)
            item.setData(Qt.UserRole, cue_id)

    def _toggle_target_selection(self):
        enabled = not self.applyAllCheck.isChecked()
        self.targetList.setEnabled(enabled)
        self.selectTargetsButton.setEnabled(enabled)

    def _descriptor(self):
        descriptor = EFFECT_MAP.get(self.effectCombo.currentData())
        if descriptor is None:
            descriptor = EFFECT_DESCRIPTORS[0]
        return descriptor

    def _update_ranges(self):
        descriptor = self._descriptor()
        for spin in (self.startValueSpin, self.endValueSpin):
            spin.setRange(descriptor.minimum, descriptor.maximum)
            spin.setSingleStep(descriptor.step)
            spin.setValue(descriptor.default)

        self._toggle_start_spin()

    def _toggle_start_spin(self):
        self.startValueSpin.setEnabled(self.useStartCheck.isChecked())

    def _update_mode_page(self):
        mode = ModulationMode(self.modeCombo.currentData())
        index_map = {
            ModulationMode.Instant: 0,
            ModulationMode.Fade: 1,
            ModulationMode.Spline: 2,
            ModulationMode.LFO: 3,
            ModulationMode.Python: 4,
        }
        self.modeStack.setCurrentIndex(index_map.get(mode, 0))

    def _parse_spline(self):
        points = []
        content = self.splineEdit.toPlainText().strip()
        for line in content.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                time_str, value_str = json.loads(f"[{line}]")
            except Exception:
                try:
                    parts = [part.strip() for part in line.split(",", 1)]
                    time_str, value_str = parts
                except ValueError:
                    continue
            try:
                points.append((float(time_str), float(value_str)))
            except ValueError:
                continue
        return points

    def _serialize_spline(self):
        lines = []
        for time_ms, value in self.spline_points:
            lines.append(f"{time_ms},{value}")
        return "\n".join(lines)


CueSettingsRegistry().add(EffectCueSettings, EffectCue)
