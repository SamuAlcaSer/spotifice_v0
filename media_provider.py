#!/usr/bin/env python3

import hashlib
import json
import logging
import secrets
import signal
import sys
import threading
import uuid
from collections import namedtuple
from datetime import datetime, timezone
from pathlib import Path
from time import monotonic, sleep

import Ice
from Ice import identityToString as id2str

import metadata
from gst_transcoder import GstTranscoder

Ice.loadSlice(f'-I{Ice.getSliceDir()} spotifice_v4.ice')
import Spotifice  # type: ignore # noqa: E402

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("MediaProvider")

LocalTrack = namedtuple('LocalTrack', 'info path')
User = namedtuple('User', 'info salt digest')


def verify_password(password, salt, digest):
    """Comprueba la contraseña: MD5 de (contraseña + salt) contra el digest guardado."""
    calc = hashlib.md5((password + salt).encode('utf-8')).hexdigest()
    try:
        return secrets.compare_digest(calc, digest)
    except TypeError:
        return False


class StreamedFile:
    def __init__(self, track_info, filepath):
        self.track = track_info

        try:
            self.transcoder = GstTranscoder(filepath)
        except Exception as e:
            raise Spotifice.IOError(track_info.id, f"Error opening media file: {e}")

    def read(self, size):
        return self.transcoder.read(size)

    def close(self):
        try:
            self.transcoder.close()
        except Exception as e:
            logger.error(f"Error closing file for track '{self.track.id}': {e}")

    def __repr__(self):
        return f"<StreamState '{self.track.id}'>"


class SecureStreamManagerI(Spotifice.SecureStreamManager):
    """Sesión de un usuario autenticado, con un alquiler (lease) que caduca."""

    def __init__(self, provider, user_info, render_id):
        self.provider = provider
        self.user_info = user_info
        self.render_id = id2str(render_id)
        self.stream = None  # StreamedFile del flujo abierto (o None)

        # los rellena provider.open_session() al registrar la sesión
        self.adapter = None
        self.identity = None

        self.last_activity = monotonic()

    # ---- Alquiler (lease) ----
    def touch(self):
        self.last_activity = monotonic()

    def is_expired(self):
        return monotonic() - self.last_activity > self.provider.session_timeout

    def release_stream(self):
        """Cierra el flujo abierto (si lo hay). Uso interno."""
        if self.stream:
            self.stream.close()
            self.stream = None
            logger.info(f"Closed stream for render '{self.render_id}'")

    # ---- Session ----
    def get_user_info(self, current=None):
        return self.user_info  # no renueva el alquiler

    def close(self, current=None):
        self.provider.close_session(self)

    def is_alive(self, current=None):
        return not self.is_expired()  # no renueva el alquiler

    def renew(self, current=None):
        self.touch()

    # ---- SecureStreamManager ----
    def open_stream(self, track_id, current=None):
        self.touch()

        with self.provider.lock:
            track = self.provider.get_track(track_id)

            self.release_stream()
            self.stream = StreamedFile(track.info, track.path)

        logger.info("Open stream for track '{}' on render '{}'".format(
            track.info.title, self.render_id))

    def close_stream(self, current=None):
        with self.provider.lock:
            self.release_stream()

    def get_chunk(self, chunk_size, current=None):
        self.touch()

        with self.provider.lock:
            if self.stream is None:
                raise Spotifice.StreamError(self.render_id, "No open stream for render")

            try:
                data = self.stream.read(chunk_size)
                if not data:
                    logger.info(f"Track exhausted: '{self.stream.track.title}'")
                    self.release_stream()
                return data

            except Exception as e:
                raise Spotifice.IOError(
                    self.stream.track.id, f"Error reading file: {e}")


class MediaProviderI(Spotifice.MediaProvider):
    def __init__(self, media_dir, users_file='users.json', session_timeout=300):
        self.media_dir = Path(media_dir)
        self.users_file = Path(users_file)
        self.session_timeout = session_timeout  # segundos
        self.tracks = {}  # track_id -> LocalTrack
        self.users = {}  # username -> User
        self.sessions = {}  # identidad (str) -> SecureStreamManagerI
        self.lock = threading.RLock()  # protege sesiones y flujos
        self.load_media()
        self.load_users()

    def get_track(self, track_id):
        try:
            return self.tracks[track_id]
        except KeyError:
            raise Spotifice.TrackError(track_id, "Track not found")

    def load_media(self):
        for filepath in sorted(Path(self.media_dir).iterdir()):
            if not filepath.is_file() or filepath.suffix.lower() != ".mp3":
                continue

            try:
                info = self.track_info(filepath)
            except metadata.UnreadableFile as e:
                logger.warning(f"Skipping '{filepath.name}': {e}")
                continue

            self.tracks[info.id] = LocalTrack(info, filepath)

        logger.info(f"Load media:  {len(self.tracks)} tracks")

    @staticmethod
    def track_info(filepath):
        return Spotifice.TrackInfo(
            id=metadata.identify(filepath),
            title=metadata.title(filepath))

    def load_users(self):
        try:
            data = json.loads(self.users_file.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                raise ValueError("a JSON object was expected")
        except Exception as e:
            logger.error(f"Could not load users file '{self.users_file}': {e}")
            return

        for username, entry in data.items():
            try:
                self.users[username] = self.read_user(username, entry)
            except Exception as e:
                logger.warning(f"Skipping user '{username}': {e}")

        logger.info(f"Load users:  {len(self.users)} users")

    @staticmethod
    def read_user(username, entry):
        # created_at viene en ISO-8601 y UserInfo lo transporta en segundos desde epoch
        created_at = datetime.fromisoformat(entry["created_at"].replace("Z", "+00:00"))
        if created_at.tzinfo is None:
            created_at = created_at.replace(tzinfo=timezone.utc)

        info = Spotifice.UserInfo(
            username=username,
            fullname=entry["fullname"],
            email=entry["email"],
            created_at=int(created_at.timestamp()))

        return User(info, entry["salt"], entry["digest"])

    # ---- Registro de sesiones ----
    def open_session(self, user_info, render_id, adapter):
        """Crea una sesión nueva, la registra y devuelve su proxy."""
        servant = SecureStreamManagerI(self, user_info, render_id)
        proxy = adapter.addWithUUID(servant)  # un objeto nuevo por cada sesión

        servant.adapter = adapter
        servant.identity = proxy.ice_getIdentity()
        with self.lock:
            self.sessions[id2str(servant.identity)] = servant

        return proxy

    def close_session(self, session):
        """Cierra una sesión (por close() o por caducidad): el objeto desaparece."""
        with self.lock:
            session.release_stream()

            if self.sessions.pop(id2str(session.identity), None) is None:
                return  # ya estaba cerrada

            try:
                session.adapter.remove(session.identity)
            except Ice.ObjectAdapterDeactivatedException:
                pass

        logger.info(f"Session closed for user '{session.user_info.username}'")

    def expire_sessions(self):
        """Cierra las sesiones cuyo alquiler ha caducado. Se invoca periódicamente."""
        with self.lock:
            for session in list(self.sessions.values()):
                if session.is_expired():
                    logger.info(f"Session of user '{session.user_info.username}' expired")
                    self.close_session(session)

    # ---- MusicLibrary (pública) ----
    def get_all_tracks(self, current=None):
        return [each.info for each in self.tracks.values()]

    def get_track_info(self, track_id, current=None):
        return self.get_track(track_id).info

    # ---- AuthManager ----
    def authenticate(self, media_render, username, password, current=None):
        if media_render is None or not media_render.ice_getIdentity().name:
            raise Spotifice.BadReference(reason="Invalid MediaRender reference")

        user = self.users.get(username)
        if user is None or not verify_password(password, user.salt, user.digest):
            logger.warning(f"Authentication failed for user '{username}'")
            raise Spotifice.AuthError(username, "Invalid credentials")

        proxy = self.open_session(user.info, media_render.ice_getIdentity(), current.adapter)
        logger.info(f"User '{username}' authenticated")

        return Spotifice.SecureStreamManagerPrx.uncheckedCast(proxy)

    def is_valid_session(self, session, current=None):
        if session is None:
            raise Spotifice.BadReference(reason="Invalid session reference")

        with self.lock:
            servant = self.sessions.get(id2str(session.ice_getIdentity()))
            return servant is not None and not servant.is_expired()


def shutdown_on_interrupt(ic):
    def shutdown(*_):
        ic.shutdown()

    if threading.current_thread() is threading.main_thread():
        signal.signal(signal.SIGINT,  shutdown)
        signal.signal(signal.SIGTERM, shutdown)


def main(ic):
    shutdown_on_interrupt(ic)

    properties = ic.getProperties()
    identity = properties.getPropertyWithDefault(
        'Spotifice.MediaProvider.Identity',  str(uuid.uuid1()))
    media_dir = properties.getPropertyWithDefault(
        'Spotifice.MediaProvider.Content', 'media')
    users_file = properties.getPropertyWithDefault(
        'Spotifice.MediaProvider.UsersFile', 'users.json')
    session_timeout = float(properties.getPropertyWithDefault(
        'Spotifice.MediaProvider.SessionTimeoutSecs', '300'))
    servant = MediaProviderI(Path(media_dir), Path(users_file), session_timeout)

    adapter = ic.createObjectAdapter("Spotifice.MediaProviderAdapter")
    proxy = adapter.add(servant, ic.stringToIdentity(identity))
    logger.info(f"MediaProvider: {proxy}")

    adapter.activate()

    # El provider revisa las sesiones periódicamente, aunque no reciba invocaciones
    interval = max(0.05, min(0.5, session_timeout / 4))
    while not ic.isShutdown():
        servant.expire_sessions()
        sleep(interval)

    logger.info("Server shutdown")


if __name__ == "__main__":
    if len(sys.argv) < 2:
        sys.exit("Usage: media_provider.py --Ice.Config=<config-file>")

    with Ice.initialize(sys.argv) as communicator:
        main(communicator)
