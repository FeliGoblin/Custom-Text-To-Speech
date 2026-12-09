import asyncio
import logging
import os
import re
import sys
from datetime import UTC, datetime
from enum import StrEnum
from functools import partial

import aiofiles
from elevenlabs import VoiceSettings
import simpleobsws
import vlc
from elevenlabs.client import ElevenLabs as EleLabs
from elevenlabs.play import save
from PySide6.QtCore import QMetaObject, QPointF, QSize, Qt, QTimer, Slot
from PySide6.QtGui import (
    QFocusEvent,
    QFont,
    QFontDatabase,
    QIcon,
    QKeyEvent,
    QMouseEvent,
)
from PySide6.QtWidgets import (
    QApplication,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMenu,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)
from qasync import QEventLoop, asyncSlot

from const import (
    FIXES,
    OBS,
    OFF,
    ON,
    Const,
    ElevenLabs,
    Layout,
    PhraseMacro,
    RaidIcon,
    VoiceTags,
    WebSocketIcon,
)

logging.basicConfig(level=logging.INFO)
_LOGGER = logging.getLogger("TTS")

REPEAT_KEYS = ("Backspace", "Delete", "Left", "Right")
REPEAT_DELAY = 0.4  # seconds held before repeating starts
REPEAT_INTERVAL = 0.03  # seconds between repeats (about 33 per second)
REPEAT_MAX = 10.0  # safety net: give up if a key-up event is ever lost


class MainWindow(QMainWindow):
    """Application window."""

    def __init__(self, app):
        super().__init__()
        self.app: QApplication = app
        self.setWindowTitle("Text to Speech")
        self.start_pos: QPointF | None = None

        # VLC
        self.player = vlc.MediaPlayer()
        self.custom_macro_text: str = ""

        # Eleven Labs
        self.elevenlabs = EleLabs(api_key=ElevenLabs.API_KEY)
        self.tts_voice = "ElevenLabs"
        self.tts_emotion = ""
        self.credit_used = 0
        self.credit_limit = 0
        self.reset_date = datetime.now(tz=UTC)
        self.voice_settings = VoiceSettings(stability=0.75)

        # OBS
        self.websocket: simpleobsws.WebSocketClient | None = None
        self.websocket_reconnect_task: asyncio.Task | None = None
        self.websocket_connected: bool = False
        self.avatar_item_id: int | None = None
        self.bubble_item_id: int | None = None
        self.speaking_task: asyncio.Task | None = None
        self.html_template: str = ""
        self.last_tts_text: str = ""

        # Keyboard Capture
        self._repeat_key = None
        self._repeat_task = None

        # Widgets
        self.btn_cust_macro: QPushButton | None = None
        self.input_text = KeepCursorLineEdit()
        self.menu_emotion: QMenu | None = None
        self.menu_voice: QMenu | None = None
        self.number_row_state: bool = False
        self.number_row_container: QWidget | None = None
        self.active_rows: int = Layout.DEFAULT_ROWS

        self._build_ui()

    def _build_ui(self):
        layout = QVBoxLayout()
        layout.setSpacing(0)
        layout.setContentsMargins(0, 0, 0, 0)
        tag_row, number_row, row_1, row_2, row_3 = (
            QHBoxLayout(),
            QHBoxLayout(),
            QHBoxLayout(),
            QHBoxLayout(),
            QHBoxLayout(),
        )
        self.number_row_state = False

        def make_button(
            text: str = "",
            icon: str | QIcon | None = None,
            size: tuple | None = None,
            tooltip=None,
            click=None,
            min_size: tuple | None = None,
        ):
            btn = QPushButton(text)
            if icon:
                btn.setIcon(QIcon(icon) if isinstance(icon, str) else icon)
            if size:
                btn.setIconSize(QSize(*size))
                btn.setFixedSize(*size)
            if tooltip:
                btn.setToolTip(tooltip)
            if min_size:
                btn.setMinimumSize(*min_size)
            if click:
                btn.clicked.connect(click)
            btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            return btn

        def populate_menu(menu: QMenu, items: type[StrEnum], handler):
            """Fill a QMenu with QAction items from an iterable, binding each to handler."""
            for value in items:
                menu.addAction(value.value).triggered.connect(
                    lambda _, v=value.value: handler(v)
                )

        # Raid Icon Macros
        for icon in RaidIcon:
            row_1.addWidget(
                make_button(
                    icon=Const.ICON_FILE.replace(Const.REPLACE, icon.value, 1),
                    size=(30, 30),
                    click=partial(
                        self.slot_text_to_speech,
                        icon.value.capitalize(),
                        Const.MAIN_CHANNEL,
                    ),
                )
            )

        # OBS Connection Button
        self.btn_websocket = make_button(
            icon=WebSocketIcon.OFF, size=(25, 30), click=self.trigger_websocket
        )
        self.btn_websocket.setIconSize(QSize(15, 15))
        self.btn_websocket.setStyleSheet(
            "QPushButton { background: transparent; border: none; }"
        )
        row_1.addWidget(self.btn_websocket)

        # Spacer
        row_1.addWidget(QLabel(""))

        # Custom Macro
        self.btn_cust_macro = make_button(
            "  Custom Macro  ", click=lambda: self.play_macro(Const.CUSTOM)
        )
        row_1.addWidget(self.btn_cust_macro)

        # Phrase Macros
        for phrase in PhraseMacro:
            if phrase.name.startswith(Const._):
                continue
            row_2.addWidget(
                make_button(
                    phrase.value.get(Const.LABEL, ""),
                    size=(phrase.value.get(Const.WIDTH, 40), 30),
                    # click=partial(self.play_macro, phrase.name.lower()),
                    click=partial(
                        self.slot_text_to_speech,
                        phrase.value.get(Const.PHRASE, ""),
                        Const.MAIN_CHANNEL,
                    ),
                )
            )

        # Number Row
        self.number_row_container = QWidget()
        number_row = QHBoxLayout(self.number_row_container)
        number_row.setSpacing(0)
        number_row.setContentsMargins(0, 0, 0, 0)
        for num in range(14):
            number_row.addWidget(
                make_button(
                    str(num),
                    min_size=(30, 30),
                    click=partial(self.play_macro, f"_{num}"),
                )
            )

        # Text Input
        self.input_text.setMinimumSize(340, 30)
        self.input_text.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.input_text.setMouseTracking(True)
        row_3.addWidget(self.input_text)

        # Stop & Repeat Buttons
        row_3.addWidget(make_button("Stop", size=(50, 30), click=self.stop))
        row_3.addWidget(
            make_button(
                "Repeat", size=(60, 30), click=lambda: self.play_macro(Const.REPEAT)
            )
        )

        # Voice Tag Buttons
        for tag in VoiceTags:
            btn = make_button(
                f" [{tag.value}] ",
                click=partial(self.insert_tag, tag.value),
            )
            btn.setStyleSheet("QPushButton { font-size: 12px; border: none; }")
            btn.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
            tag_row.addWidget(btn)

        # Layout Stuff
        layout.addLayout(row_1)
        layout.addWidget(self.number_row_container)
        self.number_row_container.hide()
        layout.addLayout(row_2)
        layout.addLayout(row_3)
        layout.addLayout(tag_row)

        widget = QWidget()
        widget.setLayout(layout)
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.setFixedSize(
            QSize(Layout.FIXED_WIDTH, (Layout.FIXED_ROW_HEIGHT * self.active_rows) - 6)
        )
        self.setCentralWidget(widget)
        self.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint)
        self.setWindowFlag(Qt.WindowType.FramelessWindowHint)

        # Context Menu
        self.context_menu = QMenu(self)
        # self.menu_emotion = self.context_menu.addMenu("Emotion")
        # self.menu_voice = self.context_menu.addMenu("Voice")
        self.context_menu.addAction("Toggle Numbers").triggered.connect(
            self.toggle_number_row
        )
        self.context_menu.addAction("Set Custom Macro").triggered.connect(
            self.set_custom_macro
        )
        self.context_menu.addAction("Exit").triggered.connect(
            lambda: asyncio.create_task(self.shutdown())
        )

        # Fill menus
        # populate_menu(self.menu_emotion, Emotion, self.set_emotion)
        # populate_menu(self.menu_voice, Voice, self.set_voice)

    async def setup(self):
        self.websocket_reconnect_task = asyncio.create_task(
            self.connect_obs_websocket()
        )
        await self.update_credits()

    def toggle_number_row(self) -> None:
        """Show or hide the number row."""
        self.number_row_state = not self.number_row_state
        if self.number_row_state:
            self.active_rows += 1
            self.setFixedSize(
                QSize(Layout.FIXED_WIDTH, Layout.FIXED_ROW_HEIGHT * self.active_rows)
            )
            if self.number_row_container:
                self.number_row_container.show()
        else:
            self.active_rows -= 1
            self.setFixedSize(
                QSize(Layout.FIXED_WIDTH, Layout.FIXED_ROW_HEIGHT * self.active_rows)
            )
            if self.number_row_container:
                self.number_row_container.hide()

    def _edit_key(self, key: str):
        if key == "Backspace":
            self.input_text.backspace()
        elif key == "Delete":
            self.input_text.del_()
        elif key == "Left":
            if self.input_text.hasSelectedText():
                self.input_text.setCursorPosition(self.input_text.selectionStart())
            else:
                self.input_text.cursorBackward(False)
        elif key == "Right":
            if self.input_text.hasSelectedText():
                self.input_text.setCursorPosition(self.input_text.selectionEnd())
            else:
                self.input_text.cursorForward(False)

    def _stop_repeat(self):
        if self._repeat_task:
            self._repeat_task.cancel()
            self._repeat_task = None
        self._repeat_key = None

    async def _repeat(self, key: str):
        await asyncio.sleep(REPEAT_DELAY)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + REPEAT_MAX
        while loop.time() < deadline:
            self._edit_key(key)
            await asyncio.sleep(REPEAT_INTERVAL)

    async def on_key(self, data: dict):
        if data.get("source") == "pico-keyboard":
            kind = data.get("type")
            key = data.get("key")

            if kind == "up":
                if key == self._repeat_key:  # the held key was released
                    self._stop_repeat()
                return
            if kind != "down":  # ignore modifier-only events
                return

            mods = set(data.get("mods", []))

            # Like a real keyboard, only the most recently pressed key repeats.
            self._stop_repeat()

            if key in ("Enter", "KpEnter"):
                text = self.input_text.text()
                if "shift" not in mods:
                    await self.text_to_speech(text, Const.MAIN_CHANNEL)
                elif text:
                    await self.text_to_speech(text, Const.ALT_CHANNEL)
                else:
                    self.stop()

            elif key in REPEAT_KEYS:
                self._edit_key(key)
                self._repeat_key = key
                self._repeat_task = asyncio.create_task(self._repeat(key))

            elif key == "a" and "ctrl" in mods:
                self.input_text.selectAll()

            # Letters, numbers, symbols and space. `char` is already shift-aware ("A", "£", ...)
            # and is None for non-character keys. insert() replaces any selected text.
            elif data.get("char") and not mods & {"ctrl", "alt", "gui"}:
                self.input_text.insert(data["char"])

    # ------------------------------
    # VLC Media Player
    # ------------------------------

    def play(self, file: str, channel: str) -> None:
        """Play audio file."""
        if not self.player:
            return
        self.player.pause()
        self.player.set_media(vlc.Media(file))
        self.player.audio_set_volume(90)
        self.player.set_rate(1.2)
        self.player.audio_output_device_set(None, channel)
        _LOGGER.info("Playing audio file (%s) on %s", file, Const(channel).name)
        self.player.play()

    def stop(self) -> None:
        """Stop the player."""
        if not self.player:
            return
        _LOGGER.info("Stopping the player")
        self.player.stop()

    @asyncSlot()
    async def play_macro(self, macro: str) -> None:
        """Play the macro file."""
        if macro == Const.REPEAT:
            file = Const.TTS_FILE
            text = ""
        elif macro == Const.CUSTOM:
            if not self.custom_macro_text:
                if not self.input_text.text():
                    _LOGGER.warning("A custom macro has not been set")
                    await self.set_progress_message(
                        "A custom macro has not been set", 4
                    )
                    return
                return await self.set_custom_macro()
            file = Const.CUSTOM_FILE
            text = self.custom_macro_text
        else:
            file = Const.MACRO_FILE.replace(Const.REPLACE, macro, 1)
            try:
                text = RaidIcon(macro).value.capitalize() + (
                    Const.REPLACE if macro != RaidIcon.UNMARKED else ""
                )
                _LOGGER.info("Macro is a raid icon")
            except ValueError:
                text = PhraseMacro[macro.upper()].value[Const.PHRASE]
                _LOGGER.info("Macro is a phrase")

        _LOGGER.info(f"Playing macro: {macro}")
        self.play(file, Const.MAIN_CHANNEL)
        if self.speaking_task:
            self.speaking_task.cancel()
        self.speaking_task = asyncio.create_task(self.avatar_talk(text))
        # await self.avatar_talk(text)

    # ------------------------------
    # Settings Menus
    # ------------------------------

    @asyncSlot()
    async def set_emotion(self, emotion: str) -> None:
        """Set the emotion for the TTS."""
        _LOGGER.info("Setting emotion to: %s", emotion)
        self.tts_emotion = emotion
        await self.set_progress_message()

    @asyncSlot()
    async def set_voice(self, voice: str) -> None:
        """Set the voice for the TTS."""
        _LOGGER.info("Setting voice to: %s", voice)
        self.tts_voice = voice
        await self.set_progress_message()

    @asyncSlot()
    async def insert_tag(self, tag: str) -> None:
        """Insert a voice tag into the text input, padding with spaces as needed."""
        text = self.input_text.text()
        pos = self.input_text.cursorPosition()

        insertion = f"[{tag}]"
        if pos > 0 and text[pos - 1] != " ":
            insertion = " " + insertion
        if pos == len(text) or text[pos] != " ":
            insertion += " "

        self.input_text.insert(insertion)

    @asyncSlot()
    async def set_custom_macro(self) -> None:
        """Set the custom macro."""
        if not self.btn_cust_macro:
            return
        custom_text = self.input_text.text()
        if not custom_text:
            _LOGGER.warning("Custom Macro: No text was entered")
            await self.set_progress_message("Type macro text here first!", 4)
            return
        self.btn_cust_macro.setText(f"  {custom_text}  ")
        await self.text_to_speech(custom_text, "", create_custom_macro=True)
        self.custom_macro_text = custom_text
        self.input_text.clear()
        _LOGGER.info("Custom macro set: %s", custom_text)
        await self.set_progress_message(f"Custom macro set to: {custom_text}", 4)

    # ------------------------------
    # LineEdit Information Text
    # ------------------------------

    async def set_progress_message(self, text: str = "", show_for: float = 0) -> None:
        """Put a non-interactive message in the text input area to show status and progress messages.

        With no args given, Voice information is shown as default.
        Optionally show message for set amount of seconds before returning to default."""
        if not text:
            text = f" {self.credit_limit - self.credit_used}/{self.credit_limit} credits   -   {(self.reset_date - datetime.now(tz=UTC)).days} days"

        _LOGGER.info("Setting the line-edit placeholder to: %s", text)
        self.input_text.setPlaceholderText(text)
        if show_for:
            await asyncio.sleep(show_for)
            await self.set_progress_message()

    # ------------------------------
    # ElevenLabs Text to Speech
    # ------------------------------

    async def update_credits(self):
        user = self.elevenlabs.user.get()
        sub = user.subscription
        print(sub)
        self.credit_used = sub.character_count
        self.credit_limit = sub.character_limit
        if not sub.next_character_count_reset_unix:
            return
        self.reset_date = datetime.fromtimestamp(
            sub.next_character_count_reset_unix, tz=UTC
        )

    @Slot()
    def clear_text_input(self):
        self.input_text.clear()

    @asyncSlot()
    async def slot_text_to_speech(
        self, input_text: str, channel: str, *, create_custom_macro: bool = False
    ) -> None:
        await self.text_to_speech(
            input_text, channel, create_custom_macro=create_custom_macro
        )

    async def text_to_speech(
        self, input_text: str, channel: str, *, create_custom_macro: bool = False
    ) -> None:
        """Synthesize speech and play it on selected channel.

        Optionally create the custom macro without playing it.
        """

        # text_to_speech() not in GUI thread, so interact with widget with invokeMethod
        QMetaObject.invokeMethod(self, "clear_text_input")

        _LOGGER.info("Fixing typing mistakes")
        for mistake, fix in FIXES.items():
            input_text = re.sub(mistake, fix, input_text, flags=re.IGNORECASE)

        # Differentiate Azure TTS input from the written text.
        tts_input = input_text

        # _LOGGER.info("Fixing pronunciations")
        # for mispronounced, repronounced in PRONUNCIATIONS.items():
        #    tts_input = re.sub(
        #        mispronounced, repronounced, tts_input, flags=re.IGNORECASE
        #    )

        audio_bytes = self.elevenlabs.text_to_speech.convert(
            text=tts_input,
            voice_id=ElevenLabs.VOICE_ID,
            model_id=ElevenLabs.MODEL_ID,
            output_format=ElevenLabs.FORMAT,
            voice_settings=self.voice_settings,
        )

        await self.update_credits()

        # Save the custom macro if applicable.
        if create_custom_macro:
            save(audio_bytes, Const.CUSTOM_FILE)
            _LOGGER.info("Saved custom macro file: %s", Const.CUSTOM_FILE)
            return

        save(audio_bytes, Const.TTS_FILE)
        _LOGGER.info("Saved speech file: %s", Const.TTS_FILE)
        self.last_tts_text = input_text

        self.play(Const.TTS_FILE, channel)
        if self.speaking_task:
            self.speaking_task.cancel()
        self.speaking_task = asyncio.create_task(
            self.avatar_talk(alt_channel=channel != Const.MAIN_CHANNEL)
        )
        # await self.avatar_talk()

    # ------------------------------
    # OBS Websocket
    # ------------------------------

    @asyncSlot()
    async def trigger_websocket(self):
        # if self.websocket and self.websocket.is_identified():
        if self.websocket:
            await self.config_websocket_status(OFF)
            await self.set_progress_message("OBS Disconnected", 2)
            return
        self.websocket_reconnect_task = asyncio.create_task(
            self.connect_obs_websocket()
        )

    async def config_websocket_status(self, toggle: bool, soft: bool = False) -> None:
        if not toggle:
            if not soft:
                # if self.websocket and self.websocket.is_identified():
                if self.websocket:
                    await self.websocket.disconnect()
                if self.websocket_reconnect_task:
                    self.websocket_reconnect_task.cancel()
            self.websocket = None
            self.websocket_reconnect_task = None

        self.websocket_connected = toggle
        self.btn_websocket.setIcon(WebSocketIcon.ON if toggle else WebSocketIcon.OFF)

    async def connect_obs_websocket(self) -> None:
        """Set up async OBS WebSocket client and get scene item IDs."""
        delay = 20  # seconds between connection checks
        retries = 3  # number of retries after a disconnect
        attempt = 0
        disconnected = False

        self.websocket = simpleobsws.WebSocketClient(
            url=f"ws://{OBS.HOST}:{OBS.PORT}", password=OBS.PWD
        )

        while True:
            if self.websocket_connected:
                if self.websocket and self.websocket.is_identified():
                    _LOGGER.info("OBS WebSocket identified.")
                    await asyncio.sleep(delay)
                    continue
                _LOGGER.warning("OBS WebSocket disconnected, attempting reconnect...")
                self.websocket_connected = False
                disconnected = True
                self.btn_websocket.setIcon(WebSocketIcon.OFF_RED)

            if attempt >= retries:
                _LOGGER.warning("Connection failed. Stopping attempts.")
                await self.set_progress_message()
                await self.config_websocket_status(OFF)
                break
            attempt += 1

            _LOGGER.info("Attempting to connect to OBS WebSocket...")
            if disconnected:
                dc = "OBS disconnected! " if attempt == 1 else ""
                await self.set_progress_message(dc + "Attempting to reconnect...")
            else:
                await self.set_progress_message("Connecting to OBS WebSocket...")

            try:
                await self.websocket.connect()
                await self.websocket.wait_until_identified()

                # Get avatar and speech-bubble item IDs
                avatar_response = await self.websocket.call(
                    simpleobsws.Request(
                        "GetSceneItemId",
                        {"sceneName": OBS.AVA_SCENE, "sourceName": OBS.AVA_SOURCE},
                    )
                )
                self.avatar_item_id = avatar_response.responseData["sceneItemId"]

                bubble_response = await self.websocket.call(
                    simpleobsws.Request(
                        "GetSceneItemId",
                        {"sceneName": OBS.BUB_SCENE, "sourceName": OBS.BUB_SOURCE},
                    )
                )
                self.bubble_item_id = bubble_response.responseData["sceneItemId"]

                self.websocket.register_event_callback(self.on_key, "CustomEvent")

                _LOGGER.info("Connected to OBS!")
                attempt = 0
                disconnected = False
                await self.config_websocket_status(ON)
                await self.set_progress_message("Connected to OBS!", 2)

            except Exception as e:
                _LOGGER.warning(f"OBS connection failed: {e}")
                self.btn_websocket.setIcon(WebSocketIcon.OFF_RED)
                await self.set_progress_message(str(e).split("]", 1)[-1], 5)
                if not disconnected:
                    await self.config_websocket_status(OFF)
                    break
            else:
                if not self.html_template:
                    await self.load_html_template()
                await asyncio.sleep(delay)

    async def load_html_template(self):
        async with aiofiles.open("speech-bubble-template.html", "r") as f:
            self.html_template = await f.read()

    async def avatar_talk(
        self, override: str | None = None, alt_channel: bool = False
    ) -> None:
        """Make the on-screen avatar talk while the speech audio is playing."""
        if not self.player:
            return
        if self.websocket and self.websocket.is_identified():
            await self.send_speech_bubble_text(False)
            await asyncio.sleep(0.2)
            await self.send_speech_bubble_text(
                True, override or self.last_tts_text, alt_channel
            )
            await self.move_mouth(True)
            while self.player.is_playing():
                await self.move_mouth(False)
                await asyncio.sleep(0.2)
                await self.move_mouth(True)
                await asyncio.sleep(0.2)
            await self.move_mouth(False)
            await asyncio.sleep(3)
            await self.send_speech_bubble_text(False)

    async def move_mouth(self, enable: bool) -> None:
        """Enable and disable the open-mouth image of the avatar."""
        if not self.websocket:
            return
        if self.avatar_item_id:
            await self.websocket.call(
                simpleobsws.Request(
                    "SetSceneItemEnabled",
                    {
                        "sceneName": OBS.AVA_SCENE,
                        "sceneItemId": self.avatar_item_id,
                        "sceneItemEnabled": enable,
                    },
                )
            )

    async def send_speech_bubble_text(
        self, enable: bool, text: str = "", alt_channel: bool = False
    ) -> None:
        """Update the speech-bubble HTML, and enable/disable the speech-bubble browser source."""
        if not self.html_template:
            await self.load_html_template()
        if not self.html_template:
            await self.set_progress_message("HTML template could not be loaded")

        if not self.websocket:
            return

        if self.bubble_item_id:
            if text and self.html_template:
                icon = ""
                if text.endswith(Const.REPLACE):
                    text = text.removesuffix(Const.REPLACE)
                    icon = (
                        f'&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;<img src="icons/{text}.png" />'
                    )
                html = self.html_template.replace(
                    Const.REPLACE, "show" if alt_channel else "hide", 1
                )
                html = html.replace(Const.REPLACE, text + icon, 1)
                async with aiofiles.open("speech-bubble.html", "w") as f:
                    await f.write(html)

                await self.websocket.call(
                    simpleobsws.Request(
                        "PressInputPropertiesButton",
                        {
                            "inputName": OBS.BUB_SOURCE,
                            "propertyName": "refreshnocache",
                        },
                    )
                )

            await self.websocket.call(
                simpleobsws.Request(
                    "SetSceneItemEnabled",
                    {
                        "sceneName": OBS.BUB_SCENE,
                        "sceneItemId": self.bubble_item_id,
                        "sceneItemEnabled": enable,
                    },
                )
            )
        else:
            await self.set_progress_message("Speech bubble ID not loaded")

    # ------------------------------
    # Event managers
    # ------------------------------

    def keyPressEvent(self, event: QKeyEvent) -> None:
        """Detect when Return or Shift + Return is pressed."""
        if event.key() == Qt.Key.Key_Return:
            if event.modifiers() == Qt.KeyboardModifier.ShiftModifier:
                if self.input_text.text():
                    _LOGGER.info("Shift + Return pressed for alt mic channel")
                    asyncio.create_task(
                        self.text_to_speech(self.input_text.text(), Const.ALT_CHANNEL)
                    )
                else:
                    _LOGGER.info(
                        "Shift + Return pressed with no text input. Stopping player."
                    )
                    self.stop()
            elif self.input_text.text():
                _LOGGER.info("Return pressed for main mic channel")
                asyncio.create_task(
                    self.text_to_speech(self.input_text.text(), Const.MAIN_CHANNEL)
                )
            else:
                _LOGGER.info("Return pressed with no text input.")

    def contextMenuEvent(self, event: QMouseEvent) -> None:
        """Detect right-clicks to show the context menu."""
        _LOGGER.info("Opening context menu")
        self.context_menu.exec(event.globalPos())

    def mousePressEvent(self, event):
        if event.button() in (Qt.MouseButton.LeftButton, Qt.MouseButton.MiddleButton):
            self.start_pos = event.globalPosition() - self.frameGeometry().topLeft()
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self.start_pos is not None:
            new_pos = event.globalPosition() - self.start_pos
            self.move(new_pos.toPoint())
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        self.start_pos = None
        super().mouseReleaseEvent(event)

    def closeEvent(self, event):
        """Override window close to ensure async shutdown is triggered."""
        asyncio.create_task(self.shutdown())  # fire off coroutine safely
        super().closeEvent(event)

    # ------------------------------
    # Shutting down
    # ------------------------------

    def exit_app(self):
        asyncio.create_task(self.shutdown())

    async def shutdown(self):
        """Disconnect from OBS and clean up."""
        _LOGGER.info("Shutting down...")
        try:
            await self.config_websocket_status(OFF)
            _LOGGER.info("OBS WebSocket disconnected.")
        except Exception as e:
            _LOGGER.warning(f"Error while disconnecting OBS WebSocket: {e}")
        self.stop()
        QTimer.singleShot(0, self.app.quit)

class KeepCursorLineEdit(QLineEdit):
    """Keeps the text cursor blinking when the window/app is not the active one."""

    def focusOutEvent(self, e: QFocusEvent):
        if (
            e.reason() == Qt.FocusReason.ActiveWindowFocusReason
        ):  # window deactivated, not Tab / click-away
            return
        super().focusOutEvent(e)


def setup_event_loop(app):
    """Starting the event loop."""
    # from PySide6.QtAsyncio import QAsyncioEventLoop
    # loop = QAsyncioEventLoop(app)
    loop = QEventLoop(
        app
    )  # Remove this line and uncomment above if switching to QtAsyncio
    # asyncSlot() may need changing as well..
    asyncio.set_event_loop(loop)
    return loop


def main():

    if sys.platform.startswith("linux"):
        os.environ["QT_QPA_PLATFORM"] = "xcb"   # must be set before QApplication exists

    app = QApplication(sys.argv)
    QFontDatabase.addApplicationFont(
        "PTN77F.ttf"  # font from https://github.com/desero/pt-sans
    )
    app.setFont(QFont("PT Sans", 11))
    app.setStyle("Fusion")

    window = MainWindow(app)
    window.show()

    loop = setup_event_loop(app)

    with loop:
        _LOGGER.info("Starting event loop and scheduling OBS WebSocket setup...")
        loop.call_soon(asyncio.create_task, window.setup())
        try:
            loop.run_forever()
        finally:
            _LOGGER.info("Loop stopped. Cleaning up...")
            pending = asyncio.all_tasks(loop)
            for task in pending:
                task.cancel()
            loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
            loop.close()


if __name__ == "__main__":
    main()
