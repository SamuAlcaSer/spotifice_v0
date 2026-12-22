#!/usr/bin/env python3

import logging
import signal
import sys
import threading
import uuid
from contextlib import contextmanager
from functools import partial
from time import sleep

import Ice
from Ice import identityToString as id2str

from gst_player import GstPlayer

Ice.loadSlice(f'-I{Ice.getSliceDir()} spotifice_v3.ice')
import Spotifice  # type: ignore # noqa: E402

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("MediaRender")


class MediaRenderI(Spotifice.MediaRender):
    def __init__(self, player):
        self.player = player
        self.provider = None
        self.stream_manager = None  # SecureStreamManager: la sesión autenticada
        self.current_track = None

    def ensure_player_stopped(self):
        if self.player.is_playing():
            raise Spotifice.PlayerError(reason="Already playing")

    def ensure_provider_bound(self):
        if not self.provider:
            raise Spotifice.BadReference(reason="No MediaProvider bound")

    # --- RenderConnectivity ---

    def bind_media_provider(self, media_provider, secure_stream_manager, current=None):
        if media_provider is None or secure_stream_manager is None:
            raise Spotifice.BadReference(
                reason="Invalid MediaProvider or SecureStreamManager reference")

        try:
            media_provider.ice_timeout(500).ice_ping()
        except Ice.LocalException as e:
            raise Spotifice.BadReference(reason=f"MediaProvider not reachable: {e}")

        try:
            secure_stream_manager.ice_timeout(500).ice_ping()
        except Ice.LocalException as e:
            raise Spotifice.BadReference(reason=f"SecureStreamManager not available: {e}")

        self.provider = media_provider
        self.stream_manager = secure_stream_manager
        logger.info(f"Bound to MediaProvider '{id2str(media_provider.ice_getIdentity())}'")

    def unbind_media_provider(self, current=None):
        try:
            self.stop(current)
        except Spotifice.PlayerError as e:
            logger.error(f"Unbinding despite stop failure: {e.reason}")

        self.provider = None
        self.stream_manager = None
        logger.info("Unbound MediaProvider")

    # --- ContentManager ---

    def load_track(self, track_id, current=None):
        self.ensure_provider_bound()

        try:
            with self.keep_playing_state(current):
                self.current_track = self.provider.get_track_info(track_id)

            logger.info(f"Current track set to: {self.current_track.title}")

        except Spotifice.TrackError as e:
            logger.error(f"Error setting track: {e.reason}")
            raise

    def get_current_track(self, current=None):
        return self.current_track

    # --- PlaybackController ---

    @contextmanager
    def keep_playing_state(self, current):
        playing = self.player.is_playing()
        if playing:
            self.stop(current)
        try:
            yield
        finally:
            if playing:
                self.play(current)

    def play(self, current=None):
        self.ensure_provider_bound()

        if not self.current_track:
            raise Spotifice.TrackError(reason="No track loaded")

        self.ensure_player_stopped()

        try:
            self.stream_manager.open_stream(self.current_track.id)
        except Ice.ObjectNotExistException:
            raise Spotifice.BadReference(reason="Session closed")

        self.player.play(partial(self.read_chunk, self.stream_manager))
        if not self.player.confirm_play_starts():
            raise Spotifice.PlayerError(reason="Failed to confirm playback")

    def read_chunk(self, stream_manager, chunk_size):
        try:
            return stream_manager.get_chunk(chunk_size)
        except Spotifice.IOError as e:
            logger.error(f"Playback of track '{e.item}' aborted: {e.reason}")
        except Spotifice.StreamError as e:
            logger.info(f"Stream closed while reading: {e.reason}")
        except Ice.ObjectNotExistException:
            logger.info("Session closed while reading")
        except Ice.Exception as e:
            logger.critical(e)

    def stop(self, current=None):
        if self.stream_manager:
            try:
                self.stream_manager.close_stream()
            except Ice.ObjectNotExistException:
                logger.info("Session already closed")

        if not self.player.stop():
            raise Spotifice.PlayerError(reason="Failed to confirm stop")

        logger.info("Stopped")


def shutdown_on_interrupt(ic):
    def shutdown(*_):
        ic.shutdown()

    if threading.current_thread() is threading.main_thread():
        signal.signal(signal.SIGINT,  shutdown)
        signal.signal(signal.SIGTERM, shutdown)


def main(ic, player):
    shutdown_on_interrupt(ic)

    servant = MediaRenderI(player)

    properties = ic.getProperties()
    identity = properties.getPropertyWithDefault(
        'Spotifice.MediaRender.Identity',  str(uuid.uuid1()))

    adapter = ic.createObjectAdapter('Spotifice.MediaRenderAdapter')
    proxy = adapter.add(servant, ic.stringToIdentity(identity))
    logger.info(f"MediaRender: {proxy}")

    adapter.activate()
    while not ic.isShutdown():
        sleep(0.5)

    logger.info("Server shutdown.")


if __name__ == "__main__":
    if len(sys.argv) < 2:
        sys.exit("Usage: media_render.py --Ice.Config=<config-file>")

    with Ice.initialize(sys.argv) as communicator, GstPlayer() as player:
        main(communicator, player)
