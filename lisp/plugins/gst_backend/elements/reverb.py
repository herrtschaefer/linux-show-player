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

from PyQt5.QtCore import QT_TRANSLATE_NOOP

from lisp.backend.media_element import ElementType, MediaType
from lisp.plugins.gst_backend.gi_repository import Gst
from lisp.plugins.gst_backend.gst_element import GstMediaElement
from lisp.plugins.gst_backend.gst_properties import GstProperty


class Reverb(GstMediaElement):
    ElementType = ElementType.Plugin
    MediaType = MediaType.Audio
    Name = QT_TRANSLATE_NOOP("MediaElementName", "Reverb")

    wet = GstProperty("echo", "drywet", default=0.3)
    delay = GstProperty("echo", "delay", default=0.3)
    feedback = GstProperty("echo", "feedback", default=0.4)

    def __init__(self, pipeline):
        super().__init__(pipeline)

        self.echo = Gst.ElementFactory.make("audioecho", None)
        self.audio_convert = Gst.ElementFactory.make("audioconvert", None)

        self.pipeline.add(self.echo)
        self.pipeline.add(self.audio_convert)

        self.echo.link(self.audio_convert)

    def sink(self):
        return self.echo

    def src(self):
        return self.audio_convert
