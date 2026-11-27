"""Starting a video chat: from a local file or a link to a site yt-dlp supports, YouTube among them, with the start
dialog, the video size question, shrinking, the download and the YouTube sign-in. Mixed into the chat list
(chat_list.ChatListFrame), whose dialogs start a chat, and into the chat windows (chat_window.ChatFrame), in which
the chat then starts."""

from __future__ import annotations

import contextlib
import shutil
import tempfile
import threading
from collections.abc import Callable, Collection
from dataclasses import replace
from functools import partial
from pathlib import Path
from typing import Any

import wx

from ..llm.models import AUTO_ROUTER
from ..media import youtube as youtube_sources
from ..media.playlist_files import playlist_options
from ..media.video_size import (
    SIZE_LIMIT,
    ShrinkCancelled,
    base64_size,
    megabytes,
    next_lower_height,
    shrink_video,
    video_height,
)
from ..media.youtube import MAX_HEIGHT_CHOICES, download_video_isolated, needs_sign_in
from ..pipeline.tools import tool_definitions
from ..prompts import system_prompt
from ..providers import LLAMA_CPP, OPENROUTER
from ..request_control import RequestCancelled, RequestControl
from ..settings.config import save_config
from ..storage.session_store import TRANSCRIPT_PENDING
from ..worker_process import run_isolated_task
from . import speech
from .chat_dialogs import SIZE_BACK, SIZE_LOWER, SIZE_SEND, SIZE_SHRINK, SizeDialog, StartChatDialog
from .dialogs import NO_PROFILE, VIDEO_FILES, ask_youtube_sign_in, cookies_description, default_download_dir


class DownloadCancelled(Exception):
    """Raised from the progress hook to stop a download the user cancelled."""


def url_from_clipboard() -> str:
    """Suggests a copied link as the default, so it does not have to be pasted."""
    text = ""
    if wx.TheClipboard.Open():
        try:
            data = wx.TextDataObject()
            if wx.TheClipboard.GetData(data):
                text = data.GetText().strip()
        finally:
            wx.TheClipboard.Close()
    return text if text.startswith(("https://", "http://")) and len(text.split()) == 1 else ""


def _remove_file(path: Path) -> None:
    with contextlib.suppress(OSError):
        path.unlink()


class NewChatMixin:
    """The New video chat part of the main window. Uses the window's config, store, owner_id, status,
    new_button, refresh_sessions, render_current and _send."""

    def on_new(self, _event: wx.CommandEvent) -> None:
        menu = wx.Menu()
        # Read the IDs now: after menu.Destroy() the items are freed and GetId() returns garbage.
        local = menu.Append(wx.ID_ANY, "Start chat from local file").GetId()
        online = menu.Append(wx.ID_ANY, "Start chat from URL").GetId()
        # Returns the chosen ID once the menu has closed, so the next dialog does not open from inside it.
        chosen = self.new_button.GetPopupMenuSelectionFromUser(menu, (0, self.new_button.GetSize().height))
        menu.Destroy()
        if chosen == local:
            self.new_from_local_file()
        elif chosen == online:
            self.new_from_url()

    def new_from_local_file(self) -> None:
        with wx.FileDialog(self, "Choose a local video", wildcard=VIDEO_FILES,
                           style=wx.FD_OPEN | wx.FD_FILE_MUST_EXIST) as dialog:
            if dialog.ShowModal() != wx.ID_OK:
                return
            source = Path(dialog.GetPath())
        start = None
        while True:
            start = self._ask_first_question(online=False, previous=start)
            if not start:
                return
            sent = self._video_to_send(source, online=False)
            if sent != SIZE_BACK:
                break
        if isinstance(sent, Path):
            self._start_chat(source, source.name, *start[:2], sent_video=sent,
                             tools=start[2] if len(start) > 2 else None)

    def new_from_url(self) -> None:
        # Any site yt-dlp supports, not only YouTube.
        with wx.TextEntryDialog(self, "Link to the video or playlist:", "Start chat from URL",
                                url_from_clipboard()) as dialog:
            if dialog.ShowModal() != wx.ID_OK:
                return
            url = dialog.GetValue().strip()
        if not url:
            return
        target_dir = self._download_dir()
        if target_dir is None:
            return
        selected = self._choose_online_video(url, target_dir)
        if selected is None:
            return
        url, downloaded = selected
        start, downloaded_height, height = None, 0, 0
        while True:
            asked_height = self.config.youtube_max_height
            start = self._ask_first_question(online=True, previous=start)
            if not start:
                return
            target_dir = self._download_dir()
            if target_dir is None:
                return
            if not height or self.config.youtube_max_height != asked_height:
                # The first round, or the quality was changed in Advanced; otherwise a file already
                # stepped down stays, e.g. when the user only came back to turn on automatic shrinking.
                height = self.config.youtube_max_height
            lowering = False
            if downloaded is not None and not downloaded_height:
                if downloaded[0].is_file():
                    # Reuse at the setting under which this file was selected.
                    # An explicit Advanced change must request the new quality.
                    downloaded_height = asked_height
                else:
                    downloaded = None
            while True:
                if downloaded is None or downloaded_height != height:
                    # A returned path may be a pre-existing yt-dlp download. Keep the previous
                    # file, including when the replacement fails or the user cancels.
                    downloaded = self._download_with_progress(url, target_dir, height)
                    if not downloaded:
                        return
                    downloaded_height = height
                lower = next_lower_height(height, video_height(downloaded[0]), MAX_HEIGHT_CHOICES)
                if lowering and lower and base64_size(downloaded[0].stat().st_size) > SIZE_LIMIT:
                    # Still too large: the next lower quality, until the video fits.
                    height = lower
                    continue
                sent = self._video_to_send(downloaded[0], online=True, lower_height=lower)
                if sent != SIZE_LOWER:
                    break
                height, lowering = lower, True
            if sent != SIZE_BACK:
                break
        if isinstance(sent, Path):
            path, title, info = downloaded
            self._start_chat(path, title, *start[:2], source_url=url, video_info=info, sent_video=sent,
                             tools=start[2] if len(start) > 2 else None)

    def _choose_online_video(self, url: str, target_dir: Path) -> tuple[str, tuple | None] | None:
        """List metadata first; select one video and reuse an existing completed file."""
        lookup = partial(youtube_sources.list_video_choices,
                         filename_fields=self.config.filename_fields,
                         max_height=self.config.youtube_max_height)
        try:
            listing = self._with_youtube_sign_in(
                lambda cookies: self._lookup_with_progress(lookup, (url,), cookies))
        except RequestCancelled:
            return None
        except Exception as error:
            wx.MessageBox(str(error), 'Could not read video or playlist', wx.OK | wx.ICON_ERROR)
            return None
        chats = [{'source_path': session.source_path, 'source_url': session.source_url}
                 for session in self.store.list_sessions(self.owner_id)]
        entries = playlist_options(listing['entries'], target_dir, chats,
                                   hide_existing_chats=listing['is_playlist'])
        if not entries:
            wx.MessageBox('No videos to choose from. Available videos with a local file and an existing chat '
                          'are hidden; unavailable playlist entries cannot be selected.',
                          'Playlist', wx.OK | wx.ICON_INFORMATION)
            return None
        entry = entries[0]
        if listing['is_playlist']:
            labels = [f"{index}. {item['title']}" +
                      (' (file present, create chat)' if item['local_path'] else '')
                      for index, item in enumerate(entries, 1)]
            with wx.SingleChoiceDialog(self, 'Which playlist video do you want? Videos with a local file '
                                       'and an existing chat are hidden.',
                                       listing.get('title') or 'Choose playlist video', labels) as dialog:
                if dialog.ShowModal() != wx.ID_OK:
                    return None
                index = dialog.GetSelection()
                if not 0 <= index < len(entries):
                    return None
                entry = entries[index]
        existing = None
        if entry['local_path'] is not None:
            metadata = entry.get('info', {})
            try:
                metadata = self._with_youtube_sign_in(
                    lambda cookies: self._lookup_with_progress(youtube_sources.fetch_video_info,
                                                               (entry['url'],), cookies))
            except RequestCancelled:
                return None
            except Exception as error:
                wx.MessageBox('The existing video can still be used, but its full information could not be loaded: '
                              f'{error}', 'Video information unavailable', wx.OK | wx.ICON_WARNING)
            existing = entry['local_path'], entry['title'], metadata
        return entry['url'], existing

    def _video_to_send(self, source: Path, online: bool, lower_height: int | None = None) -> Path | int | None:
        """The file to send for a new chat: the video itself or a shrunk copy in a temporary folder. Returns
        SIZE_BACK or SIZE_LOWER if the user chose that, or None if cancelled. lower_height is the next lower
        quality of an online video, None if there is none."""
        size = source.stat().st_size
        if self.config.auto_shrink:
            return self._shrink_with_progress(source) if base64_size(size) > self._shrink_target() else source
        model = self.config.model_for(self.config.provider)
        if (base64_size(size) <= SIZE_LIMIT or not self.config.check_video_size
                or (model != AUTO_ROUTER and model in self.config.size_check_skipped_models)):
            return source
        with SizeDialog(self, size, model, online, lower_height is not None) as dialog:
            choice = dialog.ShowModal()
            dont_ask = dialog.dont_ask.IsShown() and dialog.dont_ask.GetValue()
        if choice == SIZE_SHRINK:
            return self._shrink_with_progress(source)
        if choice == SIZE_SEND:
            # Remembered only once the first answer arrives, i.e. sending this size really worked.
            self.pending_size_skip = model if dont_ask else ""
            return source
        return choice if choice in (SIZE_BACK, SIZE_LOWER) else None

    def _shrink_target(self) -> int:
        return self.config.shrink_target_mb * 1_000_000

    def _shrink_with_progress(self, source: Path) -> Path | None:
        """Shrinks the video into a temporary folder; _start_chat removes it. None if cancelled or failed."""
        folder = Path(tempfile.mkdtemp(prefix="sceneaccess-"))
        target = folder / (source.stem + ".mp4")
        state: dict[str, Any] = {"fraction": 0.0, "done": False, "cancel": False, "error": None}

        def worker() -> None:
            try:
                shrink_video(source, target, self._shrink_target(), lambda fraction: state.update(fraction=fraction),
                             lambda: state["cancel"])
            except Exception as error:
                state["error"] = error
            finally:
                state["done"] = True

        speech.announce("Shrinking the video…")
        threading.Thread(target=worker, daemon=True).start()
        message = f"Shrinking the video with ffmpeg to at most {megabytes(self._shrink_target())} once sent"
        with wx.GenericProgressDialog("Shrinking the video", message, maximum=100, parent=self,
                                      style=wx.PD_APP_MODAL | wx.PD_CAN_ABORT | wx.PD_ELAPSED_TIME) as dialog:
            while not state["done"]:
                keep_going, _skip = dialog.Update(min(int(state["fraction"] * 100), 99))
                if not keep_going:
                    state["cancel"] = True
                wx.MilliSleep(100)
        if state["cancel"] or state["error"] is not None:
            shutil.rmtree(folder, ignore_errors=True)
            if isinstance(state["error"], ShrinkCancelled) or state["cancel"]:
                self.status.SetLabel("Shrinking the video was cancelled.")
            else:
                wx.MessageBox(str(state["error"]), "Shrinking failed", wx.OK | wx.ICON_ERROR)
            return None
        return target

    def _download_dir(self) -> Path | None:
        """Returns a usable download folder, asking for a new default when it is not available."""
        if self.config.download_dir:
            folder, available = Path(self.config.download_dir), Path(self.config.download_dir).is_dir()
            reason = f"The download folder {folder} does not exist."
        else:
            # Only the Videos folder has to exist; the scene-access subfolder is created.
            folder = default_download_dir()
            available = folder.parent.is_dir()
            reason = f"The Videos folder {folder.parent} does not exist."
        if available:
            try:
                folder.mkdir(exist_ok=True)
                return folder
            except OSError as error:
                reason = f"The download folder {folder} could not be created: {error}"
        with wx.DirDialog(self, f"{reason} Choose the default download folder:",
                          style=wx.DD_DEFAULT_STYLE | wx.DD_DIR_MUST_EXIST) as dialog:
            if dialog.ShowModal() != wx.ID_OK:
                return None
            folder = Path(dialog.GetPath())
        self.config = replace(self.config, download_dir=str(folder))
        save_config(self.config_path, self.config)
        return folder

    def _download_with_progress(self, url: str, target_dir: Path,
                                max_height: int) -> tuple[Path, str, dict[str, Any]] | None:
        filename_fields = self.config.filename_fields
        control = RequestControl()
        state: dict[str, Any] = {"percent": 0, "done": False, "cancel": False, "result": None, "error": None}

        def progress(update: dict[str, Any]) -> None:
            if state["cancel"]:
                raise DownloadCancelled()
            total = update.get("total_bytes") or update.get("total_bytes_estimate")
            if update.get("status") == "downloading" and total:
                state["percent"] = int(update.get("downloaded_bytes", 0) * 100 / total)

        def worker() -> None:
            try:
                state["result"] = download_video_isolated(url, target_dir, max_height, progress, filename_fields,
                                                          self.config.youtube_cookies, control=control)
            except Exception as error:
                state["error"] = error
            finally:
                state["done"] = True

        speech.announce("Downloading video…")
        thread = threading.Thread(target=worker, daemon=True)
        thread.start()
        message = f"Downloading the video (up to {max_height}p) to {target_dir}"
        # The native Windows progress dialog runs in its own thread and may not get the focus, so a screen
        # reader does not announce it until it closes. The generic one is a normal dialog on the main thread.
        with wx.GenericProgressDialog("Downloading the video", message, maximum=100, parent=self,
                                      style=wx.PD_APP_MODAL | wx.PD_CAN_ABORT | wx.PD_ELAPSED_TIME) as dialog:
            while not state["done"]:
                # Video and audio are separate downloads, so the percentage restarts once.
                keep_going, _skip = dialog.Update(min(state["percent"], 99))
                if not keep_going:
                    state["cancel"] = True
                    control.cancel()
                wx.MilliSleep(100)
        thread.join()
        if state["cancel"]:
            notice = (f'The download was cancelled. Native HLS downloads may leave media fragment files in '
                      f'{target_dir}. These are not automatically removed unless owned by this job.')
            self.status.SetLabel(notice)
            speech.announce(notice)
            return None
        if state["error"] is not None:
            if needs_sign_in(state["error"]) and self._ask_youtube_sign_in():
                return self._download_with_progress(url, target_dir, max_height)
            self.status.SetLabel("The video could not be downloaded.")
            wx.MessageBox(str(state["error"]) +
                          f'\n\nNative HLS downloads may leave media fragment files in {target_dir}.',
                          "Download failed", wx.OK | wx.ICON_ERROR)
            return None
        return state["result"]

    def _lookup_with_progress(self, function: Callable, args: tuple, cookies: str) -> Any:
        """Keep wx events responsive while an interruptible lookup runs outside the GUI process."""
        control = RequestControl()
        state: dict[str, Any] = {'done': False, 'result': None, 'error': None}

        def worker() -> None:
            try:
                state['result'] = run_isolated_task(function, args, kwargs={'cookies': cookies},
                                                     control=control, timeout=90)
            except Exception as error:
                state['error'] = error
            finally:
                state['done'] = True

        thread = threading.Thread(target=worker, daemon=True)
        thread.start()
        try:
            with wx.GenericProgressDialog('Video lookup', 'Looking up video information…', parent=self,
                                          style=wx.PD_APP_MODAL | wx.PD_CAN_ABORT | wx.PD_AUTO_HIDE) as dialog:
                while not state['done']:
                    keep_going, _skip = dialog.Pulse()
                    if not keep_going:
                        control.cancel()
                    # Pulse() does not deliver CallAfter callbacks on every wx port.
                    # Yield only when not already yielding; the app-modal dialog keeps
                    # other windows disabled while queued worker updates are handled.
                    wx.YieldIfNeeded()
                    wx.MilliSleep(20)
        finally:
            control.cancel()
            thread.join()
        if state['error'] is not None:
            raise state['error']
        return state['result']

    def _with_youtube_sign_in(self, call: Callable[[str], Any]) -> Any:
        """Runs a YouTube request with the configured cookies; if YouTube asks to sign in, asks where the
        user is signed in and tries again."""
        while True:
            try:
                with wx.BusyCursor():
                    return call(self.config.youtube_cookies)
            except Exception as error:
                if not (needs_sign_in(error) and self._ask_youtube_sign_in()):
                    raise

    def _ask_youtube_sign_in(self) -> bool:
        """Asks where the user is signed in to YouTube after YouTube asked to sign in. True to try again."""
        reason = ("YouTube asks to sign in to confirm that this is not a bot."
                  + (f" The current choice ({cookies_description(self.config.youtube_cookies)}) was not enough."
                     if self.config.youtube_cookies else ""))
        choice = ask_youtube_sign_in(self, reason)
        if choice is None:
            return False
        self.config = replace(self.config, youtube_cookies=choice)
        save_config(self.config_path, self.config)
        return True

    def _ask_first_question(self, online: bool,
                            previous: tuple[str, str] | tuple[str, str, tuple[str, ...]] | None = None
                            ) -> tuple[str, str, tuple[str, ...]] | None:
        """Returns the question, profile name and the keys of the chosen tools, or None if cancelled. previous
        refills the dialog when the user came back from the size question."""
        question, profile = previous[:2] if previous else ("Describe this video.", self.config.profile)
        # A new chat starts with all tools and the transcript mode from Settings; coming back from the size
        # question keeps the choices.
        tools = previous[2] if previous and len(previous) > 2 else None
        config = self.config
        transcribe = getattr(self, "chat_transcribe", config.transcribe) if previous else config.transcribe
        with StartChatDialog(self, config.profiles, profile or NO_PROFILE, online=online,
                             max_height=config.youtube_max_height,
                             auto_shrink=config.auto_shrink, shrink_target_mb=config.shrink_target_mb,
                             question=question, tools=tools, llama_cpp=config.provider == LLAMA_CPP,
                             openrouter_key=bool(self.openrouter_key()), transcribe=transcribe) as dialog:
            if dialog.ShowModal() != wx.ID_OK:
                return None
            question, profile = dialog.value()
            tools = dialog.chosen_tools()
            self.chat_transcribe = dialog.chosen_transcribe()
            # The profile and the advanced settings are preselected next time.
            chosen = replace(config, profile=profile or NO_PROFILE, youtube_max_height=dialog.max_height,
                             auto_shrink=dialog.auto_shrink, shrink_target_mb=dialog.shrink_target_mb)
        if chosen != config:
            self.config = chosen
            save_config(self.config_path, self.config)
        return (question, profile, tools) if question else None

    def _start_chat(self, source: Path, title: str, question: str, profile: str, *, source_url: str = "",
                    video_info: dict[str, Any] | None = None, sent_video: Path | None = None,
                    tools: Collection[str] | None = None) -> None:
        """tools holds the keys of the chosen tools (see tools.tool_key); None chooses all."""
        skip_model, self.pending_size_skip = self.pending_size_skip, ""
        provider = self.config.provider
        transcribe = getattr(self, "chat_transcribe", self.config.transcribe)
        try:
            # Reading a large video can take a while, and one that does not fit into memory fails here.
            with wx.BusyCursor():
                self.current = self.store.create_session(
                    # No model of its own: the chat follows Settings until Chat settings gives it one.
                    owner_id=self.owner_id, source_path=source, title=title, model="", initial_question=question,
                    # Frozen for this chat: they precede the video in every request (see VideoSession).
                    system_prompt=system_prompt(self.config.profile_text(profile)),
                    tools=tool_definitions(online_video=bool(source_url), web_search=provider == OPENROUTER,
                                           local_web_search=provider == LLAMA_CPP, chosen=tools),
                    source_url=source_url, video_info=video_info,
                    # The first request decides whether this model needs a transcript of the sound.
                    transcript_state=TRANSCRIPT_PENDING, audio_only=self.config.audio_only_auto, sent_video=sent_video,
                    provider=provider, transcribe=transcribe,
                    section_seconds=self.config.llama_cpp_section_seconds if provider == LLAMA_CPP else 0)
        except (OSError, MemoryError) as error:
            wx.MessageBox(f"The video could not be loaded: {error or type(error).__name__}", "Video not loaded",
                          wx.OK | wx.ICON_ERROR)
            return
        finally:
            if sent_video and sent_video != source:
                # A shrunk copy; the chat now keeps it as its stored video.
                shutil.rmtree(sent_video.parent, ignore_errors=True)
        self.size_skip_after_answer = (self.current.id, skip_model) if skip_model else None
        self.refresh_sessions()
        self.render_current()
        self._send(question, initial=True)
